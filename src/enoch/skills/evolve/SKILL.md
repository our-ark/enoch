# Evolve

## Purpose

Use this skill when Enoch should inspect, propose, or govern a small
self-evolution step. Evolution is an evidence-to-change pipeline, not a generic
task runner:

```text
records -> evidence -> candidate -> recommendation -> human approval
        -> archived handoff -> normal task and review lifecycle
```

Backlog entries are ordinary deferred work and are never evolution evidence by
themselves.

## Modes

- `disabled`: do not scan, synthesize, or propose self-evolution.
- `co-evolve`: notice and recommend changes, but wait for human approval.
- `auto-evolve`: schedule the same semantic proposal flow, but still wait for
  human approval before queueing, removing, or merging anything.

The default is `co-evolve`. The current theme guides synthesis, brainstorming,
curation, and deterministic fallback ranking; it is context, not an evidence
source.

## Evidence pathways

Feedback and experience are two-stage pathways. They first create durable
evidence, then a separate reasoning pass may turn unlinked evidence into
candidate changes.

### Feedback

The feedback scanner reads unprocessed conversation turns in configurable
batches, defaulting to 20 user messages. Each record contains the exact user
message and Enoch reply, plus a stable `conversation:<id>` reference. Credential
values are redacted before the records leave storage.

The scanner runs in a fresh stateless runtime invocation. It receives no normal
conversation session and returns a strict JSON array of zero or more
observations. Simple words, phrases, and regular expressions do not classify
feedback.

### Experience

The experience scanner reads configurable batches of distinct changed task
IDs, defaulting to 20. Each record contains that task's complete ordered event
history from `.enoch/artifacts/task_events.jsonl`, not merely the last event.

The scan cursor records the latest event ID for each task. A later lifecycle
event makes that task pending again, so a completion followed by a regression
is rescanned with the full causal history. A failed task, successful task,
repeated workflow, or cron definition is not evidence by itself; the semantic
scanner must identify durable operational friction or an improvement signal.

### Scan contract

Both scanners:

- may return an empty array;
- may record at most ten evidence items per batch;
- must use the exact JSON schema and cite only supplied record references;
- record confidence and whether a human stated the signal explicitly;
- describe an observation and desired outcome, not a proposed implementation;
- advance their cursor only after a valid response; and
- leave every input pending after timeout, malformed JSON, unknown references,
  or another failed scan.

Threshold scans run from the daemon loop when evolution is enabled, the chat is
locked, no task worker is active, and a source reaches its configured batch
size. This also catches up after restart. `/evolve scan` forces and drains
unprocessed batches even below the threshold. `/evolve propose` and scheduled
evolve checks also force and drain both sources before selection.

Threshold scans back off per source. After a failed scan of a source (forced
or threshold), its next threshold scan waits 5 minutes after the last failure,
then 30 minutes after a second failure in a row, 2 hours after a third, and 6
hours after any further failure. One completed scan of that source resets the
back-off. The failure streak is read from `evidence_scans.jsonl`, so it
survives restarts. While agent runtime access is known to be unavailable (tasks
are paused waiting for it to return), no threshold scan runs. Forced scans
(`/evolve scan`, `/evolve propose`, scheduled checks) ignore the back-off and
run immediately. When a source's third scan in a row fails, Enoch tells the
human once, with the source and the last error; later retries of the same
streak stay quiet. A failed batch still stays pending and is retried first.

## Evidence storage

Evidence settings are stored in `.enoch/evidence.json`.

Evidence is append-only in:

- `.enoch/artifacts/evidence.jsonl`
- `.enoch/artifacts/evidence_scans.jsonl`
- `.enoch/artifacts/evidence_syntheses.jsonl` (evidence-to-candidate syntheses)

An evidence item contains:

- `id`, `source`, observation type, and affected area;
- desired outcome, confidence, and explicit-human flag;
- immutable conversation, task, and task-event references;
- status and timestamps; and
- candidate IDs linked from that evidence.

