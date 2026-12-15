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

from hugegraph_llm.utils.graph_index_naming import (
    graph_vids_index_name,
    graph_vids_index_name_legacy,
    graph_vids_index_names,
)


def test_index_name_is_scoped_by_graphspace_and_server():
    default_name = graph_vids_index_name("hugegraph", None, "http://127.0.0.1:8080")
    default_slash = graph_vids_index_name("hugegraph", "DEFAULT", "http://127.0.0.1:8080/")
    localhost_alias = graph_vids_index_name("hugegraph", None, "http://localhost:8080")
    other_space = graph_vids_index_name("hugegraph", "space_a", "http://127.0.0.1:8080")
    other_server = graph_vids_index_name("hugegraph", None, "http://other:8080")
    proxy_a = graph_vids_index_name("hugegraph", None, "http://proxy:8080/a")
    proxy_b = graph_vids_index_name("hugegraph", None, "http://proxy:8080/b")
    proxy_upper = graph_vids_index_name("hugegraph", None, "http://proxy:8080/A")
    other_loopback = graph_vids_index_name("hugegraph", None, "http://127.0.0.2:8080")

    assert default_name == default_slash
    assert default_name != localhost_alias
    assert default_name != other_space
    assert default_name != other_server
    assert proxy_a != proxy_b
    assert proxy_a != proxy_upper
    assert proxy_a != default_name
    assert other_loopback != default_name
    assert default_name.startswith("hugegraph_")
    # The old eight-hex digest collided for these two hosts; the wider digest
    # must keep them apart.
    first = graph_vids_index_name("hugegraph", "DEFAULT", "http://server33340:8080")
    second = graph_vids_index_name("hugegraph", "DEFAULT", "http://server82074:8080")
    assert first != second
    assert graph_vids_index_name_legacy(
        "hugegraph", "DEFAULT", "http://server33340:8080"
    ) == graph_vids_index_name_legacy("hugegraph", "DEFAULT", "http://server82074:8080")


def test_index_names_include_legacy_name_for_cleanup():
    names = graph_vids_index_names("hugegraph", "space_a", "http://127.0.0.1:8080")

    assert names[0].startswith("hugegraph_")
    assert names[1] == "hugegraph"
    assert len(names) == 2
