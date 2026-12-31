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

import asyncio
import logging
import os
from unittest.mock import Mock

import gradio as gr
import pytest
from fastapi import APIRouter, FastAPI, status
from fastapi.testclient import TestClient

from hugegraph_llm.api.admin_api import admin_http_api
from hugegraph_llm.config import admin_settings
from hugegraph_llm.demo.rag_demo import admin_block

pytestmark = pytest.mark.contract


async def _empty_log_stream(_log_path):
    if False:
        yield ""


def _make_client(log_stream=None):
    router = APIRouter()
    admin_http_api(router, log_stream or _empty_log_stream)
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_logs_rejects_path_traversal_before_streaming(monkeypatch):
    monkeypatch.setattr(admin_settings, "admin_token", "secure-admin-token")
    log_stream = Mock(side_effect=_empty_log_stream)
    client = _make_client(log_stream)

    response = client.post(
        "/logs",
        json={
            "admin_token": "secure-admin-token",
            "log_file": "../config_prompt.yaml",
        },
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["detail"] == "Invalid log file name."
    log_stream.assert_not_called()


def test_logs_rejects_absolute_paths_before_streaming(monkeypatch):
    monkeypatch.setattr(admin_settings, "admin_token", "secure-admin-token")
    log_stream = Mock(side_effect=_empty_log_stream)
    client = _make_client(log_stream)

    response = client.post(
        "/logs",
        json={
            "admin_token": "secure-admin-token",
            "log_file": "/etc/passwd",
        },
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["detail"] == "Invalid log file name."
    log_stream.assert_not_called()


def test_logs_rejects_default_admin_token(monkeypatch):
    monkeypatch.setattr(admin_settings, "admin_token", "xxxx")
    log_stream = Mock(side_effect=_empty_log_stream)
    client = _make_client(log_stream)

    response = client.post(
        "/logs",
        json={
            "admin_token": "xxxx",
            "log_file": "llm-server.log",
        },
    )

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json()["detail"] == "Admin token is not configured securely."
    log_stream.assert_not_called()


def test_admin_block_rejects_default_admin_token(monkeypatch):
    monkeypatch.setattr(admin_settings, "admin_token", "xxxx")
    read_log = Mock(return_value="sensitive logs")
    monkeypatch.setattr(admin_block, "read_llm_server_log", read_log)

    output = admin_block.check_password("xxxx")

    assert output[0] == ""
    assert output[-1]["value"] == "Admin token is not configured securely."
    read_log.assert_not_called()


def test_admin_block_reads_logs_with_secure_admin_token(monkeypatch):
    monkeypatch.setattr(admin_settings, "admin_token", "secure-admin-token")
    read_log = Mock(return_value="safe logs")
    monkeypatch.setattr(admin_block, "read_llm_server_log", read_log)

    output = admin_block.check_password("secure-admin-token")

    assert output[0] == "safe logs"
    read_log.assert_called_once_with()


def test_logs_streams_valid_log_file_under_logs_dir(monkeypatch):
    monkeypatch.setattr(admin_settings, "admin_token", "secure-admin-token")
    log_stream = Mock(side_effect=_empty_log_stream)
    client = _make_client(log_stream)

    response = client.post(
        "/logs",
        json={
            "admin_token": "secure-admin-token",
            "log_file": "llm-server.log",
        },
    )

    assert response.status_code == status.HTTP_200_OK
    log_stream.assert_called_once_with(os.path.join("logs", "llm-server.log"))


@pytest.fixture(scope="module")
def admin_click():
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("GRADIO_ANALYTICS_ENABLED", "false")
        with gr.Blocks() as ui:
            admin_block.create_admin_block()
    clicks = {
        ui.blocks[target].value: event
        for event in ui.fns.values()
        for target, trigger in event.targets
        if trigger == "click"
    }

    def click(label, password):
        event = clicks[label]
        inputs = [password if component.type == "password" else "" for component in event.inputs]
        return asyncio.run(ui.process_api(event, inputs))["data"]

    return click


@pytest.fixture
def server_log(tmp_path, monkeypatch, admin_click):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(admin_settings, "admin_token", "initial")
    path = tmp_path / "logs" / "llm-server.log"
    path.parent.mkdir()
    path.write_bytes(b"first\n")
    assert admin_click("Submit", "initial")[0] == "first"
    return path


def test_admin_log_buttons_read_appends_and_clear(server_log, admin_click):
    with server_log.open("ab") as stream:
        stream.write(b"second\n")
    assert admin_click("Refresh LLM Server Log", "initial")[0] == "first\nsecond"
    assert admin_click("Clear LLM Server Log", "initial")[0] == "LLM Server log cleared."
    assert server_log.read_bytes() == b""


@pytest.mark.parametrize("button", ["Submit", "Refresh LLM Server Log", "Clear LLM Server Log"])
@pytest.mark.parametrize(
    ("current", "submitted", "error"),
    [
        ("initial", "ordinary", "Incorrect password. Access denied."),
        ("rotated", "initial", "Incorrect password. Access denied."),
        ("xxxx", "xxxx", "Admin token is not configured securely."),
        ("", "", "Admin token is not configured securely."),
        (None, "initial", "Admin token is not configured securely."),
    ],
)
def test_admin_log_buttons_recheck_access(server_log, admin_click, monkeypatch, button, current, submitted, error):
    monkeypatch.setattr(admin_settings, "admin_token", current)
    # The application's file handler was opened before chdir. Point it at the same file as the buttons.
    with server_log.open("a", encoding="utf-8") as stream:
        monkeypatch.setattr(admin_block.log, "handlers", [logging.StreamHandler(stream)])
        result = admin_click(button, submitted)
    assert server_log.read_bytes() == b"first\n"
    assert result[0] == ""
    assert result[1]["visible"] is False
    assert result[-1]["visible"] is True
    assert result[-1]["value"] == error
