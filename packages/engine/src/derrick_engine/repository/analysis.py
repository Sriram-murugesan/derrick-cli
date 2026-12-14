"""Working out what a project is from its file names and a few of its manifests.

Pure: given the names and the manifests' bytes, the answer is always the same. Nothing is run,
and what manifests say is only reported, never acted on.
"""

import json
import re
import tomllib
from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from derrick_engine.contracts import Finding, LanguageCount
from derrick_engine.repository.text import untrusted
from derrick_engine.sandbox import is_secret_path, is_sensitive_path

MAX_FINDINGS = 30
"""Of each kind, so that a large project can't crowd out the rest."""
MAX_MANIFESTS_READ = 20

LANGUAGES = {
    **dict.fromkeys((".py", ".pyi"), "Python"),
    **dict.fromkeys((".js", ".jsx", ".mjs", ".cjs"), "JavaScript"),
    **dict.fromkeys((".ts", ".tsx", ".mts", ".cts"), "TypeScript"),
    ".go": "Go",
    ".rs": "Rust",
    ".java": "Java",
    **dict.fromkeys((".kt", ".kts"), "Kotlin"),
    ".rb": "Ruby",
    ".php": "PHP",
    ".cs": "C#",
    **dict.fromkeys((".c", ".h"), "C"),
    **dict.fromkeys((".cc", ".cpp", ".cxx", ".hpp", ".hh"), "C++"),
    ".swift": "Swift",
    ".scala": "Scala",
    **dict.fromkeys((".ex", ".exs"), "Elixir"),
    ".dart": "Dart",
    ".lua": "Lua",
    **dict.fromkeys((".sh", ".bash", ".zsh"), "Shell"),
    ".sql": "SQL",
    **dict.fromkeys((".html", ".htm"), "HTML"),
    **dict.fromkeys((".css", ".scss", ".sass", ".less"), "CSS"),
    ".vue": "Vue",
    ".svelte": "Svelte",
}

_MANIFEST_NAMES = frozenset(
    {
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "Pipfile",
        "tox.ini",
        "noxfile.py",
        "pytest.ini",
        "package.json",
        "Cargo.toml",
        "go.mod",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "settings.gradle",
        "settings.gradle.kts",
        "Gemfile",
        "composer.json",
        "Makefile",
        "GNUmakefile",
        "CMakeLists.txt",
        "Dockerfile",
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
    }
)
_MANIFEST = re.compile(r"requirements[\w.-]*\.(txt|in)|Dockerfile\.[\w.-]+", re.IGNORECASE)
_WORKFLOW = re.compile(
    r"^(\.github/workflows/[^/]+\.ya?ml|\.gitlab-ci\.yml|\.circleci/config\.yml)$"
)
_READ = frozenset({"pyproject.toml", "package.json", "Makefile", "GNUmakefile", "composer.json"})

_PYTHON_FRAMEWORKS = {
    "django": "Django",
    "flask": "Flask",
    "fastapi": "FastAPI",
    "starlette": "Starlette",
    "aiohttp": "aiohttp",
    "tornado": "Tornado",
    "sqlalchemy": "SQLAlchemy",
    "pydantic": "Pydantic",
    "celery": "Celery",
    "typer": "Typer",
    "click": "Click",
    "textual": "Textual",
    "streamlit": "Streamlit",
    "pandas": "pandas",
    "numpy": "NumPy",
    "torch": "PyTorch",
    "tensorflow": "TensorFlow",
    "pytest": "pytest",
}
_JAVASCRIPT_FRAMEWORKS = {
    "react": "React",
    "next": "Next.js",
    "vue": "Vue",
    "nuxt": "Nuxt",
    "svelte": "Svelte",
    "@sveltejs/kit": "SvelteKit",
    "@angular/core": "Angular",
    "express": "Express",
    "fastify": "Fastify",
    "@nestjs/core": "NestJS",
    "electron": "Electron",
    "vite": "Vite",
    "webpack": "webpack",
    "typescript": "TypeScript",
    "jest": "Jest",
    "vitest": "Vitest",
    "mocha": "Mocha",
    "@playwright/test": "Playwright",
    "cypress": "Cypress",
}
_REQUIREMENT_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")

_TEST_DIRECTORIES = frozenset({"tests", "test", "__tests__", "spec", "specs", "e2e"})
_TEST_FILE = re.compile(
    r"^(test_.+\.py|.+_test\.(py|go|rb|exs)|.+\.(test|spec)\.[cm]?[jt]sx?|.+Tests?\.(java|kt|cs)"
    r"|.+_spec\.rb)$"
)
_ENTRY_NAMES = frozenset({"__main__.py", "manage.py", "wsgi.py", "asgi.py"})
_ENTRY_PATHS = frozenset(
    {
        "main.py",
        "app.py",
        "src/main.py",
        "main.go",
        "src/main.rs",
        "index.js",
        "index.ts",
        "server.js",
        "server.ts",
        "src/index.js",
        "src/index.ts",
        "src/main.ts",
        "src/main.js",
    }
)
_ENTRY_PATTERN = re.compile(r"^(cmd/[^/]+/main\.go|src/bin/[^/]+\.rs)$")
_MAKE_TEST = re.compile(rb"^test\s*:(?!=)", re.MULTILINE)
_NPM_DEFAULT_TEST = "no test specified"


