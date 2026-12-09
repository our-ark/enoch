from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Callable, Literal

from enoch.identity import Identity
from enoch.providers.contracts import (
    AgentRuntime,
    AuthorizationDecision,
    AuthorizationRequest,
    ChatEvent,
    ChatProvider,
    ConversationId,
    RepositoryProvider,
    ReviewProvider,
    TaskRequirements,
)
from enoch.storage import StorageLayout
from enoch.tasks.queue import TaskJob


PROFILE_API_VERSION = 5
PromptPurpose = Literal["conversation", "image", "task-context", "task", "evidence"]
TaskEnqueuer = Callable[[str, str, TaskRequirements], TaskJob]


class ProfileError(RuntimeError):
    pass


@dataclass(frozen=True)
class PromptContext:
    identity: Identity
    root: Path
    storage: StorageLayout
    purpose: PromptPurpose
    conversation_id: ConversationId
    prompt: str


PromptContributor = Callable[[PromptContext], str]


@dataclass(frozen=True)
class CommandContext:
    identity: Identity
    root: Path
    storage: StorageLayout
    conversation_id: ConversationId
    event: ChatEvent
    command: str
    argument: str
    runtime: AgentRuntime
    repository: RepositoryProvider
    review: ReviewProvider
    _enqueue: TaskEnqueuer = field(repr=False)

    def enqueue_task(
        self,
        request: str,
        *,
        context: str = "",
        required_capabilities: tuple[str, ...] = (),
    ) -> TaskJob:
        """Queue human-requested work through Enoch's single task queue."""
        return self._enqueue(
            request,
            context,
            TaskRequirements(
                capabilities=required_capabilities,
                reason=f"Profile command {self.command} queued this task.",
            ),
        )


CommandHandler = Callable[[CommandContext], str]


@dataclass(frozen=True)
class CommandSpec:
    name: str
    summary: str
    handler: CommandHandler
    usage: str = ""
    required_capabilities: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        name = _command_name(self.name)
        if not self.summary.strip():
            raise ProfileError(f"Profile command /{name} requires a summary.")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "summary", self.summary.strip())
        object.__setattr__(self, "usage", self.usage.strip())
        object.__setattr__(
            self,
            "required_capabilities",
            TaskRequirements(self.required_capabilities).capabilities,
        )

    @property
    def command(self) -> str:
        return f"/{self.name}"

    def matches(self, command: str) -> bool:
        try:
            normalized = _command_name(command)
        except ProfileError:
            return False
        return normalized == self.name


@dataclass(frozen=True)
class LifecycleContext:
    identity: Identity
    root: Path
    storage: StorageLayout
    chat: ChatProvider
    runtime: AgentRuntime
    repository: RepositoryProvider
    review: ReviewProvider


LifecycleHook = Callable[[LifecycleContext], None]


@dataclass(frozen=True)
class LifecycleHooks:
    on_initialize: LifecycleHook | None = None
    on_startup: LifecycleHook | None = None
    before_run: LifecycleHook | None = None
    after_run: LifecycleHook | None = None
    on_shutdown: LifecycleHook | None = None


@dataclass(frozen=True)
class WorkflowPolicy:
    """Profile-owned defaults for work submitted to the shared task queue.

    ``allow_direct_work`` is deprecated and ignored. It controlled the retired
    ``/do`` command, which now runs as ``/task``. Profiles that still set it
    load unchanged.
    """

    timeout_seconds: int | None = None
    max_attempts: int | None = None
    allow_direct_work: bool = True  # Deprecated: accepted and ignored.

    def __post_init__(self) -> None:
        if self.timeout_seconds is not None and (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, int)
            or self.timeout_seconds <= 0
        ):
            raise ProfileError("Profile workflow timeout must be a positive integer.")
        if self.max_attempts is not None and (
            isinstance(self.max_attempts, bool)
            or not isinstance(self.max_attempts, int)
            or not 1 <= self.max_attempts <= 100
        ):
            raise ProfileError(
                "Profile workflow max attempts must be between 1 and 100."
            )

    def task_options(self) -> dict[str, int]:
        options: dict[str, int] = {}
        if self.timeout_seconds is not None:
            options["timeout_seconds"] = self.timeout_seconds
        if self.max_attempts is not None:
            options["max_attempts"] = self.max_attempts
        return options


