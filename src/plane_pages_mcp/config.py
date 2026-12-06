"""Runtime configuration, loaded from environment variables.

See README §Configuration for the full table. Nothing here reads page content;
secrets (DATABASE_URL, PLANE_API_KEY, GITHUB_CLIENT_SECRET, JWT_SIGNING_KEY,
STORAGE_ENCRYPTION_KEY) are never logged.

Two independent subsystems, each with its own capability flag:
  * pages  (DB + live converter) — needs DATABASE_URL (+ SERVICE_USER_ID to write).
  * rest   (public REST API)      — needs PLANE_BASE_URL + PLANE_API_KEY.
The server starts if at least one is configured.

Auth (http transport only) has two independent modes; at least one is required:
  * GitHub OAuth (people): FastMCP's GitHubProvider, gated by an allowlist of
    GitHub logins. On when any GitHub OAuth variable is set, or when no
    service token is configured (the behaviour before service tokens existed).
  * Service tokens (programs): one SERVICE_TOKEN_<NAME> variable per token
    (service_tokens.py). On when at least one is set.
A mode that is on must be complete: the server fails fast at startup if a
required variable is missing, because a public server must not come up
half-armed. Service tokens alone need no GitHub or Redis OAuth settings.
stdio transport is auth-free (on-box use) and ignores all of this.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from .service_tokens import ServiceToken, ServiceTokenConfigError, load_service_tokens

# Setting any of these means "GitHub sign-in is wanted", which then requires
# the complete set (see _require_github_oauth_config). REDIS_URL and
# PUBLIC_BASE_URL are deliberately not in this list: Redis also serves the
# open-page check, and neither on its own shows an intent to use GitHub.
_GITHUB_OAUTH_INTENT_VARS = (
    "GITHUB_CLIENT_ID",
    "GITHUB_CLIENT_SECRET",
    "ALLOWED_GITHUB_LOGINS",
    "JWT_SIGNING_KEY",
    "STORAGE_ENCRYPTION_KEY",
)


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or malformed."""


def _require(name: str) -> str:
    val = os.environ.get(name)
    if not val:
        raise ConfigError(f"required environment variable {name} is not set")
    return val


