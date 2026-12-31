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

from unittest.mock import MagicMock

from hugegraph_llm.utils.gremlin_literal import gremlin_literal, gremlin_literal_list


def test_gremlin_literal_escapes_quotes_and_backslashes():
    assert gremlin_literal("a'b") == "'a\\'b'"
    assert gremlin_literal("a\\") == "'a\\\\'"
    assert gremlin_literal("a\nb") == "'a\\nb'"


def test_gremlin_literal_encodes_non_finite_floats():
    assert gremlin_literal(float("nan")) == "Double.NaN"
    assert gremlin_literal(float("inf")) == "Double.POSITIVE_INFINITY"
    assert gremlin_literal(float("-inf")) == "Double.NEGATIVE_INFINITY"


def test_gremlin_literal_list_escapes_each_value():
    assert gremlin_literal_list(["a'", "b\\"]) == "['a\\'','b\\\\']"


def test_get_vertex_details_escapes_vertex_ids(monkeypatch):
    from hugegraph_llm.utils import graph_index_utils as module

    client = MagicMock()
    client.gremlin.return_value.exec.return_value = {"data": []}

    class FakeClient:
        def __new__(cls, *args, **kwargs):
            return client

    monkeypatch.setattr(module, "PyHugeClient", FakeClient)

    module.get_vertex_details(
        ["a\\"],
        {"url": "http://127.0.0.1:8080", "graph": "hugegraph"},
    )

    gremlin_query = client.gremlin.return_value.exec.call_args.kwargs["gremlin"]
    assert gremlin_query == "g.V('a\\\\').limit(20)"


def test_exact_match_vids_escapes_keywords(monkeypatch):
    from hugegraph_llm.operators.index_op import semantic_id_query as module

    client = MagicMock()
    client.schema.return_value.get_vertex_labels.return_value = []
    client.gremlin.return_value.exec.return_value = {"data": []}
    factory = MagicMock(return_value=client)
    monkeypatch.setattr(module, "PyHugeClient", factory)
    embedding = MagicMock()
    embedding.get_embedding_dim.return_value = 4
    vector_store = MagicMock()
    vector_store.from_name.return_value = MagicMock()

    query = module.SemanticIdQuery(embedding, vector_store)

    query._exact_match_vids(["a\\"])

    gremlin_query = client.gremlin.return_value.exec.call_args.args[0]
    assert gremlin_query == "g.V('a\\\\').limit(8)"
