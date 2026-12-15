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

"""Contract tests for artifact storage quotas, durability, credential redaction, and physical target binding."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import time
from pathlib import Path

import pytest
from fastmcp import Client
from mcp.shared.exceptions import MCPError

from hugegraph_mcp import resources, server
from hugegraph_mcp import runtime as runtime_mod
from hugegraph_mcp.artifacts import ArtifactQuotaExceededError, LocalArtifactStore, get_default_artifact_store
from hugegraph_mcp.config import MCPConfig
from hugegraph_mcp.resource_uri import build_artifact_resource_uri
from hugegraph_mcp.stores.base import default_stdio_actor


def test_artifact_manifest_redacts_credentials_and_blocks_physical_backend_reroute(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Extraction artifacts bind to a credential-free physical backend fingerprint and reject rerouted reads."""
    secret_url = "http://svc_user:s3cr3t_p4ss@hg-internal.example:8080"
    monkeypatch.setenv("HUGEGRAPH_URL", secret_url)
    monkeypatch.setenv("HUGEGRAPH_GRAPH_PATH", "PROD/finance")
    monkeypatch.setenv("HUGEGRAPH_MCP_DEPLOYMENT", "eu-west-1")
    monkeypatch.setenv("HUGEGRAPH_MCP_ALLOW_AI", "true")
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path))

    monkeypatch.setattr(
        "hugegraph_mcp.tools.extract_graph_data.fetch_live_schema_or_none",
        lambda: {"vertexlabels": [{"name": "person"}], "edgelabels": []},
    )
    monkeypatch.setattr(
        "hugegraph_mcp.tools.extract_graph_data.post",
        lambda *_args, **_kwargs: {
            "ok": True,
            "data": {
                "vertices": [{"label": "person", "properties": {"name": "Alice"}}],
                "edges": [],
                "raw_summary": "ok",
            },
        },
    )

    res = server.extract_graph_data_tool(
        text="Alice works at Acme.",
        output="artifact",
    )
    assert res["ok"] is True
    artifact_id = res["data"]["artifact_id"]

    # On-disk manifest must NOT contain raw URL, credentials, or hostname,
    # while persisting an internal credential-free physical target fingerprint.
    manifest_disk = (tmp_path / "artifacts" / artifact_id / "manifest.json").read_text(encoding="utf-8")
    assert "s3cr3t_p4ss" not in manifest_disk
    assert "svc_user" not in manifest_disk
    assert "hg-internal.example" not in manifest_disk
    disk_data = json.loads(manifest_disk)
    assert "url" not in disk_data["target_graph"]
    assert disk_data["target_graph"]["deployment"] == "eu-west-1"
    assert disk_data["target_graph"]["graph"] == "finance"
    assert disk_data["target_graph"]["graphspace"] == "PROD"
    assert isinstance(disk_data["target_graph"].get("target_fingerprint"), str)
    assert len(disk_data["target_graph"]["target_fingerprint"]) == 64

    # Public resource read omits both raw URL and internal target_fingerprint.
    cfg = MCPConfig.from_env()
    rt = runtime_mod.build_runtime(cfg)
    actor = default_stdio_actor()
    resource_text = asyncio.run(resources.read_artifact_manifest_resource(artifact_id, runtime=rt, actor=actor))
    assert "s3cr3t_p4ss" not in resource_text
    assert "svc_user" not in resource_text
    assert "target_fingerprint" not in resource_text
    assert json.loads(resource_text)["manifest"]["target_graph"] == {
        "deployment": "eu-west-1",
        "graph": "finance",
        "graphspace": "PROD",
    }

    # Same physical backend with rotated credentials/trailing slash still resolves cleanly.
    rotated_cfg = MCPConfig(
        url="HTTP://rotated_user:new_pass@HG-INTERNAL.EXAMPLE:8080/",
        graph="finance",
        graphspace="PROD",
        deployment_id="eu-west-1",
        allow_ai=True,
        state_dir=tmp_path,
    )
    rotated_rt = runtime_mod.build_runtime(rotated_cfg)
    rotated_text = asyncio.run(resources.read_artifact_manifest_resource(artifact_id, runtime=rotated_rt, actor=actor))
    assert json.loads(rotated_text)["manifest"]["artifact_id"] == artifact_id

    # Same logical (deployment, graphspace, graph) rerouted to a DIFFERENT physical backend
    # MUST reject manifest reads, part reads, AND resource subscriptions.
    rerouted_cfg = MCPConfig(
        url="http://hg-other-backend.example:8080",
        graph="finance",
        graphspace="PROD",
        deployment_id="eu-west-1",
        allow_ai=True,
        state_dir=tmp_path,
    )
    rerouted_rt = runtime_mod.build_runtime(rerouted_cfg)
    with pytest.raises(ValueError, match="not found"):
        asyncio.run(resources.read_artifact_manifest_resource(artifact_id, runtime=rerouted_rt, actor=actor))
    with pytest.raises(ValueError, match="not found"):
        asyncio.run(resources.read_artifact_part_resource(artifact_id, 0, runtime=rerouted_rt, actor=actor))

    rerouted_server = server.create_server(rerouted_cfg)
    artifact_uri = build_artifact_resource_uri(artifact_id)

    async def _attempt_rerouted_subscribe() -> None:
        async with Client(rerouted_server) as mcp_client:
            await mcp_client.session.subscribe_resource(artifact_uri)

    with pytest.raises(MCPError, match="not found"):
        asyncio.run(_attempt_rerouted_subscribe())

    # Legacy manifest on disk containing a credentialed URL is sanitized before serialization
    # and still rejects a mismatched backend URL.
    store = get_default_artifact_store(cfg)
    legacy_manifest = store.put(
        '{"vertices": []}',
        owner_key=actor.principal_key,
        tenant=actor.tenant,
        target_graph={"url": secret_url, "graph": "finance", "graphspace": "PROD"},
        kind="extraction_result",
    )
    legacy_text = asyncio.run(
        resources.read_artifact_manifest_resource(legacy_manifest.artifact_id, runtime=rt, actor=actor)
    )
    assert "s3cr3t_p4ss" not in legacy_text
    assert "svc_user" not in legacy_text
    assert "url" not in json.loads(legacy_text)["manifest"]["target_graph"]
    assert json.loads(legacy_text)["manifest"]["target_graph"] == {
        "graph": "finance",
        "graphspace": "PROD",
    }
    with pytest.raises(ValueError, match="not found"):
        asyncio.run(
            resources.read_artifact_manifest_resource(legacy_manifest.artifact_id, runtime=rerouted_rt, actor=actor)
        )


