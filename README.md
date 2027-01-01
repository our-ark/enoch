# Enoch

<p align="center">
  <img src="docs/images/enoch-mark.svg" alt="Enoch mark" width="112">
</p>

<p align="center"><strong>Build your agent. Let her grow with you.</strong></p>

<p align="center">
  <a href="https://arxiv.org/abs/2609.00546"><img src="https://img.shields.io/badge/architecture-arXiv%3A2609.00546-B31B1B" alt="Runtime-Independent Persistent Agents, arXiv:2609.00546"></a>
  <a href="https://arxiv.org/abs/2607.28691"><img src="https://img.shields.io/badge/software%20body-arXiv%3A2607.28691-B31B1B" alt="Code Is the Body, arXiv:2607.28691"></a>
</p>

Enoch is a personal software agent you build for yourself. She lives in your
environment, works with your tools and repositories, and grows through your
shared history.

Tell Enoch what you want done in ordinary conversation: "retry task 12",
"merge PR 1", or "implement the change we discussed". She calls the same
registered operations as chat commands, including descendant profile and
extension capabilities. Substantial work enters the tracked task workflow and
produces progress, validation, and review results. Commands remain optional
shortcuts and work without a conversation-model call.

This repository is the reference implementation of the OurArk agent
architecture. It demonstrates governed code evolution: Enoch can turn feedback
and operational experience into tested, reviewable changes while you control
what is adopted. It is built for researchers, agent builders, and power users
who want to run or fork an agent body.

## Persistent Agent Boundary

Enoch separates the persistent agent from the runtime that currently executes
her:

![An installed persistent agent consists of identity, private durable memory, and an authorized software-body revision above a boundary that binds it to replaceable reasoners, harnesses, hosts, and interaction surfaces.](docs/images/persistent-agent-boundary.svg)

An installed agent instance is the continuity-bearing substrate
`P=(I,M,B)`: an architectural identity representation in private
`self.json`, durable memory and workflow state, and an authorized revision of
the versioned software body. The body is the repository: code, tools, policies,
tests, and provider contracts, not `body.yaml` alone.

The current reasoner or model, orchestration harness, and host form the
replaceable execution substrate `E=(R,H,D)`. Telegram, Slack, APIs, and user
interfaces are replaceable interaction surfaces `S`. These deployment
components may change without creating a new agent when identity, memory, body
lineage, and governed continuation authority are preserved.

## Research Foundation

