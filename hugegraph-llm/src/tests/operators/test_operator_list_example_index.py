# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from unittest.mock import Mock

from hugegraph_llm.operators.operator_list import OperatorList


def test_example_index_query_wires_vector_index_class(monkeypatch):
    from hugegraph_llm.config import index_settings
    from hugegraph_llm.utils import vector_index_utils

    vector_index_class = Mock()
    vector_index_instance = Mock()
    vector_index_class.exist.return_value = True
    vector_index_class.from_name.return_value = vector_index_instance

    embedding = Mock()
    embedding.get_embedding_dim.return_value = 4

    monkeypatch.setattr(vector_index_utils, "get_vector_index_class", lambda name: vector_index_class)
    monkeypatch.setattr(index_settings, "cur_vector_index", "faiss")

    operator_list = OperatorList(None, embedding)
    operator_list.example_index_query(1)

    operator = operator_list.operators[0]
    assert operator.embedding is embedding
    assert operator.num_examples == 1
    assert operator.vector_index is vector_index_instance
    vector_index_class.exist.assert_called_once_with("gremlin_examples")
    vector_index_class.from_name.assert_called_once_with(4, "gremlin_examples")


def test_example_index_query_skips_zero_examples(monkeypatch):
    from hugegraph_llm.utils import vector_index_utils

    vector_index_class = Mock()
    monkeypatch.setattr(vector_index_utils, "get_vector_index_class", lambda name: vector_index_class)

    operator_list = OperatorList(None, Mock())
    operator_list.example_index_query(0)

    assert operator_list.operators == []
    vector_index_class.exist.assert_not_called()
