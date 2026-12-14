"""Enforces the module dependency rules in ARCHITECTURE.md."""

import ast
import sys
from collections.abc import Iterator
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2] / "packages/engine/src/derrick_engine"
MODEL_LIBRARIES = {"openai", "ollama", "groq", "anthropic"}
# Untrusted text must stay out of system messages, and tools can't run without a context.
CREATED_ONLY_BY = {"SystemMessage": "instructions", "ToolContext": "execution"}
CONTRACTS_MAY_IMPORT = sys.stdlib_module_names | {"pydantic"}
# Plans are only proposals, so planning can't run tools, call models or decide permissions.
MUST_NOT_IMPORT = {
    "planning": {"execution", "host", "permissions", "providers", "runtime", "tools"},
    # Keeping plans can't run anything either, and the model reaches it only through a tool.
    "plans": {"execution", "host", "permissions", "providers", "runtime", "tools"},
}
# Looking at a project only reads it, through the sandbox.
MAY_ONLY_IMPORT = {
    "repository": {"contracts", "sandbox"},
    # Carries out plans only through the runtime's commands and events, as an interface does, so
    # it can't run a tool or grant a permission itself.
    "runs": {"checkpoints", "contracts", "plans", "repository", "runtime", "sandbox", "storage"},
}


def imported_names(source: str, package: str) -> Iterator[str]:
    """Yield the dotted name of each import, resolving relative ones against `package`."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parents = package.split(".")
                prefix = ".".join(parents[: len(parents) - node.level + 1])
                base = f"{prefix}.{base}" if base else prefix
            if base == "derrick_engine":  # `from derrick_engine import x` imports module x
                yield from (f"{base}.{alias.name}" for alias in node.names)
            else:
                yield base


def creates(name: str, source: str) -> bool:
    """Whether the source calls `name(...)`. Matching one in a `case` is fine."""
    return any(
        isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] == name
        for node in ast.walk(ast.parse(source))
    )


def find_violations(root: Path) -> list[str]:
    """Check an engine source tree, returning one message per broken rule."""
    violations: list[str] = []
    dependencies: dict[str, set[str]] = {}

    for path in sorted(root.rglob("*.py")):
        relative = path.relative_to(root)
        if len(relative.parts) == 1 and relative.stem == "__init__":
            continue
        module = relative.parts[0].removesuffix(".py")
        package = ".".join(("derrick_engine", *relative.parent.parts))
        source = path.read_text()
        for name, owner in CREATED_ONLY_BY.items():
            if module not in ("contracts", owner) and creates(name, source):
                violations.append(f"{relative}: only {owner} may create a {name}")
        for name in imported_names(source, package):
            parts = name.split(".")
            if parts[0] in MODEL_LIBRARIES and module != "providers":
                violations.append(f"{relative}: only providers may import {name}")
            elif parts[0] != "derrick_engine":
                if module == "contracts" and parts[0] not in CONTRACTS_MAY_IMPORT:
                    violations.append(f"{relative}: contracts may not import {name}")
            elif len(parts) == 1:
                violations.append(f"{relative}: import a specific module, not derrick_engine")
            elif parts[1] != module:
                dependencies.setdefault(module, set()).add(parts[1])
                if parts[1] in MUST_NOT_IMPORT.get(module, ()):
                    violations.append(f"{relative}: {module} may not import {name}")
                if module in MAY_ONLY_IMPORT and parts[1] not in MAY_ONLY_IMPORT[module]:
                    violations.append(f"{relative}: {module} may not import {name}")
                if module == "contracts":
                    violations.append(f"{relative}: contracts may not import {name}")
                if len(parts) > 2:
                    violations.append(f"{relative}: {name} is internal to {parts[1]}")

    try:
        TopologicalSorter(dependencies).prepare()
    except CycleError as exc:
        violations.append(f"dependency cycle: {' -> '.join(exc.args[1])}")
    return violations


def test_engine_follows_dependency_rules() -> None:
    assert list(ROOT.rglob("*.py")), "engine source not found"
    assert find_violations(ROOT) == []


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({"contracts/a.py": "import httpx"}, "contracts may not import httpx"),
        (
            {"contracts/a.py": "from derrick_engine.runtime import x"},
            "contracts may not import derrick_engine.runtime",
        ),
        ({"contracts/a.py": "from ..runtime import x"}, "contracts may not import"),
        (
            {"runtime/a.py": "from derrick_engine.tools.registry import x"},
            "derrick_engine.tools.registry is internal to tools",
        ),
        ({"runtime/a.py": "SystemMessage(content=x)"}, "only instructions may create"),
        ({"runtime/a.py": "ToolContext(x, y)"}, "only execution may create"),
        ({"runtime/a.py": "import openai"}, "only providers may import openai"),
        ({"runtime/a.py": "import derrick_engine"}, "import a specific module"),
        (
            {"planning/a.py": "from derrick_engine.permissions import x"},
            "planning may not import derrick_engine.permissions",
        ),
        ({"planning/a.py": "from derrick_engine import tools"}, "planning may not import"),
        (
            {"repository/a.py": "from derrick_engine.execution import x"},
            "repository may not import derrick_engine.execution",
        ),
        ({"repository/a.py": "from derrick_engine import planning"}, "repository may not import"),
        ({"repository/a.py": "from ..providers import x"}, "repository may not import"),
        (
            {"plans/a.py": "from derrick_engine.tools import x"},
            "plans may not import derrick_engine.tools",
        ),
        ({"plans/a.py": "from derrick_engine import runtime"}, "plans may not import"),
        (
            {
                "runtime/a.py": "from derrick_engine.tools import x",
                "tools/a.py": "from derrick_engine import runtime",
            },
            "dependency cycle",
        ),
    ],
)
def test_violations_are_detected(tmp_path: Path, files: dict[str, str], expected: str) -> None:
    write_tree(tmp_path, files)
    assert any(expected in violation for violation in find_violations(tmp_path))


def test_allowed_imports_pass(tmp_path: Path) -> None:
    write_tree(
        tmp_path,
        {
            "contracts/a.py": "import json, pydantic\nfrom derrick_engine.contracts.b import x",
            "providers/a.py": "import httpx\nfrom derrick_engine.contracts import x",
            "runtime/a.py": "from derrick_engine.providers import x\nfrom .b import y",
            "repository/a.py": "from derrick_engine.sandbox import x\nfrom .b import y",
            "repository/b.py": "from derrick_engine.contracts import x",
        },
    )
    assert find_violations(tmp_path) == []


def write_tree(root: Path, files: dict[str, str]) -> None:
    for name, source in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
