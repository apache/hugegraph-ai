# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

import importlib
import warnings
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hugegraph_llm.api.models.rag_response import ThinAPIError, ThinAPIMeta, ThinAPIResponse
from hugegraph_llm.api.thin_api import thin_router
from hugegraph_llm.config import prompt
from hugegraph_llm.demo.rag_demo import app as rag_demo_app
from hugegraph_llm.flows import FlowName
from hugegraph_llm.flows.graph_extract import GraphExtractFlow
from hugegraph_llm.state.ai_state import WkFlowInput


def _client(monkeypatch, scheduler):
    monkeypatch.setattr(
        "hugegraph_llm.api.thin_api.SchedulerSingleton.get_instance",
        Mock(return_value=scheduler),
    )
    app = FastAPI()
    app.include_router(thin_router)
    return TestClient(app)


def _production_router_client(monkeypatch, scheduler):
    monkeypatch.setattr(
        "hugegraph_llm.api.thin_api.SchedulerSingleton.get_instance",
        Mock(return_value=scheduler),
    )
    app = FastAPI()
    api_router, auth_enabled = rag_demo_app.create_api_router()
    assert auth_enabled is True
    app.include_router(api_router)
    return TestClient(app)


def _assert_envelope(response_json: dict, expected_ok: bool):
    assert response_json["ok"] is expected_ok
    assert "data" in response_json
    assert "error" in response_json
    assert "warnings" in response_json
    assert "next_actions" in response_json
    assert "meta" in response_json
    assert response_json["meta"]["request_id"].startswith("req-")
    assert isinstance(response_json["meta"]["duration_ms"], (int, float))
    if expected_ok:
        assert response_json["error"] is None
    else:
        assert response_json["error"] is not None
        assert "type" in response_json["error"]
        assert "message" in response_json["error"]


def test_graph_extract_api_calls_flow(monkeypatch):
    scheduler = Mock()
    scheduler.schedule_flow.return_value = '{"vertices": [], "edges": []}'
    client = _client(monkeypatch, scheduler)

    response = client.post(
        "/graph-extract",
        json={
            "text": "Alice knows Bob.",
            "schema": "{}",
            "example_prompt": "extract graph",
            "language": "en",
        },
    )

    assert response.status_code == 200
    json_body = response.json()
    _assert_envelope(json_body, expected_ok=True)
    assert json_body["data"] == '{"vertices": [], "edges": []}'
    scheduler.schedule_flow.assert_called_once_with(
        FlowName.GRAPH_EXTRACT,
        "{}",
        "Alice knows Bob.",
        "extract graph",
        "property_graph",
        split_type="document",
        language="en",
    )


def test_graph_extract_api_arguments_match_real_prepare_contract(monkeypatch):
    class FlowContractScheduler:
        prepared_input = None

        def schedule_flow(self, flow_name, *args, **kwargs):
            assert flow_name is FlowName.GRAPH_EXTRACT
            self.prepared_input = WkFlowInput()
            GraphExtractFlow().prepare(self.prepared_input, *args, **kwargs)
            return '{"vertices": [], "edges": []}'

    scheduler = FlowContractScheduler()
    client = _client(monkeypatch, scheduler)

    response = client.post(
        "/graph-extract",
        json={"text": "Alice knows Bob.", "schema": "{}", "language": "en"},
    )

    assert response.status_code == 200
    _assert_envelope(response.json(), expected_ok=True)
    assert scheduler.prepared_input is not None
    assert scheduler.prepared_input.split_type == "document"
    assert scheduler.prepared_input.language == "en"
    assert scheduler.prepared_input.example_prompt == prompt.extract_graph_prompt


def test_graph_extract_api_preserves_explicit_empty_prompt(monkeypatch):
    scheduler = Mock()
    scheduler.schedule_flow.return_value = '{"vertices": [], "edges": []}'
    client = _client(monkeypatch, scheduler)

    response = client.post(
        "/graph-extract",
        json={"text": "Alice knows Bob.", "schema": "{}", "example_prompt": ""},
    )

    assert response.status_code == 200
    scheduler.schedule_flow.assert_called_once_with(
        FlowName.GRAPH_EXTRACT,
        "{}",
        "Alice knows Bob.",
        "",
        "property_graph",
        split_type="document",
        language="zh",
    )


def test_graph_import_api_calls_flow(monkeypatch):
    scheduler = Mock()
    scheduler.schedule_flow.return_value = '{"imported": true}'
    monkeypatch.setattr("hugegraph_llm.api.thin_api.admin_settings.enable_login", "True")
    monkeypatch.setenv("HUGEGRAPH_LLM_ENABLE_THIN_WRITES", "true")
    client = _client(monkeypatch, scheduler)

    response = client.post("/graph-import", json={"data": "{}", "schema": None})

    assert response.status_code == 200
    json_body = response.json()
    _assert_envelope(json_body, expected_ok=True)
    assert json_body["data"] == '{"imported": true}'
    scheduler.schedule_flow.assert_called_once_with(FlowName.IMPORT_GRAPH_DATA, "{}", None)


def test_thin_api_request_models_do_not_emit_schema_shadow_warning():
    import hugegraph_llm.api.models.rag_requests as rag_requests

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        module = importlib.reload(rag_requests)

    assert not any('Field name "schema"' in str(item.message) for item in caught)

    extract = module.GraphExtractRequest(text="Alice knows Bob.", schema="{}")
    graph_import = module.GraphImportRequest(data="{}", schema=None)

    assert extract.graph_schema == "{}"
    assert graph_import.graph_schema is None
    assert extract.model_dump(by_alias=True)["schema"] == "{}"