@dataclass(frozen=True)
class Config:
    # pages subsystem (all optional at the config layer; gated by pages_enabled)
    database_url: str | None
    live_convert_url: str
    service_user_id: str | None
    web_url: str
    # rest subsystem
    plane_base_url: str | None
    plane_api_key: str | None
    # Email of the person create_project adds as project Admin when no lead
    # is given (otherwise only the service user would be a member).
    default_project_lead: str | None
    # auth (http transport only)
    github_client_id: str | None
    github_client_secret: str | None
    public_base_url: str | None
    allowed_github_logins: frozenset[str]
    jwt_signing_key: str | None
    storage_encryption_key: str | None
    redis_url: str | None
    # Plane's Redis, used to ask the live server whether a page is open
    # (presence.py). Defaults to redis_url: pub/sub ignores the DB number.
    live_redis_url: str | None
    token_expiry_seconds: int
    # True when GitHub sign-in is wanted (decided in from_env, see the module
    # docstring). Only meaningful on the http transport.
    github_oauth_requested: bool
    # Service tokens for machine clients (hashes only, never the tokens).
    service_tokens: tuple[ServiceToken, ...]
    # shared
    workspace_slug: str | None  # a DEFAULT, not a fixture
    transport: str  # "http" | "stdio"
    host: str
    port: int
    mcp_path: str
    log_level: str

    @property
    def pages_enabled(self) -> bool:
        return bool(self.database_url)

    @property
    def rest_enabled(self) -> bool:
        return bool(self.plane_base_url and self.plane_api_key)

    @property
    def auth_enabled(self) -> bool:
        """Auth is active only on the http transport (stdio is auth-free)."""
        return self.transport == "http"

    @property
    def github_auth_enabled(self) -> bool:
        """People can sign in through GitHub OAuth."""
        return self.auth_enabled and self.github_oauth_requested

    @property
    def service_token_auth_enabled(self) -> bool:
        """Programs can authenticate with a service token."""
        return self.auth_enabled and bool(self.service_tokens)

    @property
    def auth_modes(self) -> tuple[str, ...]:
        """Names of the active auth modes, for the startup log and ``verify``."""
        modes = []
        if self.github_auth_enabled:
            modes.append("github-oauth")
        if self.service_token_auth_enabled:
            modes.append("service-tokens")
        return tuple(modes)

    @classmethod
    def from_env(cls) -> "Config":
        transport = os.environ.get("MCP_TRANSPORT", "http").strip().lower()
        if transport not in ("http", "stdio"):
            raise ConfigError(
                f"MCP_TRANSPORT must be 'http' or 'stdio', got {transport!r}"
            )

        database_url = os.environ.get("DATABASE_URL") or None
        service_user_id = os.environ.get("SERVICE_USER_ID") or None
        plane_base_url = os.environ.get("PLANE_BASE_URL")
        plane_base_url = plane_base_url.rstrip("/") if plane_base_url else None
        plane_api_key = os.environ.get("PLANE_API_KEY") or None

        public_base_url = os.environ.get("PUBLIC_BASE_URL")
        public_base_url = public_base_url.rstrip("/") if public_base_url else None
        logins = frozenset(
            s.strip()
            for s in os.environ.get("ALLOWED_GITHUB_LOGINS", "").split(",")
            if s.strip()
        )

        try:
            service_tokens = load_service_tokens(os.environ)
        except ServiceTokenConfigError as exc:
            raise ConfigError(str(exc)) from exc
        # GitHub sign-in is wanted when any of its variables is set. With no
        # service token either, it is the only possible mode, so it is
        # required as before and the error names what is missing.
        github_oauth_requested = (
            any(os.environ.get(name) for name in _GITHUB_OAUTH_INTENT_VARS)
            or not service_tokens
        )

        cfg = cls(
            database_url=database_url,
            live_convert_url=os.environ.get(
                "LIVE_CONVERT_URL",
                "http://live:3000/live/convert-document/",
            ),
            service_user_id=service_user_id,
            web_url=os.environ.get("PLANE_WEB_URL", "http://localhost").rstrip("/"),
            plane_base_url=plane_base_url,
            plane_api_key=plane_api_key,
            default_project_lead=(os.environ.get("DEFAULT_PROJECT_LEAD") or "").strip() or None,
            github_client_id=os.environ.get("GITHUB_CLIENT_ID") or None,
            github_client_secret=os.environ.get("GITHUB_CLIENT_SECRET") or None,
            public_base_url=public_base_url,
            allowed_github_logins=logins,
            jwt_signing_key=os.environ.get("JWT_SIGNING_KEY") or None,
            storage_encryption_key=os.environ.get("STORAGE_ENCRYPTION_KEY") or None,
            redis_url=os.environ.get("REDIS_URL") or None,
            live_redis_url=(
                os.environ.get("PLANE_LIVE_REDIS_URL") or os.environ.get("REDIS_URL") or None
            ),
            token_expiry_seconds=int(os.environ.get("TOKEN_EXPIRY_SECONDS", "604800")),
            github_oauth_requested=github_oauth_requested,
            service_tokens=service_tokens,
            workspace_slug=os.environ.get("WORKSPACE_SLUG") or None,
            transport=transport,
            host=os.environ.get("MCP_HOST", "0.0.0.0"),
            port=int(os.environ.get("MCP_PORT", "8300")),
            mcp_path=os.environ.get("MCP_PATH", "/mcp"),
            log_level=os.environ.get("LOG_LEVEL", "INFO").strip().upper(),
        )

        if not cfg.pages_enabled and not cfg.rest_enabled:
            raise ConfigError(
                "nothing to serve: set DATABASE_URL (pages) and/or "
                "PLANE_BASE_URL + PLANE_API_KEY (work items)"
            )
        if cfg.pages_enabled and not cfg.service_user_id:
            raise ConfigError(
                "SERVICE_USER_ID is required when DATABASE_URL is set "
                "(it owns tool-created pages)"
            )

        if transport == "http" and cfg.github_oauth_requested:
            cfg._require_github_oauth_config()
        return cfg

    def _require_github_oauth_config(self) -> None:
        """Fail fast if GitHub sign-in is wanted but any requirement is missing."""
        missing = [
            name
            for name, val in {
                "GITHUB_CLIENT_ID": self.github_client_id,
                "GITHUB_CLIENT_SECRET": self.github_client_secret,
                "PUBLIC_BASE_URL": self.public_base_url,
                "JWT_SIGNING_KEY": self.jwt_signing_key,
                "REDIS_URL": self.redis_url,
                "STORAGE_ENCRYPTION_KEY": self.storage_encryption_key,
            }.items()
            if not val
        ]
        if not self.allowed_github_logins:
            missing.append("ALLOWED_GITHUB_LOGINS")
        if missing:
            raise ConfigError(
                "http transport uses GitHub OAuth and is missing required "
                f"configuration: {', '.join(sorted(missing))}. "
                "(Use MCP_TRANSPORT=stdio for auth-free on-box access, or "
                "configure only SERVICE_TOKEN_<NAME> variables, and none of the "
                "GitHub OAuth ones, for a server that accepts service tokens only.)"
            )
        if self.jwt_signing_key and len(self.jwt_signing_key) < 12:
            raise ConfigError("JWT_SIGNING_KEY must be at least 12 characters")
