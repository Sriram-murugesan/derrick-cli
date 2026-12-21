"""The `derrick` command."""

import asyncio
import logging
import os
import sys
from collections.abc import Callable, Coroutine
from importlib.metadata import version
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Annotated, Any

import typer
import yaml
from derrick_engine.config import (
    ConfigError,
    PermissionRule,
    config_dir,
    find_api_keys,
    load_config,
    set_default_model,
)
from derrick_engine.contracts import (
    Permission,
    Plan,
    PlanStatus,
    ProviderError,
    TaskOrigin,
    utc_now,
)
from derrick_engine.host import open_engine
from derrick_engine.instructions import (
    WORKSPACE_FILE,
    InstructionError,
    read_workspace_instructions,
)
from derrick_engine.plans import PlanError, PlanStore, StepStore
from derrick_engine.runs import RunError
from derrick_engine.runtime import CommandError
from derrick_engine.sandbox import Workspace, WorkspaceError
from derrick_engine.sessions import SessionError, SessionInfo, SessionStore
from derrick_engine.storage import Database, StorageError, data_dir
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from derrick_cli import auth
from derrick_cli.audit import show_audit
from derrick_cli.chat import Chat
from derrick_cli.doctor import Doctor
from derrick_cli.logo import logo
from derrick_cli.models import UsageError, default_model, parse_model
from derrick_cli.plan_run import run_plan
from derrick_cli.plan_view import plans_table, progress_table, short_id, show_plan, summary
from derrick_cli.planning import make_plan
from derrick_cli.run import run_task
from derrick_cli.setup import set_up
from derrick_cli.terminal import ORANGE, Terminal
from derrick_cli.text import clean

# Local variables in a traceback could include API keys.
app = typer.Typer(
    help="Derrick, an AI agent that works with any model.",
    pretty_exceptions_enable=False,
    add_completion=False,
)
models_app = typer.Typer(help="Choose which model to use.", no_args_is_help=True)
tools_app = typer.Typer(help="See what Derrick can do.", no_args_is_help=True)
sessions_app = typer.Typer(help="Saved conversations.", no_args_is_help=True)
plans_app = typer.Typer(help="Plans Derrick proposed.", no_args_is_help=True)
auth_app = typer.Typer(help="Your API keys.", no_args_is_help=True)
providers_app = typer.Typer(help="Where models come from.", no_args_is_help=True)
config_app = typer.Typer(help="Your settings.")
app.add_typer(models_app, name="models")
app.add_typer(tools_app, name="tools")
app.add_typer(sessions_app, name="sessions")
app.add_typer(plans_app, name="plans")
app.add_typer(auth_app, name="auth")
app.add_typer(providers_app, name="providers")
app.add_typer(config_app, name="config")

terminal = Terminal()

_DESTRUCTIVE = frozenset({Permission.FILESYSTEM_DESTROY, Permission.PROCESS_EXECUTE})
# derrick run's exit code when it finished, but some of what the model tried wasn't allowed. Others:
# 0 done, 1 failed, 2 wrong usage (from typer), 130 interrupted.
REFUSED = 3

ModelOption = Annotated[
    str | None, typer.Option("--model", "-m", help="Use this provider/model, just this time.")
]
WorkspaceOption = Annotated[
    Path | None,
    typer.Option("--workspace", "-w", help="The project to work on. Normally this directory."),
]
ContinueOption = Annotated[
    bool, typer.Option("--continue", "-c", help="Continue this project's latest conversation.")
]
ResumeOption = Annotated[
    str | None,
    typer.Option("--resume", "-r", help="Continue a conversation, by its ID.", metavar="ID"),
]


def main() -> None:
    _log_to_file()
    app()


def _log_to_file() -> None:
    """Otherwise warnings would appear in the middle of a conversation."""
    try:
        directory = data_dir()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = directory / "derrick.log"
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        handler: logging.Handler = RotatingFileHandler(
            path, maxBytes=1_000_000, backupCount=1, delay=True, encoding="utf-8"
        )
    except OSError:
        handler = logging.NullHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(handlers=[handler], level=logging.WARNING)


