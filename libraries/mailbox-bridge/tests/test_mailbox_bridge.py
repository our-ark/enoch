"""Hermetic tests for a provider-neutral bridge and Muse wire compatibility."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest

LIB = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(LIB / "src"), str(LIB.parent / "provider-kit" / "src")]
from our_ark_mailbox_bridge import Mailbox, MailboxChatClient, MailboxError, MailboxRuntime, request_digest
from our_ark_provider_kit.contracts import (
    AgentRuntime, AgentRuntimeCancelled, AgentRuntimeError, AgentRuntimeTimedOut,
    ChatProvider, ChatProviderError, RuntimeExecutionControl,
)


class MailboxTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.box = Mailbox(Path(temp.name) / "mailbox")

    def issue(self, attempt="nonce-1", rid="conversation:sample"):
        self.box.issue({"request_id": rid, "attempt": attempt, "message": "hello"})
        return rid

    def test_wire_roundtrip_and_permissions(self):
        rid = self.issue()
        request = self.box.pending_requests()[0]
        self.assertEqual(request["request_id"], rid)
        self.assertEqual(request["attempt"], "nonce-1")
        path = self.box.submit_reply(rid, request["attempt"], "answer")
        self.assertEqual(self.box.reply(rid, "nonce-1"), "answer")
        self.assertEqual(self.box.pending_requests(), [])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(json.loads(path.read_text())["request_id"], rid)
        with self.assertRaises(MailboxError):
            self.box.submit_reply(rid, "nonce-1", "duplicate")

    def test_stale_reply_and_quarantine_cannot_touch_retry(self):
        rid = self.issue()
        self.assertTrue(self.box.quarantine(rid, "nonce-1", "timeout"))
        self.assertEqual(self.box.pending_requests(), [])
        with self.assertRaises(MailboxError):
            self.box.submit_reply(rid, "nonce-1", "late")
        self.issue("nonce-2")
        self.assertFalse(self.box.quarantine(rid, "nonce-1", "stopped"))
        with self.assertRaises(MailboxError):
            self.box.submit_reply(rid, "nonce-1", "stale")
        self.box.submit_reply(rid, "nonce-2", "live")
        self.assertEqual(self.box.reply(rid, "nonce-2"), "live")
        self.assertIsNone(self.box.reply(rid, "nonce-1"))

    def test_same_attempt_payload_replacement_rejects_old_digest(self):
        rid = self.issue()
        captured = self.box.pending_requests()[0]
        original = request_digest(captured)
        self.assertEqual(original, request_digest(dict(reversed(list(captured.items())))))
        replacement = {**captured, "message": "changed under same attempt"}
        self.box.issue(replacement)
        with self.assertRaisesRegex(MailboxError, "content changed"):
            self.box.submit_reply(rid, captured["attempt"], "old output",
                                  expected_request_digest=original)
        self.assertIsNone(self.box.reply(rid, captured["attempt"]))
        self.box.submit_reply(rid, captured["attempt"], "new output",
                              expected_request_digest=request_digest(replacement))
        self.assertEqual(self.box.reply(rid, captured["attempt"]), "new output")

    def test_digest_match_does_not_override_cancelled_attempt(self):
        rid = self.issue()
        captured = self.box.pending_requests()[0]
        self.assertTrue(self.box.quarantine(rid, captured["attempt"], "cancel"))
        with self.assertRaises(MailboxError):
            self.box.submit_reply(rid, captured["attempt"], "late",
                                  expected_request_digest=request_digest(captured))

    def test_legacy_consumer_file_compatibility(self):
        rid = self.issue()
        out = self.box.directory("outbox") / f"{rid}.json"
        out.write_text('{"text":"partial"')
        self.assertIsNone(self.box.reply(rid, "nonce-1"))
        for reply in ({"request_id": "wrong", "attempt": "nonce-1", "text": "wrong id"},
                      {"request_id": rid, "attempt": "old", "text": "old retry"}):
            out.write_text(json.dumps(reply))
            self.assertIsNone(self.box.reply(rid, "nonce-1"))
        out.write_text(json.dumps({"request_id": rid, "attempt": "nonce-1", "text": "Muse legacy helper"}))
        self.assertEqual(self.box.reply(rid, "nonce-1"), "Muse legacy helper")

    def test_invalid_ids_and_legacy_requests_are_inert(self):
        for bad in ("../outside", "/outside", "a\\b", ".hidden", ""):
            with self.assertRaises(MailboxError):
                self.issue(rid=bad)
        (self.box.directory("inbox") / "legacy.json").write_text('{"request_id":"legacy"}')
        self.assertEqual(self.box.pending_requests(), [])

    def test_parallel_cooperating_replies_cannot_overwrite(self):
        rid = self.issue()
        def answer(text):
            try:
                self.box.submit_reply(rid, "nonce-1", text)
                return text
            except MailboxError:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            accepted = [v for v in pool.map(answer, ("a", "b")) if v is not None]
        self.assertEqual(len(accepted), 1)
        self.assertEqual(self.box.reply(rid, "nonce-1"), accepted[0])

    def test_concurrent_chat_allocation_and_cursor(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(self.box.drop_chat_message, ["one", "two", "three", "four"]))
        self.assertEqual(sorted(ids), [1, 2, 3, 4])
        self.assertEqual(self.box.drop_chat_message("next", after_cursor=10), 11)
        with self.assertRaises(MailboxError):
            self.box.drop_chat_message("   ")


class RuntimeTests(unittest.TestCase):
    setUp = MailboxTests.setUp
    def runtime(self, name="dot", **kwargs):
        return MailboxRuntime(self.box, name=name, label=name.title(), poll_seconds=.01,
                              timeout_seconds=.75, **kwargs)

    def wait_request(self):
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            reqs = self.box.pending_requests()
            if reqs:
                return reqs[0]
            time.sleep(.005)
        self.fail("runtime did not issue a request")

    def test_runtime_contract_and_two_adapter_names(self):
        for name in ("dot", "muse"):
            runtime = self.runtime(name)
            self.assertIsInstance(runtime, AgentRuntime)
            self.assertEqual(runtime.name, name)
            self.assertTrue(runtime.health().passed)
            self.assertEqual(runtime.model_options()[0].slug, f"{name}-mailbox")
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(runtime.respond, SimpleNamespace(name="Agent", mission="test"),
                                     "calculate", execution=RuntimeExecutionControl(request_id=f"request:{name}", session_key="s1"))
                request = self.wait_request()
                self.assertEqual(request["sandbox"], "read-only")
                self.assertEqual(request["session_key"], "s1")
                self.assertEqual(request["identity"]["name"], "Agent")
                self.box.submit_reply(request["request_id"], request["attempt"], "answer")
                self.assertEqual(future.result(timeout=2).final_text, "answer")

    def test_act_payload_and_distinct_mailbox(self):
        runtime = self.runtime()
        other = Mailbox(self.box.base.parent / "other")
        with ThreadPoolExecutor(max_workers=1) as pool:
            f = pool.submit(runtime.act_in_session, SimpleNamespace(name="Agent", mission="test"),
                            "work", cwd=Path("repo"), state_root=Path("state"), sandbox="workspace-write")
            request = self.wait_request()
            self.assertEqual(other.pending_requests(), [])
            self.assertEqual(request["kind"], "act_in_session")
            self.assertEqual(request["cwd"], "repo")
            self.assertEqual(request["state_root"], "state")
            self.box.submit_reply(request["request_id"], request["attempt"], "done")
            self.assertEqual(f.result(timeout=2).final_text, "done")

    def test_pre_cancel_has_no_mailbox_side_effect(self):
        cancelled = threading.Event(); cancelled.set()
        with self.assertRaises(AgentRuntimeCancelled):
            self.runtime().respond(SimpleNamespace(name="Agent"), "no", execution=RuntimeExecutionControl(cancellation_event=cancelled))
        self.assertFalse(self.box.base.exists())

    def test_timeout_quarantines(self):
        with self.assertRaises(AgentRuntimeTimedOut):
            self.runtime().respond(SimpleNamespace(name="Agent"), "no response", execution=RuntimeExecutionControl(request_id="timeout"))
        self.assertEqual(self.box.pending_requests(), [])
        dead = json.loads((self.box.base / "dead-letter/timeout.json").read_text())
        self.assertEqual(dead["cancel_reason"], "timeout")
        with self.assertRaises(MailboxError):
            self.box.submit_reply("timeout", dead["attempt"], "late")

    def test_invalid_harness_request_id(self):
        with self.assertRaises(AgentRuntimeError):
            self.runtime().respond(SimpleNamespace(name="Agent"), "no", execution=RuntimeExecutionControl(request_id="../escape"))

    def test_invalid_poll(self):
        for poll in (0, -1, float("nan")):
            with self.assertRaises(ValueError):
                MailboxRuntime(self.box, name="dot", poll_seconds=poll)


class ChatTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.box = Mailbox(Path(temp.name) / "mailbox")
        self.chat = MailboxChatClient(self.box, name="muse", conversation_id="muse-chat", idle_seconds=0)

    def test_chat_contract_and_cursor(self):
        self.assertIsInstance(self.chat, ChatProvider)
        first = self.box.drop_chat_message("first")
        second = self.box.drop_chat_message("second")
        events = self.chat.receive(first)
        self.assertEqual([e.cursor for e in events], [second])
        self.assertEqual(events[0].message_id, "chat-2")
        self.assertEqual(events[0].raw["source"], "muse-chat")
        self.assertEqual(self.chat.receive(second), [])

    def test_outbox_ack_and_edit_compatible(self):
        self.chat.send_read_ack("muse-chat", "chat-1")
        msg = self.chat.send_message("muse-chat", "answer")
        out = self.box.base / "chat_outbox"
        payload = json.loads((out / f"{msg}.json").read_text())
        self.assertEqual(payload["in_reply_to"], "chat-1")
        self.assertTrue((self.box.base / "chat_inbox/.ack-chat-1.json").exists())
        self.chat.edit_message("muse-chat", msg, "revised")
        edits = [json.loads(p.read_text()) for p in out.glob("*.json")]
        self.assertTrue(any(p.get("edit_of") == msg for p in edits))
        self.chat.clear_reply_context()
        proactive = self.chat.send_message("muse-chat", "unrelated")
        self.assertNotIn("in_reply_to", json.loads((out / f"{proactive}.json").read_text()))

    def test_reply_context_isolation(self):
        other = MailboxChatClient(self.box, name="muse", conversation_id="muse-chat", idle_seconds=0)
        self.chat.send_read_ack("muse-chat", "chat-1")
        message_id = other.send_message("muse-chat", "unrelated")
        payload = json.loads((self.box.base / "chat_outbox" / f"{message_id}.json").read_text())
        self.assertNotIn("in_reply_to", payload)
        with self.assertRaises(ChatProviderError):
            self.chat.send_message("another-chat", "no")

    def test_corrupt_or_mismatched_inbox_not_read(self):
        inbox = self.box.directory("chat_inbox")
        (inbox / "1.json").write_text("{")
        (inbox / "2.json").write_text('{"seq":3,"text":"wrong seq"}')
        self.assertEqual(self.chat.receive(), [])


if __name__ == "__main__":
    unittest.main()
