"""Test-suite state isolation.

Tests that intentionally use the source checkout as their repository root must
never read or modify a developer's live `.enoch` daemon state.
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

os.environ["ENOCH_STATE_REDIRECT_ROOT"] = str(SOURCE_ROOT)
os.environ["ENOCH_STATE_HOME"] = str(STATE_HOME)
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
    shutil.rmtree(STATE_HOME, ignore_errors=True)
    STATE_HOME.mkdir(parents=True, exist_ok=True)
    return _original_test_case_run(test_case, *args, **kwargs)


unittest.TestCase.run = _run_with_clean_resident_state

atexit.register(shutil.rmtree, STATE_HOME, ignore_errors=True)

# A patch on one enoch.app module's copy of a shared function fails the test
# when the function runs through another module's unpatched copy.
from tests import patch_guard  # noqa: E402

patch_guard.install()
