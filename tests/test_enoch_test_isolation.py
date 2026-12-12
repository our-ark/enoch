from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from enoch import brain  # noqa: E402
from enoch.app.inbox import inbox_path  # noqa: E402
from enoch.paths import storage_layout  # noqa: E402


# Test modules whose outcomes or writes depended on machine-local Codex
# discovery, Enoch overrides, or the checkout's own private state.
AFFECTED_MODULES = (
    "tests.test_enoch_brain",
    "tests.test_enoch_outbound",
    "tests.test_enoch_telegram",
)
# Variables the outer run's isolation sets. A developer shell does not have them.
ISOLATION_VARIABLES = (
    "ENOCH_STATE_REDIRECT_ROOT",
    "ENOCH_STATE_HOME",
    "ENOCH_VALIDATION_ENVIRONMENT_HOME",
)
MACHINE_CODEX_CATALOG = {
    "models": [
        {
            "slug": "gpt-5.6-machine-local",
            "display_name": "Machine local",
            "visibility": "list",
            "supported_reasoning_levels": [{"effort": "minimal"}],
        }
    ]
}


def _isolation():
    return sys.modules["tests"]


def _snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    }


def _write_executable(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


class EnochTestIsolationTests(unittest.TestCase):
    def test_canonical_discovery_loads_test_state_isolation(self) -> None:
        self.assertEqual(
            __package__,
            "tests",
            "run unittest discovery with '-t .' so tests/__init__.py is loaded",
        )
        isolation = sys.modules.get("tests")
        self.assertIsNotNone(isolation)
        state_home = isolation.STATE_HOME
        self.assertEqual(os.environ.get("ENOCH_STATE_HOME"), str(state_home))
        self.assertIs(unittest.TestCase.run, isolation._run_with_clean_resident_state)

    def test_checkout_state_stays_in_test_home_when_environment_is_cleared(self) -> None:
        isolation = _isolation()
        with patch.dict(os.environ, {}, clear=True):
            layout = storage_layout(isolation.SOURCE_ROOT)
            inbox = inbox_path("telegram", isolation.SOURCE_ROOT)

        state_home = isolation.STATE_HOME.resolve()
        self.assertEqual(layout.private_state, state_home)
        self.assertEqual(layout.artifacts, state_home / "artifacts")
        self.assertEqual(inbox, state_home / "channels" / "telegram" / "inbox.json")

    def test_machine_local_overrides_are_replaced(self) -> None:
        isolation = _isolation()
        for variable in isolation.MACHINE_LOCAL_VARIABLES:
            self.assertNotIn(variable, os.environ)
        self.assertEqual(os.environ.get("CODEX_HOME"), str(isolation.CODEX_HOME))

    def test_codex_configuration_defaults_to_empty_test_home(self) -> None:
        isolation = _isolation()
        with TemporaryDirectory() as temp:
            for environment in (dict(os.environ), {}):
                with self.subTest(cleared=not environment):
                    with patch.dict(os.environ, environment, clear=True):
                        config_path = brain._codex_config_path()
                        summary = brain.model_summary(Path(temp))

                    self.assertEqual(config_path, isolation.CODEX_HOME / "config.toml")
                    self.assertIn("AI model: Codex CLI default", summary)
                    self.assertIn("Reasoning effort: Codex CLI default", summary)

    def test_automatic_codex_discovery_ignores_machine_installs(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            catalog = json.dumps(MACHINE_CODEX_CATALOG)
            _write_executable(bin_dir / "codex", f"echo '{catalog}'\n")
            other = _write_executable(bin_dir / "other-tool", "exit 0\n")

            with patch.dict(os.environ, {"PATH": str(bin_dir)}):
                resolution = brain.resolve_codex_executable(root)
                options = brain.codex_model_options(root)
                found_other = shutil.which("other-tool")

        self.assertIsNone(resolution.path)
        self.assertEqual(resolution.source, "automatic discovery")
        self.assertEqual(options, ())
        self.assertEqual(found_other, str(other))
        self.assertEqual(brain.DEFAULT_CODEX_PATHS, [])


class SeededLocalStateRegressionTests(unittest.TestCase):
    def test_affected_modules_pass_without_touching_seeded_local_state(self) -> None:
        """Run the affected modules in a checkout copy with hostile local state.

        The copy has a corrupt inbox and its own Enoch config in `.enoch`. The
        environment adds a Codex executable on PATH and in ENOCH_CODEX_BIN, a
        Codex configuration, model overrides, and an artifact home. The run
        must pass, invoke no Codex, and leave all of that state byte-for-byte
        unchanged.
        """

        with TemporaryDirectory() as temp:
            base = Path(temp)
            checkout = base / "checkout"
            ignored = shutil.ignore_patterns("__pycache__", "build", "*.egg-info", ".enoch")
            # A descendant body inherits no libraries/; its libraries come from
            # installed pins, so copy only the paths this checkout has.
            for directory in ("src", "tests", "libraries"):
                if (ROOT / directory).is_dir():
                    shutil.copytree(ROOT / directory, checkout / directory, ignore=ignored)
            for file in ("pyproject.toml", "genesis.toml"):
                if (ROOT / file).is_file():
                    shutil.copy2(ROOT / file, checkout / file)

            checkout_state = checkout / ".enoch"
            for provider in ("telegram", "chat"):
                inbox = checkout_state / "channels" / provider / "inbox.json"
                inbox.parent.mkdir(parents=True)
                inbox.write_text('{"schema_version": 1, "events": "seeded"}\n', encoding="utf-8")
            (checkout_state / "config.yaml").write_text(
                "codex:\n  model: gpt-seeded-checkout\n  reasoning_effort: low\n",
                encoding="utf-8",
            )

            machine = base / "machine"
            (machine / "bin").mkdir(parents=True)
            invocations = machine / "codex-invocations.log"
            codex = _write_executable(
                machine / "bin" / "codex",
                f'echo "$*" >> "{invocations}"\n'
                f"echo '{json.dumps(MACHINE_CODEX_CATALOG)}'\n",
            )
            (machine / "codex-home").mkdir()
            (machine / "codex-home" / "config.toml").write_text(
                'model = "gpt-machine-config"\nmodel_reasoning_effort = "minimal"\n',
                encoding="utf-8",
            )
            (machine / "artifacts").mkdir()
            (machine / "artifacts" / "evidence.jsonl").write_text("{}\n", encoding="utf-8")

            environment = {
                key: value
                for key, value in os.environ.items()
                if key not in ISOLATION_VARIABLES
            }
            environment.update(
                {
                    "PATH": f"{machine / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}",
                    "CODEX_HOME": str(machine / "codex-home"),
                    "ENOCH_CODEX_BIN": str(codex),
                    "ENOCH_CODEX_MODEL": "gpt-machine-env",
                    "ENOCH_CODEX_REASONING_EFFORT": "minimal",
                    "ENOCH_ARTIFACT_HOME": str(machine / "artifacts"),
                }
            )
            seeded_checkout = _snapshot(checkout_state)
            seeded_machine = _snapshot(machine)

            completed = subprocess.run(
                [sys.executable, "-m", "unittest", "-q", *AFFECTED_MODULES],
                cwd=checkout,
                env=environment,
                capture_output=True,
                text=True,
                timeout=600,
                check=False,
            )

            self.assertEqual(completed.returncode, 0, completed.stderr[-4000:])
            self.assertFalse(
                invocations.exists(),
                "tests ran the machine-local Codex: "
                + (invocations.read_text(encoding="utf-8") if invocations.exists() else ""),
            )
            self.assertEqual(_snapshot(checkout_state), seeded_checkout)
            self.assertEqual(_snapshot(machine), seeded_machine)


if __name__ == "__main__":
    unittest.main()
