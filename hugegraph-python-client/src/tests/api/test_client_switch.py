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

"""Switch the graph and graph space without creating another client."""

import pytest
from pyhugegraph.client import PyHugeClient


def client():
    return PyHugeClient(
        "http://example.test",
        "g1",
        "admin",
        "password",
        graphspace="DEFAULT",
    )


def test_use_graph_switches_resolved_requests():
    huge = client()
    try:
        assert huge.graph().session.resolve("graph/vertices") == (
            "http://example.test/graphspaces/DEFAULT/graphs/g1/graph/vertices"
        )

        huge.use_graph("g2")

        assert huge.cfg.graph_name == "g2"
        assert huge.graph().session.resolve("graph/vertices") == (
            "http://example.test/graphspaces/DEFAULT/graphs/g2/graph/vertices"
        )
    finally:
        huge.close()


def test_use_graphspace_switches_resolved_requests_and_aliases():
    huge = client()
    try:
        huge.use_graphspace("S2")

        assert huge.cfg.graphspace == "S2"
        assert huge.cfg.gs_supported is True
        assert huge.graph().session.resolve("graph/vertices") == (
            "http://example.test/graphspaces/S2/graphs/g1/graph/vertices"
        )
        assert huge.graph().session.adapter.aliases() == {
            "graph": "S2-g1",
            "g": "__g_S2-g1",
        }
    finally:
        huge.close()


@pytest.mark.parametrize(
    "method, value",
    [
        ("use_graph", ""),
        ("use_graph", "  "),
        ("use_graph", None),
        ("use_graphspace", ""),
        ("use_graphspace", "  "),
        ("use_graphspace", None),
    ],
)
def test_switch_rejects_empty_names(method, value):
    huge = client()
    try:
        with pytest.raises(ValueError, match="non-empty string"):
            getattr(huge, method)(value)
        assert huge.cfg.graph_name == "g1"
        assert huge.cfg.graphspace == "DEFAULT"
    finally:
        huge.close()