def test_vid_embeddings_refresh_api_calls_flow(monkeypatch):
    scheduler = Mock()
    scheduler.schedule_flow.return_value = "Removed 0 vectors, added 1 vectors."
    monkeypatch.setattr("hugegraph_llm.api.thin_api.admin_settings.enable_login", "True")
    monkeypatch.setenv("HUGEGRAPH_LLM_ENABLE_THIN_WRITES", "true")
    client = _client(monkeypatch, scheduler)

    response = client.post("/vid-embeddings/refresh", json={})

    assert response.status_code == 200
    json_body = response.json()
    _assert_envelope(json_body, expected_ok=True)
    assert json_body["data"] == "Removed 0 vectors, added 1 vectors."
    scheduler.schedule_flow.assert_called_once_with(FlowName.UPDATE_VID_EMBEDDINGS)


@pytest.mark.parametrize(
    ("graphspace", "payload", "expected_ok"),
    [
        (None, {"expected_graph": "target", "expected_graphspace": None}, True),
        ("space", {"expected_graph": "target", "expected_graphspace": "space"}, True),
        (None, {"expected_graph": "other", "expected_graphspace": None}, False),
        ("space", {"expected_graph": "target", "expected_graphspace": "other"}, False),
        ("space", {"expected_graph": "target", "expected_graphspace": None}, False),
        (None, {"expected_graph": "target", "expected_graphspace": "space"}, False),
        (None, {"expected_graph": "target"}, False),
        (None, {"expected_graphspace": None}, False),
        (None, {"expected_graph": None, "expected_graphspace": None}, False),
    ],
)
def test_vid_embeddings_refresh_validates_target_before_flow(monkeypatch, graphspace, payload, expected_ok):
    scheduler = Mock()
    scheduler.schedule_flow.return_value = "Refreshed."
    monkeypatch.setattr("hugegraph_llm.api.thin_api.admin_settings.enable_login", "True")
    monkeypatch.setattr("hugegraph_llm.api.thin_api.huge_settings.graph_name", "target")
    monkeypatch.setattr("hugegraph_llm.api.thin_api.huge_settings.graph_space", graphspace)
    monkeypatch.setenv("HUGEGRAPH_LLM_ENABLE_THIN_WRITES", "true")
    client = _client(monkeypatch, scheduler)

    response = client.post("/vid-embeddings/refresh", json=payload)

    assert response.status_code == 200
    _assert_envelope(response.json(), expected_ok=expected_ok)
    if expected_ok:
        scheduler.schedule_flow.assert_called_once_with(FlowName.UPDATE_VID_EMBEDDINGS)
    else:
        assert response.json()["error"]["type"] == "VALIDATION_ERROR"
        scheduler.schedule_flow.assert_not_called()


@pytest.mark.parametrize("path", ["/vid-embeddings/refresh", "/v1/vid-embeddings/refresh"])
@pytest.mark.parametrize("configured_space", [None, "", "   ", "DEFAULT"])
@pytest.mark.parametrize("expected_space", [None, "", "   ", "DEFAULT"])
def test_refresh_normalizes_default_identity_without_mutating_settings(
    monkeypatch, path, configured_space, expected_space
):
    from hugegraph_llm.api.thin_api import huge_settings

    scheduler = Mock()
    scheduler.schedule_flow.return_value = "Refreshed."
    monkeypatch.setattr("hugegraph_llm.api.thin_api.admin_settings.enable_login", "true")
    monkeypatch.setattr(huge_settings, "graph_name", "target")
    monkeypatch.setattr(huge_settings, "graph_space", configured_space)
    monkeypatch.setenv("HUGEGRAPH_LLM_ENABLE_THIN_WRITES", "true")
    client = _client(monkeypatch, scheduler)

    response = client.post(path, json={"expected_graph": "target", "expected_graphspace": expected_space})

    assert response.status_code == 200
    _assert_envelope(response.json(), expected_ok=True)
    scheduler.schedule_flow.assert_called_once_with(FlowName.UPDATE_VID_EMBEDDINGS)
    assert huge_settings.graph_space == configured_space


@pytest.mark.parametrize(
    ("configured_space", "expected_graph", "expected_space", "expected_ok"),
    [
        ("space", "target", "space", True),
        ("space", "other", "space", False),
        ("space", "target", "other", False),
        ("space", "target", None, False),
        (None, "target", "space", False),
        ("space", "target", " space ", False),
    ],
)
def test_validated_refresh_checks_target_before_flow(
    monkeypatch, configured_space, expected_graph, expected_space, expected_ok
):
    scheduler = Mock()
    scheduler.schedule_flow.return_value = "Refreshed."
    monkeypatch.setattr("hugegraph_llm.api.thin_api.admin_settings.enable_login", "true")
    monkeypatch.setattr("hugegraph_llm.api.thin_api.huge_settings.graph_name", "target")
    monkeypatch.setattr("hugegraph_llm.api.thin_api.huge_settings.graph_space", configured_space)
    monkeypatch.setenv("HUGEGRAPH_LLM_ENABLE_THIN_WRITES", "true")
    client = _client(monkeypatch, scheduler)

    response = client.post(
        "/v1/vid-embeddings/refresh",
        json={"expected_graph": expected_graph, "expected_graphspace": expected_space},
    )

    assert response.status_code == 200
    _assert_envelope(response.json(), expected_ok=expected_ok)
    if expected_ok:
        scheduler.schedule_flow.assert_called_once_with(FlowName.UPDATE_VID_EMBEDDINGS)
    else:
        assert response.json()["error"]["type"] == "VALIDATION_ERROR"
        scheduler.schedule_flow.assert_not_called()


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"expected_graph": "target"},
        {"expected_graphspace": "DEFAULT"},
        {"expected_graph": None, "expected_graphspace": "DEFAULT"},
        {"expected_graph": "", "expected_graphspace": "DEFAULT"},
    ],
)
def test_validated_refresh_requires_target_fields(monkeypatch, payload):
    scheduler = Mock()
    monkeypatch.setattr("hugegraph_llm.api.thin_api.admin_settings.enable_login", "true")
    monkeypatch.setenv("HUGEGRAPH_LLM_ENABLE_THIN_WRITES", "true")
    client = _client(monkeypatch, scheduler)

    response = client.post("/v1/vid-embeddings/refresh", json=payload)

    assert response.status_code == 422
    scheduler.schedule_flow.assert_not_called()


