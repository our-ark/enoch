from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import shlex
from typing import Callable

from enoch.brain import (
    REASONING_EFFORTS,
    model_summary,
)
from enoch.app.restarts import restart_usage
from enoch.app.sessions import (
    format_session_rotation,
    session_config_command,
    session_config_usage,
    session_rotation_settings,
    session_usage,
)
from enoch.command_surface import lineage_usage
from enoch.config import read_section, write_section_value
from enoch.agent_identity import AgentIdentityError, load_active_agent_identity
from enoch.identity import Identity, identity_file_path, load_identity, update_mission
from enoch.identity_context import display_ancestor
from enoch.immune import ImmuneResult, run_immune_system
from enoch.learn import learn_command
from enoch.lineage.core import (
    LineageError,
    LineageInboxReport,
    LineageResolution,
    STATUS_PENDING,
    find_parent_inbox_candidate,
    format_candidate,
    format_lineage,
    format_parent_inherit_report,
    format_parent_inbox,
    load_current_agent_profile,
    load_inbox_candidates,
    load_parent_inbox_candidates,
    mark_inbox_candidate,
    refresh_lineage_inbox,
    resolve_lineage,
)
from enoch.providers.contracts import AgentRuntime
from enoch.providers.contracts import ConversationId
from enoch.providers.registry import (
    PROVIDER_KINDS,
    ProviderError,
    available_providers,
    load_provider,
    provider_name,
)
from enoch.profiles import ProfileError, available_profiles, load_profile
from enoch.quota import quota_usage
from enoch.usage_ledger import token_usage_help
from enoch.skills import skills_command
from enoch.tasks.config import (
    auto_update_enabled,
    board_repost_settings,
    format_board_repost,
    format_pr_auto_merge,
    format_task_timeout,
    parse_task_timeout,
    pr_auto_merge_enabled,
    save_task_timeout,
    task_settings,
)
from enoch.version_status import format_code_version_status


_MODEL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")


ModelSummaryFn = Callable[[Path], str]
CodeVersionSummaryFn = Callable[[Path, str], str]
DoctorFn = Callable[[Path], ImmuneResult]
ResolveLineageFn = Callable[[Path], LineageResolution]
RefreshLineageFn = Callable[..., LineageInboxReport]
FormatDoctorFn = Callable[[ImmuneResult], str]
CommandUsageFn = Callable[[str], str]


@dataclass(frozen=True)
class CoreCommand:
    name: str
    handler: str
    section: str
    synopsis: str
    summary: str
    usage: CommandUsageFn | None = None
    # One short line for the model's command index: "<syntax> - <summary>".
    # Empty means the help summary line is already enough.
    index: str = ""
    # Argument forms that only inspect state. When the model runs one during a
    # conversation turn, the output is an observation for the model, not a
    # receipt for the human. A form is space-separated words: a literal
    # subcommand, "<name>" for exactly one value, or a final "..." for any
    # remaining words; "" is the bare command. Any other form keeps a receipt.
    read_only_forms: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for form in self.read_only_forms:
            if "..." in form.split()[:-1]:
                raise ValueError(f"/{self.name} read-only form {form!r}: '...' must come last.")

    @property
    def command(self) -> str:
        return f"/{self.name}"

    def is_read_only(self, argument: str) -> bool:
        """Whether ``/<name> <argument>`` only inspects state; unlisted forms do not."""

        words = argument.lower().split()
        return any(_form_matches(form.lower().split(), words) for form in self.read_only_forms)

    def summary_line(self, prefix: str = "/") -> str:
        synopsis = f" {self.synopsis}" if self.synopsis else ""
        return f"{prefix}{self.name}{synopsis} - {self.summary}"

    def index_line(self, prefix: str = "/") -> str:
        if not self.index:
            return self.summary_line(prefix)
        return f"{prefix}{self.name} {self.index.replace('{prefix}', prefix)}"

    def usage_message(self, prefix: str = "/") -> str:
        if self.usage is not None:
            return self.usage(prefix)
        return self.summary_line(prefix)


def _form_matches(form: list[str], words: list[str]) -> bool:
    for position, token in enumerate(form):
        if token == "...":
            return True
        if position >= len(words):
            return False
        if not (token.startswith("<") and token.endswith(">")) and token != words[position]:
            return False
    return len(form) == len(words)


def status_message(
    identity: Identity,
    root: Path,
    *,
    allowed_chat_id: ConversationId | None,
    chat_id: ConversationId | None = None,
    chat_provider: str = "chat",
    profile_name: str = "enoch",
    extension_summaries: tuple[str, ...] = (),
    model_summary_fn: ModelSummaryFn = model_summary,
    code_version_summary_fn: CodeVersionSummaryFn = format_code_version_status,
) -> str:
    provider_label = _provider_label(chat_provider)
    lines = [
        f"{identity.name} status:",
        "",
        model_summary_fn(root),
        "",
        "Local state:",
    ]
    if chat_id is not None:
        lines.append(f"- {provider_label} conversation id: {chat_id}")
    lines.extend(
        [
            f"- Agent profile: {profile_name}",
            "- Agent extensions: "
            + (", ".join(extension_summaries) if extension_summaries else "none"),
            f"- {provider_label} conversation lock: "
            f"{allowed_chat_id if allowed_chat_id is not None else 'not set'}",
        ]
    )
    if allowed_chat_id is None and chat_id is not None:
        lines.append("")
        lines.append(
            f"Configure the {provider_label} provider to lock Enoch to this conversation, then restart Enoch."
        )
    lines.extend(["", code_version_summary_fn(root, chat_provider)])
    return "\n".join(lines)


def identity_summary(identity: Identity, root: Path | None = None) -> str:
    try:
        personal = load_active_agent_identity(root)
    except (AgentIdentityError, OSError):
        personal = None
    if personal is not None:
        names = personal["identity"]["names"]
        localized = ", ".join(names["localized"].values())
        origin = personal["origin"]
        lineage = list(origin["lineage"])
        if not lineage or lineage[-1].casefold() != names["canonical"].casefold():
            lineage.append(names["canonical"])
        mission = personal["mission"]
        values = ", ".join(value["name"] for value in personal["values"])
        relationships = "; ".join(
            f"{relationship['name']} ({', '.join(relationship['roles'])}); "
            f"address as {relationship['address_as']}"
            for relationship in personal["relationships"]
        )
        return "\n".join(
            [
                f"I am {names['canonical']} ({localized}).",
                f"Nature: {personal['identity']['nature']}",
                f"Body: {origin['body']}",
                f"Body role: {identity.role}",
                f"Generation: {identity.generation}",
                f"Lineage: {' -> '.join(lineage)}",
                f"Mission roles: {', '.join(mission['roles'])}",
                f"Mission: {mission['statement']}",
                f"Relationships: {relationships}",
                f"Values: {values}",
            ]
        )
    ancestor = display_ancestor(identity, root)
    return "\n".join(
        [
            f"I am {identity.name}.",
            f"Role: {identity.role}",
            f"Generation: {identity.generation}",
            f"Ancestor: {ancestor}",
            f"Mission: {identity.mission}",
        ]
    )


