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


import contextlib
import io
import logging
import math
import time
import zlib
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from http.client import HTTPResponse
from typing import Any

import requests
import urllib3
from requests.adapters import HTTPAdapter
from requests.structures import CaseInsensitiveDict
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.util.retry import Retry
from urllib3.util.ssltransport import SSLTransport
from urllib3.util.timeout import Timeout as Urllib3Timeout

from pyhugegraph.utils.authentication import request_auth
from pyhugegraph.utils.compat import ServerAdapter
from pyhugegraph.utils.constants import Constants
from pyhugegraph.utils.exceptions import ResponseTooLargeError
from pyhugegraph.utils.huge_config import HGraphConfig, normalize_timeout
from pyhugegraph.utils.log import log
from pyhugegraph.utils.util import ResponseValidation, redact_sensitive_data


def _tighten_response_socket_timeout(response: requests.Response, effective_deadline: float) -> None:
    remaining = effective_deadline - time.monotonic()
    if remaining <= 0:
        raise requests.exceptions.ReadTimeout("Response exceeded total deadline")
    try:
        sock = getattr(getattr(getattr(getattr(response, "raw", None), "_fp", None), "fp", None), "raw", None)
        sock = getattr(sock, "_sock", None)
        if sock is not None and hasattr(sock, "settimeout"):
            existing = sock.gettimeout() if hasattr(sock, "gettimeout") else None
            target = remaining if existing is None else min(existing, remaining)
            sock.settimeout(target)
    except Exception:
        pass


_REQUEST_RETRIES: ContextVar[bool] = ContextVar("hugegraph_request_retries", default=True)
_REQUEST_DEADLINE: ContextVar[float | None] = ContextVar("hugegraph_request_deadline", default=None)
_REQUEST_MAX_BYTES: ContextVar[int | None] = ContextVar("hugegraph_request_max_bytes", default=None)


def _close_response_without_draining(response: requests.Response) -> None:
    """Close an unconsumed response and its underlying socket without draining the body."""
    raw = getattr(response, "raw", None)
    if raw is not None:
        fp = getattr(raw, "_fp", None)
        if fp is not None:
            with contextlib.suppress(Exception):
                fp.close()
        conn = getattr(raw, "_connection", None)
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()
        with contextlib.suppress(Exception):
            raw.close()
    with contextlib.suppress(Exception):
        response.close()


def _limit_read_timeout(sock, deadline: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Response exceeded total deadline")
    timeout = sock.gettimeout()
    if timeout is None or remaining < timeout:
        sock.settimeout(remaining)


class _ProxyReadSocket:
    """SSLTransport can receive several outer TLS records during a single read."""

    def __init__(self, sock, deadline: float):
        self._sock = sock
        self._deadline = deadline

    def recv(self, size):
        _limit_read_timeout(self._sock, self._deadline)
        return self._sock.recv(size)

    def __getattr__(self, name):
        return getattr(self._sock, name)


class _DeadlineReader(io.RawIOBase):
    """Recompute the remaining time before every receive, including HTTP framing."""

    def __init__(self, raw, sock, deadline: float):
        self._raw = raw
        self._sock = sock
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, buffer):
        _limit_read_timeout(self._sock, self._deadline)
        if not isinstance(self._sock, SSLTransport):
            return self._raw.readinto(buffer)
        # The connection belongs exclusively to this response during readinto.
        outer = self._sock.socket
        self._sock.socket = _ProxyReadSocket(outer, self._deadline)
        try:
            return self._raw.readinto(buffer)
        finally:
            self._sock.socket = outer

    def close(self) -> None:
        if self.closed:
            return
        try:
            self._raw.close()
        finally:
            super().close()


class _DeadlineResponse(HTTPResponse):
    def __init__(self, sock, *args, **kwargs):
        super().__init__(sock, *args, **kwargs)
        deadline = _REQUEST_DEADLINE.get()
        if deadline is not None:
            # No bytes have been buffered yet. Keep the original socket file's
            # ownership and let HTTPResponse close it before pool reuse.
            self.fp = io.BufferedReader(_DeadlineReader(self.fp.detach(), sock, deadline))


class _DeadlineHTTPConnection(HTTPConnection):
    response_class = _DeadlineResponse


class _DeadlineHTTPSConnection(HTTPSConnection):
    response_class = _DeadlineResponse


class _DeadlineHTTPConnectionPool(urllib3.HTTPConnectionPool):
    ConnectionCls = _DeadlineHTTPConnection


class _DeadlineHTTPSConnectionPool(urllib3.HTTPSConnectionPool):
    ConnectionCls = _DeadlineHTTPSConnection


def _validate_limits(max_response_bytes: int | None, deadline_seconds: float | None) -> None:
    if max_response_bytes is not None and (type(max_response_bytes) is not int or max_response_bytes <= 0):
        raise ValueError("max_response_bytes must be a positive integer")
    if deadline_seconds is not None and (
        isinstance(deadline_seconds, bool) or not math.isfinite(deadline_seconds) or deadline_seconds <= 0
    ):
        raise ValueError("deadline_seconds must be positive and finite")


class _BoundedStreamDecompressor:
    """Incrementally decompress gzip/deflate wire streams with a hard output byte cap."""

    def __init__(self, encoding: str) -> None:
        self._encoding = encoding
        self._mode = "identity"
        self._decompressor: Any = None
        self._deflate_undecided = False
        self._deflate_prefix = bytearray()
        if encoding in {"", "identity"}:
            self._mode = "identity"
        elif encoding in {"gzip", "x-gzip"}:
            self._mode = "gzip"
            self._decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif encoding == "deflate":
            self._mode = "deflate"
            self._deflate_undecided = True
            self._decompressor = zlib.decompressobj(zlib.MAX_WBITS)
        else:
            raise requests.exceptions.ContentDecodingError(
                f"Unsupported Content-Encoding {encoding!r} under bounded response guard"
            )

    def feed(
        self,
        chunk: bytes,
        *,
        buf: bytearray,
        max_bytes: int | None,
        deadline: float | None,
    ) -> None:
        if not chunk:
            return
        if self._mode == "identity":
            buf.extend(chunk)
            if max_bytes is not None and len(buf) > max_bytes:
                raise ResponseTooLargeError(max_bytes, actual_bytes=len(buf))
            return

        data = chunk
        while data:
            if deadline is not None and time.monotonic() > deadline:
                raise requests.exceptions.ReadTimeout("Response exceeded total deadline")
            max_len = (max_bytes - len(buf)) + 1 if max_bytes is not None else 0
            if self._deflate_undecided:
                self._deflate_prefix.extend(data)
            try:
                out = self._decompressor.decompress(data, max_len)
                if self._deflate_undecided and (out or self._decompressor.eof or len(self._deflate_prefix) > 64):
                    self._deflate_undecided = False
                    self._deflate_prefix.clear()
            except zlib.error as exc:
                if self._mode == "deflate" and self._deflate_undecided:
                    # RFC 7230 fallback for raw deflate streams without zlib header,
                    # replaying the full buffered prefix (including split 1-byte reads).
                    replay = bytes(self._deflate_prefix)
                    self._deflate_undecided = False
                    self._deflate_prefix.clear()
                    self._decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
                    try:
                        out = self._decompressor.decompress(replay, max_len)
                    except zlib.error as raw_exc:
                        raise requests.exceptions.ContentDecodingError(raw_exc) from raw_exc
                else:
                    raise requests.exceptions.ContentDecodingError(exc) from exc
            if out:
                buf.extend(out)
            if max_bytes is not None and (len(buf) > max_bytes or self._decompressor.unconsumed_tail):
                raise ResponseTooLargeError(max_bytes, actual_bytes=len(buf))
            if self._mode == "gzip" and self._decompressor.eof and self._decompressor.unused_data:
                data = self._decompressor.unused_data
                self._decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
            else:
                break

    def finish(
        self,
        *,
        buf: bytearray,
        max_bytes: int | None,
        deadline: float | None,
    ) -> None:
        if self._mode == "identity" or self._decompressor is None:
            return
        if deadline is not None and time.monotonic() > deadline:
            raise requests.exceptions.ReadTimeout("Response exceeded total deadline")
        # feed() consumes all input with a bounded output buffer. A complete
        # stream must have reached its trailer without requiring a large flush.
        if not self._decompressor.eof:
            raise requests.exceptions.ContentDecodingError("Incomplete compressed response")


class _RetryAdapter(HTTPAdapter):
    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)
        self._install_deadline_pools(self.poolmanager)

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        manager = super().proxy_manager_for(proxy, **proxy_kwargs)
        # Preserve specialized transports such as SOCKS.
        if manager.pool_classes_by_scheme.get("http") is urllib3.HTTPConnectionPool:
            self._install_deadline_pools(manager)
        return manager

    @staticmethod
    def _install_deadline_pools(manager):
        pools = manager.pool_classes_by_scheme.copy()
        pools["http"] = _DeadlineHTTPConnectionPool
        pools["https"] = _DeadlineHTTPSConnectionPool
        manager.pool_classes_by_scheme = pools

    def __copy__(self):
        # HTTPAdapter's pickle hooks recreate pools; bypass them for this
        # request-local policy copy and retain the original pool ownership.
        adapter = type(self).__new__(type(self))
        adapter.__dict__.update(self.__dict__)
        return adapter

    def send(self, request, *args, **kwargs):
        # Requests has no per-request retry option. A context-local policy and a
        # shallow adapter copy retain the same pools without mutating other calls.
        adapter = self
        deadline = _REQUEST_DEADLINE.get()
        max_bytes = _REQUEST_MAX_BYTES.get()
        guarded = deadline is not None or max_bytes is not None
        if guarded or not _REQUEST_RETRIES.get():
            # Guarded calls share one retry counter across transport and status errors.
            adapter = copy(self)
            adapter.max_retries = (
                Retry(total=0, read=False, respect_retry_after_header=False) if guarded else Retry(total=0)
            )
        if deadline is not None:
            # A custom Session or auth handler can replace the prepared body.
            if request.body is not None and not isinstance(request.body, (str, bytes, bytearray)):
                raise ValueError("deadline_seconds requires a buffered request body")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise requests.exceptions.ReadTimeout("Request deadline exceeded before dispatch", request=request)
            timeout = kwargs.get("timeout")
            if isinstance(timeout, Urllib3Timeout):
                timeout = timeout.clone()
                timeout.total = remaining if timeout.total is None else min(timeout.total, remaining)
                kwargs["timeout"] = timeout
            else:
                connect, read = timeout if isinstance(timeout, tuple) else (timeout, timeout)
                kwargs["timeout"] = Urllib3Timeout(total=remaining, connect=connect, read=read)
        response = HTTPAdapter.send(adapter, request, *args, **kwargs)
        if guarded and response.is_redirect:
            # Requests reads the body to prepare Response.next even when redirects
            # are disabled. Bound it before returning to the original Session.
            _read_guarded_response(response, request.method, max_bytes, deadline)
        return response


def _prepare_deadline_upload(kwargs: dict[str, Any]) -> None:
    """Reject uploads that Requests could consume before the adapter sees them."""
    data = kwargs.get("data")
    if kwargs.get("files"):
        raise ValueError("deadline_seconds does not support multipart uploads")
    if data is None or isinstance(data, (bytes, str, bytearray)):
        return

    if isinstance(data, memoryview):
        # Requests uses len(data) as Content-Length, which may count non-byte elements.
        kwargs["data"] = data.tobytes()
        return

    # Inspect the values as well as the outer form without consuming iterators.
    if isinstance(data, (Mapping, list, tuple)) and not hasattr(data, "read"):
        fields = data.items() if isinstance(data, Mapping) else data
        for pair in fields:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                break
            value = pair[1]
            if hasattr(value, "__iter__") and not isinstance(value, (str, bytes, list, tuple, range)):
                break
        else:
            return
    raise ValueError("deadline_seconds requires a buffered request body. Materialize streaming data before dispatch.")