def _run(work: Coroutine[Any, Any, None], terminal: Terminal = terminal) -> None:
    """Run a command, explaining any problem in one line."""
    try:
        asyncio.run(work)
    except ProviderError as exc:
        terminal.error(auth.explain(exc))
        raise typer.Exit(1) from None
    except (
        CommandError,
        ConfigError,
        PlanError,
        RunError,
        SessionError,
        StorageError,
        UsageError,
        WorkspaceError,
    ) as exc:
        terminal.error(str(exc))
        raise typer.Exit(1) from None
    except (KeyboardInterrupt, EOFError):
        terminal.say()
        raise typer.Exit(130) from None


@app.callback(invoke_without_command=True)
def start(
    context: typer.Context,
    model: ModelOption = None,
    workspace: WorkspaceOption = None,
    continue_: ContinueOption = False,
    resume: ResumeOption = None,
    show_version: Annotated[
        bool, typer.Option("--version", "-V", help="Show Derrick's version.", is_eager=True)
    ] = False,
) -> None:
    """Without a command, starts a chat."""
    if show_version:
        sys.stdout.write(f"derrick {version('derrick-cli')}\n")
        raise typer.Exit
    if context.invoked_subcommand is None:
        _run(_chat(model, workspace, continue_, resume))


@app.command()
def chat(
    model: ModelOption = None,
    workspace: WorkspaceOption = None,
    continue_: ContinueOption = False,
    resume: ResumeOption = None,
) -> None:
    """Chat with Derrick about a project."""
    _run(_chat(model, workspace, continue_, resume))


@app.command()
def run(
    prompt: Annotated[str, typer.Argument(help='What to do, or "-" to read it from the input.')],
    model: ModelOption = None,
    workspace: WorkspaceOption = None,
    allow: Annotated[
        list[str] | None,
        typer.Option(help="Let Derrick use a tool that needs permission. Can be repeated."),
    ] = None,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Let it change files. Commands need --allow run_command."),
    ] = False,
) -> None:
    """Do one task, without asking anything. For scripts.

    The answer goes to standard output, and everything else to standard error.

    Exit codes: 0 done, 1 failed, 2 wrong usage, 3 something was refused, 130 interrupted.
    """
    progress = Terminal(Console(stderr=True, highlight=False))
    _run(_run_once(progress, prompt, model, workspace, allow or [], yes), progress)


async def _run_once(
    progress: Terminal,
    prompt: str,
    model: str | None,
    directory: Path | None,
    allow: list[str],
    yes: bool,
) -> None:
    if prompt == "-":
        prompt = sys.stdin.read()
    if not prompt.strip():
        raise UsageError("say what to do")
    config = load_config()
    auth.warn_about_old_file(progress, config)
    chosen = parse_model(model, config) if model else default_model(config)
    workspace = _find_workspace(directory)
    async with open_engine(config, TaskOrigin.CLI) as engine:
        names = {tool.name for tool, _ in engine.tools} - {"remember"}
        if unknown := set(allow) - names:
            raise UsageError(f"--allow can't be {min(unknown)!r}. Try: {', '.join(sorted(names))}")
        allowed = set(allow)
        if yes:
            # A command could delete anything, so has to be allowed by name.
            allowed |= names - {
                tool.name for tool, _ in engine.tools if tool.permissions & _DESTRUCTIVE
            }
        if workspace is None:
            progress.say("This directory is too broad or private to work in.", "yellow")
        elif _has_unapproved_instructions(engine.approvals.is_approved, workspace):
            progress.say(
                f"Ignoring {WORKSPACE_FILE}, because you haven't approved it in a chat.", "yellow"
            )
        outcome = await run_task(
            engine,
            progress,
            prompt=prompt,
            model=chosen,
            workspace=workspace,
            allowed=allowed,
        )
    if outcome.answer is None:
        raise typer.Exit(1)
    sys.stdout.write(f"{clean(outcome.answer)}\n")
    if outcome.refused:
        actions = "action was" if outcome.refused == 1 else "actions were"
        progress.say(f"{outcome.refused} {actions} refused, so the task may not be done.", "yellow")
        raise typer.Exit(REFUSED)


