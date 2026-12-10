"""Runtime half of the mock patch target guard.

Several enoch.app modules import the same helper separately; for example,
_record_system_event is imported into about ten of them. patch() on one
module's copy changes nothing in the others. Once code moves to another
module, it calls that module's copy, so a patch on the old module intercepts
nothing and assert_not_called() on its mock always passes.

While a test patches a function on an enoch.app module, every other enoch.app
binding of that same function is replaced by a pass-through tripwire. If the
real function runs through one of those copies before the patch ends, the
patch fails the test when it exits. The failure names each copy that was
reached and the code that called it. A copy that is patched too (with the same
mock or another one) is not a tripwire, so patching every module on the test's
path passes.

tests/__init__.py installs this for the whole suite. The static half and the
self-tests are in tests/test_enoch_patch_targets.py.
"""

from __future__ import annotations

import functools
from pathlib import Path
import sys
import types
from typing import Any
from unittest import mock


APP_PACKAGE = "enoch.app"
_SOURCE_ROOT = Path(__file__).resolve().parents[1]
# How far up the stack to look for the frame in the reached copy's module.
_CALLER_SEARCH_DEPTH = 10


class PatchMissedCalls(AssertionError):
    """A patched enoch.app function ran through another module's copy."""


class _Watch:
    """Tripwires laid for one active patch."""

    def __init__(self, target: str) -> None:
        self.target = target
        self.active = True
        self.tripwires: list[tuple[types.ModuleType, str, types.FunctionType]] = []
        self.reached: list[str] = []

    def report(self) -> str:
        reached = "\n".join(f"  {line}" for line in dict.fromkeys(self.reached))
        return (
            f"patch({self.target!r}) did not intercept calls made through other "
            f"modules' copies of the same function:\n{reached}\n"
            "Patch the copy in each module whose code makes the call, for example "
            "with the same mock."
        )


_original_enter = mock._patch.__enter__
_original_exit = mock._patch.__exit__


def installed() -> bool:
    return mock._patch.__enter__ is _enter and mock._patch.__exit__ is _exit


def install() -> None:
    mock._patch.__enter__ = _enter
    mock._patch.__exit__ = _exit


def _is_app_module(name: str, module: object) -> bool:
    return isinstance(module, types.ModuleType) and (
        name == APP_PACKAGE or name.startswith(APP_PACKAGE + ".")
    )


def _watch_of(value: object) -> _Watch | None:
    if isinstance(value, types.FunctionType):
        return value.__dict__.get("_patch_guard_watch")
    return None


def _caller(module: types.ModuleType) -> str:
    """The calling code, preferring the frame in the reached copy's module."""

    frame = sys._getframe(2)
    first = frame
    path = getattr(module, "__file__", None)
    for _ in range(_CALLER_SEARCH_DEPTH):
        if frame is None or frame.f_code.co_filename == path:
            break
        frame = frame.f_back
    frame = frame if frame is not None and frame.f_code.co_filename == path else first
    if frame is None:
        return "unknown caller"
    filename = frame.f_code.co_filename
    if Path(filename).is_absolute():
        try:
            filename = Path(filename).resolve().relative_to(_SOURCE_ROOT).as_posix()
        except (OSError, ValueError):
            pass
    return f"{frame.f_code.co_qualname} ({filename}:{frame.f_lineno})"


def _tripwire(
    watch: _Watch,
    module: types.ModuleType,
    label: str,
    original: types.FunctionType,
) -> types.FunctionType:
    @functools.wraps(original)
    def tripwire(*args: Any, **kwargs: Any) -> Any:
        if watch.active:
            watch.reached.append(f"{label}, called from {_caller(module)}")
        return original(*args, **kwargs)

    tripwire.__dict__["_patch_guard_watch"] = watch
    return tripwire


def _lay_tripwires(patcher: Any) -> _Watch | None:
    target = getattr(patcher, "target", None)
    if not isinstance(target, types.ModuleType) or not _is_app_module(target.__name__, target):
        return None
    original = getattr(patcher, "temp_original", None)
    # A tripwire here means an outer patch on another copy already watches
    # every unpatched copy.
    if not isinstance(original, types.FunctionType) or _watch_of(original) is not None:
        return None
    watch = _Watch(f"{target.__name__}.{patcher.attribute}")
    for name, module in list(sys.modules.items()):
        if not _is_app_module(name, module):
            continue
        for attribute, value in list(vars(module).items()):
            if value is original:
                label = f"{name}.{attribute}"
                wire = _tripwire(watch, module, label, original)
                setattr(module, attribute, wire)
                watch.tripwires.append((module, attribute, wire))
    return watch if watch.tripwires else None


def _lift_tripwires(watch: _Watch) -> None:
    watch.active = False
    for module, attribute, wire in reversed(watch.tripwires):
        # Otherwise a later patch replaced it. That patch puts the tripwire
        # back when it ends, and _exit then swaps in the original.
        if vars(module).get(attribute) is wire:
            setattr(module, attribute, wire.__wrapped__)


def _enter(self: Any) -> Any:
    result = _original_enter(self)
    watch = _lay_tripwires(self)
    if watch is not None:
        self._patch_guard_watch = watch
    return result


def _exit(self: Any, *exc_info: Any) -> Any:
    watch = self.__dict__.pop("_patch_guard_watch", None)
    if watch is not None:
        _lift_tripwires(watch)
    target = getattr(self, "target", None)
    attribute = getattr(self, "attribute", None)
    result = _original_exit(self, *exc_info)
    if isinstance(target, types.ModuleType) and isinstance(attribute, str):
        restored = vars(target).get(attribute)
        stale = _watch_of(restored)
        if stale is not None and not stale.active:
            setattr(target, attribute, restored.__wrapped__)
    exc_type = exc_info[0] if exc_info else None
    # Never replace KeyboardInterrupt or SystemExit. An ordinary exception is
    # kept as the context of the report.
    if watch is not None and watch.reached and (exc_type is None or issubclass(exc_type, Exception)):
        raise PatchMissedCalls(watch.report())
    return result