@dataclass(frozen=True)
class Analysis:
    languages: tuple[LanguageCount, ...]
    manifests: tuple[str, ...]
    frameworks: tuple[Finding, ...]
    entry_points: tuple[Finding, ...]
    test_directories: tuple[str, ...]
    test_files: int
    test_commands: tuple[Finding, ...]
    warnings: tuple[str, ...]


def is_manifest(path: str, files: Collection[str] = ()) -> bool:
    """`files` tells a package's own module called setup.py from one that installs it."""
    name = PurePosixPath(path).name
    if name == "setup.py" and _beside(path, "__init__.py") in files:
        return False
    return name in _MANIFEST_NAMES or bool(_MANIFEST.fullmatch(name) or _WORKFLOW.match(path))


def _beside(path: str, name: str) -> str:
    folder = _folder(path)
    return f"{folder}/{name}" if folder else name


def may_hold_secrets(path: str) -> bool:
    return is_secret_path(PurePosixPath(path)) or is_sensitive_path(path)


def manifests_to_read(files: Collection[str]) -> list[str]:
    """The manifests worth reading, nearest the top first. Never one that may hold secrets."""
    wanted = [
        path
        for path in files
        if PurePosixPath(path).name in _READ and path.count("/") <= 2 and not may_hold_secrets(path)
    ]
    return sorted(wanted, key=lambda path: (path.count("/"), path))[:MAX_MANIFESTS_READ]


def analyze(files: Collection[str], contents: Mapping[str, bytes]) -> Analysis:
    """`contents` holds the manifests that were read, by path."""
    names = sorted(files)
    warnings: list[str] = []
    frameworks: list[Finding] = []
    entry_points: list[Finding] = []
    commands: list[Finding] = []
    for path in sorted(contents, key=lambda p: (p.count("/"), p)):
        name = PurePosixPath(path).name
        try:
            if name == "pyproject.toml":
                _pyproject(path, contents[path], files, frameworks, entry_points, commands)
            elif name == "package.json":
                _package_json(path, contents[path], files, frameworks, entry_points, commands)
            elif name == "composer.json":
                _composer(path, contents[path], commands)
            elif name in ("Makefile", "GNUmakefile") and _MAKE_TEST.search(contents[path]):
                commands.append(_finding(_in(path, "make test"), path))
        # Decoding, JSON and TOML errors are ValueErrors; very deep nesting is a RecursionError.
        except (ValueError, RecursionError):
            warnings.append(f"{untrusted(path)} couldn't be understood, so was left out.")
    commands += _commands_from_names(names)
    entry_points += _entry_files(names)
    tests = sorted(
        {
            "/".join(parts[: i + 1])
            for parts in (path.split("/")[:-1] for path in names)
            for i, part in enumerate(parts)
            if part in _TEST_DIRECTORIES
        }
    )
    return Analysis(
        languages=_languages(names),
        manifests=tuple(path for path in names if is_manifest(path, files)),
        frameworks=_unique(frameworks),
        entry_points=_unique(entry_points),
        test_directories=tuple(_shallowest(tests)[:MAX_FINDINGS]),
        test_files=sum(1 for path in names if _TEST_FILE.match(PurePosixPath(path).name)),
        test_commands=_unique(commands),
        warnings=tuple(warnings),
    )


def _languages(names: Iterable[str]) -> tuple[LanguageCount, ...]:
    counts = Counter(
        language
        for path in names
        if (language := LANGUAGES.get(PurePosixPath(path).suffix.lower()))
    )
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return tuple(LanguageCount(name=name, files=count) for name, count in ranked)


def _pyproject(
    path: str,
    data: bytes,
    files: Collection[str],
    frameworks: list[Finding],
    entry_points: list[Finding],
    commands: list[Finding],
) -> None:
    document = tomllib.loads(data.decode())
    project = _table(document.get("project"))
    poetry = _table(_table(document.get("tool")).get("poetry"))
    requirements: list[Any] = [*_list(project.get("dependencies"))]
    for group in (
        *_table(project.get("optional-dependencies")).values(),
        *_table(document.get("dependency-groups")).values(),
    ):
        requirements += _list(group)
    requirements += list(_table(poetry.get("dependencies")))
    requirements += list(_table(poetry.get("dev-dependencies")))
    found = {
        match.group(1).lower().replace("_", "-")
        for requirement in requirements
        if isinstance(requirement, str) and (match := _REQUIREMENT_NAME.match(requirement))
    }
    frameworks += [
        _finding(label, path) for key, label in _PYTHON_FRAMEWORKS.items() if key in found
    ]
    for table in ("scripts", "gui-scripts"):
        for command, target in _table(project.get(table)).items():
            if isinstance(target, str):
                entry_points.append(_finding(f"{command} = {target}", path))
    for command, target in _table(poetry.get("scripts")).items():
        if isinstance(target, str):
            entry_points.append(_finding(f"{command} = {target}", path))
    uses_pytest = (
        "pytest" in found
        or "pytest" in _table(document.get("tool"))
        or _beside(path, "conftest.py") in files
    )
    if uses_pytest:
        runner = _python_runner(path, files)
        commands.append(_finding(_in(path, f"{runner}pytest"), path))


