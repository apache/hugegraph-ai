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

import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from pyhugegraph.api.schema import SchemaManager
from pyhugegraph.api.services import ServicesManager
from pyhugegraph.structure.services_data import ServiceCreateParameters
from pyhugegraph.utils.exceptions import UnsupportedOperationError
from pyhugegraph.utils.huge_requests import HGraphSession

pytestmark = pytest.mark.unit


class RecordingHTTP(requests.Session):
    def __init__(self, responses=()):
        super().__init__()
        self.responses = list(responses)
        self.requests = []

    def send(self, request, **kwargs):
        self.requests.append(request)
        response = requests.Response()
        response.status_code = 200
        response.request = request
        response._content = json.dumps(self.responses.pop(0) if self.responses else {"ok": True}).encode()
        response.headers["Content-Type"] = "application/json"
        return response


def _session(responses=(), *, graphspace="DEFAULT"):
    http = RecordingHTTP(responses)
    cfg = SimpleNamespace(
        url="https://example.test/proxy",
        graph_name="g",
        graphspace=graphspace,
        gs_supported=graphspace is not None,
        username="admin",
        password="pwd",
        timeout=(0.5, 15),
    )
    return HGraphSession(cfg, session=http), http


@pytest.mark.parametrize(
    ("builder_method", "segment"),
    [
        ("property_key", "propertykeys"),
        ("vertex_label", "vertexlabels"),
        ("edge_label", "edgelabels"),
        ("index_label", "indexlabels"),
    ],
)
@pytest.mark.parametrize(
    ("raw_name", "encoded_name"),
    [
        ("a/b?c#d%e", "a%2Fb%3Fc%23d%25e"),
        ("../vertexlabels/person", "..%2Fvertexlabels%2Fperson"),
        ("trailing/", "trailing%2F"),
        ("人/物", "%E4%BA%BA%2F%E7%89%A9"),
    ],
)
def test_schema_builder_if_not_exist_and_remove_encode_path_segment(builder_method, segment, raw_name, encoded_name):
    session, http = _session([{"name": raw_name}, {"ok": True}])
    schema = SchemaManager(session)

    getattr(schema, builder_method)(raw_name).if_not_exist()
    getattr(schema, builder_method)(raw_name).remove()

    expected_path = f"/proxy/graphspaces/DEFAULT/graphs/g/schema/{segment}/{encoded_name}"
    for req, expected_method in zip(http.requests, ("GET", "DELETE"), strict=True):
        parsed = urlsplit(req.url)
        assert req.method == expected_method
        assert parsed.path == expected_path
        assert parsed.query == ""
        assert parsed.fragment == ""


@pytest.mark.parametrize(
    ("builder_method", "segment"),
    [
        ("property_key", "propertykeys"),
        ("vertex_label", "vertexlabels"),
        ("edge_label", "edgelabels"),
    ],
)
@pytest.mark.parametrize("action", ["append", "eliminate"])
def test_schema_builder_append_and_eliminate_preserve_action_and_raw_body_name(builder_method, segment, action):
    raw_name = "a/b?x=1#frag%20"
    encoded_name = "a%2Fb%3Fx%3D1%23frag%2520"
    session, http = _session([{"ok": True}])
    builder = getattr(SchemaManager(session), builder_method)(raw_name).userdata("k", "v")

    getattr(builder, action)()

    req = http.requests[0]
    parsed = urlsplit(req.url)
    assert req.method == "PUT"
    assert parsed.path.rstrip("/") == f"/proxy/graphspaces/DEFAULT/graphs/g/schema/{segment}/{encoded_name}"
    assert parse_qs(parsed.query) == {"action": [action]}
    assert parsed.fragment == ""
    assert json.loads(req.body)["name"] == raw_name


def test_services_manager_encodes_graphspace_service_and_confirm_query():
    raw_space = "SPACE/1?a=1#frag"
    encoded_space = "SPACE%2F1%3Fa%3D1%23frag"
    raw_service = "svc/2?b=2#tail%50"
    encoded_service = "svc%2F2%3Fb%3D2%23tail%2550"
    session, http = _session([{"ok": True}] * 4)
    services = ServicesManager(session)
    body = ServiceCreateParameters(name="svc", description="test")

    services.create_services(raw_space, body)
    services.list_services(raw_space)
    services.get_service(raw_space, raw_service)
    services.delete_service(raw_space, raw_service)

    create_parsed = urlsplit(http.requests[0].url)
    assert http.requests[0].method == "POST"
    assert create_parsed.path == f"/proxy/graphspaces/{encoded_space}/services"
    assert create_parsed.query == ""
    assert create_parsed.fragment == ""

    list_parsed = urlsplit(http.requests[1].url)
    assert http.requests[1].method == "GET"
    assert list_parsed.path == f"/proxy/graphspaces/{encoded_space}/services"
    assert list_parsed.query == ""
    assert list_parsed.fragment == ""

    get_parsed = urlsplit(http.requests[2].url)
    assert http.requests[2].method == "GET"
    assert get_parsed.path == f"/proxy/graphspaces/{encoded_space}/services/{encoded_service}"
    assert get_parsed.query == ""
    assert get_parsed.fragment == ""

    delete_parsed = urlsplit(http.requests[3].url)
    assert http.requests[3].method == "DELETE"
    assert delete_parsed.path == f"/proxy/graphspaces/{encoded_space}/services/{encoded_service}"
    assert parse_qs(delete_parsed.query) == {"confirm_message": ["I'm sure to delete the service"]}
    assert delete_parsed.fragment == ""


@pytest.mark.parametrize("crafted_space", ["SPACE/auth/users", "SPACE/graphs/hugegraph"])
def test_services_manager_cannot_bypass_legacy_profile_guard_via_slashes(crafted_space):
    session, http = _session(graphspace=None)
    services = ServicesManager(session)
    body = ServiceCreateParameters(name="svc", description="test")

    for call in (
        lambda: services.create_services(crafted_space, body),
        lambda: services.list_services(crafted_space),
        lambda: services.get_service(crafted_space, "svc"),
        lambda: services.delete_service(crafted_space, "svc"),
    ):
        with pytest.raises(UnsupportedOperationError, match="graphspace-enabled"):
            call()

    assert http.requests == []


@pytest.mark.parametrize(
    ("getter_method", "builder_method"),
    [
        ("get_property_key", "property_key"),
        ("get_vertex_label", "vertex_label"),
        ("get_edge_label", "edge_label"),
        ("get_index_label", "index_label"),
    ],
)
def test_schema_builder_matches_rest_resource_url_encoding(getter_method, builder_method):
    raw_name = "team/a?v=1#tag%25"
    session, http = _session([{}, {}])
    schema = SchemaManager(session)

    getattr(schema, getter_method)(raw_name)
    getattr(schema, builder_method)(raw_name).if_not_exist()

    assert http.requests[1].url == http.requests[0].url
