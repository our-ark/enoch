"""Profile and extension command and hook methods of EnochApplication.

EnochApplication inherits these methods from ExtensionsMixin. enoch.app.core
imports this module, so this module must not import enoch.app.core.
"""

from __future__ import annotations

from enoch.app.activity import record_system_event as _record_system_event
from enoch.app.epoch import StaleDaemonEpoch, require_current_daemon_epoch
from enoch.providers.contracts import AgentRuntimeAccessUnavailable, ChatEvent
from enoch.providers.authorization import CapabilityAuthorizationError
from enoch.providers.registry import ProviderError
from enoch.profiles import CommandContext, CommandSpec
from enoch.extensions import (
    ExtensionCommandContext,
    ExtensionCommandEnqueueError,
    ExtensionCommandResult,
    ExtensionCommandSpec,
    AgentExtension,
    AgentExtensionError,
    ExtensionScheduleControlError,
    ExtensionScheduleError,
    extension_storage,
    normalize_extension_command_result,
)
from enoch.extensions.events import (
    acknowledge_extension_task_event,
    undelivered_extension_task_events,
)
from enoch.tasks.queue import TaskJob
from enoch.app.execution_context import event_idempotency_key as _event_idempotency_key


class ExtensionsMixin:
    """Profile and extension command and hook methods of EnochApplication."""

    def _run_profile_command(
        self,
        spec: CommandSpec,
        event: ChatEvent,
        command: str,
        argument: str,
    ) -> str:
        enqueue_index = 0

        def queue(
            request: str,
            context: str,
            requirements,
        ) -> TaskJob:
            nonlocal enqueue_index
            enqueue_index += 1
            return self.workflow.enqueue(
                event.conversation_id,
                request,
                thread_id=event.thread_id,
                context=context,
                context_source=f"profile:{self.profile.name}" if context else "",
                source="task",
                initiated_by="human",
                event_actor="human",
                trigger=command,
                idempotency_key=_event_idempotency_key(
                    f"profile:{self.profile.name}:{command}:{enqueue_index}"
                ),
                **self._profile_task_options(requirements.capabilities),
            )

        context = CommandContext(
            identity=self.identity,
            root=self.root,
            storage=self.storage,
            conversation_id=event.conversation_id,
            event=event,
            command=command,
            argument=argument,
            runtime=self.runtime,
            repository=self.repository,
            review=self.review,
            _enqueue=queue,
        )
        try:
            self.authorization.require(
                f"profile-command:{spec.name}",
                spec.required_capabilities,
                metadata={"command": command},
            )
            return str(spec.handler(context))
        except CapabilityAuthorizationError as error:
            return str(error)
        except Exception as error:
            _record_system_event(
                "profile_command_failed",
                self.root,
                details={
                    "profile": self.profile.name,
                    "command": command,
                    "error": str(error),
                },
            )
            return f"Profile command {command} failed: {error}"

    def _run_extension_command(
        self,
        extension: AgentExtension,
        spec: ExtensionCommandSpec,
        event: ChatEvent,
        command: str,
        argument: str,
    ) -> str:
        context = ExtensionCommandContext(
            identity=self.identity,
            root=self.root,
            storage=extension_storage(self.storage, extension.name),
            conversation_id=event.conversation_id,
            event=event,
            command=command,
            argument=argument,
            chat=self.client,
            runtime=self.runtime,
            repository=self.repository,
            review=self.review,
            workflow=self._extension_workflow(extension),
            schedules=self._extension_schedules(
                extension,
                event_actor="human",
            ),
        )
        result: ExtensionCommandResult
        try:
            self.authorization.require(
                f"extension-command:{extension.name}:{spec.name}",
                spec.required_capabilities,
                metadata={
                    "extension": extension.name,
                    "command": command,
                },
            )
            result = normalize_extension_command_result(spec.handler(context))
        except CapabilityAuthorizationError as error:
            result = ExtensionCommandResult.failure(
                str(error),
                code="authorization_denied",
            )
        except ExtensionCommandEnqueueError as error:
            result = ExtensionCommandResult.failure(
                f"Extension command {command} could not enqueue work: {error}",
                code=error.code,
                task_ids=error.task_ids,
            )
        except ExtensionScheduleControlError as error:
            result = ExtensionCommandResult.failure(
                str(error),
                code=error.code,
            )
        except ExtensionScheduleError as error:
            result = ExtensionCommandResult.failure(
                f"Extension command {command} could not validate its schedule: "
                f"{error}",
                code="schedule_validation_failed",
            )
        except AgentRuntimeAccessUnavailable as error:
            result = ExtensionCommandResult.failure(
                f"Extension command {command} cannot access a required capability: "
                f"{error}",
                code="capability_unavailable",
            )
        except ProviderError as error:
            result = ExtensionCommandResult.failure(
                f"Extension command {command} cannot access a required capability: "
                f"{error}",
                code="capability_unavailable",
            )
        except AgentExtensionError as error:
            result = ExtensionCommandResult.failure(
                f"Extension command {command} returned an invalid result: {error}",
                code="invalid_result",
            )
        except ValueError as error:
            result = ExtensionCommandResult.failure(
                f"Extension command {command} could not validate its input: {error}",
                code="validation_failed",
            )
        except Exception as error:
            _record_system_event(
                "agent_extension_command_failed",
                self.root,
                status="failed",
                details={
                    "extension": extension.name,
                    "command": command,
                    "error_class": type(error).__name__,
                },
            )
            result = ExtensionCommandResult.failure(
                f"Extension command {command} failed.",
                code="internal_failure",
            )
        _record_system_event(
            "agent_extension_command_result",
            self.root,
            status="ok" if result.succeeded else "failed",
            details={
                "extension": extension.name,
                "command": command,
                "result_api_version": result.api_version,
                "result_status": result.status,
                "code": result.code,
                "task_ids": list(result.task_ids),
                "output_refs": list(result.output_refs),
            },
        )
        return result.final_text

    def _run_extension_hooks(self, name: str, *, reverse: bool = False) -> None:
        extensions = reversed(self.extensions) if reverse else self.extensions
        for extension in extensions:
            hook = getattr(extension.lifecycle, name)
            if hook is None:
                continue
            try:
                hook(self._extension_lifecycle_context(extension))
            except Exception as error:
                _record_system_event(
                    "agent_extension_lifecycle_failed",
                    self.root,
                    details={
                        "extension": extension.name,
                        "hook": name,
                        "error": str(error),
                    },
                )

    def _drain_extension_task_events(self) -> None:
        if not self._extension_task_event_lock.acquire(blocking=False):
            return
        try:
            for extension in self.extensions:
                hook = extension.lifecycle.on_task_event
                if hook is None:
                    continue
                storage = extension_storage(self.storage, extension.name)
                for event in undelivered_extension_task_events(
                    self.workflow.root,
                    storage,
                    extension.name,
                ):
                    try:
                        require_current_daemon_epoch(
                            self.daemon_epoch,
                            self.root,
                        )
                        hook(
                            self._extension_lifecycle_context(extension),
                            event,
                        )
                        require_current_daemon_epoch(
                            self.daemon_epoch,
                            self.root,
                        )
                        acknowledge_extension_task_event(storage, event)
                    except StaleDaemonEpoch:
                        raise
                    except Exception as error:
                        _record_system_event(
                            "agent_extension_task_event_failed",
                            self.root,
                            status="failed",
                            details={
                                "extension": extension.name,
                                "event_id": event.id,
                                "task_id": event.task_id,
                                "task_event": event.event,
                                "error": str(error),
                            },
                        )
                        break
        finally:
            self._extension_task_event_lock.release()
