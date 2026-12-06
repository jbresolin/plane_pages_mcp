"""Service tokens: static bearer tokens for machine clients (e.g. Bajabot).

People sign in through GitHub OAuth (auth.py). A program cannot click through
a login page, so it presents a long random token instead. This module holds
everything about those tokens except the decision of what a token may do
(authorization.py):

  * the configuration format and its parser;
  * minting a new token (``plane-pages-mcp token new NAME``);
  * recognising a presented token, in constant time;
  * the FastMCP verifier that turns a recognised token into an access token.

Configuration: one environment variable per token, named
``SERVICE_TOKEN_<NAME>``, holding three ``:``-separated parts::

    SERVICE_TOKEN_BAJABOT=sha256:<64 hex digits>:workspaces=baja-sul:tools=read-only,add_comment

(``:`` and ``,`` were chosen because neither needs quoting in a shell, an env
file or a compose file.)

Only the SHA-256 hash of the token is ever configured or kept in memory. The
token itself is shown once, when it is minted, and exists nowhere on the
server after that. A plain (unsalted, single-round) hash is enough here
because the token is 256 bits of randomness, not a human-chosen password:
there is nothing to guess.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass

from fastmcp.server.auth import AccessToken, TokenVerifier

from .tool_policy import READ_ONLY_TOOL_NAMES, TOOL_POLICIES

ENV_PREFIX = "SERVICE_TOKEN_"

# Every minted token starts with this, so a leaked one is recognisable in a
# log or a secret scanner.
TOKEN_PREFIX = "ppm_"

HASH_PREFIX = "sha256:"

# The convenience value for "every tool that only reads".
READ_ONLY_KEYWORD = "read-only"

# Claims the verifier puts on the access token. The authorisation layer reads
# these to tell a service caller from a GitHub caller.
CLAIM_CALLER_KIND = "caller_kind"
CLAIM_TOKEN_NAME = "service_token_name"
CALLER_KIND_SERVICE = "service"

_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_]{0,62}$")
_HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
# Plane workspace slugs: letters, digits, "-" and "_".
_WORKSPACE_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")


class ServiceTokenConfigError(ValueError):
    """A SERVICE_TOKEN_* variable is malformed. The message never includes its value."""


@dataclass(frozen=True)
class ServiceToken:
    """One configured service token: who it is and what it may do."""

    name: str
    token_hash: str  # lowercase hex SHA-256 of the token
    workspaces: frozenset[str]  # workspace slugs this token may touch
    tools: frozenset[str]  # tool names this token may list and call

    def may_use_tool(self, tool_name: str) -> bool:
        return tool_name in self.tools

    def may_touch_workspace(self, workspace_slug: str) -> bool:
        return workspace_slug in self.workspaces


# --- minting ------------------------------------------------------------


def hash_token(token: str) -> str:
    """The lowercase hex SHA-256 of a token: the only form that is stored."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_token() -> str:
    """A fresh random token: the prefix plus 256 bits from the OS random source."""
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def normalise_token_name(name: str) -> str:
    """Lowercase a token name and check it can be an environment-variable suffix."""
    cleaned = (name or "").strip().lower()
    if not _NAME_PATTERN.match(cleaned):
        raise ServiceTokenConfigError(
            f"token name {name!r} is not valid: use letters, digits and '_' "
            "(it becomes the end of an environment variable name)"
        )
    return cleaned


def configuration_line(name: str, token: str, workspaces: list[str], tools: list[str]) -> str:
    """The ``SERVICE_TOKEN_<NAME>=...`` line for a token. Holds the hash, not the token."""
    return (
        f"{ENV_PREFIX}{normalise_token_name(name).upper()}="
        f"{HASH_PREFIX}{hash_token(token)}"
        f":workspaces={','.join(workspaces)}"
        f":tools={','.join(tools)}"
    )


# --- parsing configuration ----------------------------------------------


def _split_list(text: str) -> list[str]:
    return [part.strip() for part in text.split(",") if part.strip()]


def _expand_tools(variable: str, requested: list[str]) -> frozenset[str]:
    """Turn the ``tools=`` list into tool names, expanding ``read-only``."""
    tools: set[str] = set()
    for entry in requested:
        if entry == READ_ONLY_KEYWORD:
            tools.update(READ_ONLY_TOOL_NAMES)
        elif entry in TOOL_POLICIES:
            tools.add(entry)
        else:
            # A typo here would otherwise silently grant less (or, read the
            # other way round, hide that a tool was renamed), so refuse to start.
            raise ServiceTokenConfigError(
                f"{variable}: unknown tool {entry!r} in tools=. Use tool names from "
                f"docs/tool-contract.md, or {READ_ONLY_KEYWORD!r} for every read-only tool"
            )
    return frozenset(tools)


