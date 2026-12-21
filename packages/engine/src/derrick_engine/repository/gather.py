"""Looking at a project without changing or running anything in it.

Git is the one program run, and only in the sandbox, read-only, with the settings that let a
repository run programs turned off. Without a sandbox, Git isn't run at all. Files are listed
without following links, and only a few manifests that can't hold secrets are read.
"""

import asyncio
import os
import secrets
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from derrick_engine.contracts import (
    GitBaseline,
    GitState,
    RelativePath,
    RepositoryFacts,
    RepositoryProfile,
)
from derrick_engine.repository.analysis import analyze, manifests_to_read, may_hold_secrets
from derrick_engine.repository.text import untrusted
from derrick_engine.sandbox import (
    GIT_COMMAND,
    UNINTERESTING,
    Sandbox,
    Workspace,
    WorkspaceError,
)

type Clock = Callable[[], float]

_PATH: TypeAdapter[str] = TypeAdapter(RelativePath)
_GIT_OUTPUT = 32 * 1024**2
_ERRORS = "/tmp/derrick-git-errors"  # noqa: S108 - the sandbox's own, private /tmp
_SUBMODULE = "160000"


@dataclass(frozen=True)
class InspectionLimits:
    max_files: int = 20_000
    seconds: float = 10.0
    """For everything, Git included."""
    manifest_bytes: int = 256 * 1024
    summary_chars: int = 6_000


@dataclass
class _Listing:
    files: set[str]
    complete: bool = True
    skipped: int = 0


async def inspect(
    workspace: Workspace,
    sandbox: Sandbox | None,
    *,
    limits: InspectionLimits | None = None,
    clock: Clock = time.monotonic,
) -> RepositoryProfile:
    """Describe the project. Never fails because of what is in it: problems become warnings."""
    limits = limits or InspectionLimits()
    deadline = clock() + limits.seconds
    warnings: list[str] = []
    git: GitBaseline | None = None
    submodules: list[str] = []
    listing: _Listing | None = None

    state, reason = _git_state(workspace.root, sandbox)
    git_problem = reason
    if reason:
        warnings.append(reason)
    if state is GitState.REPOSITORY and sandbox is not None:
        try:
            async with asyncio.timeout(max(deadline - clock(), 0)):
                found = await _from_git(workspace, sandbox, limits)
        except TimeoutError:
            found = "Git took too long."
        if isinstance(found, str):
            state = GitState.UNAVAILABLE
            git_problem = (
                f"Git couldn't be used, so changes you haven't committed aren't known. {found}"
            )
            warnings.append(git_problem)
        else:
            git, listing, submodules = found
    if listing is None:
        listing = await asyncio.to_thread(_walk, workspace.root, limits.max_files, deadline, clock)
    if len(listing.files) > limits.max_files:
        listing.files = set(sorted(listing.files)[: limits.max_files])
        listing.complete = False
    if not listing.complete:
        warnings.append(
            f"Only some of the project's files were listed (at most {limits.max_files:,}, "
            f"in {limits.seconds:g} seconds)."
        )
    if listing.skipped:
        warnings.append(f"{listing.skipped:,} files have names that can't be used in a plan.")

    contents = await asyncio.to_thread(
        _read_manifests,
        workspace,
        manifests_to_read(listing.files),
        limits,
        deadline,
        clock,
        warnings,
    )
    analysis = analyze(listing.files, contents)
    return RepositoryProfile(
        facts=RepositoryFacts(
            files=frozenset(listing.files),
            complete=listing.complete,
            git=git,
            git_state=state,
            git_problem=git_problem if state is GitState.UNAVAILABLE else None,
        ),
        languages=analysis.languages,
        manifests=analysis.manifests,
        frameworks=analysis.frameworks,
        entry_points=analysis.entry_points,
        test_directories=analysis.test_directories,
        test_files=analysis.test_files,
        test_commands=analysis.test_commands,
        submodules=tuple(sorted(submodules)),
        sensitive=frozenset(path for path in listing.files if may_hold_secrets(path)),
        skipped=listing.skipped,
        warnings=tuple(dict.fromkeys([*warnings, *analysis.warnings])),
    )


def _git_state(root: Path, sandbox: Sandbox | None) -> tuple[GitState, str | None]:
    """Decided by looking for `.git`, without running Git."""
    marker = root / ".git"
    if marker.is_dir() and not marker.is_symlink():
        if sandbox is None:
            return GitState.UNAVAILABLE, (
                "Git isn't run without the sandbox, because a repository's settings can make it "
                "run programs. So changes you haven't committed aren't known."
            )
        return GitState.REPOSITORY, None
    if os.path.lexists(marker):
        return GitState.UNAVAILABLE, (
            "This is a linked worktree or submodule, whose Git data is outside the project, so "
            "Git can't read it here. Changes you haven't committed aren't known."
        )
    if any(os.path.lexists(parent / ".git") for parent in root.parents):
        return GitState.UNAVAILABLE, (
            "This folder is inside a Git repository that starts in a folder above it. Run Derrick "
            "from the repository's top folder, so that Git can be used."
        )
    return GitState.NOT_A_REPOSITORY, None


