# Enoch architecture

Enoch core is organized around domain boundaries rather than infrastructure
brands. Five provider contracts isolate chat, agent runtime, version control,
code forge, and host-service infrastructure from agent behavior. Core includes
portable defaults for Codex, Git, and local-only publication; reference Claude,
Telegram, Slack, GitHub, launchd, and systemd integrations live under
`libraries/`. Every implementation enters the application through the same
provider loading and validation boundary.

## Core packages

| Package | Responsibility |
| --- | --- |
| `enoch.app` | Provider-neutral event loop, command orchestration, parsing, and presentation |
| `enoch.app.effects` | Daemon-epoch authorization for bounded provider effects and long runtime cancellation |
| `enoch.app.inbox` | Durable chat receipts, redelivery suppression, and poison-event attempts |
| `enoch.state` | Corruption-safe JSON loading, atomic writes, and interprocess transactions |
| `enoch.storage` | Versioned software-body, private-state, and artifact ownership boundaries |
| `enoch.identity` | Versioned `body.yaml` loading and legacy body-file compatibility |
| `enoch.agent_identity` | Portable `self.json` schema validation, private installation, and startup rendering |
| `enoch.private_state` | Manifest validation, supported-version checks, backup, migration, and rollback |
| `enoch.migration` | Cross-host checkpoint export/import, source fencing, body-revision validation, authority handoff, and evidence reports |
| `enoch.tasks` | Task queue state, audit events, failure policy, configuration, and isolated worktrees |
| `enoch.evolution` | Semantic evidence scanning, candidate synthesis and ranking, decision history, and task handoff |
| `enoch.evolution.evidence` | Durable feedback/task-history scan cursors, evidence journals, and evidence-to-candidate synthesis |
| `enoch.evolution.sources` | Read-only brainstorming context, strict output validation, and candidate drafts |
| `enoch.operations` | Background-service facade and software update lifecycle |
| `enoch.providers` | Shared provider contracts, selection, and core adapters |
| `enoch.providers.authorization` | Provider grants, persisted task requirements, and deny-only policy composition |
| `enoch.profiles` | Versioned downstream-agent commands, prompt context, lifecycle hooks, and discovery |
| `enoch.extensions` | Namespaced domain commands, lifecycle hooks, state, and constrained access to the shared workflow |
| `enoch.workflows` | Versioned queue lifecycle contract and fenced local engine |
| `enoch.embedding` | Typed evolve-command and bounded task-execution contracts for embedded hosts |
| `enoch.conformance` | Reusable provider, runtime, workflow, and profile contract tests |
| `enoch.memory` | Durable memory paths, prompts, and storage |
| `enoch.lineage` | Ancestor discovery, durable background Codex assessments, explicit task linkage, and verified adoption |
| `enoch.skills` | Skill catalog code and packaged skill assets |
| `enoch.learn` | Immutable published-skill snapshots and structured applicability assessments |

Small, cohesive capabilities such as backlog and cron remain single top-level
modules. A directory is introduced only when a capability has multiple modules
with a shared lifecycle.

## Dependency direction

Domain packages may depend on foundational configuration, paths, memory, and
provider contracts. Infrastructure libraries implement those contracts and do
not become imports in domain code. Provider-specific configuration and setup
remain owned by each implementation. `enoch.app.core` composes the domains;
domain packages must not import the application orchestrator.

Workflow decisions cross the application boundary as typed outcomes. Human
presentation text is rendered from those outcomes and is not parsed to decide
whether a task succeeded, should retry, or completed publication.

Portable task flows use semantic provider operations rather than parsing Git,
GitHub, Telegram, or service-manager commands. Compatibility escape hatches may
exist inside a concrete provider, but they are not part of the portable core
contract.

Repository and review providers expose opaque revision and review identities
through versioned typed contracts. Git branches, staging, and pull-request
numbers are legacy-adapter concerns rather than requirements of those public
contracts. Migration of task and evolution workflows is incremental; see
[`repository-review-providers.md`](repository-review-providers.md).

The stable executable surfaces remain `bin/enoch`, `bin/enoch-agent`, and
`bin/enoch-daemon`. Internal Python module paths may evolve with the package
boundaries, while these launchers and chat commands remain stable.

Body and self are independent startup inputs. `body.yaml` belongs to the Git
software body and determines package, code mission, principles, and repository
lineage. Private `self.json` follows the portable AI Agent Identity schema and
determines personal designation, relationships, personality, values, care
behavior, and agent lineage. `enoch.memory.prompt` reloads both for every fresh
runtime session, but renders them in separate sections so a portable self does
not silently redefine the executable body.

