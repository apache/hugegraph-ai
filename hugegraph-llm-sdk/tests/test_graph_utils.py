# Licensed to the Apache Software Foundation (ASF) under one or more
# contributor license agreements. See the NOTICE file distributed with
# this work for additional information regarding copyright ownership.
# The ASF licenses this file to You under the Apache License, Version 2.0
# (the "License"); you may not use this file except in compliance with
# the License. You may obtain a copy of the License at
#     http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import sys

import pytest

from hugegraph_llm_sdk.graph_utils import primary_key_id

PERSON = {"id": 1, "name": "person", "primary_keys": ["name", "city"]}


@pytest.mark.parametrize(
    ("vertex_label", "properties", "expected"),
    [
        (PERSON, {"name": "Alice", "city": "Beijing"}, "1:Alice!Beijing"),
        (PERSON | {"id_strategy": "primary_key"}, {"name": "Alice", "city": "Beijing"}, "1:Alice!Beijing"),
        (PERSON | {"id": "a:b"}, {"name": "p!q", "city": "r:s"}, "a`:b:p`!q!r`:s"),
        (PERSON | {"id_strategy": "CUSTOMIZE_STRING"}, {"name": "Alice", "city": "Beijing"}, None),
        (PERSON, {"name": "Alice", "city": ""}, None),
        (PERSON, {"name": "Alice"}, None),
        ({"name": "person", "primary_keys": ["name"]}, {"name": "Alice"}, None),
        (PERSON | {"primary_keys": []}, {"name": "Alice"}, None),
    ],
)
def test_primary_key_id_escapes_text_keys_like_hugegraph_splicing(vertex_label, properties, expected):
    assert primary_key_id(vertex_label, properties) == expected


@pytest.mark.parametrize(
    ("data_type", "value", "expected"),
    [
        # Expected numeric values come from HugeGraph's LongEncodingTest.
        ("INT", 0, "1:10"),
        ("INT", 23, "1:1N"),
        ("INT", 1234, "1:2JI"),
        ("BYTE", 127, "1:21~"),
        ("BYTE", -128, "1:0B7~~~~~~~~z0"),
        ("INT", -1, "1:0B7~~~~~~~~~~"),
        ("INT", 2**31 - 1, "1:61~~~~~"),
        ("LONG", 2**63 - 1, "1:B7~~~~~~~~~~"),
        ("LONG", -(2**63), "1:010"),
        (None, 1234, "1:2JI"),
        ("BOOLEAN", True, "1:true"),
        ("BOOLEAN", False, "1:false"),
        ("TEXT", "1234", "1:1234"),
        ("DOUBLE", 1.234, "1:B3~okcR8i3aO"),
        ("DOUBLE", 2.1, "1:B400oCoCoCoD"),
        ("DOUBLE", sys.float_info.max, "1:B7~k~~~~~~~~"),
        ("DOUBLE", 5e-324, "1:11"),
        ("FLOAT", 3.1415926, "1:610IG~Q"),
        ("FLOAT", -1, "1:0B7~~~~~0V~~~"),
        ("FLOAT", float.fromhex("0x1.fffffep+127"), "1:61~V~~~"),
        ("DATE", 1545062400000, "1:7MUxuK00"),
        # The server timezone decides this ID, so the text stays as written.
        ("DATE", "2018-12-18", "1:2018-12-18"),
        # Values the declared type cannot hold stay readable for validation.
        ("FLOAT", 1e300, "1:1e+300"),
        ("DOUBLE", 10**400, f"1:{10**400}"),
        ("LONG", 2**63, f"1:{2**63}"),
    ],
)
def test_primary_key_id_matches_server_value_encoding(data_type, value, expected):
    label = {"id": 1, "name": "order", "primary_keys": ["key"]}
    property_keys = {"key": {"name": "key", "data_type": data_type}} if data_type else None

    assert primary_key_id(label, {"key": value}, property_keys) == expected
