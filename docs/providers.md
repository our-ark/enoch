# Enoch providers

Enoch separates replaceable infrastructure from agent behavior through five
provider kinds. Only `chat` and `vcs` must be supplied when moving the
core agent into a new environment:

| Kind | Reference provider | Responsibility |
| --- | --- | --- |
| `chat` | `telegram` / `slack` | Receive normalized chat events and deliver messages |
| `runtime` | `codex` / `claude` | Answer, edit, resume sessions, report models, and cancel work |
| `vcs` | `git` | Manage repository revisions, working copies, and isolated workspaces |
| `forge` | local fallback; `github` reference | Publish and govern review units; retain local changes when remote review is unavailable |
| `service` | `launchd` / `systemd` | Install, control, inspect, and restart the agent process |

The active providers are configured in the private instance file
`.enoch/config.yaml`:

```yaml
providers:
  chat: telegram
  runtime: codex
  vcs: git
  forge: github
  service: launchd
```

A chat provider may expose a `command_prefix` presentation hint when its host
reserves slash commands. The canonical default is `/`; the Slack reference
provider uses `.` by default, so `.help` maps to `/help` and startup and help
text show commands that Slack will accept. `!` remains a compatibility prefix
and fallback for the same commands.

The Slack reference provider uses Socket Mode and therefore does not require a
public HTTP endpoint. Import `libraries/slack/slack-app-manifest.yaml`, install
the package, and select it explicitly:

```text
python -m pip install ./libraries/slack
bin/enoch config provider chat slack
bin/enoch setup bot-token <xoxb-token>
bin/enoch setup app-token <xapp-token>
bin/enoch setup conversation <conversation-id>
bin/enoch setup user <user-id>
```

Natural conversation is sent directly in the app's Messages tab. Slack owns
the slash-command namespace, so commands use `.help`, `.task ...`, and
`.evolve ...`; the provider translates them back to the canonical `/` command
surface. In channels, mention the agent before the command, such as
`@Enoch .help`.

Slack outbound attachments use the provider-neutral notification contract and
Slack's `files.getUploadURLExternal` / binary upload /
`files.completeUploadExternal` sequence. The app needs both `files:write` for
delivery and `files:read` to reconcile an interrupted completion without
uploading a duplicate. Attachments are always bound to the configured Slack
conversation lock and retain the parent `thread_ts` when the request arrived in
a thread.

The core imports runtime file references into the instance artifact store before
offering them to a provider. It accepts only validated files already in that
store or in the generated-image root. The default generated-image root is
`$CODEX_HOME/generated_images` (falling back to `~/.codex/generated_images`),
and an instance may narrow it explicitly:

```yaml
codex:
  generated_images_root: /absolute/controlled/generated-images
outbound:
  max_attachment_bytes: "20971520"
slack:
  max_upload_bytes: "20971520"
```

Neither the generated-image root nor any arbitrary runtime path is exposed to
the Slack provider. The core copies verified content to a digest-addressed
`artifact://` location, and the provider independently rechecks containment,
regular-file and symlink status, size, extension, MIME signature, digest, and
sensitive-file rules immediately before upload. Providers without outbound
attachment support preserve the text response and add an explicit fallback
notice.

The minimal portable configuration is:

```yaml
providers:
  chat: my-chat
  vcs: my-vcs
```

The built-in Codex runtime and local forge fill the other execution-critical
roles. The local forge runs validation and commits completed changes, but does
not push or open a review. It deliberately preserves the local task branch.
`service` is optional for foreground execution.

The same settings can be inspected and changed with:

```text
/config providers
/config provider runtime claude
/config provider chat slack
/config provider service systemd
/config provider runtime default
```

Before a chat provider is running, use the admin CLI equivalents:

```text
bin/enoch config providers
bin/enoch config provider chat slack
```

Restart Enoch after changing a provider. Environment variables such as
`ENOCH_RUNTIME_PROVIDER`, `ENOCH_CHAT_PROVIDER`, and
`ENOCH_SERVICE_PROVIDER` override the file.

Provider-specific settings live in the provider's existing config section.
For example, the built-in Codex runtime keeps its model, reasoning, and
executable settings together:

```yaml
codex:
  model: gpt-5.6-sol
  reasoning_effort: high
  executable: /Applications/ChatGPT.app/Contents/Resources/codex
```

Inspect, set, or reset the Codex executable with:

```text
/config runtime codex executable
/config runtime codex executable /Applications/ChatGPT.app/Contents/Resources/codex
/config runtime codex executable auto
```

Executable resolution uses `ENOCH_CODEX_BIN`, then `codex.executable` from the
Enoch instance config, then `PATH`, then known macOS app locations. An explicit
but invalid environment or config value fails health checks instead of silently
falling through to another installation. The daemon reads this same instance
config; the executable path is not copied into a service manifest.

## Claude runtime

The standalone `our-ark-claude` reference package executes the local Claude
Code CLI through the same provider-neutral runtime contract. A source checkout
discovers `libraries/claude` directly; an installed agent body installs the
package independently. Authenticate and select it with:

```text
python -m pip install ./libraries/claude
claude auth login
bin/enoch config provider runtime claude
```

The generic model and reasoning commands write to the provider-owned `claude`
section. Provider-specific configuration controls CLI discovery and an optional
per-invocation cost boundary:

```text
/config model sonnet
/config reasoning-effort high
/config runtime claude executable /opt/homebrew/bin/claude
/config runtime claude max-budget 2.00
```

Claude runs with structured streaming output and maps Enoch logical session
keys to native Claude session IDs. Conversation reasoning receives inspection
tools and can request registered host actions through the conversation protocol;
ordinary work requests are executed without requiring the user to type a command.
Task turns receive a bounded workspace tool set inside the task worktree. The
provider uses Claude restricted mode, disables user customizations and MCP
servers for unattended execution, and never enables bypass-permissions mode.
Authentication, quota, rate-limit, and configured-budget failures raise the
shared runtime-access signal, so queued work pauses and can later continue with
`/task resume` without rewriting task history. Plan-limit detection follows the
shape of the message (`hit your … limit`, `<N>-hour limit`, `limit … resets`)
as well as Claude Code's structured `rate_limit_event` and assistant `error`
fields. The structured reset time is carried on the exception as `resets_at`.

## Automatic resume after runtime access returns

While any task is paused for runtime access, no other queued or backlog task
starts. Enoch resumes paused tasks on its own once access is back:

- It waits for the reset time: a structured `resets_at`, a time parsed from the
  message (for example `resets 3:20pm (America/Los_Angeles)`), or the reset
  reported by an exhausted account quota window.
- Before resuming, it verifies access with the active runtime's account quota.
  When quota data is unavailable or inconclusive, it sends a minimal runtime
  probe instead.
- While access stays unavailable, checks back off from 5 minutes, doubling up
  to one check per hour, and never run in a tight loop. A pause shortly after
  an automatic resume continues the back-off.
- Paused tasks resume in their original order with one chat line, for example
  `▶️ Claude limit reset; resumed tasks #42, #43.`

The schedule is stored in private `runtime_access_resume.json`, so a restart
keeps the absolute reset time. `/task resume <id|all>` still resumes tasks
manually at any time.

## Account quota

`/quota [gpt|codex|claude|all]` queries installed runtime providers without changing
the active runtime or starting model work. With no argument, it skips providers
whose CLIs are absent. Both the provider package and its CLI must be installed;
no installation or authentication is triggered by the command.

