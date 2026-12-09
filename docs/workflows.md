# Workflow engines

`enoch.workflows.WorkflowEngine` is the versioned public boundary for Enoch's
single-owner task lifecycle. The current contract is
`WORKFLOW_API_VERSION = 4`.

The engine owns:

- enqueueing queued and front-of-queue tracked work (the `queued` and `front`
  modes; the `direct` mode left with the retired `/do` command);
- starting and claiming one running task;
- durable worker heartbeats;
- cancellation, pause, retry, and terminal finalization;
- interrupted-worker recovery;
- periodic reconciliation of durable terminal evidence and stale workers;
- queue inspection and task lookup;
- task status, runtime evidence, workspace, revision, and review records;
- bounded extension request metadata and artifact references;
- persisted task capability requirements used by the application authorizer.

`LocalWorkflowEngine` is the default file-backed implementation. It preserves
the existing `.enoch/task_queue.json` state and serializes mutations through
the queue transaction lock. When Enoch constructs it, every mutation is also
guarded by the current daemon epoch, so an obsolete daemon cannot enqueue,
claim, heartbeat, cancel, finalize, recover, or update task evidence.

## Injection

An embedding application may supply another implementation without changing
`enoch.app.core`:

```python
from enoch.app.core import EnochApplication
from enoch.workflows import LocalWorkflowEngine


class RecordingWorkflow(LocalWorkflowEngine):
    def __init__(self, root):
        super().__init__(root)
        self.claimed = []

    def claim(self, task_id, worker_id, worker_pid):
        claimed = super().claim(task_id, worker_id, worker_pid)
        if claimed is not None:
            self.claimed.append(claimed.id)
        return claimed


workflow = RecordingWorkflow(root)
app = EnochApplication(
    identity,
    root,
    chat,
    runtime=runtime,
    workflow=workflow,
)
```

Enoch validates the runtime-checkable protocol and `api_version` during
application construction. Unsupported versions fail explicitly.

Version 2 replaces the Git-shaped `record_worktree`,
`record_publish_state(**state)`, and `result_has_pull_request` surface with
`record_workspace` and a typed `record_publication(TaskPublicationState)`
operation. Durable `TaskJob` state now exposes `workspace_path`,
`workspace_id`, `revision_id`, `review_id`, `review_url`, `review_urls`, and
`review_published`.

Queue schema 17 reads schema 11's `worktree_path`, `branch_name`,
`commit_sha`, `remote_branch`, `pr_url`, `pr_urls`, and
`published_remotely` keys, then writes only the provider-neutral names. It also
adds extension request metadata, typed artifact references, and canonical
execution lanes; older tasks migrate with empty values.
Read-only Python properties preserve those old attribute names during the
migration window. Workflow API v1 implementations must deliberately adopt the
v2 methods before injection; `LocalWorkflowEngine` retains v1 method adapters
for direct callers.

Version 3 replaces open-ended `Any` / `**options` mutation calls with explicit,
typed arguments for enqueue, retry, pause, resume, regression, and resolution.
This keeps provider and lifecycle evidence visible to alternate workflow
implementations and makes unsupported call shapes fail at the API boundary.
The local engine still exposes the bounded v1 publication adapters for stored
state migration, but injected engines implement only the current typed
protocol.

Task-event schema 9 records the same opaque `workspace_id`, `revision_id`, and
`review_id` values with `review_urls` at every lifecycle transition. Event
readers continue to accept earlier schemas, including Git-shaped
`branch_name`, `commit_sha`, and `pr_urls` evidence. Schema 9 also carries the
extension request payload and execution lane without mixing either into task
prompt text.