def parse_service_token(variable: str, value: str) -> ServiceToken:
    """Parse one ``SERVICE_TOKEN_<NAME>`` variable. Errors never echo the value."""
    name = normalise_token_name(variable[len(ENV_PREFIX):])
    if not value.strip().startswith(HASH_PREFIX):
        raise ServiceTokenConfigError(
            f"{variable}: must start with '{HASH_PREFIX}<hash>'. Configure the hash "
            "printed by 'plane-pages-mcp token new', never the token itself"
        )
    # parts[0] is the hash; the rest are the "key=value" fields.
    parts = [part.strip() for part in value.strip()[len(HASH_PREFIX):].split(":")]
    token_hash = parts[0].lower()
    if not _HASH_PATTERN.match(token_hash):
        raise ServiceTokenConfigError(
            f"{variable}: the hash must be 64 hexadecimal digits (a SHA-256)"
        )

    fields: dict[str, str] = {}
    for part in parts[1:]:
        key, separator, field_value = part.partition("=")
        key = key.strip()
        if not separator or key not in ("workspaces", "tools") or key in fields:
            raise ServiceTokenConfigError(
                f"{variable}: expected exactly one 'workspaces=...' and one 'tools=...' "
                f"after the hash, separated by ':' (problem near {key!r})"
            )
        fields[key] = field_value

    workspaces = _split_list(fields.get("workspaces", ""))
    if not workspaces:
        raise ServiceTokenConfigError(
            f"{variable}: workspaces= must list at least one workspace slug "
            "(there is no 'all workspaces' value)"
        )
    for slug in workspaces:
        if not _WORKSPACE_PATTERN.match(slug):
            raise ServiceTokenConfigError(
                f"{variable}: {slug!r} is not a workspace slug (replace the placeholder "
                "with a real slug such as 'baja-sul')"
            )

    requested_tools = _split_list(fields.get("tools", ""))
    if not requested_tools:
        raise ServiceTokenConfigError(
            f"{variable}: tools= must list tool names and/or {READ_ONLY_KEYWORD!r}"
        )
    return ServiceToken(
        name=name,
        token_hash=token_hash,
        workspaces=frozenset(workspaces),
        tools=_expand_tools(variable, requested_tools),
    )


def load_service_tokens(environ: Mapping[str, str]) -> tuple[ServiceToken, ...]:
    """Every ``SERVICE_TOKEN_*`` variable in ``environ``, parsed, sorted by name."""
    tokens: list[ServiceToken] = []
    for variable in sorted(environ):
        if not variable.startswith(ENV_PREFIX) or not environ[variable].strip():
            continue
        tokens.append(parse_service_token(variable, environ[variable]))

    seen_hashes: dict[str, str] = {}
    for token in tokens:
        if token.token_hash in seen_hashes:
            raise ServiceTokenConfigError(
                f"service tokens {seen_hashes[token.token_hash]!r} and {token.name!r} have "
                "the same hash; mint a separate token for each client"
            )
        seen_hashes[token.token_hash] = token.name
    return tuple(tokens)


# --- recognising a presented token --------------------------------------


class ServiceTokenRegistry:
    """The configured tokens, looked up by presented token or by name."""

    def __init__(self, tokens: tuple[ServiceToken, ...]) -> None:
        self._tokens = tokens
        self._by_name = {token.name: token for token in tokens}

    def __len__(self) -> int:
        return len(self._tokens)

    def by_name(self, name: str) -> ServiceToken | None:
        return self._by_name.get(name)

    def match(self, presented_token: str) -> ServiceToken | None:
        """The configured token whose hash equals the presented token's hash.

        Constant time on purpose: every configured hash is compared with
        ``hmac.compare_digest`` and the loop never stops early, so how long
        this takes says nothing about which token (if any) came close.
        """
        if not isinstance(presented_token, str) or not presented_token:
            return None
        presented_hash = hash_token(presented_token).encode("ascii")
        matched: ServiceToken | None = None
        for token in self._tokens:
            if hmac.compare_digest(presented_hash, token.token_hash.encode("ascii")):
                matched = token
        return matched


class ServiceTokenVerifier(TokenVerifier):
    """FastMCP token verifier: a bearer token that matches a configured hash.

    It only establishes *which* token was presented. What that token may do
    is decided on every request by authorization.py, from the configuration,
    not from anything stored in the access token.
    """

    def __init__(self, registry: ServiceTokenRegistry) -> None:
        super().__init__()
        self._registry = registry

    async def verify_token(self, token: str) -> AccessToken | None:
        matched = self._registry.match(token)
        if matched is None:
            return None
        return AccessToken(
            # Deliberately not the presented token: nothing downstream needs
            # it, so it is not kept where a log or an error could expose it.
            token=f"service-token:{matched.name}",
            client_id=f"service-token:{matched.name}",
            scopes=[],
            expires_at=None,
            claims={
                CLAIM_CALLER_KIND: CALLER_KIND_SERVICE,
                CLAIM_TOKEN_NAME: matched.name,
            },
        )