Evidence is not deleted when it becomes a candidate. A linkage update changes
its latest status to `linked` while the earlier journal record remains. There
is currently no command that deletes evidence.

## Candidate pathways

Enoch has four candidate sources:

- `feedback`: synthesized from feedback evidence;
- `experience`: synthesized from task-history evidence;
- `learning`: applicable immutable skill assessments created through `/learn`;
- `brainstorming`: bounded ideas generated under the mission and theme.

Backlog is not a source. Active cron jobs, generic task failures, repeated
successes, inheritance changes, and learning artifacts do not become hardcoded
candidates. Inheritance has its own assessed inbox and explicit `/inherit
<change_id>` task workflow. Cron, recovery, backlog promotion, approval, and
scheduling remain task triggers; a task they create can later be semantically
scanned through experience.

Candidate synthesis is a second fresh stateless reasoning invocation. It sees
only unlinked evidence, mission, theme, and a bounded summary of existing
candidates. It may return an empty array. Every returned candidate must:

- cite known evidence IDs;
- use evidence from only one source;
- be small, reversible, testable, and about improving Enoch;
- provide rationale, proposed change, benefit, risk, and test plan; and
- pass protected-scope and dangerous-action validation.

Each returned candidate is checked on its own. One that breaks a rule is
dropped: nothing is written for it and its evidence stays unlinked for a later
synthesis. The valid candidates are kept. Each synthesis with a valid JSON array
is appended to `.enoch/artifacts/evidence_syntheses.jsonl` with the evidence it
saw, the candidates it created, and every dropped item with its reason.
`/evolve propose` reports how many were dropped. A response that is not a JSON
array fails as a whole and changes nothing. Evidence scans are different: they
stay all-or-nothing, because their cursors depend on it.

Candidate records preserve `evidence_ids` and original `evidence_refs`.
Feedback/experience candidates from the retired hardcoded pathways are retained
for audit but removed from the actionable pool when they lack evidence IDs.

The other two pathways create structured candidates directly: learning from
applicable immutable skill assessments and brainstorming from one dedicated
bounded generation pass.

### Body revision

Feedback, experience, and brainstorming candidates record `body_revision`: the
authoritative main commit of Enoch's body when the candidate was written. It is
read from the repository provider's cached authoritative base, without a fetch.
Candidates never expire, so this tells a reader which code a candidate
describes. It is not `source_revision`, which is the external source revision
of a learning candidate. Candidates written before the field existed, and any
candidate whose revision could not be read, have it empty, shown as `unknown`;
it is never backfilled. `/evolve candidates` shows its first 12 characters, and
approval copies the full value into the task request and context.

### Brainstorming

`/evolve brainstorm [theme]` starts one fresh stateless, read-only Codex
session. It receives Enoch's mission, the selected theme, declared skills, up
to 30 existing candidates, and up to 12 recent completed-work summaries. It may
inspect the repository read-only to check novelty.

The session must return an exact JSON array containing zero to three complete
candidate drafts. Enoch then validates required fields, field bounds,
protected scope, dangerous actions, and duplicates before writing candidates
directly to `.enoch/evolve_candidates.json`. There is no brainstorming
artifact or later conversion pass.

Brainstorm candidates retain their source theme, a hash of the bounded context,
and their creation time. They remain visible after the theme changes; an exact
theme match only improves current ranking.

`/evolve propose` never starts brainstorming implicitly. In `co-evolve`,
brainstorming is explicit only. A scheduled `auto-evolve` check first scans
evidence and performs evidence-to-candidate synthesis. If no visible candidate
then exists, it may invoke this same brainstorming pathway at most once per
theme every 24 hours. It still only proposes the result for human approval.

## Recommendation

After synthesis, semantic curation is a third fresh stateless reasoning
invocation. Deterministic scoring only bounds and orders its input and supplies
an explicitly labelled fallback.

The curator can recommend one known candidate or suggest that a human remove an
item as duplicate, superseded, obsolete, already resolved, context-only, or not
actionable. It cannot invent candidates, approve, queue, remove, merge, deploy,
change permissions, or mutate mission or identity.

