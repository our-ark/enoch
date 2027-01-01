# OurArk mailbox bridge

Shared request/reply and chat transport extracted from the [Enoch–Muse adapter](https://github.com/our-ark/enoch-muse-runtime). It provides `AgentRuntime` and `ChatProvider` building blocks for Enoch–Muse, Enoch–Dot, or another host integration. It is a library, not a running host, inference service, or new default Enoch provider. It does not register entry points itself.

## Install

Install `our-ark-provider-kit` and this package, pinned to compatible commits of Enoch. From a local Enoch checkout:

```sh
python -m pip install ./libraries/provider-kit ./libraries/mailbox-bridge
```

For consumers outside the checkout, reference the package as `our-ark-mailbox-bridge @ git+https://github.com/our-ark/enoch.git@<reviewed-commit>#subdirectory=libraries/mailbox-bridge` alongside the consumer's compatible pinned provider-kit dependency. The pin in a published consumer must be a real reviewed commit, not a moving branch. The core Enoch application does not require this optional library. Unlike Enoch's built-in reference libraries, this external-consumer package is intentionally outside Enoch's root/Genesis pin set; each adapter owns its reviewed commit pin and compatibility tests.

## Adapter example

Each host registers its own runtime/chat factories through the existing provider registry. The caller explicitly supplies the mailbox root, provider name, conversation, and optional poll/deadline settings; nothing in this package reads Muse or Dot environment variables or requests credentials.

```python
from pathlib import Path
from our_ark_mailbox_bridge import Mailbox, MailboxRuntime, MailboxChatClient

mailbox = Mailbox(Path("./private-instance/mailbox"))
runtime = MailboxRuntime(mailbox, name="muse", label="Muse", poll_seconds=2)
chat = MailboxChatClient(mailbox, name="muse", conversation_id="muse-chat")

# External consumer (one authorized consumer per instance):
for request in mailbox.pending_requests():
    # Capture both values BEFORE initiating the host-specific inference.
    request_id, attempt = request["request_id"], request["attempt"]
    # answer = isolated_host_inference(request)  # host adapter implements this
    # mailbox.submit_reply(request_id, attempt, answer)
    pass

# Surface adapter: route literal authorized user text to the instance.
# Use persisted cursor if the adapter deletes earlier chat inbox messages.
seq = mailbox.drop_chat_message("Hello", after_cursor=0)
```

A Muse compatibility wrapper can keep `runtime.muse`, `chat.muse`, the existing `ENOCH_MUSE_*` configuration, and the exact existing `muse-chat` conversation ID; a Dot wrapper can select its own distinct names. Use `Mailbox.configured()` or `Mailbox.configured(chat=True)` as the factory's filesystem-readiness gate. Do **not** share a mailbox or chat cursor between agents, reuse another instance's identity/memory, or route unrelated conversations into the mailbox.

### Migration recipe for Enoch–Muse

The existing Muse registration names and CLI entry points can stay the same.
For example, its existing `create_provider(root)` and `create_chat_provider(root)`
can wrap the neutral classes (the functions stay in the **Muse** repo):

```python
import os
from pathlib import Path
from our_ark_mailbox_bridge import Mailbox, MailboxRuntime, MailboxChatClient


def muse_mailbox(root=None):
    path = os.environ.get("ENOCH_MUSE_MAILBOX") or str(
        Path(root or Path.cwd()) / ".enoch/muse_mailbox"
    )
    return Mailbox(path)


def create_provider(root=None):
    return MailboxRuntime(
        muse_mailbox(root), name="muse", label="Muse", root=root,
        poll_seconds=float(os.getenv("ENOCH_MUSE_POLL_SECONDS", "10")),
        timeout_seconds=float(os.getenv("ENOCH_MUSE_TIMEOUT", "1800")),
    )


def create_chat_provider(root=None):
    return MailboxChatClient(muse_mailbox(root), name="muse", conversation_id="muse-chat")
```

Keep the existing Muse adapter's named factories, compatibility exports, source
launcher/registry wiring, deployment prompts, and scheduling behavior until separately
validated. Switch its consumer helpers to `pending_requests()` and `submit_reply()`
when all cooperating writers can use the same lock. Test with existing snapshots
and fresh synthetic instances before touching running instances. In particular,
keep using the daemon-managed chat cursor; if inbox files have been pruned, pass
that cursor to `drop_chat_message()`.

## Wire contract (compatible with current Muse files)

| Direction | File | Key fields |
|---|---|---|
| Runtime request | `inbox/<request_id>.json` | `request_id`, `attempt`, `kind`, `identity`, `message`, `session_key`, `sandbox`, `cwd`, `state_root`, `image_paths`, `created_at` |
| Runtime reply | `outbox/<request_id>.json` | `request_id`, captured `attempt`, `text`, `replied_at` |
| Cancelled attempt | `dead-letter/<request_id>.json` | Original request plus `cancelled_at`, `cancel_reason` |
| Inbound chat | `chat_inbox/<seq>.json` | `seq`, literal `text`, `created_at` |
| Outbound chat | `chat_outbox/<message_id>.json` | `message_id`, `conversation_id`, `text`, `created_at`, optional `in_reply_to` or `edit_of` |
| Read ack | `chat_inbox/.ack-<message_id>.json` | `ack`, `conversation_id`, `created_at` |

Replies must match both the request ID and captured attempt nonce. For stricter content correlation, consumers may compute `request_digest(request)` on the captured payload and pass `expected_request_digest=` to `submit_reply`; the comparison and reply write occur under the same runtime lock. This detects replacement under the same ID and attempt by cooperating writers; callers omitting the optional digest retain the original behavior. Missing/malformed/legacy replies are inert; cancellation cannot quarantine a newer attempt. Cooperating writers use local advisory POSIX locks and atomic replacement; legacy consumers remain wire-compatible but must not be run concurrently with a second consumer or treated as lock participants. Request IDs allow namespaces such as `conversation:<hash>` but reject path traversal. Private files and folders use 0600 and 0700, respectively. Chat text is preserved verbatim; a legacy wrapper can strip it before enqueueing if it deliberately retains that historical behavior. `clear_reply_context()` is available before an unrelated proactive notification.

## Deliberate boundaries

- Supported local filesystem hosts are Linux/macOS; advisory locks do not provide a distributed lease. Atomic replacement does not claim complete crash/power-loss durability. The caller owns root access and authorization.
- The runtime waits for a response. Host-specific lifecycle, sleep/wake, durable scheduling, deduplication of external effects, chat delivery receipts, and recovery remain outside this library. A healthy mailbox is not proof of a live consumer. The sandbox field is a request, not an enforced downstream permission; adapters must enforce their host permissions and tool constraints.
- Request payloads contain potentially private context. Do not commit live mailbox contents, log private payloads, or reuse inference contexts across independent agent requests. The bridge is not evidence of context isolation or authenticity of the model's output. No assumption of a synchronous Muse or Dot API.
- No changes to Enoch–Muse's existing running deployment are required. Migrate through a separately reviewed consumer PR with the adapter's tests and real end-to-end smoke checks. No `genesis.toml` or root dependency pins are changed here.

## Tests

```sh
python -m unittest discover -s libraries/mailbox-bridge/tests -v
```

The tests use synthetic temporary mailboxes and no credentials or model calls. Sources: Enoch–Muse commit `7245d888bc93a2ab1cc3ecdc4cec582f8426f8b1`, Apache-2.0. The new library retains its protocol, not host-specific social experiment logic.
