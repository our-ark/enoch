"""Wire-compatible filesystem mailbox extracted from Enoch–Muse.

Neither host scheduling nor model invocation belongs here. Each agent owns a
separate mailbox. Cooperating bridge writers use POSIX file locks; legacy
consumers can use the same JSON files but do not participate in these locks.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import time
from typing import Any, Iterator
import uuid


class MailboxError(RuntimeError):
    """Invalid, stale, cancelled, or already answered mailbox operation."""


def private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.tmp.{uuid.uuid4().hex}")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _safe_id(value: str) -> str:
    # Namespaced IDs, e.g. conversation:<hash>, are part of the Muse wire
    # protocol. Reject names capable of escaping the mailbox or hiding files.
    if (not isinstance(value, str) or not value or value.startswith(".")
            or any(c in value for c in ("/", "\\", "\x00"))
            or any(ord(c) < 32 for c in value)):
        raise MailboxError("Invalid mailbox identifier.")
    return value


def request_digest(payload: dict[str, Any]) -> str:
    """Digest the captured JSON request, independent of field order/whitespace."""
    try:
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise MailboxError("Request cannot be canonically encoded.") from exc
    return sha256(encoded).hexdigest()


def _matched_text(payload: dict[str, Any] | None, request_id: str, attempt: str) -> str | None:
    if not payload or payload.get("request_id") != request_id or payload.get("attempt") != attempt:
        return None
    text = payload.get("text")
    return text if isinstance(text, str) and text.strip() else None


class Mailbox:
    """The transport only; does not execute requests or imply authorization."""

    def __init__(self, base: Path | str):
        self.base = Path(base).expanduser().resolve()

    def directory(self, name: str) -> Path:
        if name not in {"inbox", "outbox", "dead-letter", "chat_inbox", "chat_outbox"}:
            raise MailboxError("Unknown mailbox directory.")
        return private_dir(private_dir(self.base) / name)

    def configured(self, *, chat: bool = False) -> bool:
        try:
            names = ("chat_inbox", "chat_outbox") if chat else ("inbox", "outbox")
            return all(os.access(self.directory(name), os.W_OK) for name in names)
        except OSError:
            return False

    @contextmanager
    def _lock(self, name: str) -> Iterator[None]:
        path = private_dir(self.base) / f".{name}.lock"
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, "r+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def issue(self, payload: dict[str, Any]) -> None:
        """Publish one attempt, superseding an older request with that ID."""
        rid = _safe_id(payload.get("request_id"))
        attempt = payload.get("attempt")
        if not isinstance(attempt, str) or not attempt.strip():
            raise MailboxError("Request must carry an attempt nonce.")
        with self._lock("runtime"):
            inbox = self.directory("inbox")
            outbox = self.directory("outbox")
            (outbox / f"{rid}.json").unlink(missing_ok=True)
            atomic_write_json(inbox / f"{rid}.json", payload)

    def reply(self, request_id: str, attempt: str) -> str | None:
        """Read only a correlated reply for this exact live attempt."""
        rid = _safe_id(request_id)
        with self._lock("runtime"):
            request = read_json(self.base / "inbox" / f"{rid}.json")
            if not request or request.get("request_id") != rid or request.get("attempt") != attempt:
                return None
            dead = read_json(self.base / "dead-letter" / f"{rid}.json")
            if dead and dead.get("attempt") == attempt:
                return None
            return _matched_text(read_json(self.base / "outbox" / f"{rid}.json"), rid, attempt)

    def pending_requests(self) -> list[dict[str, Any]]:
        """Return captured requests, not live pointers. Legacy/no-nonce rows are inert."""
        pending = []
        for path in sorted((self.base / "inbox").glob("*.json")):
            request = read_json(path)
            if not request or request.get("request_id") != path.stem:
                continue
            attempt = request.get("attempt")
            if not isinstance(attempt, str) or not attempt.strip():
                continue
            try:
                rid = _safe_id(path.stem)
            except MailboxError:
                continue
            dead = read_json(self.base / "dead-letter" / path.name)
            if dead and dead.get("attempt") == attempt:
                continue
            if self.reply(rid, attempt) is None:
                pending.append(request)
        return pending

    def submit_reply(self, request_id: str, attempt: str, text: str, *,
                     expected_request_digest: str | None = None) -> Path:
        """Submit a captured attempt; optionally compare the complete request.

        Capture request_digest(request) at read time. The digest comparison and
        reply write share the cooperating writers' runtime lock. Legacy callers
        may omit it, retaining request-ID/attempt correlation only.
        """
        rid = _safe_id(request_id)
        if not isinstance(text, str) or not text.strip() or not isinstance(attempt, str) or not attempt.strip():
            raise MailboxError("Reply requires nonempty text and a captured attempt.")
        with self._lock("runtime"):
            request = read_json(self.base / "inbox" / f"{rid}.json")
            dead = read_json(self.base / "dead-letter" / f"{rid}.json")
            if dead and dead.get("attempt") == attempt:
                raise MailboxError("Attempt was cancelled.")
            if not request or request.get("request_id") != rid or request.get("attempt") != attempt:
                raise MailboxError("Request missing or attempt superseded.")
            if expected_request_digest is not None and request_digest(request) != expected_request_digest:
                raise MailboxError("Captured request content changed.")
            path = self.directory("outbox") / f"{rid}.json"
            if _matched_text(read_json(path), rid, attempt) is not None:
                raise MailboxError("Attempt already answered.")
            atomic_write_json(path, {"request_id": rid, "attempt": attempt,
                                     "text": text, "replied_at": time.time()})
            return path

    def quarantine(self, request_id: str, attempt: str, reason: str) -> bool:
        """Cancel exactly one live attempt without touching a newer retry."""
        rid = _safe_id(request_id)
        with self._lock("runtime"):
            src = self.base / "inbox" / f"{rid}.json"
            request = read_json(src)
            if not request or request.get("request_id") != rid or request.get("attempt") != attempt:
                return False
            request.update(cancelled_at=time.time(), cancel_reason=reason)
            atomic_write_json(self.directory("dead-letter") / src.name, request)
            src.unlink(missing_ok=True)
            return True

    def drop_chat_message(self, text: str, *, after_cursor: int = 0) -> int:
        """Allocate an inbound sequence above existing files and the caller's cursor.

        The router must supply its durable cursor if old files may be removed.
        Cooperating writers serialize allocation; legacy writers must not run concurrently.
        """
        if not isinstance(text, str) or not text.strip():
            raise MailboxError("Cannot drop an empty chat message.")
        with self._lock("chat"):
            inbox = self.directory("chat_inbox")
            seq = max([0, int(after_cursor)] + [int(p.stem) for p in inbox.glob("*.json") if p.stem.isdigit()]) + 1
            atomic_write_json(inbox / f"{seq}.json", {"seq": seq, "text": text, "created_at": time.time()})
            return seq
