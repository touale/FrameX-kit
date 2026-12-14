import sys
from enum import StrEnum
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    PyprojectTomlConfigSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)


class StrictConfigModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LogConfig(StrictConfigModel):
    simple_log: bool = True
    ignored_prefixes: tuple[str, ...] = (
        "Started executing request to method",
        "CALL register_route",
        "CALL /api/v1",
        "Initialized DeploymentHandle",
        "Finished initializing replica",
        "Got updated replicas for",
        "Started <ray.serve._private.router.SharedRouterLongPollClient object",
    )
    ignored_contains: tuple[str, ...] = ("GET /ping", "GET /health")


class SentryConfig(StrictConfigModel):
    enable: bool = False
    dsn: str = ""
    env: str = ""  # local, prod, dev
    debug: bool = False
    ignore_errors: list[str] = Field(default_factory=list)
    lifecycle: Literal["manual", "trace"] = "manual"
    enable_logs: bool = False


class Engine(StrEnum):
    SINGLE = "single"
    EXEC = "exec"
    FORKSERVER = "forkserver"
    RAY = "ray"


class ServerConfig(StrictConfigModel):
    model_config = ConfigDict(validate_assignment=True)

    host: str = "127.0.0.1"
    port: int = 8080
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8260
    engine: Engine = Engine.SINGLE
    plugin_startup_timeout: float = Field(default=60, gt=0, allow_inf_nan=False)
    enable_proxy: bool = False
    legal_proxy_code: list[int] = Field(default_factory=lambda: [200])
    num_cpus: int = -1
    excluded_log_paths: list[str] = Field(default_factory=list)
    ingress_config: dict[str, Any] = Field(default_factory=dict)
    reversion: str = ""

    @model_validator(mode="before")
    @classmethod
    def reject_legacy_engine_options(cls, data: Any) -> Any:
        if isinstance(data, dict) and ("use_ray" in data or "local_process_start_method" in data):
            raise ValueError(
                f"Replace use_ray and local_process_start_method with server.engine ({', '.join(Engine)})"
            )
        return data

    @field_validator("engine")
    @classmethod
    def validate_engine(cls, engine: Engine) -> Engine:
        if engine is Engine.FORKSERVER and sys.platform != "linux":
            raise ValueError(f"engine={engine.value!r} requires Linux")
        return engine


class CacheConfig(StrictConfigModel):
    enabled: bool = False
    mode: Literal["memory", "file"] = "memory"
    ttl: int = 60
    max_size: int = Field(default=1000, gt=0)
    file_dir: str = ".framex/cache"

    @field_validator("ttl")
    @classmethod
    def validate_ttl(cls, ttl: int) -> int:
        if ttl != -1 and ttl <= 0:
            raise ValueError("cache ttl must be -1 or a positive integer")
        return ttl


class TestConfig(StrictConfigModel):
    disable_record_request: bool = False
    silent: bool = False


class OauthConfig(StrictConfigModel):
    provider: str = ""
    client_id: str = ""
    client_secret: str = ""
    authorization_url: str = ""
    redirect_uri: str = ""
    base_url: str = ""

    token_url: str = ""
    user_info_url: str = ""
    app_url: str = ""

    jwt_secret: str
    jwt_algorithm: str = "HS256"

    @field_validator("jwt_secret")
    @classmethod
    def validate_jwt_secret(cls, jwt_secret: str) -> str:
        if not jwt_secret.strip() or len(jwt_secret.encode("utf-8")) < 32:
            raise ValueError("auth.oauth.jwt_secret must contain at least 32 UTF-8 bytes")
        return jwt_secret

    @property
    def call_back_url(self) -> str:
        return f"{self.app_url}{self.redirect_uri}"

    @property
    def use_secure_cookie(self) -> bool:
        return urlsplit(self.app_url).scheme.lower() == "https"

    def model_post_init(self, context: Any) -> None:
        super().model_post_init(context)
        if not self.authorization_url:
            self.authorization_url = f"{self.base_url}/oauth/authorize"
        if not self.token_url:
            self.token_url = f"{self.base_url}/oauth/token"
        if not self.user_info_url:
            self.user_info_url = f"{self.base_url}/api/v4/user"


class RepositoryProviderAuthConfig(StrictConfigModel):
    token: str = ""
    token_header: str = "Authorization"  # noqa
    token_scheme: str = "Bearer"  # noqa

    def build_headers(self) -> dict[str, str]:
        if not self.token:
            return {}
        if self.token_scheme:
            return {self.token_header: f"{self.token_scheme} {self.token}"}
        return {self.token_header: self.token}


class GitLabRepositoryAuthEndpointConfig(RepositoryProviderAuthConfig):
    host: str
    path_prefix: str = ""
    token_header: str = "PRIVATE-TOKEN"  # noqa
    token_scheme: str = ""

    def matches(self, host: str, path: str) -> bool:
        normalized_prefix = self.normalized_path_prefix
        if self.host.lower() != host.lower():
            return False
        if not normalized_prefix:
            return True
        return path == normalized_prefix or path.startswith(f"{normalized_prefix}/")

    @property
    def normalized_path_prefix(self) -> str:
        if not self.path_prefix:
            return ""
        return self.path_prefix if self.path_prefix.startswith("/") else f"/{self.path_prefix}"