def _has_unapproved_instructions(is_approved: Callable[[Path, str], bool], workspace: Path) -> bool:
    try:
        text = read_workspace_instructions(workspace)
    except InstructionError:
        return True
    return bool(text) and not is_approved(workspace, text)


async def _chat(
    model: str | None, directory: Path | None, continue_: bool, resume: str | None
) -> None:
    if not terminal.interactive:
        raise UsageError("chatting needs a terminal")
    if continue_ and resume:
        raise UsageError("use either --continue or --resume")
    if resume and directory:
        raise UsageError("a conversation already has its own project, so leave out --workspace")
    config = load_config()
    auth.warn_about_old_file(terminal, config)
    chosen = parse_model(model, config) if model else default_model(config)
    workspace = _find_workspace(directory)

    async with open_engine(config, TaskOrigin.CLI) as engine:
        session: SessionInfo | None = None
        if resume:
            session = await engine.sessions.get(resume)
            workspace = _find_workspace(session.workspace) if session.workspace else None
        elif continue_:
            session = await engine.sessions.latest(workspace)
            if session is None:
                raise UsageError("there is no earlier conversation about this project")

        _welcome(f"{chosen.provider}/{chosen.model}", workspace)
        if workspace is None:
            terminal.say(
                "This directory is too broad or private to work in, so Derrick can't use files "
                "or commands. Start it in a project's directory instead.",
                "yellow",
            )
        if engine.sandbox is None:
            terminal.say("Commands are turned off. To find out why: derrick doctor", "yellow")
        if session:
            terminal.say(f"Continuing: {session.title}", "dim")
        await Chat(
            engine,
            terminal,
            model=chosen,
            workspace=workspace,
            session_id=session.id if session else None,
        ).run()


def _welcome(model: str, workspace: Path | None) -> None:
    details = Text()
    details.append("Derrick", f"bold {ORANGE}")
    details.append(f" v{version('derrick-cli')}\n\n", "dim")
    for label, value in (("Model", model), ("Project", _short(workspace) if workspace else "none")):
        details.append(f"{label:<9}", "dim")
        details.append(f"{clean(value)}\n")
    details.append("\nAsk for anything, or type / to see commands.\n", "")
    details.append("Derrick asks before changing files or running commands.", "dim")
    picture = logo(terminal.console)
    grid = Table.grid(padding=(0, 3))
    if picture:
        grid.add_column(no_wrap=True)
        grid.add_column(vertical="middle")
        grid.add_row(picture, details)
    else:
        grid.add_row(details)
    terminal.show(Panel(grid, border_style=ORANGE, padding=(0, 2), expand=False))


def _short(path: Path) -> str:
    home = Path.home()
    return f"~/{path.relative_to(home)}" if path.is_relative_to(home) else str(path)


def _find_workspace(directory: Path | None) -> Path | None:
    """Check a directory. If the user didn't choose one, do without if it's unsuitable."""
    try:
        return Workspace(directory or Path.cwd()).root
    except WorkspaceError:
        if directory is not None:
            raise
        return None


@app.command()
def setup() -> None:
    """Choose a provider and model, and save your API key."""
    if not terminal.interactive:
        raise typer.Exit(
            _fail(
                "setting up needs a terminal. Without one, set your provider's API key in the "
                "environment, such as GROQ_API_KEY, then: derrick models use PROVIDER/MODEL"
            )
        )
    _run(set_up(terminal))


@app.command("init", hidden=True)
def init() -> None:
    """The old name for setup."""
    setup()


@app.command()
def doctor() -> None:
    """Find out what's wrong."""
    examination = Doctor(terminal)
    _run(examination.examine())
    if not examination.healthy:
        raise typer.Exit(1)


@config_app.callback(invoke_without_command=True)
def config(context: typer.Context) -> None:
    """Show your settings. API keys are never shown."""
    if context.invoked_subcommand is None:
        show_config()


