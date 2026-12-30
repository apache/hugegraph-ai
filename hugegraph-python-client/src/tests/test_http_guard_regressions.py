# Licensed to the Apache Software Foundation (ASF) under one or more
# contributor license agreements.  See the NOTICE file distributed with
# this work for additional information regarding copyright ownership.
# The ASF licenses this file to You under the Apache License, Version 2.0
# (the "License"); you may not use this file except in compliance with
# the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Regression tests for HGraphSession bounded HTTP guard edge cases."""

from __future__ import annotations

import contextlib
import gzip
import json
import threading
import time
import zlib
from collections import UserDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO, UnsupportedOperation
from types import MappingProxyType
from unittest.mock import Mock

import pytest
import requests
from pyhugegraph.client import PyHugeClient
from pyhugegraph.utils.exceptions import ResponseTooLargeError
from pyhugegraph.utils.huge_config import HGraphConfig
from pyhugegraph.utils.huge_requests import HGraphSession, _BoundedStreamDecompressor, _DeadlineReader
from pyhugegraph.utils.util import ResponseValidation
from urllib3.util.ssltransport import SSLTransport

pytestmark = pytest.mark.contract


@pytest.fixture(autouse=True)
def isolate_local_http(monkeypatch):
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


def _start_server(handler_cls: type[BaseHTTPRequestHandler]):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_oversized_redirect_body_enforces_byte_cap_without_requests_buffering():
    """302 responses with Location header do not bypass max_response_bytes via Response.next."""
    bytes_sent = {"count": 0}

    class _RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            payload = b"R" * (256 * 1024)
            self.send_response(302)
            self.send_header("Location", "/redirect-target")
            self.send_header("Content-Type", "application/json")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            chunk = b"R" * 4096
            try:
                for _ in range(len(payload) // len(chunk)):
                    self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                    self.wfile.flush()
                    bytes_sent["count"] += len(chunk)
                self.wfile.write(b"0\r\n\r\n")
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def log_message(self, format, *args):
            return

    server, _thread = _start_server(_RedirectHandler)
    try:
        host, port = server.server_address
        cfg = HGraphConfig(
            url=f"http://{host}:{port}",
            username="",
            password="",
            graph_name="hugegraph",
            graphspace="DEFAULT",
            timeout=(2, 5),
        )

        # Test both default session and caller-injected plain requests.Session().
        for injected in (None, requests.Session()):
            sess = HGraphSession(cfg, retries=0, session=injected)
            try:
                with (
                    sess.request_guard(max_response_bytes=1024, deadline_seconds=5.0),
                    pytest.raises(ResponseTooLargeError),
                ):
                    sess.request(
                        "big-redirect",
                        method="GET",
                        validator=lambda resp, **_kw: resp,
                    )
            finally:
                sess.close()
    finally:
        server.shutdown()
        server.server_close()


def test_oversized_retryable_502_closes_without_draining_and_recovers_on_retry():
    """Retryable 502 with oversized body is closed without draining and respects byte cap."""
    attempts = {"count": 0}

    class _Flaky502Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            attempts["count"] += 1
            if self.path.endswith("/recover") and attempts["count"] == 1:
                self.send_response(502)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                chunk = b"E" * 8192
                try:
                    for _ in range(64):
                        self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return
            if self.path.endswith("/always502"):
                self.send_response(502)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(128 * 1024))
                self.end_headers()
                with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
                    self.wfile.write(b"Z" * (128 * 1024))
                return
            body = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    server, _thread = _start_server(_Flaky502Handler)
    try:
        host, port = server.server_address
        cfg = HGraphConfig(
            url=f"http://{host}:{port}",
            username="",
            password="",
            graph_name="hugegraph",
            graphspace="DEFAULT",
            timeout=(2, 5),
        )
        sess = HGraphSession(cfg, retries=1, backoff_factor=0.01)
        try:
            with sess.request_guard(max_response_bytes=1024, deadline_seconds=5.0):
                res = sess.request(
                    "recover",
                    method="GET",
                    validator=lambda resp, **_kw: resp.json(),
                )
            assert res == {"status": "ok"}
            assert attempts["count"] == 2

            with (
                sess.request_guard(max_response_bytes=1024, deadline_seconds=5.0),
                pytest.raises(ResponseTooLargeError),
            ):
                sess.request(
                    "always502",
                    method="GET",
                    validator=lambda resp, **_kw: resp,
                )
        finally:
            sess.close()
    finally:
        server.shutdown()
        server.server_close()