class GitLabRepositoryAuthConfig(RepositoryProviderAuthConfig):
    token_header: str = "PRIVATE-TOKEN"  # noqa
    token_scheme: str = ""
    endpoints: list[GitLabRepositoryAuthEndpointConfig] = Field(default_factory=list)

    def configured_hosts(self) -> set[str]:
        return {endpoint.host.lower() for endpoint in self.endpoints}

    def build_headers_for_url(self, host: str, path: str) -> dict[str, str]:
        if endpoint := self.resolve_endpoint(host, path):
            return endpoint.build_headers()
        return self.build_headers()

    def resolve_endpoint(self, host: str, path: str) -> GitLabRepositoryAuthEndpointConfig | None:
        matches = [endpoint for endpoint in self.endpoints if endpoint.matches(host, path)]
        if not matches:
            return None
        return max(matches, key=lambda endpoint: len(endpoint.normalized_path_prefix))


class RepositoryAuthConfig(StrictConfigModel):
    github: RepositoryProviderAuthConfig = Field(default_factory=RepositoryProviderAuthConfig)
    gitlab: GitLabRepositoryAuthConfig = Field(default_factory=GitLabRepositoryAuthConfig)


class RepositoryConfig(StrictConfigModel):
    auth: RepositoryAuthConfig = Field(default_factory=RepositoryAuthConfig)


class DocsActionButtonInputConfig(StrictConfigModel):
    name: str
    label: str
    placeholder: str = ""
    default: str = ""
    required: bool = False
    target: Literal["body", "query"] = "body"


class DocsActionButtonNoAuthConfig(StrictConfigModel):
    type: Literal["none"] = "none"


class DocsActionButtonOAuthAuthConfig(StrictConfigModel):
    type: Literal["oauth"] = "oauth"
    allowed_usernames: list[str] = Field(default_factory=lambda: ["*"])


class DocsActionButtonPasswordAuthConfig(StrictConfigModel):
    type: Literal["password"] = "password"
    password: str


DocsActionButtonAuthConfig = Annotated[
    DocsActionButtonNoAuthConfig | DocsActionButtonOAuthAuthConfig | DocsActionButtonPasswordAuthConfig,
    Field(discriminator="type"),
]


class DocsActionButtonConfig(StrictConfigModel):
    title: str
    variant: Literal["default", "primary", "success", "warning", "danger"] = "default"
    requires_confirmation: bool = False
    confirmation_message: str = ""
    url: str
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "LINK"] = "POST"
    timeout: float = Field(default=30.0, gt=0)
    headers: dict[str, str] = Field(default_factory=dict)
    query: dict[str, Any] = Field(default_factory=dict)
    body_type: Literal["json", "form"] = "json"
    body: dict[str, Any] = Field(default_factory=dict)
    inputs: list[DocsActionButtonInputConfig] = Field(default_factory=list)
    auth: DocsActionButtonAuthConfig = Field(default_factory=DocsActionButtonNoAuthConfig)
    response_open_url: str = ""

    @model_validator(mode="after")
    def validate_link_url(self) -> "DocsActionButtonConfig":
        if self.method == "LINK" and not self.url.startswith(("http://", "https://")):
            raise ValueError("Docs action button LINK url must start with http:// or https://")
        return self


class DocsConfig(StrictConfigModel):
    embedded_config_file_whitelist: list[str] = Field(default_factory=list)
    action_buttons: list[DocsActionButtonConfig] = Field(default_factory=list)


class AuthConfig(StrictConfigModel):
    oauth: OauthConfig | None = Field(default=None)
    rules: dict[str, list[str]] = Field(default_factory=dict)

    def _is_url_protected(self, url: str) -> bool:
        for rule in self.rules:
            if rule == url:
                return True
            if rule.endswith("/*") and url.startswith(rule[:-1]):
                return True
        return False

    def get_auth_keys(self, url: str) -> list[str] | None:
        if not self._is_url_protected(url):
            return None

        if url in self.rules:
            return self.rules[url]

        matched_keys = None
        matched_len = -1

        for rule, keys in self.rules.items():
            if not rule.endswith("/*"):
                continue

            prefix = rule[:-1]
            if url.startswith(prefix) and len(prefix) > matched_len:
                matched_keys = keys
                matched_len = len(prefix)

        return matched_keys


class Settings(BaseSettings):
    # Global config
    base_ingress_config: dict[str, Any] = Field(
        default_factory=lambda: {"max_ongoing_requests": 10, "health_check_period_s": 15, "health_check_timeout_s": 60}
    )

    server: ServerConfig = Field(default_factory=ServerConfig)
    log: LogConfig = Field(default_factory=LogConfig)

    # plugins config
    plugins: dict[str, Any] = Field(default_factory=dict)
    load_plugins: list[str] = Field(default_factory=list)
    load_builtin_plugins: list[str] = Field(default_factory=list)

    test: TestConfig = Field(default_factory=TestConfig)
    docs: DocsConfig = Field(default_factory=DocsConfig)
    sentry: SentryConfig = Field(default_factory=SentryConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    repository: RepositoryConfig = Field(default_factory=RepositoryConfig)
    cache: CacheConfig = Field(default_factory=CacheConfig)

    model_config = SettingsConfigDict(
        # `.env.prod` takes priority over `.env`
        env_file=(".env", ".env.prod"),
        env_nested_delimiter="__",
        case_sensitive=False,
        pyproject_toml_table_header=("tool", "framex"),
        toml_file="config.toml",
        extra="forbid",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            env_settings,
            dotenv_settings,
            TomlConfigSettingsSource(settings_cls),
            PyprojectTomlConfigSettingsSource(settings_cls),
            init_settings,
            file_secret_settings,
        )


settings = Settings()
