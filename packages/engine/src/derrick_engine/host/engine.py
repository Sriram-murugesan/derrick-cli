from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass

from pydantic import SecretStr

from derrick_engine.checkpoints import Checkpoints
from derrick_engine.config import Config, PermissionRule, key_names, load_api_keys
from derrick_engine.contracts import (
    ModelCapabilities,
    ModelRef,
    Permission,
    TaskOrigin,
    ToolDefinition,
)
from derrick_engine.execution import ExecutionManager, Undo, create_tools
from derrick_engine.instructions import InstructionApprovals
from derrick_engine.memory import MemoryStore
from derrick_engine.permissions import PermissionManager
from derrick_engine.plans import PlanStore, StepStore
from derrick_engine.providers import ModelRouter, create_router
from derrick_engine.runs import PlanRunner, keep_plan_steps, plan_guard
from derrick_engine.runtime import AgentRuntime
from derrick_engine.sandbox import Sandbox, remember_secrets
from derrick_engine.sessions import SessionStore
from derrick_engine.storage import AuditLog, Database
from derrick_engine.tools import ToolRegistry


@dataclass(frozen=True)
class Engine:
    """Everything an interface needs. Use `open_engine`.

    Interfaces run tasks only through `runtime`.
    """

    config: Config
    runtime: AgentRuntime
    sessions: SessionStore
    approvals: InstructionApprovals
    memory: MemoryStore
    plans: PlanStore
    """Plans that tasks proposed. Only the user may approve or reject one."""
    runs: PlanRunner
    """Carries out approved plans, a step at a time. Only the user decides what happens next."""
    undo: Undo
    sandbox: Sandbox | None
    """None if commands can't run here."""
    _models: ModelRouter
    _tools: ToolRegistry
    _permissions: PermissionManager

    @property
    def tools(self) -> Sequence[tuple[ToolDefinition, PermissionRule]]:
        """Each tool, and what the user's config says about it."""
        definitions = [tool.definition for tool in self._tools.all]
        return [(d, self._permissions.configured_rule(d)) for d in definitions]

    async def list_models(self, provider: str) -> Sequence[str]:
        """The models a provider offers. Raises `ProviderError`."""
        return await self._models.list_models(provider)

    async def capabilities(self, model: ModelRef) -> ModelCapabilities:
        """What a model supports. Raises `ProviderError`."""
        return await self._models.capabilities(model.provider, model.model)


async def try_provider(
    config: Config, provider: str, *, key: SecretStr | None = None
) -> Sequence[str]:
    """The models a provider offers, using `key` if given, which needn't be saved yet.

    Needs no database or sandbox. Raises `ProviderError`.
    """
    keys = load_api_keys(config)
    if key is not None and (name := key_names(config).get(provider)):
        keys = keys | {name: key}
    remember_secrets(key.get_secret_value() for key in keys.values())
    async with create_router(config, keys) as router:
        return await router.list_models(provider)


@asynccontextmanager
async def open_engine(config: Config, origin: TaskOrigin) -> AsyncGenerator[Engine, None]:
    """Start an engine, and stop it at the end.

    Raises `ConfigError` or `StorageError` if it can't start.
    """
    permissions = PermissionManager(config.permissions)
    share_sensitive = (
        permissions.permission_rule(Permission.FILESYSTEM_SENSITIVE) is PermissionRule.ALLOW
    )
    sandbox = await Sandbox.detect(
        config.sandbox.programs,
        share_git=config.sandbox.share_git,
        share_sensitive=share_sensitive,
    )
    keys = load_api_keys(config)
    remember_secrets(key.get_secret_value() for key in keys.values())
    async with (
        create_router(config, keys) as models,
        await Database.open() as database,
    ):
        approvals = await InstructionApprovals.load(database)
        sessions = SessionStore(database, origin)
        memory = MemoryStore(database)
        plans = PlanStore(database)
        steps = StepStore(database)
        tools = create_tools(sandbox, memory, plans, steps)
        audit = AuditLog(database)
        checkpoints = Checkpoints(
            database,
            config.checkpoints,
            share_sensitive=share_sensitive,
            keep=keep_plan_steps(steps),
        )
        executor = ExecutionManager(
            registry=tools, permissions=permissions, audit=audit, checkpoints=checkpoints
        )
        async with AgentRuntime(
            models=models,
            tools=executor,
            origin=origin,
            sessions=sessions,
            is_approved=approvals.is_approved,
            memory=memory,
        ) as runtime:
            undo = Undo(
                checkpoints=checkpoints,
                permissions=permissions,
                audit=audit,
                origin=origin,
                guard=plan_guard(steps),
            )
            yield Engine(
                config=config,
                runtime=runtime,
                sessions=sessions,
                approvals=approvals,
                memory=memory,
                plans=plans,
                runs=PlanRunner(
                    runtime=runtime,
                    plans=plans,
                    steps=steps,
                    checkpoints=checkpoints,
                    sandbox=sandbox,
                    restorer=undo,
                ),
                undo=undo,
                sandbox=sandbox,
                _models=models,
                _tools=tools,
                _permissions=permissions,
            )