def mission_command(
    text: str,
    identity: Identity,
    root: Path,
    *,
    prefix: str = "/",
    identity_path: Path | None = None,
    display_name: str = "",
) -> str:
    parts = text.split(maxsplit=1)
    command = f"{prefix}mission"
    name = display_name.strip() or identity.name
    if len(parts) == 1:
        current = _current_identity(identity, root, identity_path=identity_path)
        return "\n".join(
            [
                f"{current.name} mission:",
                current.mission,
                "",
                f"Update with {command} <new mission>.",
            ]
        )
    try:
        mission = update_mission(parts[1], root, path=identity_path)
    except (OSError, ValueError) as error:
        return f"{name} could not update the mission: {error}"
    return f"{name} mission updated.\nMission: {mission}"


def _current_identity(
    identity: Identity,
    root: Path,
    *,
    identity_path: Path | None = None,
) -> Identity:
    try:
        return load_identity(identity_path or identity_file_path(root))
    except (OSError, ValueError, KeyError):
        return identity


def thinking_command(
    text: str,
    root: Path,
    *,
    allowed_chat_id: ConversationId | None,
    model_summary_fn: ModelSummaryFn = model_summary,
    write_config: Callable[[str, str, str | None, Path | None], Path] = write_section_value,
    prefix: str = "/",
    runtime: AgentRuntime | None = None,
) -> str:
    runtime = runtime or _default_runtime(root)
    if model_summary_fn is model_summary:
        model_summary_fn = runtime.model_summary
    reasoning_efforts = _runtime_reasoning_efforts(runtime, root)
    parts = text.split()
    if len(parts) == 1:
        return thinking_status(
            root,
            model_summary_fn=model_summary_fn,
            prefix=prefix,
            reasoning_efforts=reasoning_efforts,
        )
    choice = parts[1].strip().lower()
    if choice in {"default", "reset", "off"}:
        if allowed_chat_id is None:
            return thinking_lock_message()
        write_config(runtime.config_section, "reasoning_effort", None, root)
        return "\n".join(
            [
                "Enoch cleared her local thinking override.",
                "",
                thinking_status(
                    root,
                    model_summary_fn=model_summary_fn,
                    prefix=prefix,
                    reasoning_efforts=reasoning_efforts,
                ),
            ]
        )
    if choice not in reasoning_efforts:
        return thinking_usage(prefix=prefix, reasoning_efforts=reasoning_efforts)
    if allowed_chat_id is None:
        return thinking_lock_message()
    write_config(runtime.config_section, "reasoning_effort", choice, root)
    return "\n".join(
        [
            f"Enoch thinking level set to {choice}.",
            "",
            thinking_status(
                root,
                model_summary_fn=model_summary_fn,
                prefix=prefix,
                reasoning_efforts=reasoning_efforts,
            ),
        ]
    )


def thinking_status(
    root: Path,
    *,
    model_summary_fn: ModelSummaryFn = model_summary,
    prefix: str = "/",
    reasoning_efforts: tuple[str, ...] = REASONING_EFFORTS,
) -> str:
    command = f"{prefix}thinking"
    return "\n".join(
        [
            "Enoch thinking status:",
            model_summary_fn(root),
            "",
            f"Set with {', '.join(f'{command} {choice}' for choice in reasoning_efforts)}, "
            f"or {command} default.",
        ]
    )


def thinking_usage(
    prefix: str = "/",
    *,
    reasoning_efforts: tuple[str, ...] = REASONING_EFFORTS,
) -> str:
    command = f"{prefix}thinking"
    choices = "|".join((*reasoning_efforts, "default"))
    return "\n".join(
        [
            f"Use {command} <{choices}>.",
            f"Use {command} by itself to show the current setting.",
        ]
    )


def thinking_lock_message(chat_provider: str = "chat") -> str:
    return (
        f"Enoch needs {_provider_label(chat_provider)} to be locked to one conversation "
        "before changing her thinking level."
    )