def test_vid_embeddings_refresh_capabilities_has_no_flow_or_write(monkeypatch):
    scheduler = Mock()
    monkeypatch.delenv("HUGEGRAPH_LLM_ENABLE_THIN_WRITES", raising=False)
    client = _client(monkeypatch, scheduler)

    response = client.get("/vid-embeddings/refresh-capabilities")

    assert response.status_code == 200
    _assert_envelope(response.json(), expected_ok=True)
    assert response.json()["data"] == {"protocol_version": 1}
    scheduler.schedule_flow.assert_not_called()


@pytest.mark.parametrize("path", ["/vid-embeddings/refresh", "/v1/vid-embeddings/refresh"])
def test_ui_config_reload_waits_for_refresh_target(monkeypatch, tmp_path, path):
    from hugegraph_llm.api import thin_api
    from hugegraph_llm.config.models import base_config

    # Exercise the callback actually registered by Gradio, not a copied function.
    ui = rag_demo_app.init_rag_ui()
    reload_config = next(
        fn.fn for fn in ui.fns.values() if fn.fn and getattr(fn.fn, "__name__", None) == "refresh_ui_config_prompt"
    )
    env_path = tmp_path / "graph.env"
    env_path.write_text("GRAPH_NAME=graph_a\nGRAPH_SPACE=DEFAULT\n", encoding="utf-8")
    monkeypatch.setattr(base_config, "env_path", str(env_path))
    # Isolate all graph defaults; an explicit empty GRAPH_PWD is a real password clear.
    for field in type(thin_api.huge_settings).model_fields:
        monkeypatch.delenv(field.upper(), raising=False)
    settings = type(thin_api.huge_settings)(_env_file=env_path)
    monkeypatch.setattr(thin_api, "huge_settings", settings)
    monkeypatch.setattr(rag_demo_app, "huge_settings", settings)
    monkeypatch.setattr(prompt, "ensure_yaml_file_exists", Mock())
    monkeypatch.setattr(rag_demo_app.admin_settings, "enable_login", "true")
    monkeypatch.setattr(rag_demo_app.admin_settings, "user_token", "internal-token")
    monkeypatch.setenv("HUGEGRAPH_LLM_ENABLE_THIN_WRITES", "true")
    flow_entered, finish_flow = Event(), Event()
    reload_started, reload_finished = Event(), Event()

    def refresh_flow(*_args):
        flow_entered.set()
        assert finish_flow.wait(10)
        return {"observed_graph": settings.graph_name}

    def reload_ui():
        reload_started.set()
        try:
            return reload_config()
        finally:
            reload_finished.set()

    scheduler = Mock()
    scheduler.schedule_flow.side_effect = refresh_flow
    client = _production_router_client(monkeypatch, scheduler)
    payload = {"expected_graph": "graph_a", "expected_graphspace": "DEFAULT"}
    headers = {"Authorization": "Bearer internal-token"}
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            refresh = workers.submit(client.post, path, json=payload, headers=headers)
            try:
                assert flow_entered.wait(5)
                env_path.write_text(
                    env_path.read_text(encoding="utf-8").replace("GRAPH_NAME=graph_a", "GRAPH_NAME=graph_b"),
                    encoding="utf-8",
                )
                reloaded = workers.submit(reload_ui)
                assert reload_started.wait(5)
                assert not reload_finished.wait(0.2), "UI reload bypassed the active refresh lock"
                assert settings.graph_name == "graph_a"
            finally:
                finish_flow.set()
            response = refresh.result(timeout=5)
            assert response.status_code == 200
            assert response.json()["data"] == {"observed_graph": "graph_a"}
            assert reloaded.result(timeout=5)[1] == "graph_b"
        # After the refresh finishes, reload takes effect and old-target requests fail.
        assert settings.graph_name == "graph_b"
        rejected = client.post(path, json=payload, headers=headers)
        assert rejected.json()["error"]["type"] == "VALIDATION_ERROR"
        scheduler.schedule_flow.assert_called_once_with(FlowName.UPDATE_VID_EMBEDDINGS)
    finally:
        client.close()
        ui.close()


def test_production_router_protects_refresh_capabilities(monkeypatch):
    scheduler = Mock()
    monkeypatch.setattr(rag_demo_app.admin_settings, "enable_login", "True")
    monkeypatch.setattr(rag_demo_app.admin_settings, "user_token", "internal-token")
    client = _production_router_client(monkeypatch, scheduler)

    missing = client.get("/vid-embeddings/refresh-capabilities")
    accepted = client.get("/vid-embeddings/refresh-capabilities", headers={"Authorization": "Bearer internal-token"})

    assert missing.status_code in {401, 403}
    assert accepted.status_code == 200
    assert accepted.json()["data"] == {"protocol_version": 1}
    scheduler.schedule_flow.assert_not_called()


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        ("/graph-import", {"data": "{}", "schema": None}),
        ("/vid-embeddings/refresh", {}),
        ("/vid-embeddings/refresh", {"expected_graph": "target", "expected_graphspace": None}),
        ("/v1/vid-embeddings/refresh", {"expected_graph": "target", "expected_graphspace": None}),
    ],
)
def test_thin_write_endpoints_are_disabled_by_default(monkeypatch, path, payload):
    scheduler = Mock()
    monkeypatch.delenv("HUGEGRAPH_LLM_ENABLE_THIN_WRITES", raising=False)
    monkeypatch.setattr("hugegraph_llm.api.thin_api.admin_settings.enable_login", "False")
    client = _client(monkeypatch, scheduler)

    response = client.post(path, json=payload)

    assert response.status_code == 200
    body = response.json()
    _assert_envelope(body, expected_ok=False)
    assert body["error"]["type"] == "FEATURE_DISABLED"
    scheduler.schedule_flow.assert_not_called()