@config_app.command("show")
def show_config() -> None:
    """Show your settings. API keys are never shown."""

    async def show() -> None:
        settings = load_config()
        path = config_dir() / "config.yaml"
        terminal.say(f"# {path}" + ("" if path.exists() else " (doesn't exist, so defaults)"))
        values = settings.model_dump(mode="json", exclude_none=True)
        terminal.say(yaml.safe_dump(values, sort_keys=False).rstrip())
        terminal.say("# API keys: derrick auth status")

    _run(show())


@auth_app.command("status")
def auth_status() -> None:
    """Show which providers have an API key, and where it is kept."""

    async def show() -> None:
        auth.show_status(terminal, load_config())

    _run(show())


@auth_app.command("login")
def auth_login(provider: Annotated[str, typer.Argument(help="Such as groq.")]) -> None:
    """Save a provider's API key in your keychain, once the provider accepts it."""
    if not terminal.interactive:
        raise typer.Exit(_fail("this needs a terminal, so the key isn't shown or saved in history"))
    _run(auth.log_in(terminal, load_config(), provider))


@auth_app.command("logout")
def auth_logout(provider: Annotated[str, typer.Argument(help="Such as groq.")]) -> None:
    """Forget a provider's API key. Other providers' keys are kept."""

    async def forget() -> None:
        auth.log_out(terminal, load_config(), provider)

    _run(forget())


@auth_app.command("migrate")
def auth_migrate() -> None:
    """Move API keys from the plain-text file older versions used into your keychain."""

    async def move() -> None:
        auth.migrate(terminal, load_config())

    _run(move())


@providers_app.command("list")
def list_providers() -> None:
    """List your providers, and whether each has an API key."""

    async def show() -> None:
        settings = load_config()
        found = find_api_keys(settings)
        chosen = settings.default_model
        for name, provider in settings.providers.items():
            default = " (default)" if chosen and chosen.provider == name else ""
            terminal.say(f"{name}{default}", "bold")
            terminal.say(f"{provider.type} at {provider.base_url}", indent=2)
            terminal.say(auth.describe_key(settings, name, found), "dim", indent=2)

    _run(show())


@providers_app.command("test")
def test_providers(
    provider: Annotated[str | None, typer.Argument(help="Only this one.")] = None,
) -> None:
    """Check that providers can be reached with your API keys."""

    async def test() -> None:
        settings = load_config()
        if provider and provider not in settings.providers:
            raise UsageError(f"there is no provider called {provider!r}")
        names = [provider] if provider else list(settings.providers)
        if not await auth.test_providers(terminal, settings, names):
            raise typer.Exit(1)

    _run(test())


@models_app.command("list")
def list_models(
    provider: Annotated[str | None, typer.Argument(help="Only this provider.")] = None,
    search: Annotated[str, typer.Option("--search", "-s", help="Part of a name.")] = "",
) -> None:
    """List the models you can use."""

    async def show() -> None:
        settings = load_config()
        if provider and provider not in settings.providers:
            raise UsageError(f"there is no provider called {provider!r}")
        chosen = settings.default_model
        async with open_engine(settings, TaskOrigin.CLI) as engine:
            names = [provider] if provider else list(settings.providers)
            found = await asyncio.gather(
                *(engine.list_models(name) for name in names), return_exceptions=True
            )
        for name, models in zip(names, found, strict=True):
            terminal.say(name, "bold")
            if isinstance(models, ProviderError):
                terminal.say(str(models), "yellow", indent=2)
                continue
            if isinstance(models, BaseException):
                raise models
            matching = [model for model in sorted(models) if search.lower() in model.lower()]
            for model in matching:
                is_default = chosen and (chosen.provider, chosen.model) == (name, model)
                terminal.say(
                    f"{name}/{model}" + (" (default)" if is_default else ""),
                    "green" if is_default else "",
                    indent=2,
                )
            if not matching:
                terminal.say("none", "dim", indent=2)

    _run(show())