async def _from_git(
    workspace: Workspace, sandbox: Sandbox, limits: InspectionLimits
) -> tuple[GitBaseline, _Listing, list[str]] | str:
    """The repository's state, files and submodules, or why they couldn't be had."""
    nonce = secrets.token_hex(16)
    git = shlex.join(GIT_COMMAND)
    # The marker is an argument, so that its digits can't be read as part of an escape.
    end = f"printf '\\000%s %s\\000' {nonce} $?"
    script = "; ".join(
        [
            f"{git} status --porcelain=v2 --branch -z --untracked-files=all 2>{_ERRORS}",
            end,
            f"{git} ls-files -z --stage 2>>{_ERRORS}",
            end,
            f"head -c 2000 {_ERRORS}",
        ]
    )
    try:
        result = await sandbox.run(
            script, workspace, writable=False, git=True, max_output=_GIT_OUTPUT
        )
    except WorkspaceError as exc:
        return untrusted(str(exc))
    if result.truncated:
        return "It listed more than Derrick can take in."
    sections = result.output.split(f"\0{nonce} ")
    if len(sections) != 3:
        return untrusted(result.problem or "Its output couldn't be understood.")
    status_codes = [part.partition("\0")[0] for part in sections[1:]]
    errors = sections[2].partition("\0")[2]
    if status_codes != ["0", "0"]:
        first = next((line for line in errors.splitlines() if line.strip()), "")
        return untrusted(first or result.problem or "It failed.")
    status = sections[0]
    index = sections[1].partition("\0")[2]
    return _parse(status, index, limits.max_files)


def _parse(status: str, index: str, max_files: int) -> tuple[GitBaseline, _Listing, list[str]]:
    listing = _Listing(files=set())
    head: str | None = None
    branch: str | None = None
    dirty: set[str] = set()
    gone: set[str] = set()
    records = iter(status.split("\0"))
    for record in records:
        kind, _, rest = record.partition(" ")
        match kind:
            case "#":
                key, _, value = rest.partition(" ")
                if key == "branch.oid":
                    head = None if value == "(initial)" else value
                elif key == "branch.head":
                    branch = None if value == "(detached)" else value
            case "1" | "2" | "u":
                fields = {"1": 8, "2": 9, "u": 10}[kind]
                parts = record.split(" ", fields)
                if len(parts) <= fields:
                    continue
                codes, path = parts[1], parts[fields]
                dirty.add(path)
                if kind == "2":
                    dirty.add(next(records, ""))  # where it was renamed from
                if codes[1:2] == "D":
                    gone.add(path)  # deleted, but not yet in a commit
            case "?":
                dirty.add(rest)
                _add(listing, rest)
    for record in index.split("\0"):
        information, _, path = record.partition("\t")
        if not path:
            continue
        if information.split(" ")[0] == _SUBMODULE:
            continue
        if path not in gone:
            _add(listing, path)
    submodules = [
        path
        for record in index.split("\0")
        if record.split(" ")[0] == _SUBMODULE and (path := record.partition("\t")[2])
    ]
    usable_dirty = frozenset(path for path in dirty if _usable(path))
    if len(listing.files) > max_files:
        listing.complete = False
    return (
        GitBaseline(head=head, branch=branch, dirty=usable_dirty),
        listing,
        sorted({path for path in submodules if _usable(path)}),
    )


def _walk(root: Path, max_files: int, deadline: float, clock: Clock) -> _Listing:
    """Every file, without following links, leaving out folders nobody edits and secret ones."""
    listing = _Listing(files=set())
    for parent, directories, names in os.walk(root, onerror=lambda error: None):
        if clock() >= deadline or len(listing.files) >= max_files:
            listing.complete = False
            break
        here = Path(parent).relative_to(root).as_posix()
        prefix = "" if here == "." else f"{here}/"
        kept = []
        for directory in sorted(directories):
            path = prefix + directory
            if (Path(parent) / directory).is_symlink():
                _add(listing, path)  # a link is a file here: it is never followed
            elif directory not in UNINTERESTING and not may_hold_secrets(path):
                kept.append(directory)
        directories[:] = kept
        for name in sorted(names):
            _add(listing, prefix + name)
            if len(listing.files) > max_files:
                listing.complete = False
                return listing
    return listing


def _add(listing: _Listing, path: str) -> None:
    if _usable(path):
        listing.files.add(path)
    else:
        listing.skipped += 1


def _usable(path: str) -> bool:
    """Whether a plan can name it. Names that weren't UTF-8 can't be named exactly."""
    if "�" in path:
        return False
    try:
        path.encode()
        _PATH.validate_python(path)
    except (UnicodeEncodeError, ValidationError):
        return False
    return True


def _read_manifests(
    workspace: Workspace,
    paths: list[str],
    limits: InspectionLimits,
    deadline: float,
    clock: Clock,
    warnings: list[str],
) -> dict[str, bytes]:
    contents: dict[str, bytes] = {}
    for path in paths:
        if clock() >= deadline:
            warnings.append("There wasn't time to read every manifest.")
            break
        if may_hold_secrets(path):  # never read, even if asked to
            continue
        try:
            contents[path] = workspace.read(path, limits.manifest_bytes)
        except WorkspaceError:
            warnings.append(
                f"{untrusted(path)} couldn't be read, or is larger than "
                f"{limits.manifest_bytes // 1024:,} KB, so was left out."
            )
    return contents
