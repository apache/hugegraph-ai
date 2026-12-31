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

"""Serialization shared by every writer of the ``gremlin_examples`` index."""

import hashlib
import os
import tempfile
import threading
import time
from contextlib import contextmanager

from hugegraph_llm.config import resource_path

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None
try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None

EXAMPLE_INDEX_NAME = "gremlin_examples"
# Serialize the check/build/save within a process and across processes that
# share the resource path.
_EXAMPLE_INDEX_INIT_LOCK = threading.Lock()


def example_index_lock_path(root: str | None = None) -> str:
    root_path = resource_path if root is None else root
    key = hashlib.sha256(str(root_path).encode("utf-8")).hexdigest()[:16]
    base = tempfile.gettempdir().rstrip("/\\") + os.sep + "hugegraph_llm_example_locks"
    return base + os.sep + f"{key}_{EXAMPLE_INDEX_NAME}.lock"


@contextmanager
def gremlin_example_index_lock(root: str | None = None):
    """Coordinate all processes that read/write the gremlin example index."""

    path = example_index_lock_path(root)
    os.makedirs(path.rsplit(os.sep, 1)[0], exist_ok=True)
    with _EXAMPLE_INDEX_INIT_LOCK, open(path, "a+b") as handle:
        if msvcrt is not None:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
        elif fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if msvcrt is not None:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            elif fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
