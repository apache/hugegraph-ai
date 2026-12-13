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
full HugeGraph endpoint (including a proxy path) because two deployments can
serve graphs with the same name, and the Python client preserves proxy
prefixes that may route to different servers.  Indexes built by older versions
used the bare graph name; rebuild the index once after upgrading.  The legacy
name is retained for older instances and is only removed by an explicit clean.
"""

import hashlib
from typing import List, Optional


def _normalize_server(url: str) -> str:
    value = str(url or "").strip()
    if "://" not in value:
        value = "http://" + value
    scheme, rest = value.split("://", 1)
    scheme = scheme.lower()
    authority, _, path = rest.partition("/")
    authority = authority.lower()
    if authority.startswith("["):
        end = authority.find("]")
        host = authority[1:end] if end != -1 else authority
        port = authority[end + 1 :] if end != -1 else ""
    else:
        host, separator, port_number = authority.partition(":")
        port = f":{port_number}" if separator else ""
    if (scheme == "http" and port == ":80") or (scheme == "https" and port == ":443"):
        port = ""
    if ":" in host:
        host = f"[{host}]"
    normalized = f"{scheme}://{host}{port}"
    path = path.rstrip("/")
    return f"{normalized}/{path}" if path else normalized


def graph_vids_index_name(graph_name: str, graphspace: Optional[str], url: str) -> str:
    """Return the target-scoped ``graph_vids`` index name."""

    space = str(graphspace or "").strip() or "DEFAULT"
    server = _normalize_server(url)
    digest = hashlib.sha256(f"{space}|{server}".encode("utf-8")).hexdigest()[:32]
    return f"{graph_name}_{digest}"


def graph_vids_index_name_legacy(graph_name: str, graphspace: Optional[str], url: str) -> str:
    """Return the pre-1.8 eight-hex scoped name used before the digest widened."""

    space = str(graphspace or "").strip() or "DEFAULT"
    server = _normalize_server(url)
    digest = hashlib.md5(f"{space}|{server}".encode("utf-8")).hexdigest()[:8]
    return f"{graph_name}_{digest}"


def graph_index_provenance(graph_name: str, graphspace: Optional[str], url: str) -> dict:
    """Describe the target an on-disk vector index belongs to."""

    return {
        "graph": str(graph_name or "").strip(),
        "graphspace": str(graphspace or "").strip() or "DEFAULT",
        "server": _normalize_server(url),
    }


def graph_vids_index_names(graph_name: str, graphspace: Optional[str], url: str) -> List[str]:
    """Return the scoped index name followed by the legacy bare name.

    Lookups use only the scoped name.  The legacy name is retained for the
    builder/clean paths so an old index cannot be reused by another target.
    """

    scoped = graph_vids_index_name(graph_name, graphspace, url)
    return [scoped] if scoped == graph_name else [scoped, graph_name]