Codex uses the [app-server](https://learn.chatgpt.com/docs/app-server)
`initialize` / `initialized` handshake followed by `account/rateLimits/read`.
Named limit buckets take precedence over the legacy snapshot. Windows use the
server's actual duration; neither primary nor secondary implies a fixed period.

Claude uses the CLI's experimental `get_usage` control request, verified with
Claude Code 2.1.258. It returns the subscription windows used by
[`/usage`](https://code.claude.com/docs/en/commands). Older CLIs can reject this
request and will report quota unavailable. The query sends no user prompt and
disables tools, hooks, MCP, and session persistence. Authentication remains
inside Claude Code; the provider does not read OAuth tokens itself.

Each query has a 20-second timeout. Results are queried on demand and are not
cached. Reset dates include the host timezone and a countdown. Missing fields
remain unknown; an expired timestamp does not imply renewed quota. Error text
and unused account fields from CLI responses are not copied into chat replies.

Quota is an optional `quota(root)` method, not a new required runtime contract.
It returns `None` for an absent CLI, or a mapping with `windows`, optional `plan`
and `source`, and an optional safe user-facing `error`. A window contains
`label`, `used_percent` (0 means unused; missing means unknown), and `resets_at`
(Unix seconds or an ISO timestamp with timezone). Third-party runtimes without
this method continue to work and are skipped by `/quota`.

### Automatic low-quota warnings

The daemon checks only the active runtime's quota on an independent background
worker every 60 seconds, without starting model turns or occupying the task
scheduler. A Claude-backed agent does not query or warn about Codex quota, and
vice versa. Manual `/quota all` still checks all installed providers without
switching the active runtime. Missing or unavailable active-runtime quota does
not cause the monitor to query another provider. At
10%, 5%, and 1% remaining, it sends one warning per provider/window/threshold to
the configured owner conversation. A first check already below a threshold also
warns. Crossing multiple tiers in one check produces only the most urgent tier,
for example 12% to 4% produces one 5% warning. The message reports the actual 4%
remaining and the reset date with host timezone, countdown, and observation time.

Deduplication state lives in private `quota_warnings.json` and survives restarts.
A later reset time rearms a window; subsecond jitter, timestamp regressions, and
balance fluctuations within the same known window do not. If reset metadata is
absent, the warning says so and recovery above 10% rearms that unknown window.
Absent CLIs, query errors, invalid percentages, and expired windows stay quiet.
Checks can miss intermediate values, so warnings reflect observed crossings.

Delivery uses the existing durable notification service and daemon ownership
fence. Pending warnings are revalidated against fresh quota before retrying;
startup recovery does not blindly replay old warnings after a reset. Retries keep
their original message and observation time to preserve delivery idempotency.
After a runtime switch, pending warnings for inactive providers are not retried.
No warning is sent without a configured owner conversation.

Optional instance settings (read on each check; no restart needed):

```yaml
quota:
  warnings_enabled: "true"
  poll_interval_seconds: "60"
```

Set `warnings_enabled` to `false` to disable alerts. Poll intervals must be between
60 and 3600 seconds; invalid values fall back to 60. Manual `/quota` still works.

## Host services

The core daemon command is independent of the operating system's service
manager. The reference `launchd` provider supports macOS, while the reference
`systemd` provider installs a user service on Linux. Enoch selects the provider
supported by the current host unless `providers.service` explicitly chooses
one.

Both implementations expose the same lifecycle:

```text
bin/enoch-daemon install
bin/enoch-daemon start
bin/enoch-daemon stop
bin/enoch-daemon restart
bin/enoch-daemon status
bin/enoch-daemon logs
bin/enoch-daemon doctor
bin/enoch-daemon manifest
```

On Linux, these commands use `systemctl --user` and logs come from the user
journal. On macOS they use a LaunchAgent and file-backed logs under
`.enoch/artifacts/logs/daemon`. `/restart` and update adoption also delegate to the
selected service provider, so core code does not invoke either service manager.

## Third-party packages

A provider package registers factories with Python package entry points:

```toml
[project.entry-points."our_ark.providers"]
"chat.slack" = "enoch_slack:create_provider"
"runtime.claude" = "enoch_claude:create_provider"
"vcs.jj" = "enoch_jj:create_provider"
"service.container" = "enoch_container:create_provider"
```

The `vcs` entry point may return either the semantic `RepositoryProvider` or
the legacy `VersionControlProvider`. The `forge` entry point may similarly
return `ReviewProvider` or legacy `ForgeProvider`. New integrations should
prefer the semantic contracts; adapters keep Git- and pull-request-shaped
providers compatible during migration.

Factories may accept the Enoch repository root and return an implementation of
the corresponding protocol from `enoch.providers`:

```python
from pathlib import Path

from enoch.providers import ChatEvent


def create_provider(root: Path | None = None):
    return SlackProvider(root)


class SlackProvider:
    name = "slack"
    provider_kind = "chat"

    @property
    def allowed_conversation_id(self):
        return "C012345"

    def receive(self, cursor=None):
        return [
            ChatEvent(
                cursor="next-page-token",
                conversation_id="C012345",
                message_id="1712345.0001",
                text="hello",
            )
        ]

    def send_message(self, conversation_id, text):
        ...

    def edit_message(self, conversation_id, message_id, text):
        ...

    def send_read_ack(self, conversation_id, message_id):
        ...
```

Chat conversation and message identifiers are opaque integers or strings.
Polling cursors are also opaque integers or strings and are persisted separately
under `.enoch/channels/<provider>/`. Providers translate native events into
`ChatEvent`; core command and task code does not parse provider-specific
payloads.

When a message replies to an earlier chat message, providers that know the
replied-to message's id set `ChatEvent.replied_message_id` (Telegram does;
Slack leaves it `None`). Enoch maps that id to a task when it is the task's
start line, legacy status block or final result message, and tells the
conversation which task and review the reply points at. A reply to the pinned
task board, or to any other message, maps to nothing. The mapping is data, not
authorization: a merge still needs the human to ask for it.

Providers that support attachments implement the optional
`AttachmentProvider` contract. They expose native files as provider-neutral
`Attachment` values and materialize them only when Enoch asks:

```python
def download_attachment(self, attachment, destination, *, max_bytes):
    ...
```

Providers that can pin a message implement the optional `MessagePinProvider`
contract. Pinning should be silent where the platform allows it. Enoch uses it
for the opt-in `/board` task board and authorizes each pin with the `chat.pin`
capability; providers without it still get an unpinned board:

```python
def pin_message(self, conversation_id, message_id):
    ...
```

The task board is posted again near the bottom of the chat once enough
messages have pushed it up (by default, checked every hour, after more than
10 messages; see `/board repost`). Two more optional contracts make that quiet.
`SilentMessageProvider` sends a message without notifying the reader, and
Enoch falls back to `send_message` without it. `MessageDeleteProvider` deletes
a message Enoch sent, authorized with the `chat.delete` capability; without
it, or when the platform refuses (for example for an old message), the
retired board simply stays in the chat:

```python
def send_silent_message(self, conversation_id, text):
    ...

def delete_message(self, conversation_id, message_id):
    ...
```

`MessageUnpinProvider` unpins one message. Whenever a fresh board replaces an
old one (a re-post, a replacement for a stale board, or `/board`), Enoch first
unpins the old board and then tries to delete it, so the old board leaves the
pinned bar even when deletion is refused (Telegram does not delete messages
older than 48 hours). Unpinning reverses Enoch's own pin, so it is authorized
with the `chat.pin` capability. Without the contract Enoch only tries the
delete; unpin and delete failures are logged once and never stop the board:

```python
def unpin_message(self, conversation_id, message_id):
    ...
```

Board edits are classified by their error text. "Message is not modified"
counts as success. Network errors, timeouts, 5xx and 429 responses are
transient: the board is kept and edited again on a later cycle, after any
"retry after N" the chat asked for. "Message to edit not found" and "message
can't be edited", or three other failures in a row, mark the board stale;
Enoch then posts a fresh board through the re-post path, at most once every
10 minutes. A board stopped with `/board off` is never revived on its own.
Chat providers should therefore keep the platform's error code and
description in the `ChatProviderError` message; the Telegram provider reports
Bot API errors as `Telegram API call <method> failed (<code>): <description>`
and never includes the bot token or request URL.

### Capabilities and authorization

Providers may explicitly declare their supported operations with the versioned
`ProviderCapabilities` contract:

```python
from enoch.providers import ProviderCapabilities


class SlackProvider:
    name = "slack"
    provider_kind = "chat"
    capabilities = ProviderCapabilities(
        provider_kind="chat",
        capabilities=frozenset(
            {"chat.receive", "chat.send", "chat.edit", "chat.ack"}
        ),
    )
```

Core capability names are `chat.receive`, `chat.send`, `chat.edit`,
`chat.ack`, `chat.attachment`, `chat.pin`, `chat.delete`, `runtime.respond`,
`runtime.execute`, `vcs.read`, `vcs.write`, `forge.read`, `forge.publish`,
`forge.maintain`, `forge.merge`, `service.read`, and `service.manage`.

The versioned semantic repository and review contracts add granular
`vcs.inspect`, `vcs.resolve`, `vcs.ancestry`, `vcs.authoritative`,
`vcs.capture`, `vcs.workspace`, `vcs.restore`, `forge.review`,
`forge.inspect`, `forge.close`, `forge.land`, and `forge.stack` capabilities.
Their typed requests, optional feature discovery, compatibility adapters, and
branchless fixtures are documented in
[`repository-review-providers.md`](repository-review-providers.md).

Forge providers may also declare two optional landing capabilities.
`forge.check-status` pairs with `inspect_review_checks(reference, root=None)`,
which returns a `ReviewCheckReport` (the head revision plus each check
normalized to `pending`, `success`, or `failure`). `forge.update-branch` pairs
with `update_review_branch(reference, *, expected_head_sha, root=None)`, which
must refuse when the head is no longer `expected_head_sha`, and optionally
`verify_review_branch_update(reference, *, previous_head_sha, head_sha,
root=None)`. A forge's `merge_pull_request` may also accept
`expected_head_sha` so landing is pinned to the authorized head. A failed
update should raise with the forge's real reason; the pending-merge watcher
retries it on each cycle and stops after three failures in a row, telling the
requester why. The GitHub forge reports the HTTP status and message from
`update-branch` (any 2xx, including an empty `202 Accepted`, counts as
accepted and the new head is then confirmed). When GitHub keeps failing
without a reason (an empty error body, a 5xx, or no answer) while the PR is
still open, mergeable and at the expected head, it merges the base into the PR
branch in a throwaway local worktree and pushes without force, stopping on any
conflict.

A third optional capability, `forge.ci-repair`, pairs with
`inspect_review_check_failures(reference, *, head_sha, root=None)` (a
`ReviewCheckFailure` per failed check: raw conclusion, CI run and job ids, and a
bounded log excerpt), `rerun_failed_review_checks(reference, *, head_sha,
root=None)` (re-run only the failed jobs, refusing when the head moved), and
`compare_review_revisions(reference, *, base, head, root=None)` (a
`ReviewRevisionComparison` saying whether `head` contains `base`, plus the
commits it adds).

A fourth optional capability, `forge.base-freshness`, pairs with
`inspect_review_base_freshness(reference, *, head_sha="", root=None)`. It
returns a `ReviewBaseFreshness`: the base branch, its current tip, the compared
head, and `behind_by`, the number of base commits the head does not contain
(`contains_base` is `behind_by == 0`). Forges answer from version control
data, not from a merge status they may still be recomputing after the base
moved. The GitHub provider reads the base ref and calls the compare API.
`enoch.app.review_freshness.head_contains_base_tip` is the shared rule built
on it. It falls back to `compare_review_revisions` against the base branch
when only `forge.ci-repair` is declared, and returns `None` when the forge
cannot tell.

With `forge.check-status`, a human request to land one exact review that is
not ready yet is recorded as a pending merge in private state. The daemon
checks it about once a minute. It updates the branch from its base when the
review is behind (when `forge.update-branch` is declared). It lands the review
only when every check finished green on a head the human authorized, on a head
Enoch created by updating from the base, or on a head pushed by one of Enoch's
own CI fix tasks for this merge. It stops on other new pushes, conflicts, or
after 2 hours of waiting. Forges without `forge.check-status` keep the
immediate behavior, where reviews that are not ready are refused with the
forge's reason.

Red CI is final only on a head that already contains the base tip. Right
after the base moves, GitHub can briefly report UNSTABLE or UNKNOWN instead of
BEHIND, next to the failed checks of the old head. So before refusing or
repairing red CI, Enoch asks the forge whether the head contains the base tip.
If it does not, the review is treated as behind: the branch is updated, pinned
to the inspected head, and Enoch waits for CI on the new head. An unknown or
missing merge state means keep waiting: Enoch neither refuses nor lands on
it. The GitHub provider accepts that update while its merge state is still
stale, but only after the compare API confirms the head is behind.

With `forge.ci-repair` as well, red CI on a head that already contains the
base tip does not stop the merge. Infrastructure failures (cancelled or
timed-out jobs, runner, setup or network errors with no failing test in the
log) are re-run once per head. Other failures queue a fix task at the front of
the task queue, at most 2 per pending merge. The fix task works on the
review's own branch and reports the head it pushed in an
`[ENOCH_CI_FIX_RESULT]` block; Enoch accepts that head only when it descends
from the head the task was asked to fix. Fix commits are listed in the final
merged message. The 2-hour timeout is paused while a fix task is queued or
running, with a 6-hour overall cap. If the failure also reproduces on the
base branch, the fix task opens a separate review and the pending merge stops.
Reviews that tasks publish are watched the same way for up to 6 hours: one
line when CI passes, one re-run or one fix task when it fails, and never a
merge without a request.

A review counts as published by a task only when the task's publish stage
recorded it, or when the review's head is the tip of the task's own workspace
branch on the authoritative remote. Review URLs that a task's result merely
mentions are references: they stay visible in the result, but they are never
stored as the task's review, never watched for that task, never merged by the
PR auto-merge policy or a `--merge=auto` override, and never hold the task
queue.

A task that completes after opening its review from its own branch keeps that
review even when its final message gives no link ("opened PR #125"). Enoch
finds the review whose head is the branch tip. It first checks a "PR #N"
reference in the result against the authoritative repository, then falls back
to one listing of open reviews. The review is then watched, merged by the
policy and allowed to hold the queue like any published review.

A task that times out, fails or is stopped after it opened its review from
its own branch still has that review recorded, mentioned in its final message
and watched for CI like any published review (re-runs and fix tasks
included). Because the task did not finish, the review may be incomplete: it
is never merged by the PR auto-merge policy or a `--merge=auto` override, and
the message asks the human to decide. An explicit merge request still lands
it as usual, and `/task retry` continues on the same review and branch.

After a watched review's CI watch settles, Enoch keeps tracking the review,
on its own repository or another one, until it is merged or closed. It
re-checks the review at most every 3 minutes, for up to 14 days. A pending
merge that stops on a review nothing watches starts tracking it too, and so
does a library re-pin PR while PR auto-merge is off. The watcher caches what
the forge already told it: ready, CI running, out of date, CI failed, blocked
for a non-CI reason, merge conflicts, or draft. It also caches why the CI
watch settled and why the last pending merge stopped. The opt-in `/board`
task board reads only that cache, the pending merges and the task queue, with
no forge call per refresh. Its `Needs you:` line lists only the reviews that
cannot progress without the human, each as `#N <short reason>`:

- `ready, say merge #N` or `out of date, say merge #N`: nothing will merge it.
  For example, its task timed out, failed or was stopped, said
  `--merge=never` or published several PRs, or PR auto-merge is off. A merge
  request updates an out-of-date review first.
- `CI red`, `CI red, fixes used up` or `CI fails on base too`.
- `merge conflict` or `draft`, even while CI still runs.
- `blocked, not by CI (review threads?)`: green, but branch protection blocks
  it, for example because review threads are unresolved. The forge's merge
  state does not say which rule blocks it.
- `merge timed out, say merge #N`, `new commits pushed, say merge #N`,
  `branch update failed` (after 3 failed updates) or
  `out of date, can't update`: its pending merge stopped.
- `<repository>#N ready, your call` for a review on another repository, which
  is never merged automatically.

Reviews still progressing on their own are left out: CI running, a CI watch
re-running jobs or waiting for its fix task, and pending merges, which stay in
the board's `Merging` section. The line is ordered by repository (Enoch's own
first), then number. It holds up to five reviews, else four and `+N more`.
On a crowded board it shrinks to short reasons, then two reviews, then a
count, before any task item is hidden. It is absent when nothing needs the
human and carries no times, so the board is edited only when what needs the
human changes. `/pr` still lists every open review.

