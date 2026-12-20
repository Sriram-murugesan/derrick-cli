from pathlib import Path
from typing import Any

import pytest
from derrick_engine.config import Config, PermissionRule
from derrick_engine.contracts import (
    AgentTask,
    ModelRef,
    Permission,
    PermissionDecision,
    TaskOrigin,
    ToolDefinition,
)
from derrick_engine.permissions import Authorization, DecidedBy, PermissionManager
from pydantic import ValidationError

pytestmark = pytest.mark.anyio

ONCE = PermissionDecision.ALLOW_ONCE
SESSION = PermissionDecision.ALLOW_FOR_SESSION
DENY = PermissionDecision.DENY


def task(session: str = "s", **fields: Any) -> AgentTask:
    defaults = {
        "session_id": session,
        "prompt": "x",
        "model": ModelRef(provider="p", model="m"),
        "origin": TaskOrigin.CLI,
        "workspace": Path("/w"),
    }
    return AgentTask.model_validate(defaults | fields)


def tool(*permissions: Permission, name: str = "t") -> ToolDefinition:
    return ToolDefinition(
        name=name,
        description="d",
        input_schema={"type": "object"},
        permissions=frozenset(permissions),
    )


READ = tool(Permission.FILESYSTEM_READ)
WRITE = tool(Permission.FILESYSTEM_WRITE)
RUN = tool(Permission.PROCESS_EXECUTE)


class User:
    """Answers permission requests, in order."""

    def __init__(self, *answers: PermissionDecision) -> None:
        self.answers = list(answers)
        self.asked = 0

    async def __call__(self, permissions: frozenset[Permission]) -> PermissionDecision:
        self.asked += 1
        return self.answers.pop(0)


def manager(**rules: str) -> PermissionManager:
    names = {name.replace("_", ".", 1): rule for name, rule in rules.items()}
    return PermissionManager(Config.model_validate({"permissions": names}).permissions)


class TestRules:
    @pytest.mark.parametrize(
        ("needs", "rule"),
        [
            ([], PermissionRule.ALLOW),
            ([Permission.FILESYSTEM_READ], PermissionRule.ALLOW),
            ([Permission.FILESYSTEM_WRITE], PermissionRule.ASK),
            ([Permission.PROCESS_EXECUTE], PermissionRule.ASK),
            ([Permission.NETWORK_ACCESS], PermissionRule.ASK),
            ([Permission.BROWSER_INTERACT], PermissionRule.ASK),
            ([Permission.FILESYSTEM_READ, Permission.NETWORK_ACCESS], PermissionRule.ASK),
        ],
    )
    async def test_defaults(self, needs: list[Permission], rule: PermissionRule) -> None:
        assert manager().rule(task(), tool(*needs)) is rule

    async def test_config_changes_only_what_it_names(self) -> None:
        changed = manager(filesystem_write="allow", network_access="deny")
        assert changed.rule(task(), WRITE) is PermissionRule.ALLOW
        assert changed.rule(task(), RUN) is PermissionRule.ASK
        both = tool(Permission.FILESYSTEM_WRITE, Permission.NETWORK_ACCESS)
        assert changed.rule(task(), both) is PermissionRule.DENY

    async def test_misspelled_permission_is_an_error(self) -> None:
        with pytest.raises(ValidationError):
            manager(filesystem_wriet="deny")

    async def test_unknown_permission_is_asked_about(self) -> None:
        assert PermissionManager({}).rule(task(), READ) is PermissionRule.ASK

    @pytest.mark.parametrize("definition", [READ, WRITE, RUN])
    async def test_config_cannot_give_a_browser_access(self, definition: ToolDefinition) -> None:
        everything = manager(**{p.value.replace(".", "_"): "allow" for p in Permission})
        browser = task(origin=TaskOrigin.BROWSER)
        assert everything.rule(browser, definition) is PermissionRule.DENY
        user = User(ONCE)
        assert not (await everything.authorize(browser, definition, "{}", user)).allowed
        assert user.asked == 0

    @pytest.mark.parametrize("definition", [READ, WRITE, RUN])
    async def test_no_workspace_means_no_access(self, definition: ToolDefinition) -> None:
        assert manager().rule(task(workspace=None), definition) is PermissionRule.DENY


