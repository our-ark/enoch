"""Mock patch targets on enoch.app modules must reach live code.

patch("enoch.app.<module>.<Name>") replaces <Name> in that module's namespace
only. Targets whose module or name is gone already fail with an error. The
silent case is a module that still imports or defines <Name> after the code
using it has moved elsewhere: the patch succeeds but changes nothing, so the
test keeps passing without testing what it claims. This guard fails when
<Name> is never referenced in the target module beyond its own import or
definition.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterable
from importlib.util import find_spec
from pathlib import Path
import re
import unittest


TESTS = Path(__file__).resolve().parent
# The checked name is the first segment after the module, so a target with
# trailing attributes such as "<module>.EnochApplication.method" checks
# EnochApplication.
TARGET = re.compile(
    r"enoch\.app\.(?P<module>[A-Za-z_]\w*)\.(?P<name>[A-Za-z_]\w*)(?:\.[A-Za-z_]\w*)*"
)
PREFIX = re.compile(r"enoch\.app\.[A-Za-z_]\w*\.")
RUNTIME_TARGET = "<built at runtime>"

# Targets that are legitimately unreferenced in their module, mapped to a
# one-line reason. Keep this small and never add wildcard entries.
ALLOWED_UNREFERENCED: dict[str, str] = {}


def _literal_strings(node: ast.expr) -> list[str] | None:
    if not isinstance(node, (ast.Tuple, ast.List)):
        return None
    if not all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts):
        return None
    return [e.value for e in node.elts]


def _is_prefix(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and PREFIX.fullmatch(node.value) is not None
    )


def patch_targets(source: str) -> list[tuple[int, str]]:
    """Return (line, target) for every enoch.app target in a test source.

    Besides string literals, this expands the existing idiom
    `for name in ("a", "b"): patch("enoch.app.core." + name)`. Any other
    target assembled at runtime is returned as RUNTIME_TARGET.
    """
    tree = ast.parse(source)
    found: list[tuple[int, str]] = []
    expanded: set[int] = set()
    for loop in ast.walk(tree):
        if not isinstance(loop, ast.For) or not isinstance(loop.target, ast.Name):
            continue
        names = _literal_strings(loop.iter)
        if names is None:
            continue
        for node in ast.walk(loop):
            if (
                isinstance(node, ast.BinOp)
                and isinstance(node.op, ast.Add)
                and _is_prefix(node.left)
                and isinstance(node.right, ast.Name)
                and node.right.id == loop.target.id
            ):
                expanded.add(id(node.left))
                found.extend((node.lineno, node.left.value + name) for name in names)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if TARGET.fullmatch(node.value):
            found.append((node.lineno, node.value))
        elif PREFIX.fullmatch(node.value) and id(node) not in expanded:
            found.append((node.lineno, RUNTIME_TARGET))
    return sorted(found, key=lambda item: item[0])


def referenced_names(source: str) -> set[str]:
    """Names read anywhere in a module; imports and definitions are not reads."""
    return {
        node.id
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
    }


def module_source(module: str) -> str | None:
    """Source of the module that mock.patch imports for a target."""
    spec = find_spec(module)
    if spec is None or not spec.origin or not spec.origin.endswith(".py"):
        return None
    return Path(spec.origin).read_text(encoding="utf-8")


def stale_patch_targets(
    files: Iterable[tuple[str, str]],
    load_module: Callable[[str], str | None] = module_source,
    allowed: dict[str, str] = ALLOWED_UNREFERENCED,
) -> list[tuple[str, str, str]]:
    """Return (file:line, target, problem) for targets that cannot take effect."""
    names_by_module: dict[str, set[str] | None] = {}
    problems: list[tuple[str, str, str]] = []
    for label, source in files:
        for line, target in patch_targets(source):
            where = f"{label}:{line}"
            if target == RUNTIME_TARGET:
                problems.append((where, target, "use a string literal or a loop over a literal tuple"))
                continue
            if target in allowed:
                continue
            match = TARGET.fullmatch(target)
            assert match is not None
            module = f"enoch.app.{match['module']}"
            if module not in names_by_module:
                text = load_module(module)
                names_by_module[module] = None if text is None else referenced_names(text)
            names = names_by_module[module]
            if names is None:
                problems.append((where, target, f"no Python source for {module}"))
            elif match["name"] not in names:
                problems.append(
                    (where, target, f"{match['name']} is never used in {module}, so the patch has no effect")
                )
    return problems


def _test_files() -> list[tuple[str, str]]:
    # This file is skipped: its self-test holds sample targets for a fake module.
    return [
        (path.relative_to(TESTS.parent).as_posix(), path.read_text(encoding="utf-8"))
        for path in sorted(TESTS.rglob("*.py"))
        if path != Path(__file__).resolve()
    ]


class PatchTargetGuardTests(unittest.TestCase):
    def test_every_enoch_app_patch_target_is_used_by_its_module(self) -> None:
        files = _test_files()
        self.assertTrue(
            any(patch_targets(source) for _, source in files),
            "the guard found no patch targets to check",
        )
        problems = stale_patch_targets(files)
        self.assertEqual(
            problems,
            [],
            "Stale mock patch targets. Point each one at the module that now "
            "uses the name, or delete it:\n"
            + "\n".join(f"{where}: {target}: {problem}" for where, target, problem in problems),
        )

    def test_allowlist_entries_are_still_needed(self) -> None:
        patched = {target for _, source in _test_files() for _, target in patch_targets(source)}
        for target, reason in ALLOWED_UNREFERENCED.items():
            with self.subTest(target=target):
                self.assertTrue(reason.strip(), "every allowlist entry needs a reason")
                self.assertIn(target, patched, "no test patches this target any more")
                self.assertTrue(
                    stale_patch_targets([("allowlist", repr(target))], allowed={}),
                    "the module uses this name now; drop the allowlist entry",
                )

    def test_guard_reports_unused_names_and_runtime_targets(self) -> None:
        module = (
            "from somewhere import used, moved\n"
            "import time\n"
            "class Application:\n"
            "    def run(self):\n"
            "        return used(time.time())\n"
            "def main():\n"
            "    return Application().run()\n"
        )
        test = (
            "from unittest.mock import patch\n"
            "@patch('enoch.app.fake.used')\n"
            "@patch('enoch.app.fake.moved')\n"
            "@patch('enoch.app.fake.time.time')\n"
            "@patch('enoch.app.fake.Application.run')\n"
            "@patch('enoch.app.fake.moved.attribute')\n"
            "def test_one(*mocks): pass\n"
            "for name in ('used', 'moved'):\n"
            "    patch('enoch.app.fake.' + name)\n"
            "patch('enoch.app.fake.' + computed)\n"
            "patch('enoch.app.missing.used')\n"
        )
        sources = {"enoch.app.fake": module}

        problems = stale_patch_targets([("test_x.py", test)], sources.get, allowed={})

        prefix = "enoch.app."
        self.assertEqual(
            [(where, target) for where, target, _ in problems],
            [
                ("test_x.py:3", prefix + "fake.moved"),
                ("test_x.py:6", prefix + "fake.moved.attribute"),
                ("test_x.py:9", prefix + "fake.moved"),
                ("test_x.py:10", RUNTIME_TARGET),
                ("test_x.py:11", prefix + "missing.used"),
            ],
        )
        self.assertIn("moved is never used in enoch.app.fake", problems[0][2])
        self.assertIn("no Python source for enoch.app.missing", problems[4][2])
        allowed = {prefix + "fake.moved": "sample reason"}
        self.assertEqual(
            [where for where, _, _ in stale_patch_targets([("test_x.py", test)], sources.get, allowed)],
            ["test_x.py:6", "test_x.py:10", "test_x.py:11"],
        )


if __name__ == "__main__":
    unittest.main()