The same review tracking also tells the task queue how each task's PR ended
(landed, closed, merge conflict, or why its pending merge stopped or was
cancelled). A task queued with `/task --after=<id>` uses it to run once that
PR landed, or to pause for the human when it did not; see
[Task dependencies](workflows.md#task-dependencies). The board lists such a
paused task in its own `Needs you (resume or cancel)` section, together with
queued tasks that wait on an open PR nothing is merging.

Ordinary queued tasks require `runtime.execute`, `vcs.inspect`,
`vcs.authoritative`, `vcs.workspace`, `vcs.capture`, and `forge.review`.
Enoch verifies those grants and the required repository features before
creating the task workspace or invoking the runtime.

Providers that predate this contract receive the complete legacy capability set
for their provider kind, preserving installation compatibility. Once a
provider declares capabilities, the declaration is authoritative and missing
requirements fail closed before its method is called.

`EnochApplication` also accepts an `authorization_policy`. The base authorizer
first verifies provider grants, then asks the policy whether to tighten them.
An allow decision cannot restore a capability omitted by the provider.
Authorization therefore remains in the application shell rather than inside a
profile command or task prompt.

### Durable notifications

Core send and edit operations are written to a durable notification journal
before the provider is invoked. Every logical notification has a stable
idempotency key, and every daemon generation has a fencing epoch. An obsolete
daemon cannot claim, send, edit, reconcile, or finalize notification state.

All existing `ChatProvider` implementations remain compatible. A legacy
provider receives at-least-once retries for failures returned before a receipt
is recorded. If Enoch restarts with an ambiguous `in_flight` legacy delivery,
she fails closed and does not resend it, because the provider cannot prove
whether the external effect happened.

Providers that can offer stronger recovery implement the optional, versioned
`DurableNotificationProvider` contract:

```python
from enoch.providers import (
    NotificationCapabilities,
    NotificationReceipt,
)


class SlackProvider:
    notification_capabilities = NotificationCapabilities(
        idempotent_delivery=True,
        reconciliation=True,
    )

    def deliver_notification(self, intent):
        # Use intent.idempotency_key as the provider-native client request id.
        ...
        return NotificationReceipt(
            idempotency_key=intent.idempotency_key,
            status="delivered",
            message_id="1712345.0001",
            provider_reference="slack-request-42",
        )

    def reconcile_notification(self, intent):
        # Return delivered, not_found, or unknown without creating an effect.
        ...
```

`NotificationIntent` supports `send` and `edit`. `NotificationReceipt` reports
`delivered`, `not_found`, or `unknown`. A provider may advertise idempotent
delivery, reconciliation, both, or neither. After ambiguous success, Enoch
reconciles first, then replays only when the provider can prove absence or
guarantee idempotency. Transport-native request ids and lookup mechanisms stay
inside the provider.

The channel-neutral application lives in `src/enoch/app/`. Telegram's Bot API
transport lives in `libraries/telegram`, while Slack's Socket Mode transport
lives in `libraries/slack`. Their config adapters, setup handlers, presentation
rules, and integration skills remain provider-owned. Core code receives only
normalized `ChatEvent` values and does not import either package.

Runtime providers expose `health()` so doctor checks the selected runtime
instead of assuming a Codex binary. They should raise
`AgentRuntimeAccessUnavailable` for recoverable authentication or quota
failures and `AgentRuntimeCancelled` for human cancellation. Forge and VCS
providers should raise their matching provider errors. This preserves Enoch's
pause, resume, failure, and audit behavior across implementations.

Remote forge providers may also expose `health(root) -> ProviderHealth`.
Doctor uses it when available to detect missing clients or expired
authentication before a task reaches the publish stage. Providers without the
optional hook remain compatible and are reported as loaded with authentication
status unavailable.

## Typed runtime results

Runtime contract version 1 uses `RuntimeResult` for both `respond()` and
`act_in_session()`:

```python
from enoch.providers import (
    RuntimeEvent,
    RuntimeOutputReference,
    RuntimeResult,
    RuntimeSideEffect,
    RuntimeUsage,
)


return RuntimeResult(
    final_text="Research complete.",
    session_id="session-42",
    completion_reason="completed",
    usage=RuntimeUsage(
        input_tokens=1200,
        cached_input_tokens=800,
        output_tokens=240,
        reasoning_tokens=60,
    ),
    events=(RuntimeEvent("turn.completed"),),
    output_refs=(
        RuntimeOutputReference("artifact", "artifact://reports/42"),
    ),
    side_effects=(
        RuntimeSideEffect("file", "reports/42.md"),
    ),
)
```

`final_text` is the user-visible result. `session_id` identifies resumable
provider state, while `completion_reason` describes why the invocation ended.
Usage is provider-neutral; provider-native structured events remain available
in `events`. Output references identify durable results, and side effects
describe externally observable actions.

For migration compatibility, Enoch accepts a plain `str` and normalizes it to
`RuntimeResult(final_text=value, completion_reason="completed")`. New runtime
providers should return `RuntimeResult`. Returning any other type is a provider
contract error and does not stop the chat daemon.

Task and evolve audit records persist a bounded runtime trace: provider,
session, completion reason, token usage, event types, output references, and
side-effect references. Full provider event payloads remain in the in-memory
result and are not copied wholesale into private task logs.

## Runtime execution semantics

Runtime execution contract version 1 uses `RuntimeExecutionControl` for both
`respond()` and `act_in_session()`. It gives every invocation the same logical
session, timeout, cancellation, and progress surface:

```python
from enoch.providers import RuntimeExecutionControl


control = RuntimeExecutionControl(
    request_id="task:42:attempt:1",
    session_key="chat:42:task:42",
    timeout_seconds=600,
    cancellation_event=cancel_event,
    timeout_event=timeout_event,
    progress_callback=lambda progress: print(
        progress.stage,
        progress.elapsed_seconds,
    ),
)
```

A non-empty `session_key` identifies persistent logical provider state. The
first invocation starts that state; later invocations with the same key resume
it when available. Providers return their native resumable identifier in
`RuntimeResult.session_id` without exposing it as Enoch's routing key.

Providers emit typed `RuntimeProgress` values. `elapsed_seconds`, `stage`,
`message`, `sandbox`, `session_id`, and provider-neutral metadata are available
without coupling Enoch to provider-native event payloads.

Timeout and human cancellation are distinct terminal conditions:

- Raise `AgentRuntimeTimedOut` when the execution deadline expires.
- Raise `AgentRuntimeCancelled` when a caller requests cancellation.
- Raise `AgentRuntimeAccessUnavailable` when authentication, quota, or rate
  limits require the task to pause.
- Raise `AgentRuntimeError` for other provider failures.
- Return `RuntimeResult` only after a successful invocation has reached its
  completion boundary.

Enoch checks the control before invocation and again before accepting the
result, so a result that arrives after cancellation or timeout is not treated
as successful. Runtime providers should also poll `control.raise_if_stopped()`
while waiting on long-running external work.

For migration compatibility, Enoch adapts providers that do not explicitly
declare the `execution` keyword. Legacy providers continue to receive
`session_key`, `cancellation_event`, and `(elapsed_seconds, sandbox)` progress
callbacks. New providers should explicitly declare `execution` and use the
typed contract.

Runtime-specific settings stay with the provider. A runtime may optionally
implement `configure(args, root, prefix="/")` for
`/config runtime <provider> ...` and `config_summary(root)` for its section in
`/config`. Model and reasoning overrides remain generic through
`config_section`, `model_summary()`, and `model_options()`. Core task and resume
messages refer to agent runtime access rather than a particular implementation.

Repository providers expose working-copy inspection, immutable revision
resolution and ancestry, authoritative-base discovery and refresh, change
capture, restore, and isolated workspace lifecycle. Named branches and staging
indexes are optional implementation features used by the Git compatibility
adapter. Providers may also expose a sync summary for startup diagnostics.
`run(args, root)` remains a compatibility escape hatch implemented by the
built-in Git provider, not a required provider contract. Enoch's task, update,
and evolution handoff paths do not depend on that optional capability.

## Provider-owned setup

Provider descriptors may include a `setup` callable alongside their factory.
`bin/enoch setup` forwards provider-specific setup commands to that handler
without constructing a provider first, so credentials can be configured before
the provider is operational. The reference Telegram adapter preserves the
existing `telegram:` settings through this hook.

`bin/enoch-agent` starts whichever chat provider is selected. Provider packages
do not need to modify Enoch core or fork the application.

`load_provider()` validates the selected implementation against its provider
contract before returning it. Missing methods or properties produce an
immediate `ProviderError` naming the incomplete provider and missing members,
instead of failing later in a task.

Review providers own typed review publication, inspection, closure, and
authorized landing. Task retry and `/pr` use opaque review identities and
verified landed revisions. Approved evolution candidates use that same normal
task/review path. Legacy forge providers are adapted behind that contract.
Published skill reads and lineage discovery are separate compatibility
capabilities until their own provider boundary is introduced.