Enoch is the reference implementation of
[*Runtime-Independent Persistent Agents: Preserving Identity, Memory, and Code
Across Models, Harnesses, and Servers*](https://arxiv.org/abs/2609.00546). The
paper separates a continuity-bearing identity, memory, and body substrate from
replaceable reasoners, harnesses, hosts, and interaction surfaces. Its frozen
implementation evidence uses commit
[`c8013ed`](https://github.com/our-ark/enoch/commit/c8013ed249bc11bc13f3843ed0f0cb9729f858c1)
and reports 833 core tests plus 92 separately executed provider and library
tests.

The software-body foundation was introduced in
[*Code Is the Body: Agent-Owned Software Bodies for Recursive Evolution and
Descent*](https://arxiv.org/abs/2607.28691). That paper's frozen reproducibility
snapshot uses [Enoch
v0.3.1](https://github.com/our-ark/enoch/releases/tag/v0.3.1) at commit
[`1021e1d`](https://github.com/our-ark/enoch/commit/1021e1dacce85f4a2edebd865673671bb37a2142),
together with [Genesis
v0.1.1](https://github.com/our-ark/genesis/releases/tag/v0.1.1).

Current Enoch development has advanced beyond that evaluated snapshot. Use the
current documentation for current behavior and the frozen releases when
reproducing the paper. The [OurArk research
notes](https://github.com/our-ark/.github/blob/main/docs/papers/code-is-the-body.md)
record the evaluated artifacts, citation, reproduction steps, and the
difference between the paper's six body-change origins and Enoch's four
Evolution candidate pathways.

Later frozen checks for the developing CITB workshop version are retained in
the [8 September 2026 replication records](.github/replication/citb-2026-09-08/README.md).
They identify Genesis C1 and Enoch B2, provide reproduction commands and
path-redacted failure/success traces, and include a separate Linux CI
confirmation. They do not replace the published arXiv snapshot or RIPA's
evidence.

## Why Enoch Is Different

Memory changes what an agent remembers. Skills change how an agent works.
Enoch can evolve the governed code body that she is.

[OpenClaw](https://github.com/openclaw/openclaw) emphasizes persistent memory
and workspace skills. [Hermes Agent](https://github.com/NousResearch/hermes-agent)
adds a learning loop that creates and improves reusable skills. Enoch extends
durable learning into tested software changes.

![OpenClaw emphasizes memory, Hermes Agent emphasizes skills, and Enoch evolves a human-governed software body.](docs/images/evolution-layers.svg)

She can identify limitations in her own operation, propose a bounded change to
the code that runs her, implement it in an isolated worktree, validate it, and
publish it for human review.

This is not unrestricted self-modification. Every evolution remains traceable
from evidence to an archived candidate-to-task handoff, then through the normal
task, pull request, human review, merge, and update workflow. Enoch can evolve
her code while people retain authority over what becomes part of the running
agent.

## Lineage

Enoch belongs to a living software lineage:

![Lucy established the minimal agent genome, Adam became a functional agent, Seth added persistent work, and Enoch evolved a governed software body.](docs/images/enoch-lineage.svg)

Each generation inherits a versioned code body and Git history, then develops a
new specialization. This lineage describes software provenance, not model
checkpoints or a fictional family tree.

## Body and Self

Enoch keeps executable body identity separate from portable personal identity:

| Contract | Location | Meaning | Lifecycle |
| --- | --- | --- | --- |
| Body | `src/enoch/body.yaml` | package, role, code mission, principles, and software lineage | human-readable, reviewed, and versioned with code |
| Self | private `.enoch/self.json` | personal designation, relationships, personality, values, care behavior, and agent lineage | schema-validated, private, and portable between compatible bodies |

`self.json` is JSON because it is a strict machine-governed interchange
contract. Its public v1 schema is packaged at
`src/enoch/schemas/ai-agent-identity.schema.json`. `body.yaml` remains YAML
because it is a small human-authored repository manifest. At every fresh
session, Enoch loads both into separate startup-context sections; without a
`self.json`, Enoch runs with body identity only. A legacy `identity.yaml`
remains readable during descendant migration but is no longer Enoch's
canonical body file. `/self` reports the installed personal identity when one
exists and otherwise reports the body identity.

## Core Skills

| Skill | What Enoch can do |
| --- | --- |
| [`code`](src/enoch/skills/code/SKILL.md) | Inspect, modify, test, and explain changes to her local code body. |
| [`work`](src/enoch/skills/work/SKILL.md) | Run leased tasks in isolated worktrees through a queue, backlog, schedules, retries, and recovery. |
| [`evolve`](src/enoch/skills/evolve/SKILL.md) | Semantically scan feedback and task history for durable evidence, propose bounded self-evolution, and hand approved candidates to the normal task workflow. |
| [`learn`](src/enoch/skills/learn/SKILL.md) | Assess an immutable published skill snapshot and propose a bounded evolution candidate when applicable. |
| [`inherit`](src/enoch/skills/inherit/SKILL.md) | Discover direct-ancestor skills and changes for selective inheritance. |
| [`skill-library`](src/enoch/skills/skill-library/SKILL.md) | Package reusable, agent-neutral skill implementations as immutable libraries with thin adapters. |

The repository also carries reference providers for Claude Code, Telegram,
Slack, GitHub, launchd, and systemd, plus the `telegram-talk`,
`telegram-vision`, `slack-talk`, and `github` integration skills. They live
outside the portable behavior boundary and can be replaced. Run `/skills` on
an active instance to inspect its complete installed skill set.

## Requirements

- Python 3.11, 3.12, 3.13, or 3.14
- The tools and credentials required by the providers you select

## Reference Environment

Enoch's reference interactive deployment runs locally on a MacBook with
macOS, Codex, Telegram, Git, GitHub, and launchd. This is the environment used
to operate the original Enoch instance, not a fixed architectural requirement.
The test suite also runs on Linux, and a systemd user-service provider is
included.

| Capability | Reference provider | Replaceable with |
| --- | --- | --- |
| Chat | Telegram | Slack, Discord, another chat system, or a custom interface |
| Agent runtime | Codex CLI / Claude Code | Another local or hosted agent runtime |
| Version control | Git | Another version-control implementation |
| Code forge | GitHub | GitLab, Gitea, or another forge |
| Background service | launchd on macOS; systemd on Linux | Another process or service manager |

Enoch core depends on provider contracts rather than Telegram, GitHub,
launchd, or systemd directly. A portable deployment only needs to add `chat`
and `vcs` providers: Enoch supplies the Codex runtime and a local-only forge
fallback, while a background service manager is optional. Provider packages
can be added through the
`our_ark.providers` Python entry-point group and selected in the private
`.enoch/config.yaml` file, with `/config provider`, or with environment
variables. Add `runtime`, `forge`, or `service` providers only when the
built-in or foreground behavior is not sufficient.

The reference providers require a login for the selected Codex or Claude CLI,
Git, GitHub CLI authentication for publishing, credentials for the selected
chat provider, and either launchd or a systemd user session for background
operation.

## Quick Start

Clone the repository and start Enoch from its checked-out software body. The
core install does not install Telegram, GitHub, launchd, or systemd:

```bash
git clone https://github.com/our-ark/enoch.git
cd enoch
bin/enoch --help
bin/enoch
```

The launchers select a supported Python interpreter and keep runtime state,
downloaded dependencies, credentials, and memories under ignored private
paths. Logs and retained task/evolution evidence use the separate
`.enoch/artifacts/` namespace. Do not commit files from `.enoch/` or
`.agent/instance.yaml`.

Inspect private-state compatibility with `bin/enoch state validate`. Use
`bin/enoch state migrate --dry-run` to preview an upgrade; stop the daemon
before applying it with `bin/enoch state migrate`. Migrations back up affected
files and never rewrite artifact/evidence storage.

For migration between hosts, Enoch can export a checksummed portable-state
bundle, fence the source instance, validate and transactionally import it into the
same software-body revision, advance continuation authority on the target, and
write a machine-readable verification report. Credentials and provider-native
sessions are rebound on the target rather than copied. See
[`docs/host-migration.md`](docs/host-migration.md) for the complete procedure.

## Run

```bash
bin/enoch
```

### Multiple independent instances

Use one checkout or linked worktree per installed agent. For example, from
the source checkout:

```bash
bin/enoch init --instance work --worktree ../enoch-work
bin/enoch init --instance life --worktree ../enoch-life
```

Configure each instance from its own directory, then run its `bin/enoch-agent`
in the foreground or `bin/enoch-daemon start` in the background. Each directory
has separate `.enoch/` identity, configuration, memory, queue, and execution
authority. Use separate chat-provider credentials/endpoints for independent
agents; do not copy private state from one installation to another.

The launchd and systemd providers assign new services a stable suffix derived
from the resolved installation path. Start, stop, restart, status, logs, and
uninstall therefore target that installation only. Existing package-only
services remain manageable when their manifest points to the current
installation. See [multi-instance deployment](docs/multi-instance.md) for
compatibility and isolation boundaries.

## Telegram

Create a Telegram bot for Enoch:

1. Open `@BotFather` in Telegram.
2. Send `/newbot`.
3. Use `Enoch` as the bot name.
4. Choose a unique username, such as `genesis_enoch_bot`.
5. Copy the token from BotFather.

Configure and start the local Enoch instance:

```bash
cd /path/to/your/enoch-instance

bin/enoch setup token <token>
bin/enoch setup chat <your-chat-id>
bin/enoch-daemon start
```

Then open the bot in Telegram and send `/status`.

### Authenticated agent peers

Telegram's Bot-to-Bot Communication mode can carry structured messages between
agents on different machines. Enable that mode for both bots in `@BotFather`,
then allow each remote bot by a local alias, public username, and numeric bot
user ID:

```bash
bin/enoch setup peer worker @worker_agent_bot 7000000001
bin/enoch-daemon restart
```

Both the Telegram `from.id` and username must match. Peer messages bypass the
owner conversation lock only to an extension that explicitly implements the
agent-peer lifecycle hook; they never enter Enoch's owner command or natural
conversation paths. Remove access with
`bin/enoch setup peer remove worker` and restart the daemon.

Use `/help` to see every Telegram command. Use `/help <command>` for detailed
usage and subcommands, for example `/help task` or `/help worktree`. `/start`
only shows this getting-started guidance inside Telegram; it does not start or
restart the local daemon. Core commands use the canonical singular forms shown
by `/help`; plural aliases such as `/tasks` and `/worktrees` are not registered.

Use `/quota` to read account usage percentages, remaining quota, and reset times
for installed runtime providers. `/quota gpt` (or `/quota codex`) and
`/quota claude` select one provider. Missing CLIs are skipped; an installed CLI
with unavailable quota reports that explicitly. These are shared account limits,
not task token totals. In Slack, use `.quota` or the compatible `!quota`.
Descendants inherit this command; those with compact help list it in
`/help --all`. See [provider quota support](docs/providers.md#account-quota).

Use `/usage [today|7d]` to see where runtime tokens go. Every runtime call
(task workers, CI fix tasks, conversation turns, task-context snapshots,
evolve/evidence turns, and anything else) appends one record to a private daily
ledger under `.enoch/usage/`: timestamp, category, task id, provider, model,
and token counts only, never prompt or reply text. Raw days are kept for 14
days and then folded into `.enoch/usage/summary.json`. The report lists totals
per category, the top tasks by input tokens, and the average conversation turn.
Each task's final message ends with a `Tokens: … in (…% cached) · … out` line,
and the task board shows a rounded `Today:` line just above the quota line.

`/usage` ends with a short **Human attention** section for the same period. For
a persistent agent, the bottleneck is the human's attention; the section shows
whether work moves forward on its own:

```text
Human attention, last 7 days:
- 7 PRs landed · 1.4 touches/PR (10 touches: 5 create, 3 merge, 2 nudge)
- Waiting on you: 3h20m (paused tasks 2h, merge decisions 1h20m)
- Idle before your next task: 5h10m (2 gaps)
```

- **PRs landed**: PRs published by Enoch tasks whose first landing record falls
  in the period. Landings come from the merge records Enoch already writes to
  its system log: `task_review_outcome_recorded` (outcome landed),
  `pending_merge_landed`, `pending_merge_already_merged`, `ci_watch_stopped`
  (reason landed), and an auto-merge that landed directly.
- **Touches per PR**: distinct human touches attributable to those PRs before
  they landed, divided by the PRs. A touch is attributable to a PR when it acts
  on the task that published it (or an earlier attempt that task retried) or
  on the PR itself. The counted types:
  - `create`: the human created the task (a task `created` event whose actor
    is the human: `/task` (or the retired `/do`), or a natural-language
    request);
  - `approve`: the task came from approving proposed work (`/evolve approve`,
    `/backlog promote`);
  - `retry`: `/task retry` (the retry task's `created` event, or `retrying`);
  - `resume`: `/task resume` (a `resumed` event by the human), for example of
    a `--after` dependent paused after its earlier step failed;
  - `cancel`: `/task cancel` or `/stop` (a `cancelled` event by the human);
  - `merge`: `/pr merge` or `/pr cancel` for the PR, typed or run for a
    natural-language request;
  - `nudge`: a natural-language message that did none of the above, sent while
    the PR's task was open (from its creation until the PR landed), such as
    "still working?" or a steering note.

  Everything one chat message does is one touch: a message that queues three
  steps of a series costs one touch for three PRs. A touch that did several
  things is listed under the first type above.
- **Waiting on you**: time in the period when Enoch had work it could not move
  forward until the human acted. Overlapping waits count once, under the first
  of:
  - `paused tasks`: from a task's `paused` event with trigger
    `dependency-blocked` (a `--after` dependent whose earlier step failed or
    whose PR did not land) or `extension-recovery-hold`, until its next task
    event (resume, retry, cancel, or the dependency clearing on its own);
  - `merge decisions`: a PR on the board's `Needs you` line that only needs the
    human to say merge: ready, out of date, or a merge that timed out or saw
    new commits;
  - `other PRs`: any other PR on the `Needs you` line: CI red after Enoch's
    fixes, a conflict, a draft, blocked by review threads, or a branch Enoch
    could not update.
- **Idle before your next task**, reported separately and not part of waiting:
  stretches with no open task (none queued, running, paused, or awaiting
  completion) that ended when the human created a task. Not every gap means
  work was waiting; nights and days with nothing to do count too.

Three facts had no record, so Enoch now writes them to a private ledger,
`.enoch/attention/<date>.jsonl`, kept 35 days: when each human chat message
arrived and was handled and whether it was a slash command; each `/pr merge`
or `/pr cancel` with its PR id; and when a PR joined and left the board's
`Needs you` line (open waits live in `.enoch/attention/open_waits.json`).
Records hold event types, times, and task or PR ids, never message text.
Everything else comes from task events, the task queue, and the system log.

Known blind spots:

- Message, merge-request, and `Needs you` records start with this version.
  Earlier PRs show only the touches found in task events, and no PR waits.
- A nudge is any natural-language message while the task was open, so an
  unrelated question then counts. Discussion before the task was created does
  not; only the message that created it does.
- Read-only commands (`/queue`, `/board`, `/status`, `/usage`, `/pr` listing)
  and settings (`/pr auto-merge`, `/config`) are not touches, though they take
  attention too. Adding a backlog item is not a touch for the task it becomes.
- PRs not published by an Enoch task, such as library re-pins, are left out of
  touches per PR; their time on the `Needs you` line still counts as waiting.
- The pending-merge watcher samples `Needs you` about once a minute, and a wait
  keeps running while the daemon is down.
- Failed tasks with no paused dependent, quota pauses, and running CI are not
  waiting on you. An idle gap also includes time a PR spent merging.
- A landing is timed when Enoch recorded it. A PR merged elsewhere that Enoch
  was not watching, or merged before Enoch recorded landings, is not seen.

Conversation turns stay small. Identity, a compact command index, and the full
conversation instructions go to each runtime session once; every later turn
carries only the message, any memories it newly makes relevant, and a one-line
reminder of the safety rules. Long-term
memory is selected without model calls: preferences and authorization or
workflow policies always, other memories when relevant to the message or saved
recently. Ask Enoch in the locked conversation to retire an obsolete memory by
id; it is marked superseded, kept on disk, and no longer sent. The
`memory.conversation_relevant_max_chars` (default 2000),
`memory.conversation_recent_count` (3), and `memory.conversation_turn_max_chars`
(1500) values in `.enoch/config.yaml` tune the selection.

The conversation's runtime session does not grow without bound. Its key is
`<provider>:<chat id>:<generation>`, and the generation counter lives in private
state, so it survives restarts. Enoch starts the next generation only before a
new human message, never inside one message's action loop, post-action reply
turn, or task-context snapshot call. It does so when the previous turn's
recorded input exceeded `/config session-tokens` (default 150k, 50k to 2M), when
the conversation was idle longer than `/config session-idle` (default 6h, 10m to
7d), or after `/session new`. To avoid churn, a size rotation waits until the
session has 4 turns, unless the last turn was over twice the threshold. The new
session gets identity, memory, the command index, and the full instructions
again. Its first turn also gets a carry-over of up to 7,000 characters: the
latest human messages and the replies they were sent, read from the
conversation log without a model call and labelled as data, not authorization.
Runtime tool output never reaches that log. Durable facts live in long-term
memory. Each rotation logs a `conversation_session_rotated` system event with
the reason and sizes only. `/status` and `/session` show the session's
generation, turn count, and last turn's input size. Task sessions keep
their own `<provider>:<chat id>:task:<id>` keys.

While the daemon runs, it also checks quota once a minute and sends a warning
to its configured owner conversation at 10%, 5%, and 1% remaining. Each warning
includes the affected window, actual remaining percentage, reset time, and
countdown. Warnings are remembered across restarts and rearmed after a reset.
If a check crosses several thresholds at once, only the most urgent warning is
sent. Missing CLIs and unavailable or expired quota data do not trigger warnings.

Use `/worktree` to inspect task worktrees that Enoch preserved for debugging.
`/worktree show <task-id>` reports the branch, path, linked task records, and
changed files. `/worktree cleanup <task-id>` removes only a clean inactive
worktree and will keep a local branch that Git considers unmerged. `/worktree
discard <task-id> force` permanently removes an inactive worktree, all of its
uncommitted changes, and its local branch. Enoch refuses both operations while
the worktree is still used by a queued, running, paused, or retrying task.

`/task` is the one work command: it starts right away when nothing else is
running and otherwise waits its turn. The former `/do` command is retired; a
typed `/do` and the conversation agent's `do` action still run as `/task`, with
the same options (`--merge`, `--after`). Old task records created by `/do` load,
display, and recover as before.

The `/task` PR-maintenance shortcut requires a complete instruction with explicit
PR references, such as `/task close PR #3` or
`/task 保留 PR #1，关闭重复的 PR #2 和 #3`. Task numbers, issue numbers, quoted
examples, and requests mixing PR maintenance with other work follow the normal
task execution path. In Slack, the same commands use `.task` or `!task`.

## Codex configuration

Enoch has her own local runtime configuration in `.enoch/config.yaml`. For the
Codex model and reasoning effort, settings are resolved in this order:

1. `ENOCH_CODEX_MODEL` or `ENOCH_CODEX_REASONING_EFFORT`
2. `codex.model` or `codex.reasoning_effort` in `.enoch/config.yaml`
3. The user-level Codex configuration in `$CODEX_HOME/config.toml` (normally
   `~/.codex/config.toml`)
4. The Codex CLI default

Use `/config` in Telegram to inspect the effective settings and `/config model`
or `/config reasoning-effort` to change Enoch's local overrides.

The Codex executable is resolved independently in this order:

1. `ENOCH_CODEX_BIN`
2. `codex.executable` in `.enoch/config.yaml`
3. `codex` on `PATH`
4. Known Codex locations inside the ChatGPT or Codex macOS app

Use `/config runtime codex executable <path|auto>` to configure or restore
automatic discovery. The daemon reads this instance setting directly.

## Recurring work

Use `.cron daily <HH:MM> <IANA timezone> <request>` for work at a fixed local
time each day, or `.cron every <interval> <request>` for fixed intervals.
`.cron` lists jobs; `show`, `pause`, `resume`, `run-now`, and `cancel` take a job
ID. Use your provider's configured prefix (`/cron` when it uses `/`). Results
return to the chat bound at creation. See [cron timing and lifecycle
semantics](docs/workflow-reliability.md#daily-cron-and-lifecycle-controls).

## Doctor

Run `bin/enoch doctor` or `/doctor` before publishing changes. Doctor reports
three separate sections:

- code health: Python, the complete test suite, and import smoke tests;
- environment readiness: the locked Python build backend required by the
  portable-install tests;
- operational readiness: selected runtime access, forge authentication,
  version-control workspace state, and durable `.enoch` state storage.

Doctor preserves the beginning and end of long failures so the final exception
is not lost. It validates existing JSON and JSONL state without replacing
unreadable files. When Doctor runs for an isolated task worktree, code checks
use that worktree while operational state checks use the resident Enoch
instance.

If the build-backend preflight fails, install the same locked prerequisite used
by CI:

```bash
python -m pip install --disable-pip-version-check --require-hashes \
  -r .github/requirements/test-build.txt
```

## Providers

The optional [mailbox bridge library](libraries/mailbox-bridge/README.md) provides
a shared asynchronous filesystem request/reply and chat transport for host adapters,
including Muse and Dot. It does not install or register a runtime by itself.

Codex, Git, and a local-only forge are core defaults. Claude, Telegram, Slack,
GitHub, launchd, and systemd are reference provider packages under `libraries/`.
Installed Python packages can
add or replace chat, agent runtime, version control, code forge, and host
service providers through the `our_ark.providers` entry-point group. Select them
in `.enoch/config.yaml` or with `/config provider`. launchd is selected on
macOS; systemd user services are selected on Linux. Install the complete
reference stack, including the Claude provider, with
`pip install '.[reference]'` when working from a clone. The source checkout also
discovers `libraries/claude` directly.

For a new environment, install provider packages exposing `chat.<name>` and
`vcs.<name>` entry points, then select only those two capabilities:

```yaml
providers:
  chat: my-chat
  vcs: my-vcs
```

`bin/enoch-agent` can then run in the foreground. Without a forge provider,
successful edits are committed and retained on their local task branches;
adding a forge later enables remote push and review workflows. A service
provider is needed only for `bin/enoch-daemon` lifecycle management.

Provider contracts, packaging examples, provider-specific settings, normalized
chat events, typed runtime results, and migration compatibility are documented in
[`docs/providers.md`](docs/providers.md).
Reusable provider, runtime, workflow, and profile test suites are documented in
[`docs/conformance.md`](docs/conformance.md).
Provider-neutral repository revisions, review identities, and compatibility
adapters are documented in
[`docs/repository-review-providers.md`](docs/repository-review-providers.md).

Downstream agent bodies can also add commands, prompt context, and lifecycle
hooks through the versioned `AgentProfile` API without changing the core
application or owning a second task queue. Profiles can be injected directly or
installed through the `our_ark.profiles` entry-point group; see
[`docs/profiles.md`](docs/profiles.md). Use `/config profiles` to inspect them,
`/config profile <name>` to select one for restart, and `/status` to confirm the
profile currently running.

Descendants can add coexisting domain capabilities through the versioned
`AgentExtension` API. Extensions receive namespaced state, commands, lifecycle
hooks, declarative scheduled work, and constrained access to Enoch's single
workflow without owning polling, a second scheduler, or a second task queue.
Packages are discovered through
`our_ark.extensions`; see [`docs/extensions.md`](docs/extensions.md).

Descendant launchers can bind their own body identity, mutable body path,
presentation, required extensions, provider selections, and fenced workflow
factory through `ApplicationComposition` without subclassing the application
core. Enoch retains polling and lifecycle ownership; see
[`docs/application-composition.md`](docs/application-composition.md).

Embedders can replace the task lifecycle implementation through the versioned
`WorkflowEngine` API while preserving one queue owner. The default local engine
provides enqueue, claim, heartbeat, cancellation, finalization, recovery, and
inspection over Enoch's durable queue; see
[`docs/workflows.md`](docs/workflows.md).

The versioned `StorageLayout` API keeps the software body, private operational
state, and retained artifacts/evidence in explicit ownership areas. Profiles
receive this layout directly; see [`docs/storage.md`](docs/storage.md).

Core package boundaries and dependency direction are documented in
[`docs/architecture.md`](docs/architecture.md).
Durable chat receipts, publication stages, scheduler claims, and corruption
behavior are documented in
[`docs/workflow-reliability.md`](docs/workflow-reliability.md).

## Testing

Run the unit and hermetic evolution E2E tests with:

```bash
python -m unittest discover -s tests -t .
```

The E2E design and covered workflows are documented in
[`docs/testing.md`](docs/testing.md).

## Descending from Enoch

Genesis is the primary tool for creating a descendant from Enoch. It carries
forward the versioned code body and Git lineage, assigns the descendant a new
identity and mission, and validates it against inherited contracts.

Genesis is open source at
[`our-ark/genesis`](https://github.com/our-ark/genesis). The
[Enoch v0.7.0](https://github.com/our-ark/enoch/releases/tag/v0.7.0) release gate
uses [Genesis commit `61723cd`](https://github.com/our-ark/genesis/commit/61723cd936c6d5f9a9ed163cf00321fc3fb79722)
to verify two generations of full-body descent. The command below uses
adjacent clean checkouts so the selected Enoch source is explicit.

Enoch is a public Genesis-compatible reference body. Its `genesis.toml`
declares the Git-tracked body boundary, inherited validation, launchers, source,
packaging metadata, and regression contracts. Runtime credentials, memories,
logs, chat identifiers, and instance configuration under `.enoch/` remain
private state and are excluded from descent.

From an adjacent clean Genesis checkout:

```bash
genesis create my-agent \
  --from enoch \
  --source ../enoch \
  --ref HEAD \
  --mission "Describe the descendant's purpose." \
  --repo ../my-agent
```

Genesis stages the descendant, runs Enoch's inherited tests, and accepts birth
only if validation passes without modifying the staged body.

Reusable provider and skill implementations may live under `libraries/`, outside
the inherited body. Enoch's Telegram, Telegram vision, and GitHub integrations
use this model: descendants inherit provider contracts, configuration, and core
behavior, while `genesis.toml` keeps immutable dependencies on selected provider
commits instead of copying concrete integrations into every descendant body.
`genesis.toml` and the root `pyproject.toml` are the only files that pin those
commits; libraries depend on each other by name. Pull requests never edit pin
lines. After a merge that changes `libraries/`, Enoch opens one PR that
re-pins every library to that main commit. See
[`docs/testing.md`](docs/testing.md#library-pins).

Development CI also creates two full-body generations using an immutable
Genesis revision. This catches dependency declarations that work with the
checkout's local libraries but fail after those libraries are excluded from a
descendant. When a PR changes `libraries/`, CI installs those libraries from
the checkout under test. The follow-up re-pin PR then verifies descent from
the real pins. The `recursive-descent-evidence` CI artifact records both birth
gates per generation, exact revisions, raw validation output, and test skips.
Passing the normal core suite alone is not this recursive compatibility check.

The trade-offs between full-body descent and extending Enoch as a dependency,
and a proposal for layered extension, are recorded in
[`docs/agent-inheritance-and-extension.md`](docs/agent-inheritance-and-extension.md)
(discussion only, not implemented). The direction for when Enoch is deployed
in an organization, including a proposed mission and the Agent Architect,
Creator, Builder and User roles that both documents share, is in
[`docs/strategy.md`](docs/strategy.md). It is not current scope: for now Enoch
is a single persistent agent and its mission is unchanged.

## Provenance

- created by: Genesis
- ancestor: Seth
- codebase: body
- Git history: lineage

Seth is a private predecessor and is not part of the v1 open-source release.
Enoch is the first publicly released reference body; using or descending from
Enoch does not require access to Seth.

## Security and Autonomy

Enoch can invoke local agent runtimes and Git tooling, create branches, and
prepare changes for human review. Run it only in repositories and accounts you
intend it to access, keep credentials in ignored instance state, and inspect
proposed changes before adoption. See [SECURITY.md](SECURITY.md) for the trust
boundary and private reporting process.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for development checks and contribution
guidelines.

## Citation

Cite [*Runtime-Independent Persistent
Agents*](https://arxiv.org/abs/2609.00546) when referring to the persistent-agent
boundary, replaceable runtimes, authorized migration, or continuation
authority. Cite [*Code Is the Body*](https://arxiv.org/abs/2607.28691) when
referring to agent-owned software bodies, governed code evolution, or descent.
When reporting experiments or implementation results, also cite the exact
Enoch release using [CITATION.cff](CITATION.cff).

## License

Enoch is licensed under the [Apache License 2.0](LICENSE).
