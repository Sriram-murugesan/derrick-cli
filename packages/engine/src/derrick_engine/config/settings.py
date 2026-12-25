"""The shape of the config file."""

from enum import StrEnum
from ipaddress import ip_address
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import AfterValidator, Field, model_validator

from derrick_engine.contracts import Contract, ModelRef, NonEmptyStr, Permission


def is_loopback(url: str) -> bool:
    """Whether a URL points to this machine."""
    host = urlsplit(url).hostname or ""
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def _check_base_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("must be an http or https URL")
    if parts.username is not None or parts.password is not None:
        raise ValueError("must not contain a username or password")
    if parts.query or parts.fragment:
        raise ValueError("must not contain a query or fragment")
    return url.rstrip("/")


BaseUrl = Annotated[str, AfterValidator(_check_base_url)]
EnvVarName = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]


class TimeoutSettings(Contract):
    connect_seconds: float = Field(default=10, gt=0)
    read_seconds: float = Field(default=300, gt=0)
    """The longest silence allowed. Local models can be slow to load."""


class RetrySettings(Contract):
    max_attempts: int = Field(default=5, ge=1, le=10)
    base_delay_seconds: float = Field(default=0.5, ge=0)
    max_delay_seconds: float = Field(default=60, ge=0)
    """If a provider asks for a longer wait than this, the request fails instead."""
    max_rate_limit_wait_seconds: float = Field(default=300, ge=0)
    """How long one call may spend waiting for rate limits that say when they end, such as
    a limit per minute. Those waits don't use up attempts."""


class CapabilityOverrides(Contract):
    """Corrects what Derrick detected about a model. None keeps the detected value."""

    tool_calling: bool | None = None
    structured_output: bool | None = None
    context_window: int | None = Field(default=None, gt=0)
    max_output_tokens: int | None = Field(default=None, gt=0)


class _ProviderSettings(Contract):
    timeouts: TimeoutSettings = TimeoutSettings()
    models: dict[str, CapabilityOverrides] = Field(default_factory=dict)


class OllamaSettings(_ProviderSettings):
    type: Literal["ollama"] = "ollama"
    base_url: BaseUrl = "http://localhost:11434"
    context_window: int = Field(default=8192, gt=0)
    """Tokens of context to allocate. More needs more memory."""


class _KeyedSettings(_ProviderSettings):
    base_url: BaseUrl
    api_key_env: EnvVarName | None
    """The environment variable holding the API key. Never the key itself."""

    @model_validator(mode="after")
    def _key_is_not_sent_unencrypted(self) -> Self:
        encrypted = urlsplit(self.base_url).scheme == "https"
        if self.api_key_env and not encrypted and not is_loopback(self.base_url):
            raise ValueError("base_url must use https, because an API key is sent to it")
        return self


class OpenAICompatibleSettings(_KeyedSettings):
    """Any other server with an OpenAI-style API, such as LM Studio or vLLM."""

    type: Literal["openai_compatible"] = "openai_compatible"
    api_key_env: EnvVarName | None = None


class OpenRouterSettings(_KeyedSettings):
    type: Literal["openrouter"] = "openrouter"
    base_url: BaseUrl = "https://openrouter.ai/api/v1"
    api_key_env: EnvVarName | None = "OPENROUTER_API_KEY"


class GroqSettings(_KeyedSettings):
    type: Literal["groq"] = "groq"
    base_url: BaseUrl = "https://api.groq.com/openai/v1"
    api_key_env: EnvVarName | None = "GROQ_API_KEY"


type ProviderSettings = Annotated[
    OllamaSettings | OpenAICompatibleSettings | OpenRouterSettings | GroqSettings,
    Field(discriminator="type"),
]


class PermissionRule(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


def _default_permissions() -> dict[Permission, PermissionRule]:
    rules = dict.fromkeys(Permission, PermissionRule.ASK)
    # Saving a proposed plan, or saying how a step went, changes nothing and allows nothing.
    return rules | {
        Permission.FILESYSTEM_READ: PermissionRule.ALLOW,
        Permission.PLAN_PROPOSE: PermissionRule.ALLOW,
        Permission.PLAN_REPORT: PermissionRule.ALLOW,
    }


class SandboxSettings(Contract):
    programs: tuple[Path, ...] = ()
    """Directories of programs that commands may use, besides the system's and well-known tools."""
    share_git: bool = False
    """Let commands read `.git`. Its history can hold secrets, even ones that were removed."""


class CheckpointSettings(Contract):
    """Commands in a project bigger than this can't be undone, so always need permission."""

    max_megabytes: int = Field(default=500, gt=0)
    max_files: int = Field(default=50_000, gt=0)


def _default_providers() -> dict[str, Any]:
    return {
        "ollama": OllamaSettings(),
        "openrouter": OpenRouterSettings(),
        "groq": GroqSettings(),
    }


class Config(Contract):
    default_model: ModelRef | None = None
    providers: dict[NonEmptyStr, ProviderSettings] = Field(default_factory=_default_providers)
    """Added to the built-in providers, replacing any of the same name."""
    retry: RetrySettings = RetrySettings()
    permissions: dict[Permission, PermissionRule] = Field(default_factory=_default_permissions)
    """Added to the defaults: reading files is allowed, and anything else asks."""
    sandbox: SandboxSettings = SandboxSettings()
    checkpoints: CheckpointSettings = CheckpointSettings()

    @model_validator(mode="after")
    def _keep_default_permissions(self) -> Self:
        for permission, rule in _default_permissions().items():
            self.permissions.setdefault(permission, rule)
        return self

    @model_validator(mode="before")
    @classmethod
    def _keep_built_in_providers(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get("providers"), dict):
            return data | {"providers": _default_providers() | data["providers"]}
        return data

    @model_validator(mode="after")
    def _default_provider_exists(self) -> Self:
        if self.default_model and self.default_model.provider not in self.providers:
            raise ValueError("default_model names a provider that is not configured")
        return self