def test_thin_writes_remain_disabled_without_login(monkeypatch):
    scheduler = Mock()
    monkeypatch.setattr("hugegraph_llm.api.thin_api.admin_settings.enable_login", "False")
    monkeypatch.setenv("HUGEGRAPH_LLM_ENABLE_THIN_WRITES", "true")
    client = _client(monkeypatch, scheduler)

    response = client.post("/graph-import", json={"data": "{}", "schema": None})

    assert response.status_code == 200
    assert response.json()["error"]["type"] == "FEATURE_DISABLED"
    scheduler.schedule_flow.assert_not_called()


def test_thin_writes_remain_disabled_without_write_flag(monkeypatch):
    scheduler = Mock()
    monkeypatch.setattr("hugegraph_llm.api.thin_api.admin_settings.enable_login", "True")
    monkeypatch.delenv("HUGEGRAPH_LLM_ENABLE_THIN_WRITES", raising=False)
    client = _client(monkeypatch, scheduler)

    response = client.post("/graph-import", json={"data": "{}", "schema": None})

    assert response.status_code == 200
    assert response.json()["error"]["type"] == "FEATURE_DISABLED"
    scheduler.schedule_flow.assert_not_called()


@pytest.mark.parametrize(
    ("path", "payload", "expected_flow"),
    [
        (
            "/graph-import",
            {"data": "{}", "schema": None},
            FlowName.IMPORT_GRAPH_DATA,
        ),
        (
            "/vid-embeddings/refresh",
            {},
            FlowName.UPDATE_VID_EMBEDDINGS,
        ),
        (
            "/v1/vid-embeddings/refresh",
            {"expected_graph": "target", "expected_graphspace": "DEFAULT"},
            FlowName.UPDATE_VID_EMBEDDINGS,
        ),
    ],
)
@pytest.mark.parametrize("login_value", ["true", "TRUE", " true "])
def test_production_router_requires_bearer_for_enabled_thin_writes(
    monkeypatch, path, payload, expected_flow, login_value
):
    scheduler = Mock()
    scheduler.schedule_flow.return_value = {"status": "ok"}
    monkeypatch.setattr(rag_demo_app.admin_settings, "enable_login", login_value)
    monkeypatch.setattr(rag_demo_app.admin_settings, "user_token", "internal-token")
    monkeypatch.setattr("hugegraph_llm.api.thin_api.huge_settings.graph_name", "target")
    monkeypatch.setattr("hugegraph_llm.api.thin_api.huge_settings.graph_space", "DEFAULT")
    monkeypatch.setenv("HUGEGRAPH_LLM_ENABLE_THIN_WRITES", "true")
    client = _production_router_client(monkeypatch, scheduler)

    missing = client.post(path, json=payload)
    invalid = client.post(
        path,
        json=payload,
        headers={"Authorization": "Bearer wrong-token"},
    )
    assert missing.status_code in {401, 403}
    assert invalid.status_code == 401
    assert "wrong-token" not in invalid.text
    scheduler.schedule_flow.assert_not_called()
    accepted = client.post(
        path,
        json=payload,
        headers={"Authorization": "Bearer internal-token"},
    )
    assert accepted.status_code == 200
    assert accepted.json()["ok"] is True
    assert scheduler.schedule_flow.call_count == 1
    assert scheduler.schedule_flow.call_args.args[0] == expected_flow

    scheduler.schedule_flow.reset_mock()
    monkeypatch.setenv("HUGEGRAPH_LLM_ENABLE_THIN_WRITES", "false")
    disabled = client.post(path, json=payload, headers={"Authorization": "Bearer internal-token"})
    assert disabled.status_code == 200
    assert disabled.json()["ok"] is False
    assert disabled.json()["error"]["type"] == "FEATURE_DISABLED"
    scheduler.schedule_flow.assert_not_called()


@pytest.mark.parametrize("login_value", ["false", " FALSE ", "invalid", "", None])
@pytest.mark.parametrize("path", ["/graph-import", "/vid-embeddings/refresh", "/v1/vid-embeddings/refresh"])
def test_production_router_blocks_thin_writes_when_login_disabled(monkeypatch, login_value, path):
    scheduler = Mock()
    monkeypatch.setattr(rag_demo_app.admin_settings, "enable_login", login_value)
    monkeypatch.setenv("HUGEGRAPH_LLM_ENABLE_THIN_WRITES", "true")
    monkeypatch.setattr("hugegraph_llm.api.thin_api.SchedulerSingleton.get_instance", Mock(return_value=scheduler))
    router, auth_enabled = rag_demo_app.create_api_router()
    assert auth_enabled is False
    app = FastAPI()
    app.include_router(router)
    payload = (
        {"data": "{}", "schema": None}
        if path == "/graph-import"
        else {"expected_graph": "target", "expected_graphspace": "DEFAULT"}
    )
    response = TestClient(app).post(path, json=payload)
    assert response.status_code == 200
    assert response.json()["ok"] is False
    assert response.json()["error"]["type"] == "FEATURE_DISABLED"
    scheduler.schedule_flow.assert_not_called()


def test_graph_index_info_api_calls_flow(monkeypatch):
    scheduler = Mock()
    scheduler.schedule_flow.return_value = '{"vertices": 1}'
    client = _client(monkeypatch, scheduler)

    response = client.get("/graph-index-info")

    assert response.status_code == 200
    json_body = response.json()
    _assert_envelope(json_body, expected_ok=True)
    assert json_body["data"] == '{"vertices": 1}'
    scheduler.schedule_flow.assert_called_once_with(FlowName.GET_GRAPH_INDEX_INFO)


