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

"""Warn about client tests that neither CI marker expression selects."""

import sys

import pytest


class ClientSelection:
    def __init__(self) -> None:
        self.unselected: list[str] = []

    def pytest_deselected(self, items: list[pytest.Item]) -> None:
        self.unselected.extend(item.nodeid for item in items)


def check_selection(suite: str, unit: str, integration: str) -> int:
    # Layer D is optional. A slow or skipped test alone is not an external test.
    markers = f"({unit}) or ({integration}) or external"
    selection = ClientSelection()
    status = pytest.main(["--collect-only", "-qq", "-m", markers, suite], plugins=[selection])
    # Pytest also returns 5 when the entire suite was deselected, not just when empty.
    if status == pytest.ExitCode.NO_TESTS_COLLECTED and selection.unselected:
        status = pytest.ExitCode.OK
    if status != pytest.ExitCode.OK:
        return status

    sys.stdout.write(f"Client tests outside both CI selections (excluding external): {len(selection.unselected)}\n")
    for nodeid in selection.unselected:
        escaped = nodeid.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        sys.stdout.write(f"::warning::Client test outside both CI selections: {escaped}\n")
    return status


if __name__ == "__main__":
    sys.exit(check_selection(*sys.argv[1:]))
