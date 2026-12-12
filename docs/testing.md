# Testing Enoch

Run the complete suite with:

```bash
python -m pip install --disable-pip-version-check --require-hashes \
  -r .github/requirements/test-build.txt
python -m unittest discover -s tests -t .
python -m unittest discover -s libraries/launchd/tests
python -m unittest discover -s libraries/systemd/tests
```

The locked build backend is required because the portable-install test builds
all distributions offline with build isolation disabled. Doctor checks this
prerequisite before running the suite and reports the install command when it
is missing or below the project requirement. When that preflight fails, Doctor
skips the suite instead of reporting downstream packaging failures as source
regressions.

## Local state isolation

`tests/__init__.py` isolates tests from the machine running them, so the suite
gives the same results on a developer machine, in a task worktree, and in CI:

- The checkout's private state resolves to a temporary directory that is
  cleared before each test. Persisted inbox receipts, config, and other
  `.enoch` files never reach a test, and tests never write to them.
  `ENOCH_ARTIFACT_HOME` is cleared, so artifacts stay in that directory too.
- `CODEX_HOME` points to an empty temporary directory, and `ENOCH_CODEX_BIN`,
  `ENOCH_CODEX_MODEL`, and `ENOCH_CODEX_REASONING_EFFORT` are cleared.
- Automatic Codex discovery finds nothing: `codex` on `PATH` and the known
  macOS app locations are hidden.

Subprocesses inherit these environment variables. A test that clears
`os.environ` drops them, so the state root, the Codex configuration path, and
Codex discovery also have in-process fallbacks. A test that needs Codex
supplies its own: it patches `enoch.brain.shutil.which`, sets `ENOCH_CODEX_BIN`
to a fixture executable, or sets `CODEX_HOME` to a temporary directory.

`tests/test_enoch_test_isolation.py` checks each fallback. It also runs the
affected test modules in a copy of the checkout seeded with a corrupt inbox and
its own Enoch config. That run's environment has a Codex executable on `PATH`
and in `ENOCH_CODEX_BIN`, a Codex configuration, model overrides, and an
artifact home. The modules must pass without invoking Codex or changing any of
that state.

## Persistent test environment

Doctor maintains a persistent, content-addressed virtualenv outside the
repository (under `~/.enoch/validation/`, or `ENOCH_VALIDATION_ENVIRONMENT_HOME`)
and runs the suite with it. It contains the locked build backend from
`.github/requirements/test-build.txt`, the locked test runners from
`.github/requirements/test-tools.txt` (pytest and the pinned `pypdf`), and the
local `libraries/*` packages installed in editable mode from the resident
checkout. Task worktrees share one environment: the tests put their own
checkout's `src` and library paths first on `sys.path`.

The environment is keyed on a hash of the requirement files, the root
`pyproject.toml`, and each `libraries/*/pyproject.toml`. Doctor's
`test environment` check reports it as up to date, or creates or repairs it
when it is missing or stale. If provisioning fails, for example without
network access, the check is skipped and Doctor falls back to the configured
Python. Task work prompts give workers the environment's interpreter so they
run `-m pytest` or `-m unittest` with it instead of building throwaway
virtualenvs.

The service-provider suites verify manifest generation and lifecycle command
delegation independently. GitHub Actions runs them on Linux alongside the core
suite, so systemd support remains part of the required regression gate while
launchd behavior is tested hermetically.

Both service suites also exercise independent same-package installations,
legacy-manifest ownership, and instance-scoped lifecycle commands. The core
multi-instance test runs two real Python processes with isolated local
workflows and checks cross-instance state and epoch isolation. See
[`multi-instance.md`](multi-instance.md) for deployment scope and limitations.

## Library pins

Enoch installs its `libraries/<name>` packages instead of inheriting them.
`libraries/` is outside the Genesis `body_paths`, so descendants install
pinned requirements of the form
`our-ark-<name> @ git+https://github.com/our-ark/enoch.git@<commit>#subdirectory=libraries/<name>`.
The pins make descent reproducible. The rules:

- **One pin layer.** Only `genesis.toml` (`[[runtime_dependencies]].requirement`)
  and the root `pyproject.toml` pin commits, and every library is pinned to the
  same main commit. Libraries depend on each other by name only; the reference
  providers declare `our-ark-provider-kit>=0.9`. pip resolves that name to the
  pinned provider-kit URL listed next to them, both for `pip install
  ".[reference]"` and for the `pip install --target` that Genesis and the
  runtime use for descendants.
- **Pull requests never edit pin lines**, including PRs that change a library.
  The unit and library suites import the checkout's own `libraries/*/src`
  (`local_source` wins in `enoch.runtime_dependencies`). The depth-2 descent
  job runs `python -m enoch.library_pins ci-override` first. When any pinned
  `libraries/<name>` tree differs from the checkout, it rewrites the pins to the
  checkout's commit in a CI-only commit. It also exports `GIT_CONFIG_*`
  variables that send the pin URL to the checkout, so descendants and the
  fresh-environment install use the code under test. When every tree already
  matches, as in the re-pin PR, CI installs the real pins unchanged. That job
  then runs `verify-installed`, which checks that every library, provider-kit
  included, was installed from exactly its pinned commit.
- **Pins are re-pinned after merge.** When Enoch lands a review into main
  (`/pr merge`, the pending-merge watcher, or `/pr auto-merge`), it checks the
  pins at the new tip. If a `libraries/` tree changed, it opens one PR that
  points every pin at that main commit, closes older re-pin PRs, and registers
  the PR for merging when `/pr auto-merge` is on. A pin-only change leaves every
  library tree unchanged, so landing the re-pin PR never opens another.
  Repositories that do not host the pinned libraries, such as descendants,
  never re-pin. This is an Enoch hook rather than a GitHub Actions job: PRs
  opened with Actions' `GITHUB_TOKEN` trigger no CI, and Enoch's landing path
  already keeps the branch current and applies `/pr auto-merge`.
- **Pins stay on main.** The `Library pins are on main` job runs
  `python -m enoch.library_pins check-ancestors`. It fails when a pinned commit
  is not an ancestor of the checked commit: main itself on push, or the merge
  result on a pull request.

For a merge Enoch did not land, such as one made in the GitHub UI, the next
merge Enoch lands catches up. To re-pin by hand, run
`python -m enoch.library_pins rewrite <main commit>`, or `status` to compare
the pins with the code.

## Hermetic evolution E2E tests

`tests/test_enoch_e2e.py` exercises the reference evolution stack with real
temporary Git repositories, a bare `origin`, and a linked agent worktree. It
uses protocol-compatible local substitutes for the Codex and Claude runtimes,
GitHub forge, and Telegram channel, so it needs no network access or external credentials.
These named tools are fixtures for the reference providers, not dependencies of
Enoch core.

The suite verifies:

- natural-language action selection invokes the same tracked work, task
  retry/resume, review, profile, and extension operations as explicit commands;
- action results inform subsequent decisions, duplicate inbox deliveries reuse
  receipts, interrupted operations are not blindly repeated, and loops are bounded;
- owner conversation locks and capability policies apply to conversation actions;
- already merged reviews succeed idempotently and legacy forge errors retain
  their useful explanation instead of triggering three inbox retries;
- approved evolution publishes a ready-for-review PR with full provenance;
- each reference Git task runs in an isolated linked worktree based on that
  fixture's authoritative `origin/main`, even when the resident checkout is
  dirty;
- successful task worktrees are removed while the resident branch remains
  untouched, and failed task worktrees remain available for inspection;
- active worker leases prevent startup recovery from launching a duplicate
  worker or accepting a stale final status;
- permanent failures such as a dirty worktree fail immediately, while only
  classified transient failures retry with a three-attempt ceiling;
- `/task resume <id|all>` preserves paused task ids and can resume one or all
  paused tasks;
