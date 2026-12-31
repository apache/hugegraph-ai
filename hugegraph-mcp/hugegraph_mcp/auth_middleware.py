# Licensed to the Apache Software Foundation (ASF) under one or more
# contributor license agreements.  See the NOTICE file distributed with
# this work for additional information regarding copyright ownership.
# The ASF licenses this file to You under the Apache License, Version 2.0
# (the "License"); you may not use this file except in compliance with
# the License.  You may obtain a copy of the License at
#     http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""HTTP Bearer authentication middleware and Actor context injection."""

from __future__ import annotations

import hmac
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from starlette.authentication import AuthCredentials
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from hugegraph_mcp.config import PUBLIC_PROBE_METHODS, PUBLIC_PROBE_PATHS
from hugegraph_mcp.runtime import (
    VerifiedClaims,
    actor_from_claims,
    reset_current_actor,
    reset_current_runtime,
    set_current_actor,
    set_current_runtime,
)
from hugegraph_mcp.stores.base import Actor

if TYPE_CHECKING:
    from hugegraph_mcp.runtime import RuntimeContainer

_PUBLIC_PROBE_ACTOR = Actor(
    issuer="probe",
    tenant="anonymous",
    subject="health-probe",
    scopes=frozenset(),
    is_anonymous=True,
)


def _resolve_route_path(scope: Scope) -> str:
    """Resolve the app-relative route path matching Starlette's routing semantics."""
    path = str(scope.get("path") or "")
    root_path = str(scope.get("root_path") or "")
    if not root_path or not path.startswith(root_path):
        return path
    if path == root_path:
        return ""
    if path[len(root_path)] == "/":
        return path[len(root_path) :]
    return path


@runtime_checkable
class BearerTokenVerifier(Protocol):
    async def verify(self, token: str) -> VerifiedClaims | None:
        """Verify a Bearer token and return trusted claims, or None if invalid."""
        ...


class StaticSecretBearerVerifier:
    """Constant-time shared-secret verifier bound to fixed server-side claims."""

    def __init__(
        self,
        expected_token: str,
        *,
        default_subject: str = "bearer-client",
        tenant: str = "default",
        scopes: frozenset[str] = frozenset({"mcp:read", "mcp:write"}),
    ) -> None:
        self._expected_token = expected_token
        self._claims = VerifiedClaims(
            issuer="static-bearer",
            tenant=tenant,
            subject=default_subject,
            scopes=scopes,
        )

    async def verify(self, token: str) -> VerifiedClaims | None:
        if hmac.compare_digest(token.encode("utf-8"), self._expected_token.encode("utf-8")):
            return self._claims
        return None


class ActorContextMiddleware:
    """Pure ASGI middleware extracting verified Bearer identity and binding Actor + MCP SDK auth context."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        require_auth: bool = True,
        verifier: BearerTokenVerifier | None = None,
        runtime_getter: Callable[[], RuntimeContainer | None] | None = None,
        allowed_tenants: Iterable[str] | None = None,
    ) -> None:
        self.app = app
        self._require_auth = require_auth
        self._verifier = verifier
        self._runtime_getter = runtime_getter
        self._allowed_tenants: frozenset[str] = (
            frozenset(t.strip() for t in allowed_tenants if t and t.strip()) if allowed_tenants else frozenset()
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        rt_token = None
        if self._runtime_getter is not None:
            rt = self._runtime_getter()
            if rt is not None:
                rt_token = set_current_runtime(rt)

        try:
            route_path = _resolve_route_path(scope)
            method = str(scope.get("method") or "").upper()
            if route_path in PUBLIC_PROBE_PATHS and method in PUBLIC_PROBE_METHODS:
                probe_actor_token = set_current_actor(_PUBLIC_PROBE_ACTOR)
                try:
                    await self.app(scope, receive, send)
                finally:
                    reset_current_actor(probe_actor_token)
                return

            auth_header = ""
            for raw_name, raw_value in scope.get("headers") or ():
                if raw_name.lower() == b"authorization":
                    auth_header = raw_value.decode("latin-1")
                    break

            token: str | None = None
            if auth_header.lower().startswith("bearer "):
                token = auth_header[7:].strip() or None

            claims: VerifiedClaims | None = None
            if token is not None and self._verifier is not None:
                claims = await self._verifier.verify(token)

            if self._require_auth and claims is None:
                message = "Missing Bearer token" if token is None else "Invalid or unverifiable Bearer token"
                response = JSONResponse(
                    {"error": "unauthorized", "message": message},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return

            actor = actor_from_claims(claims)
            if self._allowed_tenants and not actor.is_anonymous and actor.tenant not in self._allowed_tenants:
                response = JSONResponse(
                    {
                        "error": "forbidden",
                        "message": f"Tenant {actor.tenant!r} is not authorized for this server",
                    },
                    status_code=403,
                )
                await response(scope, receive, send)
                return

            actor_token = set_current_actor(actor)
            sdk_auth_token = None
            forwarded_scope: Scope = scope
            if claims is not None and not actor.is_anonymous:
                access_token = AccessToken(
                    token="",
                    client_id=actor.principal_key,
                    scopes=sorted(actor.scopes),
                    subject=actor.subject,
                    claims={"iss": actor.issuer, "tenant": actor.tenant},
                )
                auth_user = AuthenticatedUser(access_token)
                forwarded_scope = dict(scope)
                forwarded_scope["user"] = auth_user
                forwarded_scope["auth"] = AuthCredentials(access_token.scopes)
                sdk_auth_token = auth_context_var.set(auth_user)
            try:
                await self.app(forwarded_scope, receive, send)
            finally:
                if sdk_auth_token is not None:
                    auth_context_var.reset(sdk_auth_token)
                reset_current_actor(actor_token)
        finally:
            if rt_token is not None:
                reset_current_runtime(rt_token)