@models_app.command("use")
def use_model(
    model: Annotated[str, typer.Argument(help="provider/model, as in ollama/qwen3:4b")],
) -> None:
    """Choose the model to use from now on."""

    async def use() -> None:
        chosen = parse_model(model, load_config())
        set_default_model(chosen)
        terminal.say(f"Derrick will use {chosen.provider}/{chosen.model}.", "green")

    _run(use())


@tools_app.command("list")
def list_tools() -> None:
    """List Derrick's tools, and whether they need your permission."""
    words = {
        PermissionRule.ALLOW: "allowed",
        PermissionRule.ASK: "asks first",
        PermissionRule.DENY: "turned off",
    }

    async def show() -> None:
        async with open_engine(load_config(), TaskOrigin.CLI) as engine:
            table = Table(box=None, pad_edge=False)
            for heading in ("Tool", "Permission", "What it does"):
                table.add_column(heading)
            for tool, rule in engine.tools:
                table.add_row(tool.name, words[rule], Text(clean(tool.description)))
            terminal.console.print(table)
            if engine.sandbox is None:
                terminal.say("Commands are turned off. To find out why: derrick doctor", "yellow")

    _run(show())


@app.command("audit")
def audit(
    limit: Annotated[
        int, typer.Option("--limit", "-n", min=1, max=10_000, help="How many to show.")
    ] = 20,
    session: Annotated[
        str | None,
        typer.Option("--session", "-s", metavar="ID", help="Only this conversation's."),
    ] = None,
) -> None:
    """Show what Derrick was asked to do, who allowed it, and what happened."""
    _run(show_audit(terminal, limit, session))


@sessions_app.command("list")
def list_sessions() -> None:
    """List recent conversations."""

    async def show() -> None:
        async with await Database.open() as database:
            sessions = await SessionStore(database, TaskOrigin.CLI).list()
        if not sessions:
            terminal.say("There are none yet.")
            return
        table = Table(box=None, pad_edge=False)
        for heading in ("ID", "Last used", "Project", "Began with"):
            table.add_column(heading)
        for session in sessions:
            table.add_row(
                session.id[:8],
                f"{session.updated_at.astimezone():%Y-%m-%d %H:%M}",
                Text(clean(session.workspace.name if session.workspace else "")),
                Text(clean(session.title)),
            )
        terminal.console.print(table)
        terminal.say("To continue one: derrick --resume ID", "dim")

    _run(show())


@sessions_app.command("delete")
def delete_session(
    session_id: Annotated[str, typer.Argument(metavar="ID")],
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask.")] = False,
) -> None:
    """Delete a conversation."""

    async def delete() -> None:
        async with await Database.open() as database:
            store = SessionStore(database, TaskOrigin.CLI)
            session = await store.get(session_id)
            if not yes and not typer.confirm(f"Delete {clean(session.title)!r}?"):
                return
            await store.delete(session.id)
            terminal.say("Deleted.")

    _run(delete())


@app.command()
def plan(
    goal: Annotated[
        str,
        typer.Argument(
            help='What to plan, or "-" to read it from the input. With --revise, your answers '
            "or the changes you want."
        ),
    ],
    model: ModelOption = None,
    workspace: WorkspaceOption = None,
    revise: Annotated[
        str | None,
        typer.Option(
            "--revise",
            metavar="ID",
            help="Revise a draft: answer its questions, or change it.",
        ),
    ] = None,
) -> None:
    """Ask for a plan, without changing anything.

    Derrick looks at the project, the model proposes a plan, and Derrick checks it, works out its
    risk and keeps it as a draft for you to approve. The plan goes to standard output, and
    progress to standard error. Exit codes: 0 a draft was kept, 1 none was, 2 wrong usage,
    130 interrupted.
    """
    progress = Terminal(Console(stderr=True, highlight=False))
    _run(_plan(progress, goal, model, workspace, revise), progress)


