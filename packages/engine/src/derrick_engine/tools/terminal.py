"""Running commands."""

from pydantic import Field

from derrick_engine.contracts import Permission
from derrick_engine.sandbox import Sandbox, WorkspaceError
from derrick_engine.tools.base import Arguments, Tool, ToolContext, ToolError, ToolOutput


class RunCommandArguments(Arguments):
    command: str = Field(min_length=1, description="For /bin/sh.")


class RunCommand(Tool[RunCommandArguments]):
    """Can only be created with a sandbox, so commands can't run without one."""

    name = "run_command"
    description = (
        "Run a shell command in the workspace. It starts in the workspace's folder, with the "
        "project's .venv, if it has one, first on PATH. It is isolated: there is no network, so "
        "nothing can be installed or downloaded, only the workspace can be changed, and there is "
        "no .git: use the git tool instead. Files that hold "
        "secrets, such as .env, look empty, and so may files whose names suggest secrets. "
        "Memory is limited, and it has two minutes to finish."
    )
    permissions = frozenset({Permission.PROCESS_EXECUTE, Permission.FILESYSTEM_DESTROY})
    timeout_seconds = 120
    arguments_type = RunCommandArguments

    def __init__(self, sandbox: Sandbox) -> None:
        self._sandbox = sandbox

    def subject(self, arguments: RunCommandArguments) -> str:
        return arguments.command

    async def run(self, arguments: RunCommandArguments, context: ToolContext) -> ToolOutput:
        workspace = context.require_workspace()
        try:
            result = await self._sandbox.run(
                arguments.command,
                workspace,
                project_programs=True,
                on_output=context.report_progress,
            )
        except WorkspaceError as exc:
            raise ToolError(str(exc)) from None
        error = f"exit code {result.exit_code}" if result.exit_code else None
        if result.problem:
            error = result.problem
        return ToolOutput(result.output, truncated=result.truncated, error=error)