Workflow API v4 engines may advertise optional behavior through a `features`
iterable. `workflow_features()` normalizes discovery, and extension workflows
expose it through `features` and `supports()`. The local engine currently
advertises `structured_task_metadata`, `artifact_references`, `execution_lanes`,
`completion_gates`, and `extension_recovery`. The last feature implements the optional
`ExtensionRecoveryWorkflow` protocol; it does not change base API v4 methods.
`CompletionGateWorkflow` lets extension-owned tasks wait for child tasks and
evidence after worker return. See [task completion gates](completion-gates.md).
See [interrupted-task recovery](extensions.md#interrupted-task-recovery) for its
typed snapshot, decisions, deadline, and operator-only hold semantics.
The local scheduler still retains one global running task;
lane support defines ordering and blocking rather than parallel workers. An
API v4 engine without `features` continues to work until an extension requests
an optional feature, which then fails before enqueue.

Version 4 adds typed terminal evidence and reconciliation. A worker records a
`TaskTerminalEvidence` immediately before final queue transition. The daemon's
periodic maintenance tick then calls `reconcile()` with the expected task,
worker, heartbeat, and collision-free lease token. The current daemon epoch
still fences the mutation. A dead worker with matching terminal evidence is
finalized exactly once; a dead worker without evidence follows bounded retry or
exhaustion; a live worker remains authoritative; and conflicting or partial
evidence fails closed. A published review is terminal proof only when its
provider-neutral publication flag and structured review identity are durable;
URLs found in free-form result text are never reconciliation evidence. Queue
inspection preserves the last material reconciliation outcome, evidence kinds,
transition, and reason without replaying provider calls or terminal delivery.

`review_urls` holds only reviews attributed to the task: those its publish
stage recorded through `record_publication`, those the worker verified and
passed as `TaskTerminalEvidence.review_urls`, and, for a retry, those the
caller confirmed as `retry_failed(reconciled_review_urls=...)`. Review URLs
that only appear in result text are references and never become the task's
reviews.

A task's worker can open its review itself and finish with a message that has
no full review URL, for example "opened PR #125". When a task completes and
neither its publish stage nor a verified URL in its result gives it a review,
the worker makes the same cheap own-branch lookup that ended tasks use (below).
It reads the tip of the task's workspace branch with one `ls-remote`; a branch
that was never pushed costs no forge call. A "PR #N" or "#N" in the result
counts only after review N on the authoritative repository is confirmed to
have that tip as its head. Otherwise one forge listing finds the open review
whose head is that tip. The found review is passed as
`TaskTerminalEvidence.review_urls`, so it is the task's review exactly like
one from the publish stage: it is watched for CI, merged under the normal
policy for completed tasks, and holds the queue until it lands. A retry that
already carries its parent's review, and Enoch's own CI fix tasks, skip the
lookup. A lookup error is recorded once as `task_review_attribution_failed`,
and the task completes as before.

A task can time out, fail or be stopped after its run already pushed its
branch and opened a review. When a task ends as failed or cancelled (paused
tasks have not ended and are skipped), Enoch makes one cheap lookup for an
open review whose head is the tip of the task's own workspace branch on the
authoritative remote, the same ownership rule as above. A lookup error only
leaves the plain failure message. A found review is attributed to the ended
task through the optional `EndedTaskReviewWorkflow.record_ended_task_reviews()`
method, which the local engine implements; engines without it still report
and watch the review. The task stays failed or cancelled, so
`task_has_unfinished_review()` marks it: a retry carries the review, is told
to continue on that review and branch instead of opening a duplicate, and is
not treated as already done because the review exists. The task's worktree
and branch are kept while that review is open.

Profiles do not receive or own the concrete engine. Their
`CommandContext.enqueue_task()` method routes through the engine selected by
the application, preserving one queue owner and keeping profile packages
portable.

Extension schedules are also application-owned rather than a second workflow
engine. `AgentExtension.schedules` is reconciled into
`.enoch/extension_schedules.json`, and the existing scheduler thread claims due
occurrences alongside user-created cron work. Each occurrence is authorized
against the active profile and providers, then enters the selected engine
through the extension-scoped workflow façade. A persisted claim and scoped
idempotency key prevent duplicate enqueue after process restart.

The schedule layer supports fixed-rate intervals and daily IANA-timezone
calendar targets. Missed targets coalesce into one occurrence, and an
outstanding pending, running, or paused task prevents overlap for that
schedule. Pause, resume, run-now, declaration upgrades, and extension removal
change schedule state without bypassing queue ownership. Task-level retry and
recovery remain responsibilities of the workflow engine.

## Task dependencies

A queued task can wait for one earlier task: `/task --after=<id> <request>`
(it combines with `--merge=auto|never`). The dependency is stored on the task as `depends_on` and shown by
`/task show`, `/queue` and the task board. The conversation agent queues an
approved ordered series in one message: the first step as usual, then each
next step with `--after=<id from the previous receipt>`. The request text of a
chained step no longer needs to check that the previous PR landed.

`enoch.tasks.dependencies` decides from the queue state alone:

- **Ready**: the earlier task completed and every PR it published landed, or
  it completed without publishing a PR. The task runs normally.
- **Waiting**: the earlier task is still queued, running or paused, or its PR
  is still on its way: CI running, a pending merge (including a branch that is
  behind and being updated), or a PR nobody asked to merge yet. The task stays
  queued. Later tasks without a dependency may start before it. While the PR
  is moving on its own (a pending merge, which PR auto-merge registers when it
  applies, or CI that is still running or being fixed) the task is not on the
  board's "needs you" list. Once the PR is open and nothing in Enoch is moving
  it toward a merge, the board lists the task under `Needs you (resume or
  cancel)` with a reason such as `#93 PR #133 open, nothing merging it`, so it
  never waits unseen. `/task resume <id>` runs a waiting task without waiting.
- **Blocked**: the earlier task failed, timed out, was stopped, cancelled or
  reverted, or completed with a captured revision it never published, or its
  PR was closed without merging, hit a merge conflict, or had its pending
  merge cancelled or stopped (timed out, new commits pushed, red CI, branch
  update failed, and so on). The task moves to Paused with a short reason such
  as `#94 failed` or `#94 PR #91 merge conflict`. It is not run or deleted. The
  human hears once, and the board lists it under `Needs you (resume or cancel)`
  with that reason. `/task resume <id>` runs it anyway; `/task cancel <id>`
  drops it. `/task resume all` and automatic resumes (runtime access,
  restarts) skip it, and never release a waiting task either.

A dependency-paused task does not hold the rest of the queue, unlike tasks
paused for runtime access, and it is not counted in `paused_count`. A task
waiting on a paused or blocked step keeps waiting until the human decides;
cancelling that step pauses it in turn. A retry stands in for the task it
retries: after `/task retry <id>` of the failed step, the paused tasks after it
go back to the queue and wait for the retry. Asking to merge a stopped PR
again requeues them the same way, to wait for it to land. Tasks without a
dependency behave exactly as before.

How a PR ended is recorded on the task that published it
(`TaskJob.review_outcomes`) by the existing review tracking: the pending-merge
watcher (landed, stopped with its reason, cancelled, closed), CI and board
tracking of published reviews (landed, closed, merge conflict, no longer
tracked after 14 days), and Enoch's own landings through `/pr merge` and PR
auto-merge. A new merge request clears a stopped outcome. The daemon settles
dependencies before it starts work, once per poll cycle and between tasks.

A PR can also end where that tracking does not see it: merged by hand on the
forge, landed while the daemon was down or restarting, or landed by a daemon
still running older code. So before settling, the daemon looks up the PRs a
waiting task needs whose task completed and that have no recorded outcome,
and only those, through the review provider (`forge.inspect`). It looks each
one up at most every three minutes, and right away after the daemon starts.
There is no general polling. A landed PR is recorded as landed and the waiting
task starts; a closed one is recorded as closed and the task pauses with that
reason; an open one stays as it is. A lookup error is recorded as a system
event (`task_dependency_review_check_failed`) and the queue keeps running.

Engines declare this optional feature as `WORKFLOW_FEATURE_TASK_DEPENDENCIES`
and implement `TaskDependencyWorkflow` (`settle_dependencies()` and
`record_review_outcome(url, outcome)`); `enqueue()` then accepts `depends_on`
in queued mode. With an engine that lacks it, `--after` is refused and nothing
else changes. The local engine stores the new fields only when they are set,
so older queue files load unchanged.

## Contract behavior

`enqueue()` accepts `mode="queued"`, `"front"`, or `"direct"`. `start_next()`
atomically moves one due task into the running slot, and `claim()` binds that
task to a worker identity and process. `heartbeat()` refreshes the durable
claim and rotates its lease token. The reference local engine records the
actual in-process thread at `claim()` time, while external
workflow engines remain responsible for their own worker topology.
`record_terminal_evidence()` persists the structured outcome before
`finalize()`, which accepts only `completed`, `failed`, or `cancelled`.
`reconcile()` returns a typed no-op, terminal repair, interrupted-worker
recovery, conflict, or unsupported-evidence result.

An extension may assign a local lane token such as `project-17`. Enoch stores
the canonical key `extension:<extension-name>:<lane>`, preventing two
extensions with the same local token from sharing a concurrency boundary.
Within one lane, pending work remains FIFO: a delayed retry or paused task
blocks later work in that lane. A ready task in another lane may proceed, so
one blocked domain workflow does not stall unrelated extension work. Cancelling
the blocker releases the lane. Retry and interrupted-worker recovery preserve
the lane; extension rerun preserves it by default and may explicitly replace
or clear it.

Every core repository task records `runtime.execute`, `vcs.inspect`,
`vcs.authoritative`, `vcs.workspace`, `vcs.capture`, and `forge.review`
requirements when it is queued. Profiles may add requirements but cannot remove
these core guarantees. Requirements survive pause, restart, recovery, and
retry, and authorization denial is a permanent, non-retryable task failure
recorded before the runtime or repository provider is invoked.

The default engine uses worker identity checks on owned mutations and daemon
epoch fencing around every state-changing operation. `inspect()` and `find()`
are read-only. Implementations may use another storage backend, but must retain
the single-running-task invariant, idempotent enqueue behavior, ownership
checks, and explicit recovery semantics.

Workflow state fencing is paired with `enoch.app.effects.DaemonEffectFence`.
Bounded VCS, forge, notification, and private-state effects execute while
holding the daemon epoch lock, so takeover and the effect have one atomic
order. Long runtime calls do not hold that lock. An epoch monitor instead sets
their standard cancellation event when a replacement daemon takes ownership,
and the stale invocation cannot record a result, finalize its task, publish,
or send a terminal notification.

The core and portable-install suites run the application with an injected fake
runtime and recording workflow implementation. This verifies profile command
enqueueing, claim, execution, evidence recording, and terminal finalization
through only the public APIs.
