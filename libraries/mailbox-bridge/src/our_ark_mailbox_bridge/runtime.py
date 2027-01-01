"""Reusable text-mailbox AgentRuntime; provider names belong to adapters."""
from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
import threading
import time
from typing import Callable, Sequence
import uuid

from our_ark_provider_kit.contracts import (
    AgentIdentity, AgentRuntimeError, AgentRuntimeTimedOut, ProviderCapabilities,
    ProviderHealth, RuntimeExecutionControl, RuntimeProgress, RuntimeResult,
    RuntimeResultLike,
)
from .transport import Mailbox, MailboxError


@dataclass(frozen=True)
class MailboxModelOption:
    slug: str
    label: str


def _control(session_key: str, progress_callback: Callable[[int, str], None] | None,
             cancellation_event: threading.Event | None,
             execution: RuntimeExecutionControl | None) -> RuntimeExecutionControl:
    if execution is not None:
        return execution
    def progress(event: RuntimeProgress) -> None:
        if progress_callback is not None:
            progress_callback(event.elapsed_seconds, event.stage)
    return RuntimeExecutionControl(session_key=session_key, cancellation_event=cancellation_event,
                                   progress_callback=progress if progress_callback else None)


class MailboxRuntime:
    """Blocking provider over a durable request/reply transport.

    The consumer is supplied by the host adapter. A ``passed`` health check
    attests filesystem access only, never the consumer's availability. The
    sandbox field describes the requested authority; the consumer must enforce
    its own actual sandbox and permissions. No shared inference-context claim.
    """
    provider_kind = "runtime"
    capabilities = ProviderCapabilities(provider_kind="runtime", capabilities=frozenset({
        "runtime.respond", "runtime.execute"}))

    def __init__(self, mailbox: Mailbox, *, name: str, label: str | None = None,
                 root: Path | None = None, poll_seconds: float = 10,
                 timeout_seconds: float = 1800):
        if not name.strip():
            raise ValueError("A provider name is required.")
        if not all(math.isfinite(v) and v > 0 for v in (poll_seconds, timeout_seconds)):
            raise ValueError("Polling and timeout intervals must be finite and positive.")
        self.mailbox = mailbox
        self.name = self.config_section = name
        self.label = label or name
        self._root = root
        self.poll_seconds = poll_seconds
        self.timeout_seconds = timeout_seconds

    def respond(self, identity: AgentIdentity, message: str, cwd: Path | None = None,
                progress_callback: Callable[[int, str], None] | None = None,
                session_key: str = "", image_paths: Sequence[Path] = (),
                execution: RuntimeExecutionControl | None = None) -> RuntimeResultLike:
        return self._call(identity, message, cwd, session_key, "read-only", self._root,
                          image_paths, "respond", _control(session_key, progress_callback, None, execution))

    def act_in_session(self, identity: AgentIdentity, message: str, cwd: Path | None = None,
                       progress_callback: Callable[[int, str], None] | None = None,
                       sandbox: str = "", session_key: str = "",
                       cancellation_event: threading.Event | None = None,
                       state_root: Path | None = None,
                       execution: RuntimeExecutionControl | None = None) -> RuntimeResultLike:
        return self._call(identity, message, cwd, session_key, sandbox or "workspace-write",
                          state_root if state_root is not None else self._root, (), "act_in_session",
                          _control(session_key, progress_callback, cancellation_event, execution))

    def _call(self, identity: AgentIdentity, message: str, cwd: Path | None,
              session_key: str, sandbox: str, state_root: Path | None,
              image_paths: Sequence[Path], kind: str,
              control: RuntimeExecutionControl) -> RuntimeResultLike:
        control.raise_if_stopped()
        request_id = control.request_id or uuid.uuid4().hex
        attempt = uuid.uuid4().hex
        payload = {"request_id": request_id, "attempt": attempt, "kind": kind,
                   "identity": {"name": str(getattr(identity, "name", "") or ""),
                                "mission": str(getattr(identity, "mission", "") or "")},
                   "message": message, "session_key": control.session_key or session_key,
                   "sandbox": sandbox, "cwd": str(cwd) if cwd else "",
                   "state_root": str(state_root) if state_root else "",
                   "image_paths": [str(p) for p in image_paths], "created_at": time.time()}
        try:
            self.mailbox.issue(payload)
        except (MailboxError, OSError) as exc:
            raise AgentRuntimeError(f"Cannot issue mailbox request: {exc}") from exc
        timeout = control.timeout_seconds or self.timeout_seconds
        deadline = time.monotonic() + timeout
        last_progress = control.started_at_monotonic
        try:
            while True:
                control.raise_if_stopped()
                text = self.mailbox.reply(request_id, attempt)
                if text is not None:
                    control.raise_if_stopped()
                    return RuntimeResult(final_text=text, session_id=request_id)
                now = time.monotonic()
                if now >= deadline:
                    raise AgentRuntimeTimedOut(f"{self.label} mailbox wait timed out after {timeout}s (request {request_id}).")
                if now - last_progress >= 60:
                    control.emit_progress(RuntimeProgress(elapsed_seconds=int(now-control.started_at_monotonic),
                                                         stage="mailbox-wait", sandbox=sandbox,
                                                         session_id=request_id))
                    last_progress = now
                time.sleep(min(self.poll_seconds, max(0, deadline-now)))
        except BaseException as exc:
            # Do not cancel another attempt with the same request ID. Preserve
            # the original error if quarantine fails because storage is offline.
            try:
                self.mailbox.quarantine(request_id, attempt,
                                        "timeout" if isinstance(exc, AgentRuntimeTimedOut) else "stopped")
            except (MailboxError, OSError):
                pass
            raise

    def model_summary(self, root: Path | None = None) -> str:
        return f"{self.label} (mailbox runtime provider)"

    def model_options(self) -> tuple[MailboxModelOption, ...]:
        return (MailboxModelOption(f"{self.name}-mailbox", f"{self.label} (mailbox)"),)

    def reset_usage(self) -> None:
        return None

    def health(self, root: Path | None = None) -> ProviderHealth:
        ok = self.mailbox.configured()
        return ProviderHealth(name=f"{self.name} mailbox", passed=ok, command="mailbox check",
                              summary=f"mailbox {self.mailbox.base} {'writable' if ok else 'not writable'}")