def test_thin_api_returns_flow_execution_failed(monkeypatch):
    scheduler = Mock()
    scheduler.schedule_flow.side_effect = RuntimeError("secret path /tmp/token")
    error_log = Mock()
    monkeypatch.setattr("hugegraph_llm.api.thin_api.log.error", error_log)
    monkeypatch.setattr(
        "hugegraph_llm.api.thin_api._generate_request_id",
        Mock(return_value="req-safe-error"),
    )
    client = _client(monkeypatch, scheduler)

    response = client.get("/graph-index-info")

    assert response.status_code == 200
    json_body = response.json()
    _assert_envelope(json_body, expected_ok=False)
    assert json_body["data"] is None
    assert json_body["error"]["type"] == "FLOW_EXECUTION_FAILED"
    assert json_body["error"]["message"] == "An internal error occurred during flow execution."
    assert "secret" not in json_body["error"]["message"]
    assert json_body["error"]["source"] == "hugegraph-llm"
    assert "details" in json_body["error"]
    assert json_body["meta"]["request_id"] == "req-safe-error"
    error_log.assert_called_once_with(
        "Thin API flow execution failed: request_id=%s flow=%s exception_type=%s",
        "req-safe-error",
        FlowName.GET_GRAPH_INDEX_INFO.value,
        "RuntimeError",
    )
    assert "secret" not in repr(error_log.call_args)
    assert "/tmp/token" not in repr(error_log.call_args)


def test_thin_api_response_defaults_are_not_shared():
    first = ThinAPIResponse(ok=True, meta=ThinAPIMeta(request_id="req-a"))
    second = ThinAPIResponse(ok=True, meta=ThinAPIMeta(request_id="req-b"))
    first.warnings.append("one")
    first.next_actions.append("next")

    assert second.warnings == []
    assert second.next_actions == []

    first_error = ThinAPIError(type="X", message="x")
    second_error = ThinAPIError(type="Y", message="y")
    first_error.details["secret"] = "value"
    assert second_error.details == {}


def test_retrieve_context_api_uses_connection_snapshot_from_lock(monkeypatch):
    from hugegraph_llm.api import thin_api

    monkeypatch.setattr(thin_api.huge_settings, "graph_url", "http://127.0.0.1:8080")
    monkeypatch.setattr(thin_api.huge_settings, "graph_name", "graph_a")
    monkeypatch.setattr(thin_api.huge_settings, "graph_user", "user_a")
    monkeypatch.setattr(thin_api.huge_settings, "graph_pwd", "pwd_a")
    monkeypatch.setattr(thin_api.huge_settings, "graph_space", "space_a")

    captured_connections = []
    mock_client = Mock()
    mock_client.graph.return_value = Mock(get_vertices_by_id=Mock(return_value=[{"id": "1:v1"}]))
    mock_client.traverser.return_value = Mock(k_neighbor=Mock(return_value={"vertices": []}))

    def fake_get_hg_client(connection):
        captured_connections.append(dict(connection))
        return mock_client

    def mutating_retrieve_meta(graph, graphspace, **_kwargs):
        # Simulate concurrent config change after lock release, before client creation.
        thin_api.huge_settings.graph_name = "graph_b"
        thin_api.huge_settings.graph_space = "space_b"
        return {"index_generation": 1, "refreshed_at": None}

    monkeypatch.setattr("hugegraph_llm.utils.hugegraph_utils.get_hg_client", fake_get_hg_client)
    monkeypatch.setattr(
        "hugegraph_llm.operators.index_op.build_semantic_index.read_vid_index_meta",
        mutating_retrieve_meta,
    )

    client = _client(monkeypatch, Mock())
    response = client.post(
        "/v1/retrieve-context",
        json={
            "mode": "graph",
            "seed_ids": ["1:v1"],
            "expected_graph": "graph_a",
            "expected_graphspace": "space_a",
        },
    )

    assert response.status_code == 200
    body = response.json()
    _assert_envelope(body, expected_ok=True)
    assert captured_connections == [
        {
            "url": "http://127.0.0.1:8080",
            "graph": "graph_a",
            "user": "user_a",
            "pwd": "pwd_a",
            "graphspace": "space_a",
        }
    ]
    assert body["data"]["evidence"][0]["graph_target"] == {"graph": "graph_a", "graphspace": "space_a"}


def test_readonly_faiss_dimension_mismatch_fails_instead_of_false_empty(monkeypatch, tmp_path):
    from hugegraph_llm.api import thin_api
    from hugegraph_llm.indices.vector_index.faiss_vector_store import FaissVectorIndex
    from hugegraph_llm.operators.index_op import build_semantic_index

    monkeypatch.setattr(build_semantic_index, "resource_path", str(tmp_path))
    monkeypatch.setattr("hugegraph_llm.indices.vector_index.faiss_vector_store.resource_path", str(tmp_path))
    monkeypatch.setattr(thin_api.huge_settings, "graph_name", "target")
    monkeypatch.setattr(thin_api.huge_settings, "graph_space", "DEFAULT")
    monkeypatch.setattr(thin_api.index_settings, "cur_vector_index", "Faiss")

    parts = build_semantic_index.vid_index_name_parts("target", "DEFAULT")
    old_index = FaissVectorIndex(4)
    old_index.add([[1.0, 0.0, 0.0, 0.0]], ["1:alice"])
    old_index.save_index_by_name(*parts)
    build_semantic_index._write_vid_index_meta(
        "target",
        "DEFAULT",
        total_vids=1,
        added_count=1,
        removed_count=0,
    )

    mock_embedding = Mock()
    mock_embedding.get_embedding_dim.return_value = 8
    mock_embedding.get_text_embedding.return_value = [0.0] * 8
    monkeypatch.setattr(
        "hugegraph_llm.models.embeddings.init_embedding.Embeddings.get_embedding",
        Mock(return_value=mock_embedding),
    )
    monkeypatch.setattr("hugegraph_llm.utils.hugegraph_utils.get_hg_client", Mock())

    client = _client(monkeypatch, Mock())

    search_resp = client.post(
        "/v1/vid-embeddings/search",
        json={"query": "alice", "top_k": 5, "expected_graph": "target", "expected_graphspace": "DEFAULT"},
    )
    assert search_resp.status_code == 200
    _assert_envelope(search_resp.json(), expected_ok=False)
    assert search_resp.json()["error"]["type"] == "FLOW_EXECUTION_FAILED"

    retrieve_resp = client.post(
        "/v1/retrieve-context",
        json={
            "query": "alice",
            "mode": "vector",
            "top_k": 5,
            "expected_graph": "target",
            "expected_graphspace": "DEFAULT",
        },
    )
    assert retrieve_resp.status_code == 200
    _assert_envelope(retrieve_resp.json(), expected_ok=False)
    assert retrieve_resp.json()["error"]["type"] == "FLOW_EXECUTION_FAILED"