class TestAnswers:
    async def test_allow_once(self) -> None:
        user, permissions = User(ONCE, ONCE), manager()
        for _ in range(2):
            answer = await permissions.authorize(task(), WRITE, "{}", user)
            assert answer == Authorization(True, DecidedBy.USER)
        assert user.asked == 2

    async def test_allow_for_session(self) -> None:
        user, permissions = User(SESSION), manager()
        await permissions.authorize(task(), WRITE, "{}", user)
        answer = await permissions.authorize(task(), WRITE, '{"other": 1}', user)
        assert answer == Authorization(True, DecidedBy.EARLIER_ANSWER)
        assert user.asked == 1

    @pytest.mark.parametrize(
        ("session", "other"),
        [
            ("s2", WRITE),
            ("s", tool(Permission.FILESYSTEM_WRITE, name="other")),
            ("s", tool(Permission.FILESYSTEM_WRITE, Permission.NETWORK_ACCESS)),
        ],
        ids=["another-session", "another-tool", "more-permissions"],
    )
    async def test_session_permission_goes_no_further(
        self, session: str, other: ToolDefinition
    ) -> None:
        user, permissions = User(SESSION, DENY), manager()
        await permissions.authorize(task(), WRITE, "{}", user)
        assert not (await permissions.authorize(task(session), other, "{}", user)).allowed

    async def test_repeating_a_refused_call_does_not_ask_again(self) -> None:
        user, permissions, same = User(DENY), manager(), task()
        await permissions.authorize(same, WRITE, "{}", user)
        answer = await permissions.authorize(same, WRITE, "{}", user)
        assert (answer.allowed, answer.by) == (False, DecidedBy.EARLIER_ANSWER)
        assert "already refused" in answer.reason

    async def test_variations_stop_being_asked_about(self) -> None:
        user, permissions, same = User(DENY, DENY, DENY, ONCE), manager(), task()
        for i in range(10):
            answer = await permissions.authorize(same, WRITE, str(i), user)
            assert not answer.allowed
        assert user.asked == 3
        # Other tools aren't affected.
        other = tool(Permission.PROCESS_EXECUTE, name="other")
        assert (await permissions.authorize(same, other, "{}", user)).allowed

    async def test_next_task_starts_afresh(self) -> None:
        user, permissions = User(DENY, ONCE), manager()
        await permissions.authorize(task(), WRITE, "{}", user)
        assert (await permissions.authorize(task(), WRITE, "{}", user)).allowed


class TestMemory:
    """The model obeys memories, so the user has to see each one."""

    REMEMBER = tool(Permission.MEMORY_WRITE)

    async def test_always_asks(self) -> None:
        permissions = manager(memory_write="allow")
        assert permissions.rule(task(), self.REMEMBER) is PermissionRule.ASK
        user = User(SESSION, SESSION)
        for _ in range(2):
            assert (await permissions.authorize(task(), self.REMEMBER, "{}", user)).allowed
        assert user.asked == 2

    async def test_can_be_turned_off(self) -> None:
        rule = manager(memory_write="deny").rule(task(), self.REMEMBER)
        assert rule is PermissionRule.DENY

    async def test_not_from_a_browser(self) -> None:
        rule = manager().rule(task(origin=TaskOrigin.BROWSER), self.REMEMBER)
        assert rule is PermissionRule.DENY


class TestDestruction:
    COMMAND = tool(Permission.PROCESS_EXECUTE, Permission.FILESYSTEM_DESTROY)
    FOREVER = tool(Permission.FILESYSTEM_WRITE, Permission.FILESYSTEM_IRREVERSIBLE)

    async def test_permission_for_a_command_covers_only_that_command(self) -> None:
        user, permissions = User(SESSION, DENY), manager()
        safe, harmful = '{"command": "ls"}', '{"command": "rm -rf ."}'
        for _ in range(2):
            assert (await permissions.authorize(task(), self.COMMAND, safe, user)).allowed
        assert user.asked == 1
        assert not (await permissions.authorize(task(), self.COMMAND, harmful, user)).allowed
        assert user.asked == 2

    async def test_permission_to_run_programs_is_not_enough(self) -> None:
        rule = manager(process_execute="allow", filesystem_write="allow").rule(task(), self.COMMAND)
        assert rule is PermissionRule.ASK

    async def test_what_cannot_be_undone_is_always_asked_about(self) -> None:
        permissions = manager(filesystem_write="allow", filesystem_irreversible="allow")
        assert permissions.rule(task(), WRITE) is PermissionRule.ALLOW
        assert permissions.rule(task(), self.FOREVER) is PermissionRule.ASK
        user = User(SESSION, SESSION)
        for _ in range(2):
            await permissions.authorize(task(), self.FOREVER, "{}", user)
        assert user.asked == 2

    @pytest.mark.parametrize("rule", ["filesystem_destroy", "filesystem_irreversible"])
    async def test_can_be_turned_off(self, rule: str) -> None:
        definition = self.COMMAND if rule == "filesystem_destroy" else self.FOREVER
        assert manager(**{rule: "deny"}).rule(task(), definition) is PermissionRule.DENY
