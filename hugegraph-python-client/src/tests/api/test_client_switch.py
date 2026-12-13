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

"""Switch the graph and graph space without creating another client."""

import threading

import pytest
from pyhugegraph.client import PyHugeClient
from pyhugegraph.utils.exceptions import UnsupportedOperationError

pytestmark = pytest.mark.unit


class _VersionResponse:
    def __init__(self, core):
        self._core = core

    def json(self):
        return {"versions": {"core": self._core}}

    def raise_for_status(self):
        pass


def client():
    return PyHugeClient(
        "http://example.test",
        "g1",
        "admin",
        "password",
        graphspace="DEFAULT",
    )


def test_use_graph_switches_resolved_requests():
    huge = client()
    try:
        assert huge.graph().session.resolve("graph/vertices") == (
            "http://example.test/graphspaces/DEFAULT/graphs/g1/graph/vertices"
        )

        huge.use_graph("g2")

        assert huge.cfg.graph_name == "g2"
        assert huge.graph().session.resolve("graph/vertices") == (
            "http://example.test/graphspaces/DEFAULT/graphs/g2/graph/vertices"
        )
    finally:
        huge.close()


def test_use_graphspace_switches_resolved_requests_and_aliases():
    huge = client()
    try:
        huge.use_graphspace("S2")

        assert huge.cfg.graphspace == "S2"
        assert huge.cfg.gs_supported is True
        assert huge.graph().session.resolve("graph/vertices") == (
            "http://example.test/graphspaces/S2/graphs/g1/graph/vertices"
        )
        assert huge.graph().session.adapter.aliases() == {
            "graph": "S2-g1",
            "g": "__g_S2-g1",
        }
    finally:
        huge.close()


def test_use_graphspace_rejects_legacy_server_and_keeps_target(monkeypatch):
    monkeypatch.setattr(
        "pyhugegraph.utils.huge_config.requests.get",
        lambda *_args, **_kwargs: _VersionResponse("1.6.0"),
    )
    huge = PyHugeClient("http://example.test", "g1", "admin", "password")
    try:
        resolve = "http://example.test/graphs/g1/graph/vertices"
        assert huge.graph().session.resolve("graph/vertices") == resolve

        with pytest.raises(UnsupportedOperationError, match="does not support graph spaces"):
            huge.use_graphspace("S2")

        assert huge.cfg.graphspace is None
        assert huge.cfg.gs_supported is False
        assert huge.graph().session.resolve("graph/vertices") == resolve

        huge.use_graph("g2")
        assert huge.graph().session.resolve("graph/vertices") == ("http://example.test/graphs/g2/graph/vertices")
    finally:
        huge.close()


def test_request_does_not_hold_the_target_lock_during_send():
    huge = client()
    session = huge.graph().session
    started = threading.Event()
    release = threading.Event()

    def blocking_get(*_args, **_kwargs):
        started.set()
        assert release.wait(5)
        return object()

    session._session.get = blocking_get  # pylint: disable=protected-access
    sender = threading.Thread(target=lambda: session.request("graph/vertices", validator=lambda *_a, **_k: None))
    try:
        sender.start()
        assert started.wait(5)
        acquired = session.target_lock.acquire(blocking=False)
        assert acquired
        if acquired:
            session.target_lock.release()
        release.set()
        sender.join(5)
    finally:
        release.set()
        sender.join(5)
        huge.close()


def test_operations_share_the_hold():
    huge = client()
    session = huge.graph().session
    entered_a = threading.Event()
    entered_b = threading.Event()
    release = threading.Event()

    def operation(entered):
        with session.operation():
            entered.set()
            assert release.wait(5)

    first = threading.Thread(target=operation, args=(entered_a,))
    second = threading.Thread(target=operation, args=(entered_b,))
    try:
        first.start()
        assert entered_a.wait(5)
        second.start()
        # The second job must not wait for the first to finish.
        assert entered_b.wait(5)
        release.set()
    finally:
        release.set()
        first.join(5)
        second.join(5)
        huge.close()


def test_switch_waits_for_an_active_operation():
    huge = client()
    session = huge.graph().session
    started = threading.Event()
    release = threading.Event()
    switched = threading.Event()

    def operation():
        with session.operation():
            started.set()
            assert release.wait(5)

    def switch():
        huge.use_graphspace("S2")
        switched.set()

    worker = threading.Thread(target=operation)
    switcher = threading.Thread(target=switch)
    try:
        worker.start()
        assert started.wait(5)
        switcher.start()
        assert not switched.wait(0.2)
        release.set()
        assert switched.wait(5)
        assert huge.cfg.graphspace == "S2"
    finally:
        release.set()
        worker.join(5)
        switcher.join(5)
        huge.close()


def test_nested_operation_ignores_a_pending_switch():
    huge = client()
    session = huge.graph().session
    entered = threading.Event()
    nested = threading.Event()
    release = threading.Event()

    def job():
        with session.operation():
            entered.set()
            assert release.wait(5)
            with session.operation():
                nested.set()

    def switch():
        huge.use_graphspace("S2")

    worker = threading.Thread(target=job)
    switcher = threading.Thread(target=switch)
    try:
        worker.start()
        assert entered.wait(5)
        switcher.start()
        assert not nested.wait(0.2)
        release.set()
        # The nested entry must not wait for the pending switch.
        assert nested.wait(5)
        switcher.join(5)
        assert huge.cfg.graphspace == "S2"
    finally:
        release.set()
        worker.join(5)
        switcher.join(5)
        huge.close()


def test_overlapping_switches_do_not_deadlock():
    huge = client()
    session = huge.graph().session
    release = threading.Event()
    started = threading.Event()

    def operation():
        with session.operation():
            started.set()
            assert release.wait(5)

    switches = [threading.Thread(target=huge.use_graphspace, args=(name,)) for name in ("S1", "S2")]
    worker = threading.Thread(target=operation)
    try:
        worker.start()
        assert started.wait(5)
        for switcher in switches:
            switcher.start()
        release.set()
        for switcher in switches:
            switcher.join(5)
        assert huge.cfg.graphspace in ("S1", "S2")
    finally:
        release.set()
        worker.join(5)
        huge.close()


def test_switch_waits_for_an_in_flight_target():
    huge = client()
    session = huge.graph().session
    started = threading.Event()
    release = threading.Event()
    switched = threading.Event()

    def hold_target():
        with session.target_lock:
            started.set()
            assert release.wait(5)

    def switch():
        huge.use_graphspace("S2")
        switched.set()

    holder = threading.Thread(target=hold_target)
    switcher = threading.Thread(target=switch)
    try:
        holder.start()
        assert started.wait(5)
        switcher.start()
        assert not switched.wait(0.2)
        release.set()
        assert switched.wait(5)
        assert huge.cfg.graphspace == "S2"
    finally:
        release.set()
        holder.join(5)
        switcher.join(5)
        huge.close()


@pytest.mark.parametrize(
    "method, value",
    [
        ("use_graph", ""),
        ("use_graph", "  "),
        ("use_graph", None),
        ("use_graphspace", ""),
        ("use_graphspace", "  "),
        ("use_graphspace", None),
    ],
)
def test_switch_rejects_empty_names(method, value):
    huge = client()
    try:
        with pytest.raises(ValueError, match="non-empty string"):
            getattr(huge, method)(value)
        assert huge.cfg.graph_name == "g1"
        assert huge.cfg.graphspace == "DEFAULT"
    finally:
        huge.close()