def _package_json(
    path: str,
    data: bytes,
    files: Collection[str],
    frameworks: list[Finding],
    entry_points: list[Finding],
    commands: list[Finding],
) -> None:
    document = _table(json.loads(data.decode()))
    found: set[str] = set()
    for key in ("dependencies", "devDependencies", "peerDependencies"):
        found |= set(_table(document.get(key)))
    frameworks += [
        _finding(label, path) for key, label in _JAVASCRIPT_FRAMEWORKS.items() if key in found
    ]
    if isinstance(main := document.get("main"), str):
        entry_points.append(_finding(f"main: {main}", path))
    match document.get("bin"):
        case str() as target:
            entry_points.append(_finding(f"bin: {target}", path))
        case dict() as targets:
            entry_points += [
                _finding(f"bin {name}: {target}", path)
                for name, target in targets.items()
                if isinstance(target, str)
            ]
    scripts = _table(document.get("scripts"))
    if isinstance(start := scripts.get("start"), str):
        entry_points.append(_finding(f"start: {start}", path))
    test = scripts.get("test")
    if isinstance(test, str) and _NPM_DEFAULT_TEST not in test:
        manager = _javascript_manager(path, files)
        commands.append(_finding(_in(path, f"{manager} test") + f" (runs: {test})", path))


def _composer(path: str, data: bytes, commands: list[Finding]) -> None:
    scripts = _table(_table(json.loads(data.decode())).get("scripts"))
    if "test" in scripts:
        commands.append(_finding(_in(path, "composer test"), path))


def _commands_from_names(names: list[str]) -> list[Finding]:
    """Commands that a manifest's name alone suggests."""
    present = set(names)
    found: list[Finding] = []
    for path in names:
        name = PurePosixPath(path).name
        match name:
            case "Cargo.toml":
                found.append(_finding(_in(path, "cargo test"), path))
            case "go.mod":
                found.append(_finding(_in(path, "go test ./..."), path))
            case "pom.xml":
                found.append(_finding(_in(path, "mvn test"), path))
            case "build.gradle" | "build.gradle.kts":
                gradle = "./gradlew" if _beside(path, "gradlew") in present else "gradle"
                found.append(_finding(_in(path, f"{gradle} test"), path))
            case "tox.ini":
                found.append(_finding(_in(path, "tox"), path))
            case "noxfile.py":
                found.append(_finding(_in(path, "nox"), path))
            case "pytest.ini":
                found.append(_finding(_in(path, "pytest"), path))
    return found


def _entry_files(names: list[str]) -> list[Finding]:
    return [
        _finding(path, path)
        for path in names
        if path in _ENTRY_PATHS
        or PurePosixPath(path).name in _ENTRY_NAMES
        or _ENTRY_PATTERN.match(path)
    ]


def _python_runner(manifest: str, files: Collection[str]) -> str:
    for lock, runner in (("uv.lock", "uv run "), ("poetry.lock", "poetry run ")):
        if _beside(manifest, lock) in files:
            return runner
    return ""


def _javascript_manager(manifest: str, files: Collection[str]) -> str:
    for lock, manager in (
        ("pnpm-lock.yaml", "pnpm"),
        ("yarn.lock", "yarn"),
        ("bun.lockb", "bun"),
        ("bun.lock", "bun"),
    ):
        if _beside(manifest, lock) in files:
            return manager
    return "npm"


def _in(manifest: str, command: str) -> str:
    folder = _folder(manifest)
    return f"{command} (in {folder})" if folder else command


def _folder(path: str) -> str:
    return path.rpartition("/")[0]


def _finding(value: str, source: str) -> Finding:
    return Finding(value=untrusted(value), source=source)


def _unique(findings: Iterable[Finding]) -> tuple[Finding, ...]:
    return tuple(dict.fromkeys(findings))[:MAX_FINDINGS]


def _shallowest(directories: list[str]) -> list[str]:
    """Nearest the top first, leaving out those inside another."""
    kept: list[str] = []
    for path in sorted(directories, key=lambda path: (path.count("/"), path)):
        if not any(path.startswith(f"{outer}/") for outer in kept):
            kept.append(path)
    return kept


def _table(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []
