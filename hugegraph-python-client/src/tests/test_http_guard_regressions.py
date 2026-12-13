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
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO, UnsupportedOperation

import pytest
import requests
from pyhugegraph.utils.exceptions import ResponseTooLargeError
from pyhugegraph.utils.huge_config import HGraphConfig
from pyhugegraph.utils.huge_requests import HGraphSession, _BoundedStreamDecompressor


def _start_server(handler_cls: type[BaseHTTPRequestHandler]):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_oversized_redirect_body_enforces_byte_cap_without_requests_buffering():
    """Qodo #6: 302 responses with Location header do not bypass max_response_bytes via Response.next."""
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

        # Test both default _GuardedSession and caller-injected plain requests.Session().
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
    """Qodo #6: Retryable 502 with oversized body is closed without draining and respects byte cap."""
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
    """Qodo #13: Raw deflate stream split after its first byte falls back cleanly and enforces max_bytes."""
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
    """Qodo #17: Deadline-only guarded requests advertise gzip, deflate (not br) unless caller overrides."""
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
def test_guarded_put_replays_from_original_offset_or_returns_first_error(seekable):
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
            resp = sess.request("sample", method="PUT", data=body, max_response_bytes=1024, validator=lambda r, **kw: r)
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
