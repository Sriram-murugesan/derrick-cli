"""Finds development tools installed in the user's home directory."""

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from derrick_engine.sandbox.errors import WorkspaceError
from derrick_engine.sandbox.workspace import Workspace

logger = logging.getLogger(__name__)

# Only places that hold programs. Never their parents, which hold credentials:
# ~/.cargo/credentials.toml, for example. ~/.local/bin isn't shared whole, because people
# keep their own scripts there.
_SHARED = (
    ".local/bin/uv",
    ".local/bin/uvx",
    ".local/share/uv/python",
    ".rustup/toolchains",
    ".cargo/bin",
    ".nvm/versions",
    ".pyenv/versions",
    ".bun/bin",
    ".deno/bin",
    "go/bin",
)
_SEARCHED = (
    ".local/bin",
    ".rustup/toolchains/*/bin",  # before ~/.cargo/bin, which needs rustup's settings
    ".cargo/bin",
    ".nvm/versions/node/*/bin",
    ".pyenv/versions/*/bin",
    ".bun/bin",
    ".deno/bin",
    "go/bin",
)


@dataclass(frozen=True)
class Programs:
    shared: tuple[Path, ...] = ()
    """Made visible to commands, read-only."""
    searched: tuple[Path, ...] = ()
    """Added to PATH."""


def find_programs(extra: Iterable[Path] = ()) -> Programs:
    """Find well-known tools, and any extra directories from the user's config."""
    home = Path.home()
    shared = [path for name in _SHARED if (path := home / name).exists()]
    searched = [
        path
        for pattern in _SEARCHED
        for path in sorted(home.glob(pattern), key=_version, reverse=True)
        if path.is_dir()
    ]
    for directory in extra:
        try:
            # The same rule as for workspaces: nothing too broad or private.
            path = Workspace(directory.expanduser()).root
        except WorkspaceError as exc:
            logger.warning("Not sharing programs with the sandbox: %s", exc)
            continue
        shared.append(path)
        searched += [path, *([path / "bin"] if (path / "bin").is_dir() else [])]
    return Programs(tuple(shared), tuple(searched))


PROJECT_ENVIRONMENT = ".venv"
"""Where a project keeps its own Python environment, as uv, venv and Poetry make it."""


def project_environment(root: Path) -> Path | None:
    """The programs of the project's own Python environment, `.venv/bin`, if it has one.

    Neither folder may be a link, so they can't lead outside the project. Its programs are the
    project's, as untrusted as the rest of it: they are only for the model's own commands, never
    for anything Derrick runs to look at the project, such as Git.
    """
    folder = root / PROJECT_ENVIRONMENT
    programs = folder / "bin"
    try:
        if folder.is_symlink() or programs.is_symlink() or not programs.is_dir():
            return None
        if not programs.resolve().is_relative_to(root.resolve()):
            return None
    except OSError:
        return None
    return programs


def _version(path: Path) -> list[int]:
    return [int(number) for number in re.findall(r"\d+", str(path))]