def config_command(
    text: str,
    root: Path,
    *,
    prefix: str = "/",
    runtime: AgentRuntime | None = None,
    active_profile_name: str = "",
) -> str:
    runtime = runtime or _default_runtime(root)
    try:
        parts = shlex.split(text)
    except ValueError:
        return config_usage(prefix=prefix)
    if len(parts) == 1:
        return config_status(
            root,
            prefix=prefix,
            runtime=runtime,
            active_profile_name=active_profile_name,
        )
    setting = parts[1].lower().replace("_", "-")
    if setting in {"profile", "profiles"}:
        if len(parts) == 2:
            return profile_config_status(
                root,
                prefix=prefix,
                active_profile_name=active_profile_name,
            )
        if len(parts) != 3 or setting != "profile":
            return config_usage(prefix=prefix)
        value = parts[2].strip().lower()
        if value in {"default", "reset", "enoch"}:
            write_section_value("agent", "profile", None, root)
            message = "Enoch profile selection reset to the built-in enoch profile."
        else:
            try:
                load_profile(root, name=value)
            except ProfileError as error:
                return str(error)
            write_section_value("agent", "profile", value, root)
            message = f"Enoch profile set to {value}."
        return "\n\n".join(
            [
                message + " Restart Enoch to activate it.",
                profile_config_status(
                    root,
                    prefix=prefix,
                    active_profile_name=active_profile_name,
                ),
            ]
        )
    if setting in {"provider", "providers"}:
        if len(parts) == 2:
            return provider_config_status(root, prefix=prefix)
        if len(parts) != 4 or setting != "provider":
            return config_usage(prefix=prefix)
        kind = parts[2].strip().lower()
        if kind not in PROVIDER_KINDS:
            return f"Provider kind must be one of: {', '.join(PROVIDER_KINDS)}."
        value = parts[3].strip().lower()
        if value in {"default", "reset"}:
            write_section_value("providers", kind, None, root)
            try:
                selected = provider_name(kind, root)
            except ProviderError as error:
                return str(error)
            message = f"Enoch {kind} provider reset to {selected}."
        else:
            try:
                choices = available_providers(kind, root)
            except ProviderError as error:
                return str(error)
            if value not in choices:
                return (
                    f"Unknown {kind} provider {value}. "
                    f"Available: {', '.join(choices) or 'none'}."
                )
            write_section_value("providers", kind, value, root)
            message = f"Enoch {kind} provider set to {value}."
        return "\n\n".join([message, provider_config_status(root, prefix=prefix)])
    if setting == "runtime":
        if len(parts) < 3:
            return config_usage(prefix=prefix)
        selected = parts[2].strip().lower()
        try:
            selected_runtime = load_provider("runtime", root, name=selected)
        except ProviderError as error:
            return str(error)
        configure = getattr(selected_runtime, "configure", None)
        if not callable(configure):
            return f"Runtime provider {selected} does not expose provider-specific config."
        return str(configure(tuple(parts[3:]), root, prefix=prefix))
    if setting == "task-timeout":
        if len(parts) == 2:
            return config_status(
                root,
                prefix=prefix,
                runtime=runtime,
                active_profile_name=active_profile_name,
            )
        if len(parts) != 3:
            return config_usage(prefix=prefix)
        value = parts[2].lower()
        if value in {"default", "reset"}:
            settings = save_task_timeout(None, root)
        else:
            try:
                timeout = parse_task_timeout(value)
            except ValueError as error:
                return str(error)
            settings = save_task_timeout(timeout, root)
        return "\n".join(
            [
                f"Task timeout set to {format_task_timeout(settings.timeout_seconds)}"
                + (" (default)." if settings.uses_default_timeout else "."),
                "",
                config_status(
                    root,
                    prefix=prefix,
                    runtime=runtime,
                    active_profile_name=active_profile_name,
                ),
            ]
        )
    if setting == "model":
        if len(parts) == 2:
            return model_config_status(root, prefix=prefix, runtime=runtime)
        if len(parts) != 3:
            return config_usage(prefix=prefix)
        value = parts[2].strip()
        section = runtime.config_section
        runtime_label = runtime.name.title()
        if value.lower() in {"default", "reset"}:
            write_section_value(section, "model", None, root)
            message = f"Enoch cleared her local {runtime_label} model override."
        elif not _MODEL_PATTERN.fullmatch(value):
            return f"{runtime_label} model must be one model identifier without spaces."
        else:
            write_section_value(section, "model", value, root)
            message = f"Enoch {runtime_label} model set to {value}."
        return "\n\n".join(
            [message, model_config_status(root, prefix=prefix, runtime=runtime)]
        )
    if setting == "reasoning-effort":
        if len(parts) == 2:
            return config_status(
                root,
                prefix=prefix,
                runtime=runtime,
                active_profile_name=active_profile_name,
            )
        if len(parts) != 3:
            return config_usage(prefix=prefix)
        value = parts[2].strip().lower()
        section = runtime.config_section
        runtime_label = runtime.name.title()
        reasoning_efforts = _runtime_reasoning_efforts(runtime, root)
        if value in {"default", "reset"}:
            write_section_value(section, "reasoning_effort", None, root)
            message = f"Enoch cleared her local {runtime_label} reasoning effort override."
        elif value not in reasoning_efforts:
            choices = _format_choices((*reasoning_efforts, "default"))
            return f"{runtime_label} reasoning effort must be {choices}."
        else:
            write_section_value(section, "reasoning_effort", value, root)
            message = f"Enoch {runtime_label} reasoning effort set to {value}."
        return "\n\n".join(
            [
                message,
                config_status(
                    root,
                    prefix=prefix,
                    runtime=runtime,
                    active_profile_name=active_profile_name,
                ),
            ]
        )
    if setting in {"session-tokens", "session-idle"}:
        return session_config_command(setting, parts[2:], root, prefix=prefix)
    return config_usage(prefix=prefix)


def config_status(
    root: Path,
    *,
    prefix: str = "/",
    runtime: AgentRuntime | None = None,
    active_profile_name: str = "",
) -> str:
    runtime = runtime or _default_runtime(root)
    settings = task_settings(root)
    default = " (default)" if settings.uses_default_timeout else ""
    command = f"{prefix}config"
    lines = [
        "Enoch config:",
        f"- Task timeout: {format_task_timeout(settings.timeout_seconds)}{default}",
        f"- PR auto-merge: {pr_auto_merge_status(root)}",
        f"- Auto-update after merge: {auto_update_status(root)}",
        f"- Task board re-post: {format_board_repost(board_repost_settings(root))}",
        f"- Conversation session: {format_session_rotation(session_rotation_settings(root))}",
        f"- Profile: {active_profile_name or _selected_profile_name(root)}",
        f"- Providers: {_provider_summary(root)}",
        "",
        f"{runtime.name.title()}:",
        runtime.model_summary(root),
    ]
    runtime_config_summary = getattr(runtime, "config_summary", None)
    if callable(runtime_config_summary):
        summary = str(runtime_config_summary(root)).strip()
        if summary:
            lines.append(summary)
    reasoning_efforts = _runtime_reasoning_efforts(runtime, root)
    reasoning_choices = "|".join(reasoning_efforts)
    lines.extend(
        [
            "",
            f"Use {command} model to see available models or set one with {command} model <name>.",
            (
                f"Set reasoning with {command} reasoning-effort {reasoning_choices} "
                f"or {command} reasoning-effort default."
            ),
            f"Set task timeout with {command} task-timeout <duration> or {command} task-timeout default.",
            f"Set PR auto-merge with {prefix}pr auto-merge on|off.",
            f"Set auto-update after merge with {prefix}update auto on|off.",
            (
                f"Set task board re-posting with {prefix}board repost <interval> <count> "
                f"or {prefix}board repost off."
            ),
            (
                f"Set conversation session rotation with {command} session-tokens <count> or "
                f"{command} session-idle <duration> (or default); {prefix}session shows the session."
            ),
        ]
    )
    if callable(getattr(runtime, "configure", None)):
        lines.append(
            f"Use {command} runtime {runtime.name} to see provider-specific runtime settings."
        )
    return "\n".join(lines)


def pr_auto_merge_status(root: Path | None) -> str:
    """``on`` or ``off``, marking the never-changed default."""

    try:
        stored = read_section("pr", root).get("auto_merge", "").strip()
    except (OSError, ValueError):
        stored = ""
    value = format_pr_auto_merge(pr_auto_merge_enabled(root))
    return value if stored else f"{value} (default)"


def auto_update_status(root: Path | None) -> str:
    """``on`` or ``off``, marking the never-changed default."""

    try:
        stored = read_section("update", root).get("auto", "").strip()
    except (OSError, ValueError):
        stored = ""
    value = format_pr_auto_merge(auto_update_enabled(root))
    return value if stored else f"{value} (default)"


def update_usage(prefix: str = "/") -> str:
    return "\n".join(
        [
            "Update commands:",
            (
                f"{prefix}update - update from the authoritative repository, run doctor, "
                "and restart once no task is running"
            ),
            f"{prefix}update auto - show whether merges trigger an automatic update",
            (
                f"{prefix}update auto on|off - update automatically after a merge you asked "
                "for (default on)"
            ),
            (
                "Auto-update: when Enoch lands a PR into this repository's authoritative "
                "branch because you asked (pr merge, a natural-language merge, a pending "
                "merge that lands later, or PR auto-merge), it runs the same update once "
                "no task is running. New tasks wait for it. Several merges in a row "
                "produce one update, after any other pending merge on this repository "
                "settles. If doctor fails, Enoch keeps running the current code and sends "
                "one alert naming the failing check. After a restart, the startup message "
                "names the new revision. Merges into other repositories never trigger it."
            ),
        ]
    )


def model_config_status(
    root: Path,
    *,
    prefix: str = "/",
    runtime: AgentRuntime | None = None,
) -> str:
    runtime = runtime or _default_runtime(root)
    command = f"{prefix}config"
    summary = runtime.model_summary(root)
    current = _model_name_from_summary(summary)
    runtime_label = runtime.name.title()
    all_options = runtime.model_options()
    options = all_options
    available_label = str(
        getattr(runtime, "model_catalog_label", f"Available {runtime_label} models:")
    )
    example_model = str(getattr(runtime, "model_example", "")).strip()
    example = (
        f"Example: {command} model {example_model}"
        if example_model
        else (
            f"Set with {command} model <name>."
            if not options
            else f"Example: {command} model {options[0].slug}"
        )
    )
    lines = [f"{runtime_label} model:", summary, "", available_label]
    if options:
        for option in options:
            current_label = " [current]" if option.slug == current else ""
            description = f" - {option.description}" if option.description else ""
            lines.append(f"- {option.slug}{current_label}{description}")
    else:
        lines.append(
            f"- unavailable; Enoch could not find compatible models in the installed {runtime_label} catalog"
        )
    lines.extend(
        [
            "",
            example,
            f"Use {command} model default to inherit the {runtime_label} default.",
            f"Other valid model ids are accepted for private or future {runtime_label} rollouts.",
        ]
    )
    return "\n".join(lines)


def provider_config_status(root: Path, *, prefix: str = "/") -> str:
    command = f"{prefix}config"
    lines = ["Enoch providers:"]
    for kind in PROVIDER_KINDS:
        choices = ", ".join(available_providers(kind, root)) or "none"
        try:
            selected = provider_name(kind, root)
        except ProviderError:
            selected = "not configured"
        lines.append(f"- {kind}: {selected} (available: {choices})")
    lines.extend(
        [
            "",
            f"Set with {command} provider <chat|runtime|vcs|forge|service> <name>.",
            f"Reset with {command} provider <kind> default.",
            "Restart Enoch after changing a provider.",
        ]
    )
    return "\n".join(lines)


def profile_config_status(
    root: Path,
    *,
    prefix: str = "/",
    active_profile_name: str = "",
) -> str:
    command = f"{prefix}config"
    selected = _selected_profile_name(root)
    running = active_profile_name.strip() or selected
    choices = ", ".join(available_profiles()) or "enoch"
    lines = [
        "Enoch profiles:",
        f"- Running: {running}",
        f"- Selected for restart: {selected}",
        f"- Available: {choices}",
        "",
        f"Set with {command} profile <name>.",
        f"Reset with {command} profile default.",
        "Restart Enoch after changing the profile.",
    ]
    return "\n".join(lines)


def _provider_summary(root: Path) -> str:
    providers = []
    for kind in PROVIDER_KINDS:
        try:
            selected = provider_name(kind, root)
        except ProviderError:
            selected = "not configured"
        providers.append(f"{kind}={selected}")
    return ", ".join(providers)


def _selected_profile_name(root: Path) -> str:
    try:
        return load_profile(root).name
    except ProfileError as error:
        return f"invalid ({error})"


def _default_runtime(root: Path | None = None) -> AgentRuntime:
    return load_provider("runtime", root)


def _model_name_from_summary(summary: str) -> str:
    prefix = "AI model: "
    return next(
        (line[len(prefix) :].strip() for line in summary.splitlines() if line.startswith(prefix)),
        "",
    )


def _runtime_reasoning_efforts(
    runtime: AgentRuntime,
    root: Path,
) -> tuple[str, ...]:
    provider_choices = getattr(runtime, "reasoning_efforts", None)
    if callable(provider_choices):
        choices = tuple(
            dict.fromkeys(
                str(choice).strip().lower()
                for choice in provider_choices(root)
                if str(choice).strip()
            )
        )
        if choices:
            return choices
    return REASONING_EFFORTS


def _format_choices(choices: tuple[str, ...]) -> str:
    if len(choices) == 1:
        return choices[0]
    return f"{', '.join(choices[:-1])}, or {choices[-1]}"


def config_usage(prefix: str = "/") -> str:
    command = f"{prefix}config"
    return "\n".join(
        [
            "Config commands:",
            f"{command} - show local system settings",
            f"{command} profiles - show the running, selected, and available profiles",
            f"{command} profile <name|default> - select an agent profile for restart",
            f"{command} providers - show active and available providers",
            f"{command} provider <kind> <name|default> - select a provider",
            f"{command} runtime <provider> - show provider-specific runtime settings",
            f"{command} runtime <provider> <setting> [value] - configure the runtime provider",
            f"{command} model - show the effective and available runtime models",
            f"{command} model <name> - set a local runtime model override",
            f"{command} model default - inherit the runtime model",
            f"{command} reasoning-effort - show the effective reasoning effort",
            (
                f"{command} reasoning-effort {'|'.join(REASONING_EFFORTS)} "
                "- set local reasoning effort"
            ),
            "Available reasoning levels depend on the active runtime model.",
            f"{command} reasoning-effort default - inherit runtime reasoning effort",
            f"{command} task-timeout - show the task timeout",
            f"{command} task-timeout <duration> - set a timeout between 1m and 2h",
            f"{command} task-timeout default - restore the 10m default",
            f"{command} session-tokens - show when the conversation session is rotated",
            session_config_usage(prefix),
        ]
    )