def _replayable_params(params, defaults):
    """Snapshot query pairs and multi-value fields before Requests consumes them."""
    if isinstance(params, (str, bytes)):
        return params
    mapping = isinstance(params, Mapping)
    if mapping and isinstance(defaults, Mapping):
        # Keep explicit None overrides so Requests drops those session keys.
        params = {**defaults, **params}
    pairs = params.items() if mapping else params
    fields = [
        (key, list(value) if isinstance(value, Iterable) and not isinstance(value, (str, bytes)) else value)
        for key, value in pairs
    ]
    if mapping:
        return dict(fields)
    # A truthy iterator of pairs bypasses Session.params even when empty.
    # An empty list would be replaced with {} by Session.request.
    return fields or iter(())


def _retry_body_position(kwargs: dict[str, Any]) -> tuple[bool, int | None]:
    """A guarded retry prepares a new request, so its input must be replayable."""
    if kwargs.get("files"):
        # Multipart preparation can consume several streams at once.
        return False, None
    data = kwargs.get("data")
    if data is None or isinstance(data, (bytes, bytearray, str)):
        return True, None
    if callable(getattr(data, "seek", None)) and callable(getattr(data, "tell", None)):
        try:
            position = data.tell()
        except (OSError, ValueError):
            return False, None
        if isinstance(position, int) and position >= 0:
            return True, position
    # One-shot iterables can also be nested inside form fields.
    return False, None


def _read_guarded_response(
    response: requests.Response, method: str, max_bytes: int | None, deadline: float | None
) -> None:
    """Read and close a bounded response before handing it to the usual validator."""
    try:
        if deadline is not None and time.monotonic() >= deadline:
            raise requests.exceptions.ReadTimeout("Response exceeded total deadline")
        # Session response hooks run before the validator and may have cached
        # the decoded body already. Reading the raw stream again would lose it.
        if getattr(response, "_content_consumed", False) and isinstance(response._content, bytes):
            if max_bytes is not None and len(response._content) > max_bytes:
                raise ResponseTooLargeError(max_bytes, actual_bytes=len(response._content))
            return
        raw_headers = response.headers if hasattr(response, "headers") else {}
        content_encoding = str(raw_headers.get("Content-Encoding") or "").strip().lower()
        is_compressed = content_encoding not in {"", "identity"}
        max_raw_bytes = (
            None if max_bytes is None else (max(max_bytes * 2, max_bytes + 4096) if is_compressed else max_bytes)
        )
        no_body = method.upper() == "HEAD" or response.status_code in (204, 304)
        if no_body:
            response._content = b""
            return
        if max_bytes is not None:
            raw_cl = raw_headers.get("Content-Length")
            if raw_cl is not None:
                try:
                    cl_val = int(raw_cl)
                except (TypeError, ValueError):
                    cl_val = None
                if cl_val is not None and max_raw_bytes is not None and cl_val > max_raw_bytes:
                    raise ResponseTooLargeError(max_bytes, actual_bytes=cl_val)
        buf = bytearray()
        if deadline is not None:
            _tighten_response_socket_timeout(response, deadline)
        chunk_limit = min(16384, max_bytes) if max_bytes is not None else 16384
        raw_stream = getattr(response, "raw", None)
        read1_fn = getattr(raw_stream, "read1", None) if raw_stream is not None else None
        if callable(read1_fn) and hasattr(raw_stream, "decode_content"):
            decompressor = _BoundedStreamDecompressor(content_encoding)
            raw_bytes_read = 0
            while True:
                if deadline is not None:
                    _tighten_response_socket_timeout(response, deadline)
                try:
                    chunk = read1_fn(chunk_limit, decode_content=False)
                except (urllib3.exceptions.ReadTimeoutError, TimeoutError) as exc:
                    raise requests.exceptions.ReadTimeout(exc, response=response) from exc
                except urllib3.exceptions.ProtocolError as exc:
                    raise requests.exceptions.ChunkedEncodingError(exc) from exc
                except urllib3.exceptions.DecodeError as exc:
                    raise requests.exceptions.ContentDecodingError(exc) from exc
                except urllib3.exceptions.SSLError as exc:
                    raise requests.exceptions.SSLError(exc) from exc
                if deadline is not None and time.monotonic() > deadline:
                    raise requests.exceptions.ReadTimeout("Response exceeded total deadline")
                if not chunk:
                    break
                raw_bytes_read += len(chunk)
                if max_bytes is not None and max_raw_bytes is not None and raw_bytes_read > max_raw_bytes:
                    raise ResponseTooLargeError(max_bytes, actual_bytes=raw_bytes_read)
                decompressor.feed(
                    chunk,
                    buf=buf,
                    max_bytes=max_bytes,
                    deadline=deadline,
                )
            if raw_bytes_read:
                decompressor.finish(buf=buf, max_bytes=max_bytes, deadline=deadline)
        else:
            for chunk in response.iter_content(chunk_size=chunk_limit):
                if deadline is not None and time.monotonic() > deadline:
                    raise requests.exceptions.ReadTimeout("Response exceeded total deadline")
                if not chunk:
                    continue
                buf.extend(chunk)
                if max_bytes is not None and len(buf) > max_bytes:
                    raise ResponseTooLargeError(max_bytes, actual_bytes=len(buf))
                if deadline is not None:
                    _tighten_response_socket_timeout(response, deadline)
        if deadline is not None and time.monotonic() > deadline:
            raise requests.exceptions.ReadTimeout("Response exceeded total deadline")
        response._content = bytes(buf)
        response._content_consumed = True
    finally:
        response.close()