def test_split_first_byte_raw_deflate_decodes_and_enforces_byte_cap():
    """Raw deflate stream split after its first byte falls back cleanly and enforces max_bytes."""
    raw_payload = b'{"vertices":["1:alice","1:bob"],"ok":true}' * 4
    compressor = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    raw_deflate = compressor.compress(raw_payload) + compressor.flush()

    dec = _BoundedStreamDecompressor("deflate")
    buf = bytearray()
    dec.feed(raw_deflate[:1], buf=buf, max_bytes=len(raw_payload) + 10, deadline=None)
    dec.feed(raw_deflate[1:], buf=buf, max_bytes=len(raw_payload) + 10, deadline=None)
    dec.finish(buf=buf, max_bytes=len(raw_payload) + 10, deadline=None)
    assert bytes(buf) == raw_payload

    # Same 1-byte split must still enforce max_bytes strictly.
    dec_capped = _BoundedStreamDecompressor("deflate")
    buf_capped = bytearray()
    with pytest.raises(ResponseTooLargeError):
        dec_capped.feed(raw_deflate[:1], buf=buf_capped, max_bytes=16, deadline=None)
        dec_capped.feed(raw_deflate[1:], buf=buf_capped, max_bytes=16, deadline=None)
        dec_capped.finish(buf=buf_capped, max_bytes=16, deadline=None)