def test_retrieve_context_api_graph_timeout_and_hybrid_partial_error(monkeypatch, tmp_path):
    from hugegraph_llm.api import thin_api
    from hugegraph_llm.indices.vector_index.faiss_vector_store import FaissVectorIndex
    from hugegraph_llm.operators.index_op import build_semantic_index

    monkeypatch.setattr(build_semantic_index, "resource_path", str(tmp_path))
    monkeypatch.setattr("hugegraph_llm.indices.vector_index.faiss_vector_store.resource_path", str(tmp_path))
    monkeypatch.setattr(thin_api.huge_settings, "graph_name", "target")
    monkeypatch.setattr(thin_api.huge_settings, "graph_space", "DEFAULT")
    monkeypatch.setattr(thin_api.index_settings, "cur_vector_index", "Faiss")

    parts = build_semantic_index.vid_index_name_parts("target", "DEFAULT")
    vid_index = FaissVectorIndex(2)
    vid_index.add([[1.0, 0.0]], ["1:alice"])
    vid_index.save_index_by_name(*parts)
    build_semantic_index._write_vid_index_meta(
        "target",
        "DEFAULT",
        total_vids=1,
        added_count=1,
        removed_count=0,
    )

    mock_embedding = Mock()
    mock_embedding.get_embedding_dim.return_value = 2
    mock_embedding.get_text_embedding.return_value = [1.0, 0.0]
    monkeypatch.setattr(
        "hugegraph_llm.models.embeddings.init_embedding.Embeddings.get_embedding",
        Mock(return_value=mock_embedding),
    )

    mock_client = Mock()
    mock_client.graph.return_value.get_vertices_by_id.side_effect = TimeoutError("graph timeout secret=db_pass")
    mock_client.traverser.return_value.k_neighbor.side_effect = TimeoutError("traverser timeout token=api_key")
    monkeypatch.setattr("hugegraph_llm.utils.hugegraph_utils.get_hg_client", Mock(return_value=mock_client))

    client = _client(monkeypatch, Mock())

    graph_resp = client.post(
        "/v1/retrieve-context",
        json={
            "mode": "graph",
            "seed_ids": ["1:alice"],
            "expected_graph": "target",
            "expected_graphspace": "DEFAULT",
        },
    )
    assert graph_resp.status_code == 200
    _assert_envelope(graph_resp.json(), expected_ok=False)
    assert graph_resp.json()["error"]["type"] == "FLOW_EXECUTION_FAILED"
    assert "db_pass" not in graph_resp.text
    assert "api_key" not in graph_resp.text

    hybrid_resp = client.post(
        "/v1/retrieve-context",
        json={
            "query": "alice",
            "mode": "hybrid",
            "top_k": 5,
            "expected_graph": "target",
            "expected_graphspace": "DEFAULT",
        },
    )
    assert hybrid_resp.status_code == 200
    hybrid_body = hybrid_resp.json()
    _assert_envelope(hybrid_body, expected_ok=True)
    assert [item["vid"] for item in hybrid_body["data"]["evidence"]] == ["1:alice"]
    assert len(hybrid_body["data"]["partial_errors"]) == 2
    assert hybrid_body["warnings"] == [
        "graph_vertices: TimeoutError (count=1)",
        "graph_neighborhood: TimeoutError (count=1)",
    ]
    assert "db_pass" not in hybrid_resp.text
    assert "api_key" not in hybrid_resp.text


