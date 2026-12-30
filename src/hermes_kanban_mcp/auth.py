"""Optional NPM-style bearer auth for the MCP endpoint.

When ``HERMES_KANBAN_MCP_ACCESS_TOKEN`` is set (>= 32 characters) the HTTP
transports require ``Authorization: Bearer <token>`` on every MCP request
(including ``initialize``), matched in constant time by the SDK's bearer
middleware against :class:`StaticTokenVerifier`. The verified credential maps
to one stable server-configured principal (``bearer:kanban-mcp``), which the
native events extension binds as the subscribe/refresh/unsubscribe owner with
no additive credential parameter.

Unset, the server stays byte-identical to the trusted-LAN default: no
verifier, anonymous tool surface, and the operator
``HERMES_KANBAN_EVENTS_CREDENTIALS`` route unchanged. The token is never
logged; no forwarded-header identity is trusted; malformed configuration
fails fast at startup (npm-mcp pattern).
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Optional

from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings

#: npm-mcp pattern: a dedicated long-lived bearer token, minimum length checked at startup.
MIN_TOKEN_LENGTH = 32
#: The single service principal's stable client_id bound by this verifier.
PRINCIPAL_CLIENT_ID = "bearer:kanban-mcp"
#: Fallback public endpoint URL for the protected-resource metadata when neither
#: ``HERMES_KANBAN_MCP_PUBLIC_URL`` nor a --host/--port derivation is available.
DEFAULT_PUBLIC_URL = "http://127.0.0.1:8000"


class StaticTokenVerifier:
    """SDK ``TokenVerifier`` protocol for one server-configured bearer token.

    ``secrets.compare_digest`` match over UTF-8 bytes (a non-ASCII presented
    token is a mismatch, never a ``TypeError``); anything else (missing, wrong,
    near match) returns ``None`` so the SDK middleware answers a structured
    401. The presented token is never logged.
    """

    def __init__(self, token: str) -> None:
        self._token = token

    async def verify_token(self, token: str) -> Optional[AccessToken]:
        if not token or not secrets.compare_digest(token.encode("utf-8"),
                                                  self._token.encode("utf-8")):
            return None
        return AccessToken(token=token, client_id=PRINCIPAL_CLIENT_ID, scopes=[])


@dataclass(frozen=True)
class McpAuthConfig:
    """Parsed ``HERMES_KANBAN_MCP_ACCESS_TOKEN`` configuration, fail-fast validated."""

    enabled: bool
    token: str = ""
    public_url: Optional[str] = None

    @classmethod
    def from_env(cls, env: dict, *,
                 default_public_url: Optional[str] = None) -> "McpAuthConfig":
        token = (env.get("HERMES_KANBAN_MCP_ACCESS_TOKEN") or "").strip()
        if not token:
            return cls(enabled=False)
        if len(token) < MIN_TOKEN_LENGTH:
            raise ValueError(
                "HERMES_KANBAN_MCP_ACCESS_TOKEN must be at least "
                f"{MIN_TOKEN_LENGTH} characters "
                "(generate with: openssl rand -hex 32)"
            )
        public_url = (env.get("HERMES_KANBAN_MCP_PUBLIC_URL") or "").strip() or default_public_url
        return cls(enabled=True, token=token, public_url=public_url)


def auth_settings_for(public_url: Optional[str]) -> AuthSettings:
    """Resource-server auth settings for the static verifier (no OAuth provider routes).

    ``validate_token_resource=False`` is set explicitly: the verifier owns the
    token check itself, and leaving it unset warns (3.0 defaults it to True).
    """
    url = public_url or DEFAULT_PUBLIC_URL
    return AuthSettings(issuer_url=url, resource_server_url=url, validate_token_resource=False)