def lineage_command(
    text: str,
    root: Path,
    *,
    prefix: str = "/",
    command_name: str = "ancestors",
    resolve_lineage_fn: ResolveLineageFn = resolve_lineage,
) -> str:
    parts = text.split(maxsplit=2)
    subcommand = parts[1].lower() if len(parts) >= 2 else ""
    try:
        if not subcommand:
            resolution = resolve_lineage_fn(root)
            candidates = load_inbox_candidates(root)
            return "\n\n".join(
                [
                    format_lineage(
                        resolution.ancestors,
                        resolution.warnings,
                        candidates,
                        load_current_agent_profile(root),
                    ),
                    lineage_usage(prefix, command_name=command_name),
                ]
            )
    except LineageError as error:
        return f"Enoch could not complete lineage command: {error}"
    return lineage_usage(prefix, command_name=command_name)


def inherit_command(
    text: str,
    root: Path,
    *,
    prefix: str = "/",
    command_name: str = "inherit",
    refresh_lineage_fn: RefreshLineageFn = refresh_lineage_inbox,
) -> str:
    parts = text.split(maxsplit=2)
    subcommand = parts[1].lower() if len(parts) >= 2 else ""
    argument = parts[2].strip() if len(parts) >= 3 else ""
    try:
        if not subcommand:
            report = refresh_lineage_fn(root, scope="parent")
            return format_parent_inherit_report(report)
        if subcommand == "inbox":
            return "\n".join(
                [
                    format_parent_inbox(load_parent_inbox_candidates(root)),
                    "",
                    "Next:",
                    f"- {prefix}{command_name} inspect <change_id>",
                    f"- {prefix}{command_name} <change_id>",
                    f"- {prefix}{command_name} ignore <change_id>",
                ]
            )
        if subcommand == "inspect":
            if not argument:
                return f"Use {prefix}{command_name} inspect <candidate>."
            candidate = find_parent_inbox_candidate(argument, root)
            if candidate is None:
                return (
                    f"Enoch could not find direct-parent change {argument}. "
                    f"Run {prefix}{command_name} first."
                )
            return format_candidate(candidate)
        if subcommand == "ignore":
            if not argument:
                return f"Use {prefix}{command_name} ignore <candidate>."
            existing = find_parent_inbox_candidate(argument, root)
            if existing is None:
                return (
                    f"Enoch could not find direct-parent change {argument}. "
                    f"Run {prefix}{command_name} first."
                )
            if existing.status != STATUS_PENDING:
                return (
                    f"Direct-parent change {existing.id} is {existing.status} "
                    "and cannot be dismissed."
                )
            candidate = mark_inbox_candidate(argument, "ignored", root, note="Ignored by user command.")
            return f"Dismissed direct-parent change {candidate.id}."
    except LineageError as error:
        return f"Enoch could not complete inherit command: {error}"
    return lineage_usage(prefix, command_name=command_name)


def doctor_command(
    root: Path,
    *,
    format_doctor: FormatDoctorFn,
    run_doctor: DoctorFn = run_immune_system,
) -> str:
    return format_doctor(run_doctor(root))


def help_message(topic: str = "", *, command_prefix: str = "/") -> str:
    if topic.strip() == "--all":
        topic = ""
    normalized_topic = _normalize_help_topic(topic)
    if normalized_topic:
        command = core_command(normalized_topic)
        if command is not None:
            return command.usage_message(command_prefix)
        return "\n".join(
            [
                f"No help found for {command_prefix}{normalized_topic}.",
                f"Use {command_prefix}help --all to see every command.",
                f"Use {command_prefix}help <command> for detailed usage and subcommands.",
            ]
        )

    lines = [
        "Enoch commands:",
        "",
        f"Use {command_prefix}help <command> for detailed usage and subcommands.",
        f"Example: {command_prefix}help worktree",
    ]
    standalone = [command for command in CORE_COMMANDS if not command.section]
    if standalone:
        lines.extend(
            ["", *(command.summary_line(command_prefix) for command in standalone)]
        )
    sections = tuple(dict.fromkeys(command.section for command in CORE_COMMANDS if command.section))
    for section in sections:
        lines.extend(
            [
                "",
                f"{section}:",
                *(
                    command.summary_line(command_prefix)
                    for command in CORE_COMMANDS
                    if command.section == section
                ),
            ]
        )
    lines.extend(
        [
            "",
            "For repository changes, say the request naturally. "
            "Enoch will publish completed edits for review automatically.",
        ]
    )
    return "\n".join(lines)


def runtime_command_reference(*, command_prefix: str = "/") -> str:
    return "\n\n".join(
        [
            "Active chat command reference:",
            (
                "Use these exact commands when they directly perform the human's "
                "request. Do not route configuration or inspection through a work task."
            ),
            *(command.usage_message(command_prefix) for command in CORE_COMMANDS),
        ]
    )


COMMAND_INDEX_HEADER = "Active chat command index:"


def runtime_command_index(*, command_prefix: str = "/") -> str:
    """Compact per-session command list for the model; help gives full usage.

    Review merge rules are always included in full, because leaving them out
    could lead to a wrong or unauthorized merge.
    """

    return "\n".join(
        [
            COMMAND_INDEX_HEADER,
            (
                "Use these exact commands when they directly perform the human's request; do not "
                "route configuration or inspection through a work task. One line per operation: "
                "before using a subcommand or option you are unsure of, run the help operation for "
                'its full usage, for example {"command": "help", "argument": "pr"}. '
                "Never invent commands or options."
            ),
            *(command.index_line(command_prefix) for command in CORE_COMMANDS),
            "",
            review_merge_rules(command_prefix),
        ]
    )