def test_local_artifact_store_enforces_quotas_durability_and_private_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LocalArtifactStore enforces private permissions, per-artifact & cumulative quotas, and durable fsync."""
    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def _spy_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _spy_fsync)

    store = LocalArtifactStore(tmp_path, max_artifact_bytes=1024, max_total_bytes=1800)

    # Single artifact over max_artifact_bytes fails cleanly without leaving staging debris.
    with pytest.raises(ArtifactQuotaExceededError):
        store.put(b"x" * 1025, owner_key="u1", tenant="t1", target_graph={"graph": "g"}, kind="extraction_result")

    # Valid artifact succeeds, calls os.fsync for part + manifest, and uses private permissions on POSIX.
    m1 = store.put(
        b"a" * 800, owner_key="u1", tenant="t1", target_graph={"graph": "g"}, kind="extraction_result", ttl_seconds=60
    )
    assert len(fsync_calls) >= 2
    if os.name != "nt":
        assert stat.S_IMODE(store.root.stat().st_mode) == 0o700
        art_dir = store.root / m1.artifact_id
        assert stat.S_IMODE(art_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE((art_dir / "part-0.bin").stat().st_mode) == 0o600
        assert stat.S_IMODE((art_dir / "manifest.json").stat().st_mode) == 0o600

    # Cumulative quota rejects a second artifact that exceeds max_total_bytes.
    with pytest.raises(ArtifactQuotaExceededError):
        store.put(b"b" * 900, owner_key="u1", tenant="t1", target_graph={"graph": "g"}, kind="extraction_result")

    # Expired artifact is reclaimed automatically before rejecting on quota.
    expired_store = LocalArtifactStore(tmp_path / "exp", max_artifact_bytes=1024, max_total_bytes=1500)
    m_exp = expired_store.put(
        b"e" * 800, owner_key="u1", tenant="t1", target_graph={"graph": "g"}, kind="extraction_result", ttl_seconds=1
    )
    manifest_file = expired_store.root / m_exp.artifact_id / "manifest.json"
    manifest_file.write_text(
        manifest_file.read_text(encoding="utf-8").replace(str(m_exp.expires_at), str(time.time() - 10)),
        encoding="utf-8",
    )
    m_new = expired_store.put(
        b"n" * 800, owner_key="u1", tenant="t1", target_graph={"graph": "g"}, kind="extraction_result"
    )
    assert m_new.size_bytes == 800

    # extract_graph_data_tool maps ArtifactQuotaExceededError to structured VALIDATION_ERROR.
    monkeypatch.setenv("HUGEGRAPH_MCP_ALLOW_AI", "true")
    monkeypatch.setenv("HUGEGRAPH_MCP_STATE_DIR", str(tmp_path / "extract"))
    monkeypatch.setattr(
        "hugegraph_mcp.tools.extract_graph_data.fetch_live_schema_or_none",
        lambda: {"vertexlabels": [{"name": "person"}], "edgelabels": []},
    )
    monkeypatch.setattr(
        "hugegraph_mcp.tools.extract_graph_data.post",
        lambda *_args, **_kwargs: {
            "ok": True,
            "data": {"vertices": [{"label": "person", "properties": {"name": "A" * 2048}}], "edges": []},
        },
    )
    monkeypatch.setattr(
        "hugegraph_mcp.tools.extract_graph_data.get_default_artifact_store",
        lambda _cfg: LocalArtifactStore(tmp_path / "extract", max_artifact_bytes=256, max_total_bytes=512),
    )
    err_res = server.extract_graph_data_tool(text="hello", output="artifact")
    assert err_res["ok"] is False
    assert err_res["error"]["type"] == "VALIDATION_ERROR"
    assert err_res["error"]["details"]["reason_code"] == "ARTIFACT_QUOTA_EXCEEDED"
