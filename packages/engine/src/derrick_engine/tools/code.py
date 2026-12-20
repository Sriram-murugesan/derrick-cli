"""Tools for finding one's way around code.

These run programs, but need only permission to read. They are sandboxed, and can't change
even the workspace, because a repository's own Git settings can make Git run anything.
"""

import posixpath
import re
import shlex
from collections.abc import Sequence
from pathlib import PurePosixPath
from typing import Literal

from pydantic import Field

from derrick_engine.contracts import Permission
from derrick_engine.sandbox import (
    GIT_COMMAND,
    SECRET_PATTERNS,
    CommandResult,
    Sandbox,
    WorkspaceError,
    is_sensitive_path,
)
from derrick_engine.tools.base import Arguments, Tool, ToolContext, ToolError, ToolOutput

MAX_MATCHES = 100
MAX_LINE = 300
MAX_OUTPUT = 18_000
_MAX_SEARCH_OUTPUT = 200_000
_UNINTERESTING = (".venv", "venv", "node_modules", "__pycache__", ".mypy_cache")


async def _run(
    sandbox: Sandbox, arguments: Sequence[str], context: ToolContext, *, git: bool = False
) -> CommandResult:
    try:
        return await sandbox.run(
            shlex.join(arguments),
            context.require_workspace(),
            writable=False,
            git=git,
            max_output=_MAX_SEARCH_OUTPUT,
        )
    except WorkspaceError as exc:
        raise ToolError(str(exc)) from None


def _relative(path: str, context: ToolContext) -> str:
    """A path as Git expects it. The sandbox, not this, is what confines it."""
    if posixpath.isabs(path):
        root = context.require_workspace().root.as_posix()
        if not PurePosixPath(path).is_relative_to(root):
            raise ToolError(f"{path} is outside the workspace")
        path = posixpath.relpath(path, root)
    path = posixpath.normpath(path)
    if path.split("/")[0] == "..":
        raise ToolError(f"{path} is outside the workspace")
    return path


class SearchFilesArguments(Arguments):
    pattern: str = Field(min_length=1, description="A regular expression, matched line by line.")
    path: str = Field(default=".", description="A file or directory, relative to the workspace.")
    files: str = Field(default="", description="Only files with names like this, such as *.py.")
    ignore_case: bool = False


class SearchFiles(Tool[SearchFilesArguments]):
    name = "search_files"
    description = (
        "Search the text of the workspace's files. Gives the file, line number and line of each "
        "match. Leaves out files that Git ignores."
    )
    permissions = frozenset({Permission.FILESYSTEM_READ})
    arguments_type = SearchFilesArguments

    def __init__(self, sandbox: Sandbox) -> None:
        self._sandbox = sandbox

    async def run(self, arguments: SearchFilesArguments, context: ToolContext) -> ToolOutput:
        path = _relative(arguments.path, context)
        command = [*GIT_COMMAND, "grep", "--no-index", "--exclude-standard", "-nIP"]
        if arguments.ignore_case:
            command.append("-i")
        command += ["-e", arguments.pattern, "--", *_pathspecs(path, arguments.files)]
        result = await _run(self._sandbox, command, context)
        if result.exit_code == 1 and not result.output.strip():
            return ToolOutput("No matches.")
        if result.exit_code not in (0, 1) or result.problem:
            raise ToolError(result.problem or result.output.strip()[:500] or "the search failed")

        lines = result.output.splitlines()
        shown: list[str] = []
        size = 0
        for line in lines[:MAX_MATCHES]:
            if len(line) > MAX_LINE:
                line = f"{line[:MAX_LINE]}…"
            size += len(line) + 1
            if size > MAX_OUTPUT:
                break
            shown.append(line)
        if len(shown) < len(lines) or result.truncated:
            shown.append("(there are more: be more specific)")
            return ToolOutput("\n".join(shown), truncated=True)
        return ToolOutput("\n".join(shown))


def _pathspecs(path: str, files: str) -> list[str]:
    start = "" if path == "." else f"{path}/"
    if files:
        literal = re.sub(r"([*?\[\\])", r"\\\1", start)
        specs = [f":(glob){literal}{files if '/' in files else f'**/{files}'}"]
    else:
        specs = [f":(literal){path}"] if start else ["."]
    skipped = [name for name in _UNINTERESTING if name not in path.split("/")]
    return [*specs, *(f":(exclude,glob)**/{name}/**" for name in skipped)]


def _without_sensitive_files(output: str) -> str:
    """Leave out the changes to files that may hold secrets, which only the user may see."""
    sections = re.split(r"(?m)^(?=diff --git )", output)
    kept = [
        section
        for section in sections
        if not (
            (match := re.match(r'diff --git "?a/(.*?)"? "?b/', section))
            and is_sensitive_path(PurePosixPath(match[1]))
        )
    ]
    removed = len(sections) - len(kept)
    note = f"\n({removed} file{'s' if removed > 1 else ''} left out: may hold secrets)\n"
    return "".join(kept) + (note if removed else "")


class GitArguments(Arguments):
    action: Literal["status", "diff", "log", "show"] = Field(
        description="status: which files changed. diff: what changed since the last commit, or "
        "since `revision`. log: recent commits. show: one commit."
    )
    path: str = Field(default=".", description="Only this file or directory.")
    revision: str = Field(
        default="",
        pattern=r"^([A-Za-z0-9][A-Za-z0-9_./~^@{}-]*)?$",
        description="Such as a commit, branch or HEAD~1.",
    )


class Git(Tool[GitArguments]):
    name = "git"
    description = "Look at the workspace's Git history and uncommitted changes. Changes nothing."
    permissions = frozenset({Permission.FILESYSTEM_READ})
    arguments_type = GitArguments

    def __init__(self, sandbox: Sandbox) -> None:
        self._sandbox = sandbox

    async def run(self, arguments: GitArguments, context: ToolContext) -> ToolOutput:
        path = _relative(arguments.path, context)
        # Only commits, so that a file's contents can't be asked for by its hash.
        revision = [f"{arguments.revision}^{{commit}}"] if arguments.revision else []
        safely = ["--no-ext-diff", "--no-textconv"]
        match arguments.action:
            case "status":
                command = ["status", "--short", "--branch"]
            case "diff":
                command = ["diff", *safely, "--stat", "-p", *(revision or ["HEAD"])]
            case "log":
                form = "--format=%h %ad %an: %s"
                command = ["log", "-n", "20", "--date=short", form, *revision]
            case "show":
                command = ["show", *safely, "--stat", "-p", *(revision or ["HEAD"])]
        # Files are hidden in the sandbox, but not what was once committed.
        hidden = [f":(exclude,icase,glob)**/{pattern}" for pattern in SECRET_PATTERNS]
        only = "." if path == "." else f":(literal){path}"
        command = [*GIT_COMMAND, *command, "--", only, *hidden]
        result = await _run(self._sandbox, command, context, git=True)
        output = _without_sensitive_files(result.output).rstrip()
        if result.exit_code:
            raise ToolError(result.problem or output[:500] or "Git failed")
        if not output:
            return ToolOutput("(nothing)")
        if len(output) > MAX_OUTPUT:
            return ToolOutput(
                f"{output[:MAX_OUTPUT]}\n(there is more: choose a path)", truncated=True
            )
        return ToolOutput(output)