@pytest.mark.parametrize("graphspace", ["DEFAULT", "tenant_a"])
def test_thin_api_never_serves_unowned_legacy_vid_index(monkeypatch, tmp_path, graphspace):
    from hugegraph_llm.api import thin_api
    from hugegraph_llm.indices.vector_index.faiss_vector_store import FaissVectorIndex
    from hugegraph_llm.operators.index_op import build_semantic_index

    monkeypatch.setattr(build_semantic_index, "resource_path", str(tmp_path))
    monkeypatch.setattr("hugegraph_llm.indices.vector_index.faiss_vector_store.resource_path", str(tmp_path))
    monkeypatch.setattr(thin_api.huge_settings, "graph_name", "target")
    monkeypatch.setattr(thin_api.huge_settings, "graph_space", graphspace)
    monkeypatch.setattr(thin_api.huge_settings, "graph_url", "http://127.0.0.1:8080")
    monkeypatch.setattr(thin_api.index_settings, "cur_vector_index", "Faiss")

    legacy_parts = build_semantic_index.legacy_vid_index_name_parts("target")
    legacy_index = FaissVectorIndex(2)
    legacy_index.add([[1.0, 0.0]], ["1:foreign_legacy"])
    legacy_index.save_index_by_name(*legacy_parts)

    mock_embedding = Mock()
    mock_embedding.get_embedding_dim.return_value = 2
    mock_embedding.get_text_embedding.return_value = [1.0, 0.0]
    monkeypatch.setattr(
        "hugegraph_llm.models.embeddings.init_embedding.Embeddings.get_embedding",
        Mock(return_value=mock_embedding),
    )

    mock_client = Mock()
    get_hg_client_mock = Mock(return_value=mock_client)
    monkeypatch.setattr("hugegraph_llm.utils.hugegraph_utils.get_hg_client", get_hg_client_mock)

    client = _client(monkeypatch, Mock())

    search_resp = client.post(
        "/v1/vid-embeddings/search",
        json={"query": "alice", "top_k": 5, "expected_graph": "target", "expected_graphspace": graphspace},
    )
    assert search_resp.status_code == 200
    search_body = search_resp.json()
    _assert_envelope(search_body, expected_ok=True)
    assert search_body["data"]["vids"] == []
    assert search_body["data"]["count"] == 0
    assert search_body["data"]["index_generation"] == 0
    assert search_body["data"]["refreshed_at"] is None

    for mode in ("vector", "hybrid"):
        retrieve_resp = client.post(
            "/v1/retrieve-context",
            json={
                "query": "alice",
                "mode": mode,
                "top_k": 5,
                "expected_graph": "target",
                "expected_graphspace": graphspace,
            },
        )
        assert retrieve_resp.status_code == 200
        body = retrieve_resp.json()
        _assert_envelope(body, expected_ok=True)
        assert body["data"]["evidence"] == []
        assert body["data"]["coverage_status"] == "missing"
        assert body["data"]["index_generation"] == 0
        assert "hint" in body["data"]
        assert body["next_actions"]

    get_hg_client_mock.assert_not_called()
    mock_client.graph.assert_not_called()
    mock_client.traverser.assert_not_called()


def test_thin_api_fails_closed_when_graph_url_changes(monkeypatch, tmp_path):
    from hugegraph_llm.api import thin_api
    from hugegraph_llm.indices.vector_index.faiss_vector_store import FaissVectorIndex
    from hugegraph_llm.operators.index_op import build_semantic_index

    monkeypatch.setattr(build_semantic_index, "resource_path", str(tmp_path))
    monkeypatch.setattr("hugegraph_llm.indices.vector_index.faiss_vector_store.resource_path", str(tmp_path))
    monkeypatch.setattr(thin_api.huge_settings, "graph_name", "target")
    monkeypatch.setattr(thin_api.huge_settings, "graph_space", "DEFAULT")
    monkeypatch.setattr(thin_api.huge_settings, "graph_url", "http://server-a:8080")
    monkeypatch.setattr(thin_api.index_settings, "cur_vector_index", "Faiss")

    canonical_parts = build_semantic_index.vid_index_name_parts("target", "DEFAULT")
    vid_index = FaissVectorIndex(2)
    vid_index.add([[1.0, 0.0]], ["1:server_a_only"])
    vid_index.save_index_by_name(*canonical_parts)
    build_semantic_index._write_vid_index_meta(
        "target",
        "DEFAULT",
        total_vids=1,
        added_count=1,
        removed_count=0,
        graph_url="http://server-a:8080/",
        incomplete_reason="duplicate_page_token",
        backend="FaissVectorIndex",
        embed_dim=2,
    )

    mock_embedding = Mock()
    mock_embedding.get_embedding_dim.return_value = 2
    mock_embedding.get_text_embedding.return_value = [1.0, 0.0]
    monkeypatch.setattr(
        "hugegraph_llm.models.embeddings.init_embedding.Embeddings.get_embedding",
        Mock(return_value=mock_embedding),
    )
    get_hg_client_mock = Mock()
    monkeypatch.setattr("hugegraph_llm.utils.hugegraph_utils.get_hg_client", get_hg_client_mock)

    client = _client(monkeypatch, Mock())

    # Same URL (modulo casing/trailing slash) succeeds.
    monkeypatch.setattr(thin_api.huge_settings, "graph_url", "HTTP://SERVER-A:8080")
    ok_search = client.post(
        "/v1/vid-embeddings/search",
        json={"query": "alice", "top_k": 5, "expected_graph": "target", "expected_graphspace": "DEFAULT"},
    )
    assert ok_search.json()["data"]["vids"] == ["1:server_a_only"]
    assert ok_search.json()["data"]["index_generation"] == 1

    assert ok_search.json()["data"]["coverage_status"] == "partial"
    partial = client.post(
        "/v1/retrieve-context",
        json={"query": "alice", "mode": "vector", "expected_graph": "target", "expected_graphspace": "DEFAULT"},
    ).json()
    assert partial["data"]["coverage_status"] == "partial"
    assert partial["data"]["coverage_reason"] == "duplicate_page_token"
    assert partial["data"]["evidence"][0]["coverage_status"] == "partial"
    assert partial["warnings"]

    # Different graph_url fails closed everywhere.
    monkeypatch.setattr(thin_api.huge_settings, "graph_url", "http://server-b:8080")
    blocked_search = client.post(
        "/v1/vid-embeddings/search",
        json={"query": "alice", "top_k": 5, "expected_graph": "target", "expected_graphspace": "DEFAULT"},
    )
    assert blocked_search.json()["data"]["vids"] == []
    assert blocked_search.json()["data"]["index_generation"] == 0

    blocked_retrieve = client.post(
        "/v1/retrieve-context",
        json={
            "query": "alice",
            "mode": "hybrid",
            "top_k": 5,
            "expected_graph": "target",
            "expected_graphspace": "DEFAULT",
        },
    )
    body = blocked_retrieve.json()
    _assert_envelope(body, expected_ok=True)
    assert body["data"]["evidence"] == []
    assert body["data"]["coverage_status"] == "missing"
    assert body["data"]["index_generation"] == 0
    assert body["next_actions"]
    get_hg_client_mock.assert_not_called()