async def _plan(
    progress: Terminal, goal: str, model: str | None, directory: Path | None, revise: str | None
) -> None:
    if goal == "-":
        goal = sys.stdin.read()
    if not goal.strip():
        raise UsageError("say what to plan" if revise is None else "say what to change")
    if revise and directory:
        raise UsageError("a plan already has its own project, so leave out --workspace")
    config = load_config()
    auth.warn_about_old_file(progress, config)
    chosen = parse_model(model, config) if model else default_model(config)
    workspace = _find_workspace(directory)
    async with open_engine(config, TaskOrigin.CLI) as engine:
        session_id = None
        if revise:
            earlier = await engine.plans.find(revise)
            if earlier.status is not PlanStatus.DRAFT:
                raise PlanError(
                    f"plan {short_id(earlier)} is {earlier.status.value}, so can't be revised"
                    + _hint(earlier)
                )
            workspace = Workspace(earlier.workspace).root
            session_id = earlier.session_id
            goal = (
                f"Revise plan {short_id(earlier)} (version {earlier.version}) and submit it again. "
                f"My answers and changes:\n\n{goal}"
            )
        if workspace is None:
            raise UsageError(
                "this directory is too broad or private to plan for. Start Derrick in a "
                "project's directory, or use --workspace"
            )
        if _has_unapproved_instructions(engine.approvals.is_approved, workspace):
            progress.say(
                f"Ignoring {WORKSPACE_FILE}, because you haven't approved it in a chat.", "yellow"
            )
        made = await make_plan(
            engine, progress, goal=goal, model=chosen, workspace=workspace, session_id=session_id
        )
    if made is None:
        progress.error("no plan was kept.")
        raise typer.Exit(1)
    terminal.show(show_plan(made, utc_now()))
    _say_what_next(progress, made)


def _say_what_next(output: Terminal, plan: Plan) -> None:
    if plan.status is not PlanStatus.DRAFT:
        return
    if plan.has_blocking_questions:
        output.say(f'To answer its questions: derrick plan --revise {short_id(plan)} "…"', "dim")
    else:
        output.say(
            f"To approve it: derrick approve {short_id(plan)}. That doesn't carry it out by "
            "itself.",
            "dim",
        )


def _hint(plan: Plan) -> str:
    """What to do instead, for a plan that can't be approved or revised."""
    match plan.status:
        case PlanStatus.EXPIRED:
            return '. Make a new one: derrick plan "…"'
        case PlanStatus.SUPERSEDED:
            return ". A newer version replaced it: derrick plans list"
        case PlanStatus.DRAFT if plan.has_blocking_questions:
            return f'. Answer them first: derrick plan --revise {short_id(plan)} "…"'
        case _:
            return ""


@plans_app.command("list")
def list_plans(workspace: WorkspaceOption = None) -> None:
    """List a project's plans, newest first."""

    async def show() -> None:
        directory = _find_workspace(workspace)
        if directory is None:
            raise UsageError("this directory is too broad or private to have plans")
        async with await Database.open() as database:
            plans = await PlanStore(database).for_workspace(directory)
        if not plans:
            terminal.say('There are none yet. To ask for one: derrick plan "…"')
            return
        terminal.show(plans_table(plans))
        terminal.say("To see one: derrick plans show ID", "dim")

    _run(show())


@plans_app.command("show")
def show_one_plan(plan_id: Annotated[str, typer.Argument(metavar="ID")]) -> None:
    """Show a plan in full."""

    async def show() -> None:
        async with await Database.open() as database:
            found = await PlanStore(database).find(plan_id)
            runs = await StepStore(database).steps(found.id)
        terminal.show(show_plan(found, utc_now()))
        if runs:
            terminal.say()
            terminal.show(progress_table(found, runs))
        _say_what_next(terminal, found)
        if found.status in {PlanStatus.APPROVED, PlanStatus.IN_PROGRESS}:
            terminal.say(f"To carry it out: derrick plans run {short_id(found)}", "dim")

    _run(show())


@plans_app.command("run")
def run_one_plan(
    plan_id: Annotated[str, typer.Argument(metavar="ID")], model: ModelOption = None
) -> None:
    """Carry out an approved plan, a step at a time, or carry on with one.

    Each step may change only the files the plan names for it, and each change still needs your
    permission. After each step you check it and decide what happens next: nothing goes on
    without you. Needs a terminal.
    """
    _run(_run_plan(plan_id, model))