@dataclass(frozen=True)
class CapabilityPolicy:
    """Deny-only profile policy applied to every governed provider effect."""

    denied_capabilities: tuple[str, ...] = ()
    reason: str = ""

    def __post_init__(self) -> None:
        denied = TaskRequirements(self.denied_capabilities).capabilities
        object.__setattr__(self, "denied_capabilities", denied)
        object.__setattr__(self, "reason", self.reason.strip())

    def authorize(self, request: AuthorizationRequest) -> AuthorizationDecision:
        denied = tuple(
            capability
            for capability in request.requirements.capabilities
            if capability in self.denied_capabilities
        )
        if not denied:
            return AuthorizationDecision(allowed=True)
        return AuthorizationDecision(
            allowed=False,
            reason=self.reason or "The active profile denies this capability.",
            denied_capabilities=denied,
        )


@dataclass(frozen=True)
class ProfilePresentation:
    """Bounded human-facing labels owned by a downstream profile."""

    display_name: str = ""
    help_heading: str = ""
    task_label: str = "Task"

    def __post_init__(self) -> None:
        for field_name in ("display_name", "help_heading", "task_label"):
            value = str(getattr(self, field_name)).strip()
            if "\n" in value:
                raise ProfileError(
                    f"Profile presentation {field_name.replace('_', ' ')} "
                    "must be a single line."
                )
            if len(value) > 80:
                raise ProfileError(
                    f"Profile presentation {field_name.replace('_', ' ')} "
                    "must be 80 characters or fewer."
                )
            object.__setattr__(self, field_name, value)
        if not self.task_label:
            raise ProfileError("Profile presentation task label is required.")

    def resolved_display_name(self, profile_name: str) -> str:
        return self.display_name or profile_name

    def resolved_help_heading(self, profile_name: str) -> str:
        return self.help_heading or (
            f"Profile ({self.resolved_display_name(profile_name)})"
        )


@dataclass(frozen=True)
class AgentProfile:
    name: str
    api_version: int = PROFILE_API_VERSION
    commands: tuple[CommandSpec, ...] = ()
    prompt_contributors: tuple[PromptContributor, ...] = ()
    workflow: WorkflowPolicy = field(default_factory=WorkflowPolicy)
    authorization: CapabilityPolicy = field(default_factory=CapabilityPolicy)
    presentation: ProfilePresentation = field(default_factory=ProfilePresentation)
    lifecycle: LifecycleHooks = field(default_factory=LifecycleHooks)

    def __post_init__(self) -> None:
        name = self.name.strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", name):
            raise ProfileError(f"Invalid profile name {self.name!r}.")
        if self.api_version != PROFILE_API_VERSION:
            raise ProfileError(
                f"Profile {name} uses API version {self.api_version}; "
                f"Enoch supports version {PROFILE_API_VERSION}."
            )
        seen: set[str] = set()
        for spec in self.commands:
            if spec.name in seen:
                raise ProfileError(f"Duplicate profile command /{spec.name}.")
            seen.add(spec.name)
        object.__setattr__(self, "name", name)

    @property
    def display_name(self) -> str:
        return self.presentation.resolved_display_name(self.name)

    @property
    def help_heading(self) -> str:
        return self.presentation.resolved_help_heading(self.name)

    def command(self, name: str) -> CommandSpec | None:
        candidate = name.strip().split(maxsplit=1)[0] if name.strip() else ""
        try:
            normalized = _command_name(candidate)
        except ProfileError:
            return None
        return next(
            (
                spec
                for spec in self.commands
                if normalized == spec.name
            ),
            None,
        )


def extend_prompt(prompt: str, profile: AgentProfile, context: PromptContext) -> str:
    sections: list[str] = []
    for contributor in profile.prompt_contributors:
        try:
            contribution = contributor(context).strip()
        except Exception as error:
            raise ProfileError(
                f"Profile {profile.name} prompt contributor failed: {error}"
            ) from error
        if contribution:
            sections.append(contribution)
    if not sections:
        return prompt
    return "\n\n".join([prompt.rstrip(), "Profile context:\n" + "\n\n".join(sections)])


def _command_name(value: str) -> str:
    name = value.strip().lower().lstrip("/")
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name):
        raise ProfileError(f"Invalid profile command {value!r}.")
    return name