def test_thin_api_remote_fresh_replica_isolates_canonical_from_legacy(monkeypatch, tmp_path):
    from hugegraph_llm.api import thin_api
    from hugegraph_llm.indices.vector_index.base import VectorStoreBase
    from hugegraph_llm.operators.index_op import build_semantic_index

    monkeypatch.setattr(build_semantic_index, "resource_path", str(tmp_path))
    monkeypatch.setattr(thin_api.huge_settings, "graph_name", "target")
    monkeypatch.setattr(thin_api.huge_settings, "graph_space", "DEFAULT")
    monkeypatch.setattr(thin_api.huge_settings, "graph_url", "http://127.0.0.1:8080")

    legacy_parts = build_semantic_index.legacy_vid_index_name_parts("target")
    default_canonical = build_semantic_index.vid_index_name_parts("target", "DEFAULT")
    collections: dict[tuple[str, ...], list[str]] = {
        legacy_parts: ["1:legacy_foreign"],
        default_canonical: ["1:default_remote"],
    }

    class _FakeRemoteStore(VectorStoreBase):
        def __init__(self, vids: list[str]):
            self._vids = vids

        @staticmethod
        def exist(*name: str) -> bool:
            return tuple(name) in collections

        @staticmethod
        def from_name(embed_dim: int, *name: str, read_only: bool = False):
            return _FakeRemoteStore(collections[tuple(name)])

        def add(self, vectors, props):
            pass

        def remove(self, props):
            return 0

        def search(self, query_vector, top_k, dis_threshold=0.9):
            return list(self._vids[:top_k])

        def get_all_properties(self):
            return list(self._vids)

        def save_index_by_name(self, *name: str):
            pass

        def get_vector_index_info(self):
            return {}

        @staticmethod
        def clean(*name: str):
            collections.pop(tuple(name), None)

    mock_embedding = Mock()
    mock_embedding.get_embedding_dim.return_value = 2
    mock_embedding.get_text_embedding.return_value = [1.0, 0.0]
    monkeypatch.setattr(
        "hugegraph_llm.models.embeddings.init_embedding.Embeddings.get_embedding",
        Mock(return_value=mock_embedding),
    )
    monkeypatch.setattr(
        "hugegraph_llm.utils.vector_index_utils.get_vector_index_class",
        Mock(return_value=_FakeRemoteStore),
    )

    client = _client(monkeypatch, Mock())

    # Fresh replica (no local vid_index_meta.json) for DEFAULT uses its namespaced canonical collection.
    default_resp = client.post(
        "/v1/retrieve-context",
        json={
            "query": "alice",
            "mode": "vector",
            "top_k": 5,
            "expected_graph": "target",
            "expected_graphspace": "DEFAULT",
        },
    )
    default_body = default_resp.json()
    _assert_envelope(default_body, expected_ok=True)
    assert default_body["data"]["coverage_status"] == "ready"
    assert [item["vid"] for item in default_body["data"]["evidence"]] == ["1:default_remote"]

    # tenant_a has NO canonical collection; it must NEVER fall back to legacy or DEFAULT!
    monkeypatch.setattr(thin_api.huge_settings, "graph_space", "tenant_a")
    tenant_resp = client.post(
        "/v1/retrieve-context",
        json={
            "query": "alice",
            "mode": "vector",
            "top_k": 5,
            "expected_graph": "target",
            "expected_graphspace": "tenant_a",
        },
    )
    tenant_body = tenant_resp.json()
    _assert_envelope(tenant_body, expected_ok=True)
    assert tenant_body["data"]["coverage_status"] == "missing"
    assert tenant_body["data"]["evidence"] == []


def test_retrieve_context_api_rejects_oversized_query_and_seed_ids_before_embedding(monkeypatch):
    """Qodo #18: Direct /v1/retrieve-context bounds query length and seed_ids before embedding work."""
    from hugegraph_llm.api import thin_api

    monkeypatch.setattr(thin_api.huge_settings, "graph_name", "target")
    monkeypatch.setattr(thin_api.huge_settings, "graph_space", "DEFAULT")

    embed_spy = Mock(side_effect=AssertionError("embedding should not be invoked for invalid request"))
    monkeypatch.setattr("hugegraph_llm.models.embeddings.init_embedding.Embeddings.get_embedding", embed_spy)
    client_spy = Mock(side_effect=AssertionError("graph client should not be invoked for invalid request"))
    monkeypatch.setattr("hugegraph_llm.utils.hugegraph_utils.get_hg_client", client_spy)

    client = _client(monkeypatch, Mock())

    cases = [
        {"query": "q" * 501, "mode": "vector", "expected_graph": "target", "expected_graphspace": "DEFAULT"},
        {
            "mode": "graph",
            "seed_ids": [f"1:v{i}" for i in range(101)],
            "expected_graph": "target",
            "expected_graphspace": "DEFAULT",
        },
        {"mode": "graph", "seed_ids": [True], "expected_graph": "target", "expected_graphspace": "DEFAULT"},
        {"mode": "graph", "seed_ids": ["a" * 257], "expected_graph": "target", "expected_graphspace": "DEFAULT"},
        {"mode": "graph", "seed_ids": [{"nested": 1}], "expected_graph": "target", "expected_graphspace": "DEFAULT"},
        {"mode": "graph", "seed_ids": ["   "], "expected_graph": "target", "expected_graphspace": "DEFAULT"},
    ]
    for payload in cases:
        resp = client.post("/v1/retrieve-context", json=payload)
        assert resp.status_code == 200
        body = resp.json()
        _assert_envelope(body, expected_ok=False)
        assert body["error"]["type"] == "VALIDATION_ERROR"

    assert embed_spy.call_count == 0
    assert client_spy.call_count == 0