class HGraphSession:
    def __init__(
        self,
        cfg: HGraphConfig,
        retries: int = 3,
        backoff_factor: float = 0.1,
        status_forcelist=(500, 502, 504),
        session: requests.Session | None = None,
    ):
        """
        Initialize the HGraphSession object.
        :param retries: The maximum number of retries.
        :param backoff_factor: The backoff factor, used to calculate the interval between retries.
        :param status_forcelist: A list of status codes that trigger a retry.
        :param session: An optional requests.Session instance, for testing or advanced use cases.
        """
        self._cfg = cfg
        self.adapter = ServerAdapter(cfg)
        self._closed = False
        self._retries = retries
        self._backoff_factor = backoff_factor
        self._status_forcelist = status_forcelist
        self._auth = (cfg.username, cfg.password)
        self._headers = {"Content-Type": Constants.HEADER_CONTENT_TYPE}
        self._timeout = normalize_timeout(cfg.timeout)
        self._limits: ContextVar[tuple[int | None, float | None, bool]] = ContextVar(
            "hugegraph_request_limits", default=(None, None, True)
        )
        self._session = session if session else requests.Session()
        self.__configure_session()

    def __configure_session(self):
        """
        Configure the retry strategy and connection adapter for the session.
        """
        retry_strategy = Retry(
            total=self._retries,
            read=self._retries,
            connect=self._retries,
            backoff_factor=self._backoff_factor,
            status_forcelist=self._status_forcelist,
            # Hand the last response to the validator once the retries are spent,
            # so the server's error message is raised instead of a RetryError.
            raise_on_status=False,
        )
        adapter = _RetryAdapter(max_retries=retry_strategy)
        self._session.mount("http://", adapter)
        self._session.mount("https://", adapter)
        log.debug(
            "Session configured with retries=%s and backoff_factor=%s",
            self._retries,
            self._backoff_factor,
        )

    @property
    def timeout(self) -> tuple[float, float]:
        return self._timeout

    @property
    def cfg(self):
        """
        Get the configuration information of the current instance.

        Args:
            None.

        Returns:
        -------
            HGraphConfig: The configuration information of the current instance.
        """
        return self._cfg

    def resolve(self, path: str):
        """
        Constructs the full URL for the given pathinfo based on the session context and API version.

        :param path: The pathinfo to be appended to the base URL.
        :return: The fully resolved URL as a string.

        When path is "/some/things":
        - Since path starts with "/", it is considered an absolute path,
          and urljoin will replace the path part of the base URL.
        - Assuming the base URL is "http://127.0.0.1:8000/graphspaces/default/graphs/test_graph/"
        - The result will be "http://127.0.0.1:8000/some/things"

        When path is "some/things":
        - Since path is a relative path, urljoin will append it to the path part of the base URL.
        - Assuming the base URL is "http://127.0.0.1:8000/graphspaces/default/graphs/test_graph/"
        - The result will be "http://127.0.0.1:8000/graphspaces/default/graphs/test_graph/some/things"
        """

        return self.adapter.resolve(path)

    def use_token(self, token: str | None) -> None:
        if token is None:
            self._headers.pop("Authorization", None)
        else:
            if not token.strip():
                raise ValueError("token must not be empty")
            self._headers["Authorization"] = f"Bearer {token}"

    def close(self):
        """
        closes the session.

        Args:
            None

        Returns:
            None

        """
        if not self._closed:
            self._session.close()
            self._closed = True

    @contextmanager
    def request_guard(
        self,
        *,
        max_response_bytes: int | None = None,
        deadline_seconds: float | None = None,
        retries: bool | None = None,
    ):
        """Apply bounded response size, total deadline, and retry policy to nested requests."""
        token = self._limits.set(self._effective_limits(max_response_bytes, deadline_seconds, retries))
        try:
            yield
        finally:
            self._limits.reset(token)

    def _effective_limits(self, max_response_bytes, deadline_seconds, retries):
        _validate_limits(max_response_bytes, deadline_seconds)
        cap, deadline, retry_allowed = self._limits.get()
        if max_response_bytes is not None:
            cap = max_response_bytes if cap is None else min(cap, max_response_bytes)
        if deadline_seconds is not None:
            candidate = time.monotonic() + deadline_seconds
            deadline = candidate if deadline is None else min(deadline, candidate)
        return cap, deadline, retry_allowed and (retries is None or bool(retries))

    def _is_method_retryable(self, url: str, method: str) -> bool:
        """Return whether the configured retry policy permits status retries for ``method``."""
        upper_method = method.upper()
        allowed: Any = Retry.DEFAULT_ALLOWED_METHODS
        get_adapter = getattr(self._session, "get_adapter", None)
        if callable(get_adapter):
            try:
                adapter = get_adapter(url)
                max_retries = getattr(adapter, "max_retries", None)
                if isinstance(max_retries, Retry):
                    allowed = max_retries.allowed_methods
            except Exception:
                pass
        if allowed is None or allowed is False:
            return True
        return upper_method in {str(item).upper() for item in allowed}

    def _send_guarded(
        self, session, method, url, auth, headers, timeout, effective_retries, effective_deadline, kwargs
    ) -> requests.Response:
        """Count status and transport retries together, preserving the original body offset."""
        remaining_retries = 0
        body_position = None
        if effective_retries and self._is_method_retryable(url, method):
            replayable, body_position = _retry_body_position(kwargs)
            if replayable:
                remaining_retries = max(0, int(self._retries))
        if remaining_retries and (kwargs.get("params") or session.params):
            kwargs["params"] = _replayable_params(kwargs.get("params") or {}, session.params)
        retry_policy = Retry(
            total=remaining_retries, status_forcelist=self._status_forcelist, backoff_factor=self._backoff_factor
        )
        while True:
            if effective_deadline is not None and time.monotonic() >= effective_deadline:
                raise requests.exceptions.ReadTimeout("Request deadline exceeded before dispatch")
            try:
                response = getattr(session, method.lower())(url, auth=auth, headers=headers, timeout=timeout, **kwargs)
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
                if effective_deadline is not None and time.monotonic() >= effective_deadline:
                    raise requests.exceptions.ReadTimeout("Request deadline exceeded") from exc
                if not retry_policy.total or isinstance(
                    exc, (requests.exceptions.SSLError, requests.exceptions.ProxyError)
                ):
                    raise
                if body_position is not None:
                    try:
                        kwargs["data"].seek(body_position)
                    except (OSError, ValueError):
                        raise exc from None
                retry_policy = retry_policy.increment(method=method, url=url, error=exc)
                delay = retry_policy.get_backoff_time()
            else:
                if not retry_policy.total or not retry_policy.is_retry(
                    method.upper(), response.status_code, "Retry-After" in response.headers
                ):
                    return response
                if body_position is not None:
                    try:
                        kwargs["data"].seek(body_position)
                    except (OSError, ValueError):
                        return response
                _close_response_without_draining(response)
                retry_policy = retry_policy.increment(method=method, url=url, response=response.raw)
                delay = retry_policy.get_retry_after(response) or retry_policy.get_backoff_time()
            if delay:
                if effective_deadline is not None and delay >= effective_deadline - time.monotonic():
                    raise requests.exceptions.ReadTimeout("Retry delay exceeds remaining deadline")
                time.sleep(delay)

    def request(
        self,
        path: str,
        method: str = "GET",
        validator=None,
        retries: bool | None = None,
        max_response_bytes: int | None = None,
        deadline_seconds: float | None = None,
        **kwargs: Any,
    ) -> Any:
        if validator is None:
            validator = ResponseValidation()
        if self._closed:
            raise RuntimeError("The HugeGraph client is closed")
        url = self.resolve(path)
        headers = CaseInsensitiveDict(self._headers)
        request_headers = kwargs.pop("headers", None) or {}
        headers.update({key: value for key, value in request_headers.items() if value is not None})
        auth = request_auth(headers, self._auth)
        timeout = kwargs.pop("timeout", self._timeout)

        effective_max_bytes, effective_deadline, effective_retries = self._effective_limits(
            max_response_bytes, deadline_seconds, retries
        )
        guarded = effective_max_bytes is not None or effective_deadline is not None
        if effective_deadline is not None:
            _prepare_deadline_upload(kwargs)
        session = self._session
        if guarded:
            if not any(k.lower() == "accept-encoding" for k in headers):
                headers["Accept-Encoding"] = "gzip, deflate"
            kwargs["stream"] = True
            kwargs["allow_redirects"] = False

        policy = _REQUEST_RETRIES.set(effective_retries)
        deadline_token = _REQUEST_DEADLINE.set(effective_deadline)
        cap_token = _REQUEST_MAX_BYTES.set(effective_max_bytes)
        try:
            if guarded:
                response = self._send_guarded(
                    session, method, url, auth, headers, timeout, effective_retries, effective_deadline, kwargs
                )
                _read_guarded_response(response, method, effective_max_bytes, effective_deadline)
            else:
                response = getattr(session, method.lower())(url, auth=auth, headers=headers, timeout=timeout, **kwargs)
        finally:
            _REQUEST_MAX_BYTES.reset(cap_token)
            _REQUEST_DEADLINE.reset(deadline_token)
            _REQUEST_RETRIES.reset(policy)
        if log.isEnabledFor(logging.DEBUG):
            log.debug(
                "Request: %s %s validator=%s kwargs=%s %s",
                method,
                url,
                validator,
                redact_sensitive_data(kwargs),
                response,
            )
        if guarded and isinstance(validator, ResponseValidation):
            validator.check_redirect(response)
        return validator(response, method=method, path=path)