async def _run_plan(plan_id: str, model: str | None) -> None:
    if not terminal.interactive:
        raise UsageError("carrying out a plan needs a terminal, to ask you as it goes")
    config = load_config()
    auth.warn_about_old_file(terminal, config)
    chosen = parse_model(model, config) if model else default_model(config)
    async with open_engine(config, TaskOrigin.CLI) as engine:
        found = await engine.plans.find(plan_id)
        if found.status not in {PlanStatus.APPROVED, PlanStatus.IN_PROGRESS}:
            raise PlanError(
                f"plan {short_id(found)} is {found.status.value}, so it can't be carried out"
                + (". Approve it first" if found.status is PlanStatus.DRAFT else "")
            )
        await run_plan(engine, terminal, found, chosen)


YesOption = Annotated[bool, typer.Option("--yes", "-y", help="Don't ask to confirm.")]


@app.command()
def approve(plan_id: Annotated[str, typer.Argument(metavar="ID")], yes: YesOption = False) -> None:
    """Approve a plan. That allows nothing by itself: carry it out with derrick plans run."""
    _run(_decide(plan_id, PlanStatus.APPROVED, yes))


@app.command()
def reject(plan_id: Annotated[str, typer.Argument(metavar="ID")], yes: YesOption = False) -> None:
    """Reject a plan. It is kept, so you can still see it."""
    _run(_decide(plan_id, PlanStatus.REJECTED, yes))


async def _decide(plan_id: str, decision: PlanStatus, yes: bool) -> None:
    """Only the store decides whether a plan may be approved or rejected; --yes skips asking."""
    word = "approve" if decision is PlanStatus.APPROVED else "reject"
    # Only the database: no model, tool or runtime is started, so deciding can't run anything.
    async with await Database.open() as database:
        store = PlanStore(database)
        found = await store.find(plan_id)
        if _already(found, decision):
            return
        possible = found.status is PlanStatus.DRAFT and not (
            decision is PlanStatus.APPROVED and found.has_blocking_questions
        )
        if possible and not yes:
            if not terminal.interactive:
                raise UsageError(f"to {word} a plan without a terminal, add --yes")
            terminal.show(summary(found))
            if terminal.ask(f"{word.capitalize()} it? [y/N] ").strip().lower() not in {"y", "yes"}:
                terminal.say("Nothing was changed.")
                return
        try:
            decided = await store.decide(found.id, decision)
        except PlanError as exc:
            raise PlanError(f"{exc}{_hint(found)}") from None
    if decided.status is PlanStatus.APPROVED:
        terminal.say(
            f"Approved plan {short_id(decided)}. That allows nothing by itself: each change "
            "will still need your permission.",
            "green",
        )
        terminal.say(f"To carry it out: derrick plans run {short_id(decided)}", "dim")
    else:
        terminal.say(f"Rejected plan {short_id(decided)}. It's kept, so you can still see it.")


def _already(plan: Plan, decision: PlanStatus) -> bool:
    """Say so if the plan was already decided that way. Doing it again changes nothing."""
    name = short_id(plan)
    if plan.status is PlanStatus.REJECTED and decision is PlanStatus.REJECTED:
        terminal.say(f"Plan {name} is already rejected.")
        return True
    if decision is not PlanStatus.APPROVED:
        return False
    match plan.status:
        case PlanStatus.APPROVED:
            terminal.say(f"Plan {name} is already approved.")
            terminal.say(f"To carry it out: derrick plans run {name}", "dim")
        case PlanStatus.IN_PROGRESS:
            terminal.say(f"Plan {name} is already approved, and is being carried out.")
            terminal.say(f"To carry on: derrick plans run {name}", "dim")
        case PlanStatus.COMPLETED:
            terminal.say(f"Plan {name} was already approved, and has been carried out.")
        case _:
            return False
    return True


def _fail(message: str) -> int:
    terminal.error(message)
    return 1