def test_deadline_only_request_advertises_supported_accept_encoding():
    """Deadline-only guarded requests advertise gzip, deflate (not br) unless caller overrides."""
    seen_accept: list[str | None] = []

    class _EncodingHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen_accept.append(self.headers.get("Accept-Encoding"))
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    server, _thread = _start_server(_EncodingHandler)
    try:
        host, port = server.server_address
        cfg = HGraphConfig(
            url=f"http://{host}:{port}",
            username="",
            password="",
            graph_name="hugegraph",
            graphspace="DEFAULT",
            timeout=(2, 5),
        )
        sess = HGraphSession(cfg, retries=0)
        try:
            with sess.request_guard(deadline_seconds=5.0):
                res = sess.request("enc-default", method="GET", validator=lambda resp, **_kw: resp.json())
            assert res == {"ok": True}
            assert seen_accept[-1] == "gzip, deflate"

            with sess.request_guard(deadline_seconds=5.0):
                res2 = sess.request(
                    "enc-custom",
                    method="GET",
                    headers={"Accept-Encoding": "identity"},
                    validator=lambda resp, **_kw: resp.json(),
                )
            assert res2 == {"ok": True}
            assert seen_accept[-1] == "identity"
        finally:
            sess.close()
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("seekable", [True, False])
@pytest.mark.parametrize("disconnect", [False, True])
def test_guarded_put_replays_from_original_offset_or_returns_first_error(seekable, disconnect):
    bodies = []

    class _Body(BytesIO):
        def __len__(self):
            # Send a known Content-Length even when the stream cannot seek.
            return len(self.getvalue())

        def seek(self, offset, whence=0):
            if not seekable:
                raise UnsupportedOperation("not seekable")
            return super().seek(offset, whence)

    class _PutHandler(BaseHTTPRequestHandler):
        def do_PUT(self):
            bodies.append(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            if disconnect and len(bodies) == 1:
                self.close_connection = True
                return
            self.send_response(502 if len(bodies) == 1 else 200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format, *args):
            return

    server, _thread = _start_server(_PutHandler)
    try:
        host, port = server.server_address
        cfg = HGraphConfig(
            url=f"http://{host}:{port}",
            username="",
            password="",
            graph_name="hugegraph",
            graphspace="DEFAULT",
            timeout=(2, 5),
        )
        with contextlib.closing(HGraphSession(cfg, retries=1, backoff_factor=0)) as sess:
            body = _Body(b"skip-payload")
            body.read(5)
            if disconnect and not seekable:
                with pytest.raises(requests.ConnectionError):
                    sess.request("sample", method="PUT", data=body, max_response_bytes=1024)
            else:
                resp = sess.request(
                    "sample", method="PUT", data=body, max_response_bytes=1024, validator=lambda r, **kw: r
                )
                assert resp.status_code == (200 if seekable else 502)
            assert bodies == ([b"payload", b"payload"] if seekable else [b"payload"])
    finally:
        server.shutdown()
        server.server_close()


def test_guarded_post_does_not_retry_on_retryable_status():
    """Guarded status retries must respect retry policy allowed_methods and never replay POST writes."""
    post_attempts = {"count": 0}

    class _Post502Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            post_attempts["count"] += 1
            length = int(self.headers.get("Content-Length") or 0)
            if length > 0:
                self.rfile.read(length)
            body = b'{"message":"bad gateway"}'
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    server, _thread = _start_server(_Post502Handler)
    try:
        host, port = server.server_address
        cfg = HGraphConfig(
            url=f"http://{host}:{port}",
            username="",
            password="",
            graph_name="hugegraph",
            graphspace="DEFAULT",
            timeout=(2, 5),
        )
        sess = HGraphSession(cfg, retries=2, backoff_factor=0.01)
        try:
            with sess.request_guard(max_response_bytes=4096, deadline_seconds=5.0):
                resp = sess.request(
                    "graphs/hugegraph/graph/vertices",
                    method="POST",
                    json={"label": "person", "properties": {"name": "Alice"}},
                    validator=lambda r, **_kw: r,
                )
            assert resp.status_code == 502
            assert post_attempts["count"] == 1
        finally:
            sess.close()
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def http_client():
    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Length", "10000")
            self.send_header("Set-Cookie", "seen=yes")
            self.end_headers()

        def do_GET(self):
            body = gzip.compress(b"x" * 2048) if self.path.endswith("gzip") else b"[]"
            if self.path.endswith("slow"):
                time.sleep(0.6)
            self.send_response(200)
            if self.path.endswith("gzip"):
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            with contextlib.suppress(OSError):
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server, thread = _start_server(Handler)
    try:
        with PyHugeClient(
            f"http://127.0.0.1:{server.server_port}", "hugegraph", "", "", graphspace="DEFAULT"
        ) as client:
            yield client
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_nested_guard_tightens_and_restores_limits(http_client):
    session = http_client.session
    with session.request_guard(max_response_bytes=2048):
        with session.request_guard(max_response_bytes=128), pytest.raises(ResponseTooLargeError):
            session.request("gzip", max_response_bytes=4096)
        assert session.request("gzip", validator=lambda r, **kw: r.content) == b"x" * 2048
    with session.request_guard(max_response_bytes=1), pytest.raises(ResponseTooLargeError):
        http_client.graphs().list()
    assert http_client.graphs().list() == []


def test_shared_deadline_expires_and_resets(http_client):
    session = http_client.session
    with session.request_guard(deadline_seconds=0.15, retries=False):
        with pytest.raises(requests.exceptions.Timeout):
            session.request("slow", deadline_seconds=5)
        with pytest.raises(requests.exceptions.ReadTimeout, match="before dispatch"):
            session.request("fast")
    assert session.request("fast") == []


def test_injected_session_preserves_hooks_and_head_metadata(http_client):
    seen = []
    injected = requests.Session()
    injected.hooks["response"].append(lambda r, **kwargs: seen.append(r.status_code))
    with contextlib.closing(HGraphSession(http_client.cfg, session=injected)) as session:
        with http_client.session.request_guard(max_response_bytes=1):
            assert session.request("fast") == []
        seen.clear()
        result = session.request(
            "fast",
            method="HEAD",
            max_response_bytes=1,
            deadline_seconds=3,
            timeout=(None, 1),
            validator=lambda r, **kwargs: r,
        )
        assert result.content == b""
        assert seen == [200]
        assert injected.cookies.get("seen") == "yes"

        # An inspection hook may read the body before the standard validator.
        injected.hooks["response"].append(lambda r, **kwargs: seen.append(r.content))
        assert session.request("fast", max_response_bytes=2) == []
        assert seen[-1] == b"[]"
        with pytest.raises(ResponseTooLargeError):
            session.request("gzip", max_response_bytes=128)


def test_guarded_retries_share_one_attempt_budget():
    attempts = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            attempts.append(self.path)
            if len(attempts) == 1:
                self.close_connection = True
                return
            self.send_response(502 if len(attempts) == 2 else 200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format, *args):
            pass

    server, thread = _start_server(Handler)
    try:
        cfg = HGraphConfig(f"http://127.0.0.1:{server.server_port}", "", "", "hugegraph", "DEFAULT")
        with contextlib.closing(HGraphSession(cfg, retries=1, backoff_factor=0)) as session:
            result = session.request("mixed", deadline_seconds=3, validator=lambda r, **kw: r)
            assert result.status_code == 502
            assert len(attempts) == 2
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_truncated_gzip_does_not_return_partial_content():
    decoder = _BoundedStreamDecompressor("gzip")
    buf = bytearray()
    decoder.feed(gzip.compress(b"hello")[:-8], buf=buf, max_bytes=64, deadline=None)
    with pytest.raises(requests.exceptions.ContentDecodingError):
        decoder.finish(buf=buf, max_bytes=64, deadline=None)


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf"), True])
def test_invalid_limits_rejected_before_dispatch(bad):
    cfg = HGraphConfig("http://127.0.0.1", "", "", "hugegraph", "DEFAULT")
    with contextlib.closing(HGraphSession(cfg)) as session:
        with pytest.raises(ValueError), session.request_guard(deadline_seconds=bad):
            pass
        with pytest.raises(ValueError):
            session.request("fast", max_response_bytes=bad)


@pytest.mark.parametrize("phase", ["proxy", "env_proxy", "chunk_size", "trailer"])
def test_deadline_covers_proxy_headers_and_chunk_framing(phase, monkeypatch):
    via_proxy = phase in {"proxy", "env_proxy"}
    paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            with contextlib.suppress(OSError):
                if via_proxy:
                    self.flush_headers()
                    self.wfile.write(b"X-Test: ")
                else:
                    self.end_headers()
                    self.wfile.write(b"0\r\nX-Test: " if phase == "trailer" else b"1;test=")
                for _ in range(30):
                    self.wfile.write(b"a")
                    time.sleep(0.05)
                if via_proxy:
                    self.wfile.write(b"\r\n\r\n0\r\n\r\n")
                elif phase == "chunk_size":
                    self.wfile.write(b"\r\nx\r\n0\r\n\r\n")
                else:
                    self.wfile.write(b"\r\n\r\n")

        def log_message(self, format, *args):
            pass

    server, thread = _start_server(Handler)
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        options = {"proxies": {"http": url}} if phase == "proxy" else {}
        if phase == "env_proxy":
            monkeypatch.setenv("http_proxy", url)
            monkeypatch.setenv("no_proxy", "example.invalid")
        with PyHugeClient(url, "hugegraph", "", "", graphspace="DEFAULT") as client:
            start = time.monotonic()
            with pytest.raises(requests.exceptions.Timeout):
                client.session.request("read", deadline_seconds=0.35, retries=False, **options)
            assert time.monotonic() - start < 1.1
            assert len(paths) == 1
            if via_proxy:
                assert paths[0].startswith(url + "/")
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_injected_subclass_does_not_prepare_redirect_body():
    class DerivedSession(requests.Session):
        def send(self, request, **kwargs):
            self.seen.append(request.url)
            return super().send(request, **kwargs)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", "/next")
            self.send_header("Content-Length", "4096")
            self.end_headers()
            time.sleep(0.8)

        def log_message(self, format, *args):
            pass

    server, thread = _start_server(Handler)
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        cfg = HGraphConfig(url=url, username="", password="", graph_name="hugegraph", graphspace="DEFAULT")
        injected = DerivedSession()
        injected.seen = []
        with (
            contextlib.closing(HGraphSession(cfg, retries=0, session=injected)) as session,
            pytest.raises(ResponseTooLargeError),
        ):
            session.request("redirect", max_response_bytes=32, deadline_seconds=0.5)
        assert len(injected.seen) == 1
        assert "resolve_redirects" not in vars(injected)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("slots", [(), ("calls",)])
def test_guard_preserves_session_identity_and_state(http_client, slots):
    class CountingSession(requests.Session):
        __slots__ = slots

        def send(self, request, **kwargs):
            self.calls += 1
            return super().send(request, **kwargs)

    injected = CountingSession()
    injected.calls = 0
    with contextlib.closing(HGraphSession(http_client.cfg, session=injected)) as session:
        assert session.request("fast", max_response_bytes=2) == []
        assert session.request("fast", deadline_seconds=2) == []
        assert injected.calls == 2
        assert session.request("fast") == []
        assert injected.calls == 3


def test_nested_tls_recomputes_deadline_and_restores_outer_socket(monkeypatch):
    from pyhugegraph.utils import huge_requests

    clock = Mock(monotonic=Mock(side_effect=[10.0, 10.25, 11.1]))
    monkeypatch.setattr(huge_requests, "time", clock)
    outer = Mock()
    outer.gettimeout.return_value = 5.0
    transport = SSLTransport.__new__(SSLTransport)
    transport.socket = outer

    def receive_records(buffer):
        transport.socket.recv(len(buffer))
        transport.socket.recv(len(buffer))

    raw = Mock(readinto=Mock(side_effect=receive_records))
    with _DeadlineReader(raw, transport, 11.0) as reader, pytest.raises(TimeoutError):
        reader.readinto(bytearray(16))
    outer.settimeout.assert_called_with(0.75)
    outer.recv.assert_called_once_with(16)
    assert transport.socket is outer
    raw.close.assert_called_once()


def test_redirect_within_limit_preserves_session_hooks_and_cookies():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", "/next")
            self.send_header("Set-Cookie", "seen=yes")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"[]")

        def log_message(self, format, *args):
            pass

    server, thread = _start_server(Handler)
    try:
        cfg = HGraphConfig(f"http://127.0.0.1:{server.server_port}", "", "", "hugegraph", "DEFAULT")
        injected = requests.Session()
        seen = []
        injected.hooks["response"].append(lambda response, **kwargs: seen.append(response.status_code))
        with contextlib.closing(HGraphSession(cfg, session=injected)) as session:
            response = session.request("redirect", max_response_bytes=2, validator=lambda r, **kwargs: r)
            assert response.content == b"[]"
            assert response.next.url.endswith("/next")
            assert injected.cookies.get("seen") == "yes"
            assert seen == [302]
            raw = session.request("redirect", max_response_bytes=2, validator=ResponseValidation(content_type="raw"))
            assert raw.status_code == 302
            assert raw.content == b"[]"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_deadline_rejects_slow_upload_before_production_or_dispatch():
    received = []
    produced = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(self.path)
            while size := int(self.rfile.readline(), 16):
                self.rfile.read(size + 2)
            self.rfile.readline()
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"[]")

        def log_message(self, format, *args):
            pass

    def slow_body():
        for _ in range(4):
            time.sleep(0.25)
            produced.append(time.monotonic())
            yield b"part"

    server, thread = _start_server(Handler)
    try:
        with PyHugeClient(
            f"http://127.0.0.1:{server.server_port}", "hugegraph", "", "", graphspace="DEFAULT"
        ) as client:
            with pytest.raises(ValueError, match="deadline_seconds"):
                client.session.request("upload", method="POST", data=slow_body(), deadline_seconds=0.2)
            assert not produced
            assert not received
            assert client.session.request("upload", method="POST", data=iter([b"part"]), max_response_bytes=8) == []
            assert len(received) == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("kind", ["file", "multipart", "form_iterator", "mapping_iterator"])
