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

"""Transport selection and startup contracts."""

from unittest.mock import Mock

import pytest

from hugegraph_mcp import server


@pytest.fixture(autouse=True)
def core_settings(monkeypatch):
    monkeypatch.setattr(server, "ACTIVE_TOOLSET", "core")
    monkeypatch.setenv("HUGEGRAPH_MCP_READONLY", "true")
    monkeypatch.setenv("HUGEGRAPH_MCP_ADMIN_MODE", "false")
    monkeypatch.setenv("HUGEGRAPH_MCP_ALLOW_AI", "false")


@pytest.mark.parametrize("transport", [None, "stdio"])
def test_stdio_ignores_http_settings(monkeypatch, tmp_path, transport):
    if transport is None:
        monkeypatch.delenv("HUGEGRAPH_MCP_TRANSPORT", raising=False)
    else:
        monkeypatch.setenv("HUGEGRAPH_MCP_TRANSPORT", transport)
    monkeypatch.setenv("HUGEGRAPH_MCP_HTTP_PORT", "invalid")
    run = Mock()
    monkeypatch.setattr(server.mcp, "run", run)
    server.main()
    run.assert_called_once_with(transport="stdio")
    assert not (tmp_path / "state").exists()


def test_invalid_transport(monkeypatch):
    monkeypatch.setenv("HUGEGRAPH_MCP_TRANSPORT", "unknown")
    with pytest.raises(ValueError, match="TRANSPORT"):
        server.main()


def test_http_launch(monkeypatch):
    monkeypatch.setenv("HUGEGRAPH_MCP_TRANSPORT", "streamable-http")
    monkeypatch.delenv("HUGEGRAPH_MCP_HTTP_PORT", raising=False)
    http = Mock()
    monkeypatch.setattr(server, "create_http_server", lambda: http)
    server.main()
    http.run.assert_called_once_with(
        transport="streamable-http", host="127.0.0.1", port=8000, path="/mcp", stateless_http=True, json_response=True
    )


@pytest.mark.parametrize("value", ["0", "65536", "-1", "", "1.2"])
def test_invalid_port(monkeypatch, value):
    from hugegraph_mcp.http_transport import http_port

    monkeypatch.setenv("HUGEGRAPH_MCP_HTTP_PORT", value)
    with pytest.raises(ValueError, match="HTTP_PORT"):
        http_port()


@pytest.mark.parametrize("setting", ["READONLY", "ADMIN_MODE", "ALLOW_AI", "TOOLSET"])
def test_http_rejects_incompatible_configuration(monkeypatch, setting):
    if setting == "TOOLSET":
        monkeypatch.setattr(server, "ACTIVE_TOOLSET", "legacy")
    else:
        monkeypatch.setenv("HUGEGRAPH_MCP_" + setting, "false" if setting == "READONLY" else "true")
    with pytest.raises(ValueError, match="read-only core"):
        server.create_http_server()


@pytest.mark.parametrize("setting", ["ISSUER", "AUDIENCE", "PUBLIC_KEY_FILE"])
def test_missing_verifier_configuration(monkeypatch, setting):
    for name in ("ISSUER", "AUDIENCE", "PUBLIC_KEY_FILE"):
        monkeypatch.setenv("HUGEGRAPH_MCP_OAUTH_" + name, " " if name == setting else "configured")
    with pytest.raises(ValueError, match=setting):
        server.create_http_server()


@pytest.mark.parametrize("kind", ["missing", "malformed", "non_rsa"])
def test_public_key_errors_identify_the_setting(monkeypatch, tmp_path, kind):
    from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, generate_private_key
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    path = tmp_path / "public.pem"
    if kind == "malformed":
        path.write_text("invalid configuration", encoding="ascii")
    elif kind == "non_rsa":
        key = generate_private_key(SECP256R1()).public_key()
        path.write_bytes(key.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo))
    monkeypatch.setenv("HUGEGRAPH_MCP_OAUTH_ISSUER", "https://issuer.example.org")
    monkeypatch.setenv("HUGEGRAPH_MCP_OAUTH_AUDIENCE", "https://mcp.example.org/mcp")
    monkeypatch.setenv("HUGEGRAPH_MCP_OAUTH_PUBLIC_KEY_FILE", str(path))
    with pytest.raises(ValueError, match="HUGEGRAPH_MCP_OAUTH_PUBLIC_KEY_FILE"):
        server.create_http_server()
