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


class HugeGraph18SchemaHTTP(requests.Session):
    """Mimic HugeGraph 1.8.0, which answers an encoded slash in a path with an empty HTTP 500."""

    def __init__(self, existing=()):
        super().__init__()
        self.existing = set(existing)
        self.requests = []

    def send(self, request, **kwargs):
        self.requests.append(request)
        parsed = urlsplit(request.url)
        response = requests.Response()
        response.request = request
        response.headers["Content-Type"] = "application/json"
        if "%2F" in parsed.path:
            response.status_code = 500
            response._content = b""
            return response
        if request.method == "GET":
            names = parse_qs(parsed.query).get("names", [])
            collection = parsed.path.rsplit("/", 1)[-1]
            if names and names[0] in self.existing:
                response.status_code = 200
                response._content = json.dumps({collection: [{"name": names[0]}]}).encode()
                return response
            response.status_code = 404
            response._content = json.dumps({"exception": "NotFoundException"}).encode()
            return response
        response.status_code = 200
        response._content = json.dumps({"ok": True}).encode()
        return response


def _config(graphspace="DEFAULT"):
    return SimpleNamespace(
        url="https://example.test/proxy",
        graph_name="g",
        graphspace=graphspace,
        gs_supported=graphspace is not None,
        username="admin",
        password="pwd",
        timeout=(0.5, 15),
    )


def _session(responses=(), *, graphspace="DEFAULT"):
    http = RecordingHTTP(responses)
    return HGraphSession(_config(graphspace), session=http), http


def _hugegraph18_session(existing=()):
    http = HugeGraph18SchemaHTTP(existing)
    return HGraphSession(_config(), session=http), http


_SCHEMA_BUILDERS = [
    ("property_key", "schema/propertykeys", lambda builder: builder.as_text()),
    ("vertex_label", "schema/vertexlabels", lambda builder: builder),
    ("edge_label", "schema/edgelabels", lambda builder: builder.source_label("person").target_label("software")),
    ("index_label", "schema/indexlabels", lambda builder: builder.on_v("person").by("name").secondary()),
]
_SCHEMA_BUILDER_PATHS = [(method, path) for method, path, _ in _SCHEMA_BUILDERS]
_SCHEMA_BUILDER_CASES = [(method, prepare) for method, _, prepare in _SCHEMA_BUILDERS]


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
def test_schema_builder_if_not_exist_probes_list_endpoint_and_remove_encodes_path_segment(
    builder_method, segment, raw_name, encoded_name
):
    session, http = _session([{"name": raw_name}, {"ok": True}])
    schema = SchemaManager(session)

    getattr(schema, builder_method)(raw_name).if_not_exist()
    getattr(schema, builder_method)(raw_name).remove()

    probe_parsed = urlsplit(http.requests[0].url)
    assert http.requests[0].method == "GET"
    assert probe_parsed.path == f"/proxy/graphspaces/DEFAULT/graphs/g/schema/{segment}"
    assert parse_qs(probe_parsed.query) == {"names": [raw_name]}
    assert probe_parsed.fragment == ""

    remove_parsed = urlsplit(http.requests[1].url)
    assert http.requests[1].method == "DELETE"
    assert remove_parsed.path == f"/proxy/graphspaces/DEFAULT/graphs/g/schema/{segment}/{encoded_name}"
    assert remove_parsed.query == ""
    assert remove_parsed.fragment == ""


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
    ("rest_operation", "builder_method"),
    [
        ("property_key.list", "property_key"),
        ("vertex_label.list", "vertex_label"),
        ("edge_label.list", "edge_label"),
        ("index_label.list", "index_label"),
    ],
)
def test_schema_builder_matches_rest_resource_url_encoding(rest_operation, builder_method):
    raw_name = "team/a?v=1#tag%25"
    session, http = _session([{}, {}])
    schema = SchemaManager(session)

    schema.request(rest_operation, params={"names": raw_name})
    getattr(schema, builder_method)(raw_name).if_not_exist()

    assert http.requests[1].url == http.requests[0].url


@pytest.mark.parametrize(("builder_method", "collection_path"), _SCHEMA_BUILDER_PATHS)
@pytest.mark.parametrize("raw_name", ["km/h", "a?b", "a%b", "a/b?c%d"])
def test_schema_builder_if_not_exist_probes_the_list_endpoint(builder_method, collection_path, raw_name):
    """The existence probe must not put the name in a path segment: 1.8.0 answers %2F with an empty 500."""
    session, http = _hugegraph18_session()
    schema = SchemaManager(session)

    getattr(schema, builder_method)(raw_name).if_not_exist()

    probe = http.requests[0]
    parsed = urlsplit(probe.url)
    assert probe.method == "GET"
    assert parsed.path == f"/proxy/graphspaces/DEFAULT/graphs/g/{collection_path}"
    assert parse_qs(parsed.query) == {"names": [raw_name]}


@pytest.mark.parametrize(("builder_method", "prepare"), _SCHEMA_BUILDER_CASES)
def test_schema_builder_if_not_exist_then_create_proceeds_for_names_with_slash(builder_method, prepare):
    session, http = _hugegraph18_session()
    schema = SchemaManager(session)

    builder = prepare(getattr(schema, builder_method)("km/h"))
    result = builder.if_not_exist().create()

    assert "success" in result
    assert [req.method for req in http.requests] == ["GET", "POST"]


@pytest.mark.parametrize(("builder_method", "prepare"), _SCHEMA_BUILDER_CASES)
def test_schema_builder_if_not_exist_detects_existing_schema(builder_method, prepare):
    session, http = _hugegraph18_session(existing={"km/h"})
    schema = SchemaManager(session)

    builder = prepare(getattr(schema, builder_method)("km/h"))
    result = builder.if_not_exist().create()

    assert "already exists" in result
    assert [req.method for req in http.requests] == ["GET"]