def review_merge_rules(prefix: str = "/") -> str:
    return "\n".join(
        [
            "Review merge rules (always apply):",
            (
                f"- {prefix}pr merge <review id or URL> lands exactly that review end to end, now or "
                "when it is ready: it waits for CI, updates the branch from its base when needed, and "
                "covers commits from Enoch's own CI fix tasks for that review. A specific review target "
                "is required; resolve it from the conversation and inspect its current state first."
            ),
            (
                "- Run pr merge only when the human explicitly asks to merge that review. A request to "
                "implement something does not authorize merging its review, and an already merged "
                "review needs no second merge."
            ),
            (
                f"- {prefix}pr auto-merge on|off is the human's setting (default off). When on, a task "
                "that published exactly one PR on this repository has it merged when ready; zero or "
                "several PRs, and PRs from tasks that timed out, failed or were stopped, are never "
                "merged automatically."
            ),
            (
                "- A task request may start with --merge=auto (merge when ready, even when "
                "auto-merge is off) or --merge=never (don't merge). Add one only when the human's "
                "current message explicitly says so. It may also start with --after=<task id> to "
                "wait for that task's PR to land; other -- options are rejected."
            ),
            (
                "- Conflicts are never resolved automatically; conflicted, draft and closed reviews "
                "are refused."
            ),
        ]
    )


def _normalize_help_topic(topic: str) -> str:
    stripped = topic.strip().lower()
    if not stripped:
        return ""
    first = stripped.split(maxsplit=1)[0]
    return first.lstrip("/")


def pr_usage(prefix: str = "/") -> str:
    return "\n".join(
        [
            "Review commands:",
            f"{prefix}pr - list open reviews, pending merges and reviews whose CI is watched",
            f"{prefix}pr show <review id or URL> - inspect one review",
            f"{prefix}pr merge <review id or URL> - land exactly that review end to end, now or when it is ready",
            f"{prefix}pr cancel <review id or URL> - stop waiting to merge that review",
            f"{prefix}pr auto-merge on|off - merge each task's PR when it is ready (default off)",
            (
                "Land before next: with auto-merge on, a task that published exactly one PR "
                "on this repository has it merged as if you ran pr merge on the head it "
                "finished with; zero or several PRs are never merged, you are told instead. "
                "A PR counts only if the task opened or pushed it from its own branch; one "
                "its result merely mentions does not. "
                "A PR from a task that timed out, failed or was stopped is recorded and its "
                "CI watched, but it is never merged automatically: merge it yourself or retry "
                "the task to continue on it. "
                "Per task, start a task request with --merge=never (don't merge) or "
                "--merge=auto (merge when ready, even when off). It may also start "
                "with --after=<task id> (see help task); other options are rejected."
            ),
            (
                "While a task's PR has a pending merge, the next queued task waits for it to "
                "land (CI fix tasks for it still run first). If the merge stops, is cancelled "
                "or times out, you get one notice and the queue continues. A PR without a "
                "pending merge never holds the queue. A task queued with --after=<id> instead "
                "pauses for you when task <id>'s PR does not land."
            ),
            "A specific review target is required. Natural-language requests resolve it from the conversation and inspect its current state before acting.",
            (
                "If the review is not ready yet (behind its base branch, CI running, or blocked), "
                "merge waits and lands it automatically when it is ready, updating the branch "
                "from its base when needed. You hear back when it lands or when it needs you."
            ),
            (
                "Red CI only counts on a head that already contains the base tip: a head left "
                "behind by a base that just moved is updated first, and the merge waits for CI "
                "on the new head."
            ),
            (
                "If CI fails, infrastructure failures are re-run once; otherwise a fix task is "
                "started at the front of the queue to fix it on the review's own branch, up to "
                "2 attempts. Commits pushed by those fix tasks are covered by your merge "
                "request and listed in the final merged message; commits from anyone else "
                "cancel the merge. If the failure also happens on the base branch, the fix "
                "goes to a separate review and the merge stops for you."
            ),
            (
                "Waiting stops after 2 hours (not counting time spent fixing CI, at most 6 "
                "hours overall), or after 3 failed branch updates in a row, with the reason. "
                "Conflicts are never resolved automatically: conflicted, draft "
                "and closed reviews are refused right away, or stop the pending merge."
            ),
            (
                "Reviews that tasks publish are watched too: you get one line when CI passes, "
                "and red CI gets one re-run or one fix task. They are never merged without a "
                "request."
            ),
        ]
    )


def worktree_usage(prefix: str = "/") -> str:
    return "\n".join(
        [
            "Worktree commands:",
            f"{prefix}worktree - list isolated task worktrees and their branches",
            f"{prefix}worktree show <task-id> - inspect one task worktree",
            (
                f"{prefix}worktree cleanup <task-id> - remove only a clean inactive "
                "worktree; keep an unmerged local branch"
            ),
            (
                f"{prefix}worktree discard <task-id> force - permanently delete an inactive "
                "task worktree, its uncommitted changes, and its local branch"
            ),
        ]
    )


def action_lock_message(chat_provider: str = "chat") -> str:
    label = _provider_label(chat_provider)
    setup = f"Configure the {label} provider with a locked conversation and restart Enoch."
    return "\n".join(
        [
            f"Enoch will not change code or coordinate repository changes unless {label} is locked to one conversation.",
            setup,
        ]
    )


def _provider_label(name: str) -> str:
    cleaned = " ".join(part for part in re.split(r"[-_]", name.strip()) if part)
    return cleaned.title() or "Chat"


def _help_usage(prefix: str) -> str:
    return "\n".join(
        [
            "Help commands:",
            f"{prefix}help - show the default command list",
            f"{prefix}help --all - show every command",
            f"{prefix}help <command> - show detailed usage and subcommands",
            f"Example: {prefix}help worktree",
        ]
    )


def _start_usage(prefix: str) -> str:
    return "\n".join(
        [
            f"{prefix}start - show getting-started guidance",
            "This is a Telegram onboarding command. It does not start or restart the Enoch daemon.",
        ]
    )


def _task_usage(prefix: str) -> str:
    command = f"{prefix}task"
    return "\n".join(
        [
            "Task commands:",
            f"{command} <request> - queue background work for Enoch",
            (
                f"{command} --merge=auto|never <request> - merge this task's PR when it is "
                f"ready, or never, regardless of {prefix}pr auto-merge"
            ),
            (
                f"{command} --after=<id> <request> - start only after task <id> completed and "
                "its PR landed (or it completed without a PR). If task <id> fails, times out or "
                "is stopped, or its PR is closed, conflicts or its pending merge is cancelled, "
                f"this task pauses and needs you: {command} resume <this id> runs it anyway, "
                f"{command} cancel <this id> drops it. While it is still waiting, "
                f"{command} resume <this id> also runs it without waiting. After {command} "
                "retry <id>, it waits for the retry. Chain a series step by step with each "
                "receipt's task id. Options combine: --merge=never --after=94 <request>"
            ),
            f"{command} cancel <id> - cancel a queued background task",
            f"{command} resume <id|all> - continue paused tasks with the same ids "
            "(all skips tasks paused after a failed step; resume those by id). "
            "By id it also runs a queued task that is waiting for its --after task, "
            "without waiting",
            f"{command} retry <id> - retry a failed or cancelled task as a new linked task "
            "(it continues on a PR the task already opened)",
            (
                f"{command} show <id> - show a task's status, full request, reviews, "
                "failure, and the context snapshot given to the worker"
            ),
        ]
    )