The curator also sees recent completed tasks. Already-resolved and superseded
suggestions about a body change must cite a task labelled
`authoritative-body`. A completed task gets that label when every PR it
published on Enoch's own repository has landed, according to the task queue's
recorded review outcomes, or when a `promoted` event records its landed
revision. This applies to any task, whether or not it came from a candidate,
because ordinary work can resolve a candidate. PRs that landed before this rule
existed count too when their outcome was recorded. Open, unmerged, partial,
failed, cancelled, and regressed work never gets the label.

The curator also sees each candidate's `body_revision` and the current main
commit. A candidate written against an older or unknown revision may be
obsolete if the code it cites changed since. The curator may only suggest its
removal; removing it stays a human decision.

The recommendation and each remove suggestion are checked on their own, with
the same rules. An invalid one is dropped and recorded with its reason in the
curation's `dropped_items`; the valid ones are kept. If the recommendation is
invalid, the valid remove suggestions stand with no recommendation. A remove
suggestion for the recommended candidate is dropped and the recommendation
kept. `/evolve propose` lists the dropped items, and a dropped suggestion
cannot back `/evolve remove`. Only a response that is not a JSON object with
exactly the expected keys and a `remove_suggestions` array fails as a whole;
then the deterministic fallback is used.

Curations are appended to `.enoch/evolve_curations.jsonl`. Candidates are
stored in `.enoch/evolve_candidates.json`, and proposal, decision, and handoff
events are appended to `.enoch/artifacts/evolve_events.jsonl`.

## Candidate-to-task handoff

Candidates have only a decision lifecycle:

- `candidate`: active and available for proposal, approval, or removal.
- `approved`: archived after a normal task was successfully queued.
- `removed`: archived after a human removal decision.

Approval copies the full candidate context and provenance into the task and
records an immutable candidate-to-task link. The task then exclusively owns
execution, retries, worktrees, commits, reviews, and outcomes. Use `/queue` and
`/task retry <task_id>` after handoff. `/evolve candidates` shows only active
candidates; `/evolve candidates all` includes the archive.

## Merge outcomes

Enoch merges a PR only under a human's authority: an explicit merge request
(`/pr merge` or the natural-language form), a task's `--merge=auto`, or the
human's `/pr auto-merge on` setting. Each landing records a `landed` outcome on
the task that published the PR. That outcome is the durable merge record used
for completion evidence (see Recommendation).

When the landed PR belongs to a candidate's task and went into the
authoritative branch, Enoch also appends a `promoted` event to
`evolve_events.jsonl` (recording mode `realtime`). It records actor `human`,
the landed merge commit, the branch, the land time, and the authorization path
as the trigger: `/pr merge`, `pr-auto-merge:auto` (the task's `--merge=auto`),
`pr-auto-merge:setting` (the `/pr auto-merge` setting), or `pending-merge` for
a merge requested before triggers were stored. A PR merged outside Enoch gets
the `landed` outcome but no `promoted` event, because Enoch cannot tell who
authorized it.

Enoch does not record `adopted` yet. After a merge, auto-update knows the
revision it checked out and whether doctor passed. It does not know which tasks
or candidates that revision covers, though, and the new code runs only after
the deferred restart.

## Commands

- `/evolve` — read-only dashboard
- `/evolve evidence [feedback|experience|all]`
- `/evolve scan [feedback|experience|all]`
- `/evolve candidates [all]`
- `/evolve propose`
- `/evolve brainstorm [theme]`
- `/evolve approve <id>`
- `/evolve remove <id> [reason]`
- `/evolve config`
- `/evolve config mode <disabled|co-evolve|auto-evolve>`
- `/evolve config theme <text>`
- `/evolve config feedback-batch <1-100>`
- `/evolve config experience-batch <1-100>`
- `/evolve config schedule <text>`

There are no top-level `/feedback`, `/experience`, or `/propose` aliases, and
the older `/evolve list`, `/evolve mode`, `/evolve theme`, and
`/evolve schedule` forms are not commands. `/help evolve` is the authoritative
command reference.
