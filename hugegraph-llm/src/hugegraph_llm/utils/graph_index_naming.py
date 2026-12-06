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

"""Stable names for graph-scoped vector indexes.

The index builder, the index info/clean paths and the semantic id lookup must
address the same ``graph_vids`` index.  The key includes the graphspace and the
HugeGraph server because two deployments can serve graphs with the same name,
and reusing the other target's vertex ids would silently return wrong results.
Previously built indexes used the bare graph name, so that name is kept as a
read-only fallback while users rebuild their indexes.
"""

import hashlib
import ipaddress
from typing import List, Optional


def _normalize_server(url: str) -> str:
    value = str(url or "").strip().lower()
    if "://" in value:
        value = value.split("://", 1)[1]
    value = value.split("/", 1)[0]
    if value.startswith("["):
        end = value.find("]")
        host, rest = (value[1:end], value[end + 1 :]) if end != -1 else (value, "")
    else:
        host, separator, port = value.partition(":")
        rest = f":{port}" if separator else ""
    try:
        if ipaddress.ip_address(host).is_loopback:
            host = "localhost"
    except ValueError:
        pass
    return host + rest


def graph_vids_index_name(graph_name: str, graphspace: Optional[str], url: str) -> str:
    """Return the target-scoped ``graph_vids`` index name."""

    space = str(graphspace or "").strip() or "DEFAULT"
    server = _normalize_server(url)
    digest = hashlib.md5(f"{space}|{server}".encode("utf-8")).hexdigest()[:8]
    return f"{graph_name}_{digest}"


def graph_vids_index_names(graph_name: str, graphspace: Optional[str], url: str) -> List[str]:
    """Return the scoped index name followed by the legacy bare name."""

    scoped = graph_vids_index_name(graph_name, graphspace, url)
    return [scoped] if scoped == graph_name else [scoped, graph_name]