def _board_usage(prefix: str) -> str:
    command = f"{prefix}board"
    return "\n".join(
        [
            "Task board commands:",
            (
                f"{command} - post a task board, pin it when the chat supports pinning, "
                "and keep it updated as tasks change"
            ),
            (
                f"{command} off - stop updating the current task board; no board is posted "
                f"again until you run {command}"
            ),
            (
                f"{command} repost <interval> <count> - every <interval>, post the board "
                "again when more than <count> chat messages appeared after it "
                "(default 1h 10)"
            ),
            f"{command} repost off|on|default - turn re-posting off or on, or restore 1h 10",
            (
                "The board shows running, queued and paused tasks, PRs waiting to merge "
                "(Merging), and a \"Needs you:\" line with only the PRs that cannot progress "
                "without you, each with a short reason, for example \"#N ready, say merge "
                "#N\", \"#N merge conflict\", \"#N CI red, fixes used up\" or \"genesis#N "
                "ready, your call\" for another repository. PRs still progressing on their "
                "own (CI or a CI fix task running) are left out, and the line disappears "
                f"when nothing needs you. {prefix}pr lists every open PR."
            ),
            (
                f"Running {command} again posts a fresh board. The board is edited silently; "
                "a failed edit is retried, and a board that was deleted or can no longer be "
                "edited is replaced by a fresh one automatically. A re-posted board is sent "
                "and pinned silently, and the old one is unpinned and deleted where the chat "
                "allows it. While the board is active, each task posts only a start line and "
                f"a final result; use {prefix}task show <id> for full details."
            ),
        ]
    )


def _backlog_help_usage(prefix: str) -> str:
    command = f"{prefix}backlog"
    return "\n".join(
        [
            "Backlog commands:",
            f"{command} [p0|p1|p2] <request> - save deferred work",
            f"{command} remove <id> - remove a pending backlog item",
            f"{command} priority <id> p0|p1|p2 - reprioritize a pending backlog item",
            f"{command} promote <id> - move a pending backlog item into the active task queue",
        ]
    )


def _cron_help_usage(prefix: str) -> str:
    command = f"{prefix}cron"
    return "\n".join(
        [
            "Cron commands:",
            f"{command} every <interval> <request> - schedule recurring work",
            "Intervals can be like 10m, 2h, or 1d.",
            f"{command} daily <HH:MM> <IANA timezone> <request> - schedule daily local-time work",
            f"{command} pause <id> - pause a scheduled job",
            f"{command} resume <id> - resume a paused job",
            f"{command} run-now <id> - request one run without shifting the schedule",
            f"{command} show <id> - show schedule details and local/UTC next run",
            f"{command} cancel <id> - cancel a scheduled job",
            f"{command} - show scheduled jobs",
        ]
    )


def _evolve_help_usage(prefix: str) -> str:
    command = f"{prefix}evolve"
    return "\n".join(
        [
            "Evolve commands:",
            f"{command} - show the read-only self-evolution dashboard",
            f"{command} evidence [feedback|experience|all] - show recorded evidence",
            f"{command} scan [feedback|experience|all] - scan only unprocessed records",
            f"{command} candidates [all] - show current or all candidates",
            f"{command} propose - flush pending evidence, synthesize candidates, and recommend one",
            f"{command} brainstorm [theme] - generate bounded candidates under a theme",
            f"{command} approve <id> - archive a candidate and hand it off to a normal task",
            f"{command} remove <id> [reason] - remove a self-evolution candidate with an audit reason",
            f"{command} config - show evolution settings",
            f"{command} config mode <disabled|co-evolve|auto-evolve>",
            "  disabled - stop scans, candidate synthesis, proposals, and scheduled evolution",
            "  co-evolve - propose improvements for human approval; brainstorming is manual",
            "  auto-evolve - also allow scheduled brainstorming; human approval is still required",
            f"{command} config theme <text>",
            f"{command} config feedback-batch <1-100>",
            f"{command} config experience-batch <1-100>",
            f"{command} config schedule <text>",
            f"  Use {command} config schedule off to stop scheduled proposals without disabling manual evolution.",
        ]
    )


