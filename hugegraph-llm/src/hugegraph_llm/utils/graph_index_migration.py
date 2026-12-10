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

"""Adopt a legacy graph_vids index for the target-scoped index name."""

import shutil
from pathlib import Path
from typing import Any

from hugegraph_llm.config import resource_path
from hugegraph_llm.utils.log import log


def copy_legacy_faiss_index(vector_index_class: Any, scoped_name: str, legacy_name: str) -> bool:
    """Copy a pre-scoping FAISS index without removing the legacy copy.

    Older instances can keep reading the bare-name index during a rolling
    upgrade, while new instances start from the scoped copy without paying for
    a full re-embedding.  Other vector backends keep their data server-side,
    so they still need an explicit rebuild.
    """

    if getattr(vector_index_class, "__name__", "") != "FaissVectorIndex":
        return False
    if scoped_name == legacy_name:
        return False
    source = Path(resource_path) / legacy_name / "graph_vids"
    target = Path(resource_path) / scoped_name / "graph_vids"
    if target.exists() or not source.exists():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, target)
    log.warning("Copied legacy graph_vids index %s to scoped index %s", legacy_name, scoped_name)
    return True
