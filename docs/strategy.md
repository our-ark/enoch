# Strategy

**Status:** Strategic direction recorded 2026-11-29. The mission wording below
is a proposal; [`src/enoch/body.yaml`](../src/enoch/body.yaml) is unchanged.

This document records the strategic direction the maintainer set on
2026-11-29. [Agent inheritance and extension](agent-inheritance-and-extension.md)
uses the same role model and describes in detail what each role owns and
maintains.

## Proposed mission

> Empower humans to build, grow, and manage multiple specialized agents across
> domains.

## Four roles

Both documents use the names Agent Architect, Agent Creator, Agent Builder and
Agent User. The short forms Architect, Creator, Builder and User refer to the
same roles.

- **Agent Architect** designs the base architecture and the evolution system.
  Very few people hold this role.
- **Agent Creator** builds and maintains an organization's seed agent. The
  work is close to infrastructure engineering and is usually done by a small
  team in each organization.
- **Agent Builder** grows and manages several specialist agents across domains
  to create real value. This is the core target and the role with the most
  growth potential. Its hardest parts are judgment and ramping up quickly in
  new domains.
- **Agent User** uses agents and shapes them without code, through memory,
  feedback, configuration and skills.

## The shift

The direction moves from agent-centric evolution to human-centric empowerment
through agent evolution.

Self-evolution is the means; expanding what a Builder can do is the goal. The
aim is that one person, by growing and managing several continuously evolving
agents, can take on work that one person, or even a team, could not take on
before. Agent evolution expands human capability, and human growth decides how
far that capability can be used.

This strengthens Enoch's existing idea of human-AI co-evolution.

## Implications

- **Specialists are configured, not forked.** A specialist should be the same
  seed body with its own profile, extensions, memory and skills, not a fork of
  the body. See [profiles](profiles.md) and [extensions](extensions.md).
- **Multi-generation descent drops in priority.** Over time, the depth-2
  descent CI check should move toward an extension-compatibility check, as
  [agent inheritance and extension](agent-inheritance-and-extension.md#7-implications-and-next-steps)
  already proposes. CI settings are not changed now.
- **The bottleneck is human attention.** The measures are human touches per
  landed PR and time spent waiting on the human. `/usage` reports both in its
  Human attention section; see the description under
  [Telegram in the README](../README.md#telegram).
- **Approved work should move forward on its own.** `--after` task chaining
  exists (PR #133): a queued task waits for an earlier task and starts once
  that task has completed and its PR, if any, has landed. See
  [task dependencies](workflows.md#task-dependencies).
  Event-driven wake-ups are a later step.
