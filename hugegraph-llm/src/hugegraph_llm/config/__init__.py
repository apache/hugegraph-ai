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


__all__ = [
    "huge_settings",
    "admin_settings",
    "llm_settings",
    "resource_path",
    "resource_file",
    "index_settings",
    "runtime_config_lock",
    "snapshot_llm_settings",
    "snapshot_index_settings",
]

import threading

from .admin_config import AdminConfig
from .hugegraph_config import HugeGraphConfig
from .index_config import IndexConfig
from .llm_config import LLMConfig
from .paths import resolve_resource_path, resource_file
from .prompt_config import PromptConfig

resource_path = str(resolve_resource_path())

llm_settings = LLMConfig()
prompt = PromptConfig(llm_settings)
prompt.ensure_yaml_file_exists()

huge_settings = HugeGraphConfig()
admin_settings = AdminConfig()
index_settings = IndexConfig()
# Shared by configuration transactions, graph runtime operations, and reviewed
# extraction snapshots. Model inference in reviewed extraction does not hold it.
runtime_config_lock = threading.RLock()


def snapshot_llm_settings() -> LLMConfig:
    """Copy one complete LLM configuration under the shared runtime lock."""
    with runtime_config_lock:
        return llm_settings.model_copy(deep=True)


def snapshot_index_settings() -> IndexConfig:
    """Copy one complete vector-index configuration under the shared runtime lock.

    Connection code passes host, port and credentials from one snapshot, so a
    concurrent `refresh_settings_snapshot()` cannot mix an old endpoint with
    new credentials (or send a credential to the wrong store).
    """
    with runtime_config_lock:
        return index_settings.model_copy(deep=True)
