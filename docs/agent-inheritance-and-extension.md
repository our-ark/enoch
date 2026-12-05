# Agent inheritance and extension

**Status:** Discussion / proposal (not implemented)

This document records an architecture discussion about how new agents should
be derived from Enoch. One option is to inherit the full software body, which
Genesis does today. The other is to extend a small seed through shared
libraries and extension points. The document describes what the code supports
today and proposes a direction. The maintainer leans toward the extension
model, but no implementation decision has been made. The role model in
section 2 matches the one in the [strategy](strategy.md); both describe the
organization stage, which is not Enoch's current scope.

## 1. Problem: full-body inheritance behaves like a fork

Genesis creates a descendant by copying the `body_paths` in
[`genesis.toml`](../genesis.toml) (`src/enoch`, `tests`, `bin`,
`pyproject.toml`, `LICENSE`, `.gitignore`) into a new repository, together
with its Git history. The descendant then owns a copy of every line.

That differs from a plain fork in only three ways:

1. the inherited tests act as a contract;
2. upstream sync is semi-automatic: `/inherit` discovers direct-parent changes
   and queues an advisory assessment, but each adopted change is still
   adaptation work in the descendant;
3. there is a lineage record.

The maintenance cost is still a fork's cost. Every parent change has to be
assessed and adapted downstream, descendants drift apart, and the total cost
grows with the number of descendants times the number of upstream changes.

The repository already shows this cost:

- **Descent-check upkeep.** CI runs a full-body depth-2 descent job: Genesis
  creates two generations and runs the inherited tests in each. Keeping it
  green needs its own pin-override and install-verification steps.
- **Tests must not depend on `libraries/` paths.** `libraries/` is outside the
  body, so descendants inherit `tests/` but install the libraries from pins.
  Tests that built import paths into `libraries/` had to be rewritten so they
  also run in descendants.
- **Repository-only tests are skipped in descendant copies.** Tests that need
  `libraries/` or `.github/` are guarded with `skipUnless` because those paths
  are "outside the inheritable agent body". Part of the parent's verification
  is therefore not inherited.
