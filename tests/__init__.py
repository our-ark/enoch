"""Test-suite state isolation.

Tests that intentionally use the source checkout as their repository root must
never read or modify a developer's live `.enoch` daemon state. Machine-local
Codex installs, Codex configuration, and Enoch overrides must not change test
outcomes either.
"""

from __future__ import annotations

import atexit
from importlib.util import find_spec
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest


SOURCE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE_ROOT / "src"))
STATE_HOME = Path(tempfile.mkdtemp(prefix="enoch-test-state-"))
# Stands in for the developer's ~/.codex. It stays empty unless a test writes
# its own Codex configuration there.
CODEX_HOME = Path(tempfile.mkdtemp(prefix="enoch-test-codex-home-"))
# Settings that point Enoch at a developer's own Codex or retained evidence.
# A test that needs one sets it itself.
MACHINE_LOCAL_VARIABLES = (
    "ENOCH_ARTIFACT_HOME",
    "ENOCH_CODEX_BIN",
    "ENOCH_CODEX_MODEL",
    "ENOCH_CODEX_REASONING_EFFORT",
)

os.environ["ENOCH_STATE_REDIRECT_ROOT"] = str(SOURCE_ROOT)
os.environ["ENOCH_STATE_HOME"] = str(STATE_HOME)
os.environ["CODEX_HOME"] = str(CODEX_HOME)
for _variable in MACHINE_LOCAL_VARIABLES:
    os.environ.pop(_variable, None)
# Doctor and task prompts discover Enoch's managed test environment. Tests must
# never inspect, provision, or repair the developer's persistent environments.
os.environ["ENOCH_VALIDATION_ENVIRONMENT_HOME"] = str(STATE_HOME / "validation")

# Reuse the PDF dependency installed by the test environment. Private state is
# cleared between cases, so tests must not fetch it into that state repeatedly.
_pdf_spec = find_spec("pypdf")
if _pdf_spec is not None and _pdf_spec.origin:
    _preloaded = os.environ.get("OUR_ARK_RUNTIME_DEPENDENCY_PATHS", "")
    os.environ["OUR_ARK_RUNTIME_DEPENDENCY_PATHS"] = os.pathsep.join(filter(None, (
        _preloaded, str(Path(_pdf_spec.origin).resolve().parents[1]),
    )))


_original_test_case_run = unittest.TestCase.run


def _run_with_clean_resident_state(
    test_case: unittest.TestCase,
    *args: object,
    **kwargs: object,
):
    for home in (STATE_HOME, CODEX_HOME):
        shutil.rmtree(home, ignore_errors=True)
        home.mkdir(parents=True, exist_ok=True)
    return _original_test_case_run(test_case, *args, **kwargs)


unittest.TestCase.run = _run_with_clean_resident_state

atexit.register(shutil.rmtree, STATE_HOME, ignore_errors=True)
atexit.register(shutil.rmtree, CODEX_HOME, ignore_errors=True)

# Subprocesses inherit the variables above, but a test that clears os.environ
# drops them. These in-process fallbacks keep such a test isolated as well.
from enoch import brain as _brain  # noqa: E402
from enoch.storage import local as _local_storage  # noqa: E402

_environment_private_state_root = _local_storage._private_state_root
_environment_codex_config_path = _brain._codex_config_path
_machine_which = shutil.which


def _isolated_private_state_root(body: Path) -> Path:
    if body == SOURCE_ROOT:
        return STATE_HOME
    return _environment_private_state_root(body)


def _isolated_codex_config_path() -> Path:
    if os.environ.get("CODEX_HOME", "").strip():
        return _environment_codex_config_path()
    return CODEX_HOME / "config.toml"


def _which_without_machine_codex(command, *args, **kwargs):
    # Automatic discovery finds no Codex on PATH. A test that needs one patches
    # enoch.brain.shutil.which or sets ENOCH_CODEX_BIN to a fixture executable.
    if command == "codex":
        return None
    return _machine_which(command, *args, **kwargs)


_local_storage._private_state_root = _isolated_private_state_root
_brain._codex_config_path = _isolated_codex_config_path
# The known macOS app locations are machine-local too.
_brain.DEFAULT_CODEX_PATHS = []
shutil.which = _which_without_machine_codex

# A patch on one enoch.app module's copy of a shared function fails the test
# when the function runs through another module's unpatched copy.
from tests import patch_guard  # noqa: E402

patch_guard.install()
