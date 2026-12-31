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

"""Local, stateless Streamable HTTP for a single read-only graph."""

import os
import re
from collections.abc import Callable
from functools import wraps
from pathlib import Path

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from fastmcp.server.auth import AccessToken
from fastmcp.server.auth.providers.jwt import JWTVerifier


class _ReadVerifier(JWTVerifier):
    """Require a finite token lifetime in addition to the provider's checks."""

    async def verify_token(self, token: str) -> AccessToken | None:
        verified = await super().verify_token(token)
        return verified if verified is not None and verified.expires_at is not None else None


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"{name} is required for Streamable HTTP")
    return value


def read_verifier() -> JWTVerifier:
    issuer = _required("HUGEGRAPH_MCP_OAUTH_ISSUER")
    audience = _required("HUGEGRAPH_MCP_OAUTH_AUDIENCE")
    setting = "HUGEGRAPH_MCP_OAUTH_PUBLIC_KEY_FILE"
    path = Path(_required(setting))
    try:
        key = path.read_bytes()
        public_key = load_pem_public_key(key)
    except (OSError, ValueError, UnsupportedAlgorithm) as exc:
        raise ValueError(f"{setting} must point to a readable PEM public key") from exc
    if not isinstance(public_key, RSAPublicKey):
        raise ValueError(f"{setting} must contain an RSA public key")
    return _ReadVerifier(
        public_key=key,
        algorithm="RS256",
        issuer=issuer,
        audience=audience,
        required_scopes=["hugegraph:read"],
    )


def http_port() -> int:
    value = os.getenv("HUGEGRAPH_MCP_HTTP_PORT", "8000").strip()
    if not value.isascii() or not value.isdecimal() or len(value) > 5 or not 1 <= int(value) <= 65535:
        raise ValueError("HUGEGRAPH_MCP_HTTP_PORT must be an integer in 1..65535")
    return int(value)


def http_read_tool(tool: Callable, available: frozenset[str]) -> Callable:
    """Keep the shared input schema but suggest only tools registered on this server."""

    @wraps(tool)
    def call(*args, **kwargs):
        result = tool(*args, **kwargs)
        if result.get("next_actions"):
            result = dict(result)
            result["next_actions"] = [
                action for action in result["next_actions"] if available.issuperset(re.findall(r"\b\w+_tool\b", action))
            ]
        return result

    return call