- **Pin layering.** Before PR #118 the reference providers pinned
  provider-kit in their own `pyproject.toml`, on top of the pins in
  `genesis.toml` and the root `pyproject.toml`, and the layers could disagree.
  PR #118 reduced this to one pin layer and added a re-pin step after merge
  (see [library pins](testing.md#library-pins)).

Conclusion: true inheritance, meaning a fork of the whole body, should be a
rare, deliberate, organization-level operation. An individual should not need
it just to make an agent.

## 2. Four roles

**Scope note.** The roles, seed agents and multiple specialist agents in this
section apply only once Enoch is deployed in an organization. That is a future
stage, not current scope: for now Enoch is a single persistent agent and its
mission is unchanged (see the [strategy](strategy.md) status).

This document and the [strategy](strategy.md) use the same four roles and the
same names: Agent Architect, Agent Creator, Agent Builder and Agent User. The
short forms Architect, Creator, Builder and User refer to the same roles. Each
role is defined by what it owns and maintains, not by skill or creativity.

| Role | Shapes agents through | Owns and maintains | Depends on |
| --- | --- | --- | --- |
| Agent Architect | designing the base architecture and the evolution system | the base architecture and the evolution system | — |
| Agent Creator | founding and maintaining a seed body | a seed body and its lineage: code, tests, the extension contract it offers Builders, and its version history | the base architecture; upstream, if the seed was forked |
| Agent Builder | profiles, extensions, skills and shared libraries on a seed's extension points | several specialist agents across domains: their profiles, extensions, skills and domain libraries | the seed's extension contract |
| Agent User | memory, feedback, configuration and skills, without code | the instance's data | the agent as delivered |

- **The Agent Architect** designs the base architecture and the evolution
  system that seeds are built on. Very few people hold this role.
- **The Agent Creator owns and maintains a seed body and its extension
  contract, and serves Builders.** Founding a seed is founding a lineage;
  "Creator" refers to that, not to being more creative. Under the extend
  model, the lineage is mainly the seed's contract and version history, so
  owning it means keeping the extension contract stable and seed upgrades
  compatible for Builders, not producing descendants. Forking a body to make
  a single specialist is not Creator work: making a specialist is Builder
  work, done through extensions. The role is close to infrastructure
  engineering and is usually held by a small team in each organization.
- **The Agent Builder grows and manages several specialist agents** across
  domains, each built on a seed through extensions rather than a body fork.
  This is the core target role of the organization-stage
  [strategy](strategy.md).
- **Users are not passive.** A memory-bearing agent keeps changing as its
  User gives feedback, corrects memory and adjusts configuration. This is
  human-agent co-evolution, so the Agent User role is "shaping an agent
  without code", not just using it.
- **Hierarchy.** Architects design the architecture that seeds are built on,
  Creators provide seeds for Builders, and Builders provide agents for Users.
  Each tier up has fewer people and more responsibility.
- **Roles apply per agent, not per person.** The same person can be the
  Creator of one seed, a Builder of specialists on another seed and a User of
  a third agent.
- **Value flows back up.** User feedback and evidence go to Builders. Generic
  extensions go back into the seed and the shared libraries through a
  contribute-back path, a reverse `/inherit`.

This follows a progression from using AI, to building agents, to evolving the
builder itself.

The Creator, Builder and User roles map onto tiers of variation. Architects
work on the architecture that all tiers share.

| Tier | Who | What varies |
| --- | --- | --- |
| instance | every Agent User | same body; memory, configuration and skills differ |
| extension | Agent Builders | the seed as a dependency, plus profiles, extensions and libraries; specialists are made here |
| fork / true inheritance | Agent Creators, rarely | a new seed; its team owns the new lineage and keeps up with upstream |

In biological terms, most variation is phenotype (configuration, memory,
skills), and a specialist built through extensions stays within its species.
A new species, meaning a body fork, should be rare.

## 3. What inheritance means under the extend model

Under extension, a new agent is the seed used as a dependency, plus its own
extensions, skills, configuration and memory. It inherits:

- **contracts**: the versioned composition, profile, extension, workflow,
  storage and provider APIs;
- **shared libraries**: provider-kit, the provider packages and the skill
  catalog, which have had a single pin layer since PR #118;
- **skills**;
- **lessons**: memory and evidence, adopted through learning rather than
  through copied source.

Upgrading the seed becomes a dependency bump, guarded by contract versions and
compatibility tests, instead of a code merge. Lineage then lives in the
dependency graph and in the history of contract versions, not in the Git
history of a copied body.

**Open question for the maintainer.** [`src/enoch/body.yaml`](../src/enoch/body.yaml)
states the principle "Treat code as body and repository history as lineage."
Under the extend model most agents would not own a body repository. The
principle could be reinterpreted (the body is the seed plus extensions, and
the lineage is the dependency and contract history), kept for the Agent
Creator tier only, or replaced. This document does not decide.

## 4. Current architecture

The following was verified against the code at the time of writing.

| Extension point | Code | Version | Per agent |
| --- | --- | --- | --- |
| `ApplicationComposition` | `src/enoch/application.py` | `APPLICATION_COMPOSITION_API_VERSION = 1` | one |
| `AgentProfile` | `src/enoch/profiles/contracts.py`, `registry.py` | `PROFILE_API_VERSION = 5` | exactly one active |
| `AgentExtension` | `src/enoch/extensions/contracts.py`, `registry.py` | `AGENT_EXTENSION_API_VERSION = 1` | zero or more siblings |
| Providers | `src/enoch/providers`, `libraries/provider-kit`, `libraries/*` | per-record `contract_version` | one per kind |
| Skill catalog | `libraries/skill-catalog`, `src/enoch/skills` | none (per-skill version strings) | many skills |

- **`ApplicationComposition`** holds the descendant-owned startup inputs:
  `name`, `identity_loader` and `identity_path_resolver`, `presentation`, one
  `profile_name`, `required_extensions` and `include_configured_extensions`,
  `providers` (chat, runtime, vcs, forge), `workflow_factory` and a deny-only
  `authorization_policy`. Enoch keeps polling and lifecycle ownership. See
  [application composition](application-composition.md).
- **`AgentProfile`** is the single active operating mode. It has commands,
  prompt contributors, a `WorkflowPolicy`, a deny-only `CapabilityPolicy`,
  presentation and lifecycle hooks. It is selected by the composition,
  `ENOCH_PROFILE` or `agent.profile`, and discovered through `our_ark.profiles`
  or `register_profile`. See [profiles](profiles.md).
- **`AgentExtension`** modules are siblings. They are discovered through the
  `our_ark.extensions` entry point or `register_extension`, and selected by
  `agent.extensions` or `ENOCH_EXTENSIONS` plus the composition's required
  extensions. Each extension has its own commands, schedules, lifecycle hooks
  and private storage namespace (`extensions/<name>`). See
  [extensions](extensions.md).
- **Providers** come in five kinds (chat, runtime, vcs, forge, service). They
  are discovered through `our_ark.providers`, with contracts in provider-kit
  and reference implementations under `libraries/`. See
  [providers](providers.md).
- **The skill catalog** lists skills declared in `body.yaml`, including skills
  shipped by libraries.

All of the API versions above are checked by exact equality. This includes
the extension command-result and schedule contracts, the workflow and storage
APIs, and provider-kit contract records. Enoch already carries hand-written
fallbacks for older provider-kit releases (for example
`src/enoch/providers/_runtime_result_compat.py`), which shows that exact
equality is being worked around. The skill catalog is the exception: it has
no API version, and its per-skill `version` strings are only displayed.

**Conclusion.** Horizontal composition (the seed plus one profile plus several
sibling extensions) is supported today. Vertical, multi-level extension, where
B builds on A and A builds on the seed, is not.

## 5. Gaps for multi-level extension

- **No extension-to-extension dependencies.** There are no version
  constraints, no declared load order and no cycle detection. Required
  extensions load in declaration order, then the configured ones. Order
  already matters implicitly, because the first extension that answers a peer
  event wins, but it cannot be declared.
- **No profile inheritance or layering.** Only one profile is active, so B
  would have to copy A's profile.
- **No override or wrap rules between extensions.** Command names must be
  unique across core, the profile and every extension, and a conflict fails at
  startup. `register_extension(..., replace=True)` replaces a whole
  registration, not a single command or hook.
- **No declared parent composition.** A composition cannot say that it builds
  on another one, and nothing records that relationship as lineage.
- **Exact-equality API versions.** One seed contract bump breaks every layer
  at once.

## 6. Proposed design (proposal only)

**Base composition.** An `ApplicationComposition` may declare a base
composition. Resolution walks the chain and merges it:

- **Extensions** are unioned, de-duplicated by name, and loaded in dependency
  order.
- **Profiles** are layered. Commands are added, and conflicts still fail.
  Prompt contributors are chained base-first. Presentation is overridden by
  the child.
- **Capabilities** can only be narrowed by a child layer, never widened.
  Profile and composition policies are already deny-only and already composed,
  so a child adds denials but cannot remove a base layer's denial. This means
  no layer can bypass authorization.
- **Lineage**: the resolved chain of composition names and versions is
  recorded and reported, for example in `/status`.

**Extension dependencies.** An extension declares the extensions it requires,
with version ranges. The loader orders extensions topologically and rejects
missing, incompatible or cyclic dependencies before polling starts.

**Compatible version ranges.** Exact-equality checks become supported ranges
with deprecation windows. A deprecated version keeps working for a stated
period and produces a warning instead of a startup failure.

**Guidance.** Keep layering shallow: one or two levels, such as an Agent
Builder's domain agent customized by an organization. Prefer flat composition,
meaning several sibling extensions on one seed, over deep chains. Deep chains
multiply version skew and make behavior hard to trace.

**Trade-offs.**

- The hard part moves from merging code to designing the seed's interface.
- Anything the seed does not expose forces a fork or a monkeypatch. That is
  where extension stops working.
- A public interface is a commitment, and it slows the seed's own evolution.
- Versions can drift apart between the seed and its layers.
- Mitigations: versioned contracts, compatibility tests and deprecation
  windows.

## 7. Implications and next steps

- Keep the seed small.
- Move more code into shared libraries.
- Make extension points and contract versions explicit.
- Evolve the depth-2 descent check toward an extension-compatibility check, in
  which CI builds a sample extended agent against the seed under test. The
  portable-install test, which installs independent provider, profile and
  extension wheels, is a starting point. The organization-stage
  [strategy](strategy.md), which is not current scope, would lower the
  priority of multi-generation descent; CI settings are unchanged for now.
- Split `src/enoch/app/core.py` (about 9,000 lines) along extension points.
- Add a contribute-back path for generic extensions and lessons.

## Open questions

- How should the body principle "treat code as body and repository history as
  lineage" apply under the extend model (see section 3)?
- An agent's self-evolution is effectively the agent extending itself. Where
  does an agent acting as its own Builder fit in the role model?
  *Proposed answer, not decided:* an agent that changes its own seed body
  under human review is doing Agent Creator-tier work on behalf of its human
  Creator; it is not a separate role.
- Which parts of today's core should become public extension points, and
  which should stay private so the seed can keep evolving?
- What evidence should justify a body fork instead of a new extension point?
- Should Genesis gain an extend mode that produces a dependency-based agent
  instead of a body copy?
- How long should deprecation windows be, and who reviews contribute-back
  changes?