def test_inherited_deadline_rejects_streams_before_preparation(http_client, kind, monkeypatch):
    body = BytesIO(b"abc")
    values = iter([1, 2])
    kwargs = {
        "file": {"data": body},
        "multipart": {"files": {"file": body}},
        "form_iterator": {"data": {"a": values}},
        "mapping_iterator": {"data": UserDict({"a": values})},
    }[kind]
    send = Mock(side_effect=AssertionError("unexpected dispatch"))
    monkeypatch.setattr(requests.Session, "send", send)
    with http_client.session.request_guard(deadline_seconds=1), pytest.raises(ValueError, match="deadline_seconds"):
        http_client.session.request("upload", method="POST", **kwargs)
    if kind in ("form_iterator", "mapping_iterator"):
        assert next(values) == 1
    else:
        assert body.tell() == 0
    send.assert_not_called()


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"data": b"body"}, b"body"),
        ({"data": bytearray(b"binary")}, b"binary"),
        ({"data": memoryview(b"view").cast("H")}, b"view"),
        ({"data": "text"}, b"text"),
        ({"json": {"a": 1}}, {"a": 1}),
        ({"data": {"a": [1, 2]}}, b"a=1&a=2"),
        ({"data": [("a", "b")]}, b"a=b"),
        ({"data": UserDict({"a": "a b&c"})}, b"a=a+b%26c"),
        ({"data": MappingProxyType({"a": (1, 2)})}, b"a=1&a=2"),
        ({"data": requests.structures.CaseInsensitiveDict({"Name": "Alice"})}, b"Name=Alice"),
        ({"data": {"a": range(3)}}, b"a=0&a=1&a=2"),
    ],
)
def test_buffered_bodies_with_deadline(kwargs, expected):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"[]")

        def log_message(self, format, *args):
            pass

    server, thread = _start_server(Handler)
    try:
        with PyHugeClient(
            f"http://127.0.0.1:{server.server_port}", "hugegraph", "", "", graphspace="DEFAULT"
        ) as client:
            assert client.session.request("upload", method="POST", deadline_seconds=2, **kwargs) == []
        assert len(received) == 1
        actual = json.loads(received[0]) if "json" in kwargs else received[0]
        assert actual == expected
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_deadline_rejects_stream_added_during_preparation(http_client, monkeypatch):
    original = requests.Session.prepare_request

    def replace_body(self, request):
        prepared = original(self, request)
        prepared.body = iter([b"chunk"])
        return prepared

    monkeypatch.setattr(requests.Session, "prepare_request", replace_body)
    dispatch = Mock(side_effect=AssertionError("unexpected dispatch"))
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", dispatch)
    with pytest.raises(ValueError, match="deadline_seconds"):
        http_client.session.request("upload", method="POST", data=b"ready", deadline_seconds=1)
    dispatch.assert_not_called()