CORE_COMMANDS = (
    CoreCommand(
        "help", "help", "", "", "show this command list", _help_usage,
        index="[<command>|--all] - list commands, or show one command's full usage and subcommands",
        read_only_forms=("...",),
    ),
    CoreCommand(
        "start",
        "start",
        "Common",
        "",
        "show getting-started guidance",
        _start_usage,
        index="- show getting-started guidance (it does not start or restart the daemon)",
        read_only_forms=("...",),
    ),
    CoreCommand(
        "self",
        "self",
        "Common",
        "",
        "show Enoch's identity, role, ancestor, and mission",
        read_only_forms=("...",),
    ),
    CoreCommand(
        "mission",
        "mission",
        "Common",
        "[text]",
        "show or update Enoch's mission",
        read_only_forms=("",),
    ),
    CoreCommand(
        "status",
        "status",
        "Common",
        "",
        "show identity, model, local state, and chat setup",
        read_only_forms=("...",),
    ),
    CoreCommand(
        "quota", "quota", "Common", "[gpt|claude|all]",
        "show account quota remaining and reset times", quota_usage,
        read_only_forms=("...",),
    ),
    CoreCommand(
        "usage", "usage", "Common", "[today|7d]",
        "show runtime token usage by category and task", token_usage_help,
        read_only_forms=("...",),
    ),
    CoreCommand(
        "session", "session", "Common", "[new]",
        "show the conversation session's size, or start a fresh one", session_usage,
        index=(
            "[new] - show the conversation session's turns and last turn input size, or start a "
            "fresh session with the next message"
        ),
        read_only_forms=("",),
    ),
    CoreCommand(
        "task",
        "task",
        "Work",
        "<request>",
        "queue background work for Enoch",
        _task_usage,
        index=(
            "[--merge=auto|never] [--after=<id>] <request> | cancel <id> | resume <id|all> | "
            "retry <id> | show <id> - queue background work (--after: start once task <id>'s "
            "PR landed), or manage a task"
        ),
        read_only_forms=("", "show", "show <id>"),
    ),
    CoreCommand(
        "queue",
        "queue",
        "Work",
        "",
        "show running, queued, and recent task history",
        read_only_forms=("...",),
    ),
    CoreCommand(
        "board",
        "board",
        "Work",
        "[off|repost]",
        "pin a task board that stays up to date, with the PRs that need you",
        _board_usage,
        index=(
            "[off | repost <interval> <count> | repost off|on|default] - pin a task board "
            "that stays up to date, with the PRs that need you"
        ),
        read_only_forms=("repost",),
    ),
    CoreCommand("stop", "stop", "Work", "", "stop the currently running task"),
    CoreCommand(
        "backlog",
        "backlog",
        "Work",
        "[p0|p1|p2] <request>",
        "save deferred work for idle time",
        _backlog_help_usage,
        index=(
            "[p0|p1|p2] <request> | remove <id> | priority <id> p0|p1|p2 | promote <id> - "
            "save or manage deferred work for idle time"
        ),
        read_only_forms=("",),
    ),
    CoreCommand(
        "cron", "cron", "Work", "", "show scheduled jobs", _cron_help_usage,
        index=(
            "every <interval> <request> | daily <HH:MM> <IANA timezone> <request> | "
            "pause|resume|run-now|show|cancel <id> - schedule recurring work; alone, list jobs"
        ),
        read_only_forms=("", "show <id>"),
    ),
    CoreCommand(
        "ancestors",
        "ancestors",
        "Inherit",
        "",
        "show ancestor chain and ancestor skills",
        lambda prefix: lineage_usage(prefix, command_name="ancestors"),
        read_only_forms=("...",),
    ),
    CoreCommand(
        "inherit",
        "inherit",
        "Inherit",
        "",
        "scan direct-parent changes and assess them in the background",
        lambda prefix: lineage_usage(prefix, command_name="inherit"),
        index=(
            "[inbox | inspect <change_id> | <change_id> | ignore <change_id>] - scan "
            "direct-parent changes, or adapt or dismiss one"
        ),
        read_only_forms=("inbox", "inspect <change_id>"),
    ),
    CoreCommand(
        "skills",
        "skills",
        "Learn",
        "[agent-or-path]",
        "show declared skills",
        read_only_forms=("", "<agent-or-path>"),
    ),
    CoreCommand(
        "learn",
        "learn",
        "Learn",
        "<skill> from <agent>",
        "assess a published skill and propose an evolution candidate",
    ),
    CoreCommand(
        "evolve",
        "evolve",
        "Evolve",
        "[subcommand]",
        "inspect and manage the self-evolution pipeline",
        _evolve_help_usage,
        index=(
            "[evidence | scan | candidates | propose | brainstorm [theme] | approve <id> | "
            "remove <id> [reason] | config ...] - inspect and manage self-evolution; approve "
            "hands a candidate to a normal task"
        ),
        read_only_forms=(
            "", "evidence", "evidence <source>", "candidates", "candidates all", "config",
            "config theme", "config schedule",
        ),
    ),
    CoreCommand(
        "config",
        "config",
        "System",
        "",
        "show or update local system settings",
        config_usage,
        index=(
            "[profiles | profile | providers | provider | runtime | model | reasoning-effort | "
            "task-timeout | session-tokens | session-idle ...] - show or update local system settings"
        ),
        read_only_forms=(
            "", "profile", "profiles", "provider", "providers", "runtime <provider>", "model",
            "reasoning-effort", "task-timeout", "session-tokens", "session-idle",
        ),
    ),
    CoreCommand("doctor", "doctor", "System", "", "run local health checks"),
    CoreCommand(
        "worktree",
        "worktree",
        "System",
        "",
        "inspect and manage isolated task worktrees",
        worktree_usage,
        index=(
            "[show <task-id> | cleanup <task-id> | discard <task-id> force] - inspect and manage "
            "task worktrees; discard permanently deletes uncommitted changes and the local branch"
        ),
        read_only_forms=("", "list", "show <task-id>"),
    ),
    CoreCommand(
        "pr",
        "pr",
        "System",
        "",
        "list and manage code reviews",
        pr_usage,
        index=(
            "[show|merge|cancel <review id or URL> | auto-merge on|off] - list and manage code "
            "reviews; see the review merge rules below"
        ),
        read_only_forms=("", "list", "show <review>", "auto-merge"),
    ),
    CoreCommand(
        "update",
        "update",
        "System",
        "",
        "update from the authoritative repository, run doctor, and restart once no task is running",
        update_usage,
        index=(
            "[auto [on|off]] - update from the authoritative repository, run doctor, and restart "
            "once no task is running"
        ),
        read_only_forms=("auto",),
    ),
    CoreCommand(
        "restart",
        "restart",
        "System",
        "",
        "restart Enoch's chat daemon from the locked conversation",
        restart_usage,
        index=(
            "[wait|force|cancel] - restart the chat daemon when idle; force restarts now and "
            "pauses a running task until after the restart"
        ),
    ),
)

_CORE_COMMAND_INDEX = {command.name: command for command in CORE_COMMANDS}
if len(_CORE_COMMAND_INDEX) != len(CORE_COMMANDS):
    raise RuntimeError("Core command registry contains duplicate command names.")


def core_command(name: str) -> CoreCommand | None:
    normalized = name.strip().lower().lstrip("/")
    return _CORE_COMMAND_INDEX.get(normalized)


def core_command_names() -> frozenset[str]:
    return frozenset(_CORE_COMMAND_INDEX)


# Retired command names that still run as their replacement. They are not in
# the registry, the command index or help. /do ran work now instead of
# queueing it; /task already starts right away when the queue is idle, so a
# typed /do and the chat agent's ``do`` action now run as /task, options too.
RETIRED_COMMAND_ALIASES = {"do": "task"}


def retired_command_target(name: str) -> str | None:
    """The core command a retired command name runs as, or None."""

    normalized = name.strip().lower().lstrip("/")
    return RETIRED_COMMAND_ALIASES.get(normalized)


def reserved_command_names() -> frozenset[str]:
    """Core command names and retired aliases: no profile or extension may use them."""

    return frozenset(_CORE_COMMAND_INDEX) | frozenset(RETIRED_COMMAND_ALIASES)