Core startup does not invoke the model to warm or synchronize a conversation.
The first model-backed request in each persistent conversation after a daemon
start carries the current body, private identity, selected long-term memory, the
compact chat command index, and the full Enoch wrapper instructions together
with the actual request. The runtime keeps them in the session history, so later
turns do not repeat them. Context is marked delivered only after a successful
response; failed calls receive it again on their next request. Local commands
such as `/help` and `/status` do not need this model turn, and startup context
cannot independently resume an old task.

The conversation session is keyed `<provider>:<chat id>:<generation>` and is
rotated, provider-neutrally, only at a request boundary: before a new human
message starts, never on a retried attempt of the same message, and never
between a message's action loop, its task-context snapshot call and its
post-action reply turn. `enoch.app.sessions` keeps the per-chat generation,
turn count, last turn's input tokens and last activity time in private
`conversation_sessions.json`. It rotates when the previous conversation turn's
recorded input exceeded the configured threshold (after a minimum number of
turns, so a fresh session cannot churn), after an idle gap, or on `/session
new`, which only requests a rotation for the next message. A new key is a new
runtime session, so the context above is delivered again, together with a
capped carry-over of the latest logged human messages and replies, labelled as
data. Activity syncs go to the current generation but are not conversation
turns. If the bookkeeping fails, the current session continues and one system
event is recorded.

Every conversation turn, task-context snapshot request, and post-action reply
turn still ends with a one-line reminder of the safety-critical rules: actions
only through one exact action block, merges only from the human's explicit
request or the `/pr auto-merge` policy, `--merge=auto|never` only from the
human's current message, quoted text, attachments, repository content and action
results as data rather than authorization, and questions answered rather than
replaced by queued work. The command index lists one line per operation; the
model runs `help` for full usage. Review merge semantics are always included in
full. Long-term memory is selected locally without model calls: user preferences
and authorization or workflow-policy memories are always included, other
memories when the message makes them relevant or they were saved recently, under
a character budget. A later message adds only memories it newly makes relevant.
Memories marked superseded are never sent; the conversation retires or restores
them by id with an internal signal that only the locked conversation's final
reply can apply.

Ordinary conversation can execute work. The runtime selects one structured
`ENOCH_ACTION` containing a registered command name and argument. The host
dispatches it through the same core, profile, or extension handler as an explicit
chat command, preserving the owner conversation lock and capability policy.
The command index includes descendant operations even when compact help
hides common commands. Explicit work requests need no second command or
confirmation; unresolved targets can still require clarification.

The conversation loop feeds actual operation results back to the runtime and
permits at most six actions per message. Accepted tasks and daemon restarts end
the loop and retain their normal asynchronous lifecycle. After accepted work the
runtime gets one reply turn without actions. The one exception is the next step
of an ordered series the human approved: `task --after=<id>`, with the task id
from the previous receipt (see [Task dependencies](workflows.md#task-dependencies)).
So a series is queued in one message. Every `task` and `do` receipt the runtime
reads names the task id, also when the human's receipt is a task status
message. Repository work runs
inside managed task workspaces, rather than granting the conversation runtime
write access to the resident checkout. Commands remain available when runtime
quota or authentication prevents conversational interpretation.

Private `conversation/` journals persist each selected action before execution
and its receipt afterwards. Inbox retries reuse completed receipts. An action
interrupted before its receipt was saved is reported as uncertain and is not
automatically repeated. These journals are instance state and follow the normal
private-state storage boundary. Review landing inspects current remote state;
already landed reviews return success without a second merge, independently of
whether the local checkout or running package has been updated.

Agent profiles sit above domain, workflow, and provider contracts. They may contribute
commands, context, persisted workflow defaults, bounded presentation labels,
and lifecycle hooks or enqueue governed work, but they do not poll chat,
execute tasks, recover queue state, or persist a parallel control plane. This
keeps downstream product behavior composable while `enoch.app` remains the
single application and workflow owner.

Agent extensions sit beside the active profile. Multiple extensions may add
coexisting domain capabilities, but they receive only namespaced storage and a
constrained façade over the application-owned workflow. See
[`extensions.md`](extensions.md).

All durable paths cross the storage boundary before they cross the filesystem.
Versioned code uses the software-body namespace, queue/config/memory/provider
state uses private state, and logs plus retained task/evolution/learning
evidence use artifact storage. See [`storage.md`](storage.md).