- a failed task can be retried without rewriting history, and retry reconciles
  journaled or branch-linked PRs before starting duplicate work;
- reference-runtime authentication failure pauses a task and `/task resume`
  completes that same task after access returns;
- plan-limit wording such as `You've hit your 5-hour limit · resets 3:20pm
  (America/Los_Angeles)` pauses instead of failing. The queue does not drain,
  and paused tasks resume automatically in order after a verified reset, with
  bounded back-off between checks;
- Claude session-limit failures pause the queue without losing partial work;
  explicit resume remains paused while quota is exhausted, and switching runtime
  after an application restart can complete the same task with its work intact;
- reference-channel progress updates edit one Telegram status message;
- experience scanning batches distinct task IDs, sees each task's complete
  causal chain, and does not turn failure into a candidate without semantic
  evidence.

The E2E doctor result is deterministic because the outer test run already
executes the complete test suite. Git branch, commit, push, cleanup, queue,
event, provenance, and PR command behavior remain real.

Live GitHub, Telegram, and Codex smoke tests should remain opt-in reference
provider checks. They exercise credentials and external services, so they do
not belong in pull request CI.

## Portable installation E2E

`tests/test_enoch_portable_install.py` independently builds wheels for Enoch,
the shared contracts, the skill catalog, a third-party chat provider, and a
third-party VCS provider, plus a separate researcher profile package. It
installs only those wheel artifacts into an empty target without network
access. The provider and profile distributions expose independent entry
points; the VCS provider implements semantic repository operations without
subclassing Enoch's Git provider or exposing raw command compatibility.

The installed Enoch starts with those providers, sends a startup notification,
loads the researcher profile, and handles its custom `/research` command. The
command submits work to Enoch's single queue, then the built-in Codex runtime
adapter and local forge complete, validate, commit, and clean up the task while
preserving its profile trigger, context provenance, workflow timeout and retry
policy, presentation labels, and unpushed task branch. The fake runtime also
emits a session id and structured completion events; the test verifies that
the installed core preserves them in task history.

Runtime contract tests additionally cover typed execution delivery, typed and
legacy progress bridging, persistent session keys, distinct timeout and human
cancellation outcomes, and rejection of results that arrive after execution
has stopped.

This catches packaging metadata conflicts and source-checkout imports that unit
tests can accidentally hide.

## Host migration

`tests/test_enoch_migration.py` exercises checksummed portable-state export,
source fencing, exact body-revision matching, read-only import preview,
transactional import rollback, credential and native-session exclusion,
optional artifact transfer, authority-generation handoff, verification-report
generation, and a second migration from an already verified target. The suite
uses temporary source and target instances and includes one real Git revision
check without external credentials.

The independent `libraries/claude/tests` suite runs a fake Claude Code CLI
through the packaged runtime provider. It verifies stream-json parsing, usage
and progress delivery, restricted read/write tool policies, logical-to-native
session resume, stale-session recovery, authentication and subscription-limit
pause behavior (JSON results, stderr, and plain stdout), native-session retention,
human cancellation, health checks, model/effort selection, and per-invocation budget
configuration without external credentials or network access.

`tests/test_enoch_application.py` covers startup through command reception and
reply with a runtime that fails if inference or work is invoked. It also checks
deferred context delivery per conversation and retry after the first model call
fails. This prevents startup notifications from hiding a blocking model warm-up.

## Extension conformance suites

`our_ark_provider_kit.conformance` publishes reusable provider and runtime
`unittest` mixins. `enoch.conformance` re-exports those and adds durable
notification, workflow, and profile suites. Enoch applies them to its core implementations, while the
Telegram, GitHub, launchd, and systemd reference packages apply the structural
provider suite in their independent test jobs.

Together they cover cancellation, timeout, stale fencing tokens, duplicate
requests, restart recovery, and containment of partial failures. The portable
installation E2E imports the conformance API from the built wheel so a release
cannot expose it only from the source checkout. Usage and compatibility policy
are documented in [`conformance.md`](conformance.md).
