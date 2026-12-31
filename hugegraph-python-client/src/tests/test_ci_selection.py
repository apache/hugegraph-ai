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

import os
import shutil
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

pytestmark = pytest.mark.unit
CHECK = Path(__file__).with_name("check_ci_selection.py")


def run_selection_check(tmp_path, source):
    shutil.copyfile(CHECK.parents[3] / "pyproject.toml", tmp_path / "pyproject.toml")
    (tmp_path / "test_sample.py").write_text("import pytest\n" + dedent(source), encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(CHECK), ".", "unit or contract", "integration and hugegraph"],
        cwd=tmp_path,
        env={**os.environ, "PYTEST_ADDOPTS": "", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        capture_output=True,
        text=True,
    )


def test_warns_only_for_test_items_outside_both_groups(tmp_path):
    result = run_selection_check(
        tmp_path,
        """
        @pytest.mark.contract
        class TestContract:
            def test_request(self): assert False

        @pytest.mark.integration
        @pytest.mark.parametrize("n", [pytest.param(1, marks=pytest.mark.hugegraph), 2])
        def test_server(n): assert False

        @pytest.mark.parametrize("n", [
            pytest.param(1, marks=pytest.mark.unit),
            pytest.param(2, marks=pytest.mark.external),
            pytest.param(3, marks=pytest.mark.slow),
            pytest.param(4, marks=pytest.mark.skip),
            pytest.param(5, marks=pytest.mark.hugegraph),
            pytest.param(6, id="unassigned%0A"),
        ])
        def test_client(n): assert False
        """,
    )
    assert result.returncode == 0, result
    warnings = [line for line in result.stdout.splitlines() if line.startswith("::warning::")]
    assert [line.split("::")[-1] for line in warnings] == [
        "test_server[2]",
        "test_client[3]",
        "test_client[4]",
        "test_client[5]",
        "test_client[unassigned%250A]",
    ]


@pytest.mark.parametrize(
    ("source", "status", "warn"),
    [
        ("@pytest.mark.unit\ndef test_new(): assert False", pytest.ExitCode.OK, False),
        ("@pytest.mark.external\ndef test_new(): assert False", pytest.ExitCode.OK, False),
        ("def test_new(): assert False", pytest.ExitCode.OK, True),
        ("", pytest.ExitCode.NO_TESTS_COLLECTED, False),
        ("raise ImportError('broken module')", pytest.ExitCode.INTERRUPTED, False),
    ],
    ids=["covered", "external-only", "unassigned-only", "empty", "import-error"],
)
def test_distinguishes_advisories_from_collection_failures(tmp_path, source, status, warn):
    result = run_selection_check(tmp_path, source)
    assert result.returncode == status, result
    assert ("::warning::" in result.stdout) is warn
    if status == pytest.ExitCode.INTERRUPTED:
        assert "ImportError: broken module" in result.stdout
    if warn:
        assert "test_sample.py::test_new" in result.stdout