@pytest.mark.parametrize("guard", [{"max_response_bytes": 128}, {"deadline_seconds": 2}])
@pytest.mark.parametrize("disconnect", [False, True])
def test_guarded_get_replays_iterator_query(guard, disconnect):
    targets = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            targets.append(self.path)
            if len(targets) == 1 and disconnect:
                self.close_connection = True
                return
            self.send_response(502 if len(targets) == 1 else 200)
            self.end_headers()
            self.wfile.write(b'{"edges":[]}')

        def log_message(self, format, *args):
            pass

    server, _ = _start_server(Handler)
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        with (
            PyHugeClient(url, "hugegraph", "", "", graphspace="DEFAULT") as client,
            client.session.request_guard(**guard),
        ):
            client.rest().edges.list(ids=iter(["a", "b"]))
        assert targets[0].endswith("?ids=a&ids=b")
        assert targets == [targets[0]] * 2
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("guard", [{"max_response_bytes": 128}, {"deadline_seconds": 2}])
def test_guarded_delete_rejects_json_redirect(guard):
    targets = []

    class Handler(BaseHTTPRequestHandler):
        def do_DELETE(self):
            targets.append(self.path)
            self.send_response(307)
            self.send_header("Location", "/new")
            self.end_headers()
            self.wfile.write(b'{"message":"moved"}')

        def log_message(self, format, *args):
            pass

    server, _ = _start_server(Handler)
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        with (
            PyHugeClient(url, "hugegraph", "", "", graphspace="DEFAULT") as client,
            client.session.request_guard(**guard),
        ):
            with pytest.raises(requests.HTTPError, match="307") as exc:
                client.graph().remove_vertex_by_id(42)
            assert exc.value.response.status_code == 307
        assert len(targets) == 1
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("empty_pairs", [False, True])
def test_guarded_retry_preserves_session_query_semantics(empty_pairs):
    targets = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            targets.append(self.path)
            self.send_response(502 if len(targets) == 1 else 200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format, *args):
            pass

    server, _ = _start_server(Handler)
    try:
        cfg = HGraphConfig(f"http://127.0.0.1:{server.server_port}", "", "", "hugegraph", "DEFAULT")
        injected = requests.Session()
        injected.params = {"ids": iter(["a", "b"]), "lang": "en"}
        params = iter([]) if empty_pairs else {"lang": None, "q": "x"}
        with contextlib.closing(HGraphSession(cfg, session=injected)) as session:
            session.request("sample", params=params, max_response_bytes=128)
        assert targets == [targets[0]] * 2
        assert targets[0].partition("?")[2] == ("" if empty_pairs else "ids=a&ids=b&q=x")
    finally:
        server.shutdown()
        server.server_close()
