"""Combines Derrick's rules, the user's config, and the user's answers."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from derrick_engine.config import PermissionRule
from derrick_engine.contracts import (
    AgentTask,
    Permission,
    PermissionDecision,
    TaskOrigin,
    TaskPurpose,
    ToolDefinition,
)

# After this many refusals, a tool is off for the rest of the task.
MAX_REFUSALS = 3

_FILES = frozenset(
    {
        Permission.FILESYSTEM_READ,
        Permission.FILESYSTEM_WRITE,
        Permission.FILESYSTEM_DESTROY,
        Permission.FILESYSTEM_IRREVERSIBLE,
        Permission.FILESYSTEM_SENSITIVE,
    }
)
_NEEDS_WORKSPACE = _FILES | {
    Permission.PROCESS_EXECUTE,
    Permission.MEMORY_WRITE,
    Permission.PLAN_PROPOSE,
    Permission.PLAN_REPORT,
}
# A plan task only looks, so it may use nothing else, whatever the config says. Reading what may
# be secret is still asked about each time.
_FOR_PLANS = frozenset(
    {Permission.FILESYSTEM_READ, Permission.FILESYSTEM_SENSITIVE, Permission.PLAN_PROPOSE}
)
# Carrying out a step must be undoable, and its changes known, so it may do nothing that can't be
# undone. It has no need to remember or propose plans either.
_NOT_FOR_EXECUTION = frozenset(
    {Permission.FILESYSTEM_IRREVERSIBLE, Permission.MEMORY_WRITE, Permission.PLAN_PROPOSE}
)
# Memories are obeyed, so the user must approve the text of each one. What can't be undone,
# and reading what may be secret, must be approved each time too.
_ALWAYS_ASK = frozenset(
    {
        Permission.MEMORY_WRITE,
        Permission.FILESYSTEM_IRREVERSIBLE,
        Permission.FILESYSTEM_SENSITIVE,
    }
)
# A web page can influence a browser task, so it must never reach the user's machine.
_NEVER_FOR_BROWSER = _NEEDS_WORKSPACE

type Ask = Callable[[frozenset[Permission]], Awaitable[PermissionDecision]]


class DecidedBy(StrEnum):
    RULE = "rule"
    """Derrick's own rules, or the config."""
    USER = "user"
    EARLIER_ANSWER = "earlier_answer"


@dataclass(frozen=True)
class Authorization:
    allowed: bool
    by: DecidedBy
    reason: str = ""
    """Why not. Shown to the model."""


@dataclass
class _Refusals:
    task_id: str
    calls: set[tuple[str, str]] = field(default_factory=set)
    counts: dict[str, int] = field(default_factory=dict)


class PermissionManager:
    def __init__(self, rules: Mapping[Permission, PermissionRule]) -> None:
        self._rules = rules
        self._grants: set[tuple[str, str, frozenset[Permission], str]] = set()
        self._refusals: dict[str, _Refusals] = {}  # by session, for its latest task

    def rule(self, task: AgentTask, tool: ToolDefinition) -> PermissionRule:
        """What to do before the user is asked. The strictest rule wins."""
        needed = tool.permissions
        if task.origin is TaskOrigin.BROWSER and needed & _NEVER_FOR_BROWSER:
            return PermissionRule.DENY
        if task.workspace is None and needed & _NEEDS_WORKSPACE:
            return PermissionRule.DENY
        if task.purpose is TaskPurpose.PLAN and needed - _FOR_PLANS:
            return PermissionRule.DENY
        if task.purpose is not TaskPurpose.PLAN and Permission.PLAN_PROPOSE in needed:
            return PermissionRule.DENY
        if task.purpose is TaskPurpose.EXECUTE and needed & _NOT_FOR_EXECUTION:
            return PermissionRule.DENY
        if task.purpose is not TaskPurpose.EXECUTE and Permission.PLAN_REPORT in needed:
            return PermissionRule.DENY
        if Permission.PLAN_OUT_OF_SCOPE in needed:
            return PermissionRule.DENY  # whatever the config says
        return self.configured_rule(tool)

    def permission_rule(self, permission: Permission) -> PermissionRule:
        return self._rules.get(permission, PermissionRule.ASK)

    def configured_rule(self, tool: ToolDefinition) -> PermissionRule:
        """What the user's config says, leaving aside any particular task."""
        rules = {self.permission_rule(permission) for permission in tool.permissions}
        for rule in (PermissionRule.DENY, PermissionRule.ASK):
            if rule in rules:
                return rule
        return PermissionRule.ASK if tool.permissions & _ALWAYS_ASK else PermissionRule.ALLOW

    async def authorize(
        self, task: AgentTask, tool: ToolDefinition, arguments: str, ask: Ask
    ) -> Authorization:
        """Decide about one call, asking the user if necessary.

        `arguments` identifies the call, so must be the same for equal arguments.
        """
        match self.rule(task, tool):
            case PermissionRule.ALLOW:
                return Authorization(True, DecidedBy.RULE)
            case PermissionRule.DENY:
                return Authorization(False, DecidedBy.RULE, _why_not(task, tool))

        # Approving one destructive call says nothing about the next.
        exact = arguments if Permission.FILESYSTEM_DESTROY in tool.permissions else ""
        grant = (task.session_id, tool.name, tool.permissions, exact)
        if grant in self._grants:
            return Authorization(True, DecidedBy.EARLIER_ANSWER)

        refusals = self._refusals.get(task.session_id)
        if refusals is None or refusals.task_id != task.id:
            refusals = self._refusals[task.session_id] = _Refusals(task.id)
        if (tool.name, arguments) in refusals.calls:
            return Authorization(
                False, DecidedBy.EARLIER_ANSWER, "the user already refused this. Do not repeat it"
            )
        if refusals.counts.get(tool.name, 0) >= MAX_REFUSALS:
            return Authorization(
                False,
                DecidedBy.EARLIER_ANSWER,
                f"the user keeps refusing {tool.name}. Do not use it again",
            )

        decision = await ask(tool.permissions)
        if decision is PermissionDecision.DENY:
            refusals.calls.add((tool.name, arguments))
            refusals.counts[tool.name] = refusals.counts.get(tool.name, 0) + 1
            return Authorization(False, DecidedBy.USER, "the user refused permission")
        if decision is PermissionDecision.ALLOW_FOR_SESSION and not tool.permissions & _ALWAYS_ASK:
            self._grants.add(grant)
        return Authorization(True, DecidedBy.USER)


def _why_not(task: AgentTask, tool: ToolDefinition) -> str:
    """Told to the model, so that it can do something else."""
    if Permission.PLAN_OUT_OF_SCOPE in tool.permissions and task.step is not None:
        files = ", ".join(sorted(task.step.files)) or "none"
        return (
            "this step may only change the files the plan names for it, which are: "
            f"{files}. Do not change other files; if the step needs to, report it with finish_step"
        )
    if Permission.FILESYSTEM_IRREVERSIBLE in tool.permissions and task.step is not None:
        return "carrying out a plan may only do what can be undone, and this couldn't be"
    return f"this task is not allowed to use {tool.name}"
