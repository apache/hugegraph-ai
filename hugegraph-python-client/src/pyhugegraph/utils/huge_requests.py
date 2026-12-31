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
import logging
import socket
import threading
import time
import zlib
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from typing import Any

import requests
import urllib3
from requests.adapters import HTTPAdapter
from requests.structures import CaseInsensitiveDict
from urllib3.util.retry import Retry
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
_REQUEST_MAX_RESPONSE_BYTES: ContextVar[int | None] = ContextVar("hugegraph_request_max_response_bytes", default=None)
_REQUEST_DEADLINE: ContextVar[float | None] = ContextVar("hugegraph_request_deadline", default=None)
_REQUEST_GUARDED: ContextVar[bool] = ContextVar("hugegraph_request_guarded", default=False)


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


class _GuardedSession(requests.Session):
    """Session subclass that suppresses implicit redirect-body buffering when redirects are disabled under guard."""

    def resolve_redirects(
        self,
        resp,
        req,
        stream=False,
        timeout=None,
        verify=True,
        cert=None,
        proxies=None,
        yield_requests=False,
        **adapter_kwargs,
    ):
        if yield_requests and _REQUEST_GUARDED.get():
            return iter(())
        return super().resolve_redirects(
            resp,
            req,
            stream=stream,
            timeout=timeout,
            verify=verify,
            cert=cert,
            proxies=proxies,
            yield_requests=yield_requests,
            **adapter_kwargs,
        )


class _DeadlineHTTPConnectionMixin:
    """Enforce hard wall-clock deadline even while parsing slow-trickle response headers."""

    def getresponse(self):
        deadline = _REQUEST_DEADLINE.get()
        if deadline is None:
            return super().getresponse()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            self.close()
            raise urllib3.exceptions.ReadTimeoutError(None, "", "Response exceeded total deadline")
        sock = getattr(self, "sock", None)
        timed_out = threading.Event()

        def _abort() -> None:
            timed_out.set()
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
                with contextlib.suppress(OSError):
                    sock.close()

        timer = threading.Timer(remaining, _abort)
        timer.daemon = True
        timer.start()
        try:
            resp = super().getresponse()
        except Exception as exc:
            if timed_out.is_set() or time.monotonic() > deadline:
                raise urllib3.exceptions.ReadTimeoutError(None, "", "Response headers exceeded total deadline") from exc
            raise
        finally:
            timer.cancel()
        if timed_out.is_set() or time.monotonic() > deadline:
            with contextlib.suppress(Exception):
                resp.close()
            raise urllib3.exceptions.ReadTimeoutError(None, "", "Response headers exceeded total deadline")
        return resp


class _DeadlineHTTPConnection(_DeadlineHTTPConnectionMixin, urllib3.connection.HTTPConnection):
    pass


class _DeadlineHTTPSConnection(_DeadlineHTTPConnectionMixin, urllib3.connection.HTTPSConnection):
    pass


class _DeadlineHTTPConnectionPool(urllib3.HTTPConnectionPool):
    ConnectionCls = _DeadlineHTTPConnection


class _DeadlineHTTPSConnectionPool(urllib3.HTTPSConnectionPool):
    ConnectionCls = _DeadlineHTTPSConnection


class _DeadlineRetry(Retry):
    """Retry policy that respects the active request wall-clock deadline."""

    def increment(self, *args, **kwargs):
        deadline = _REQUEST_DEADLINE.get()
        if deadline is not None and time.monotonic() >= deadline:
            error = kwargs.get("error") or (args[3] if len(args) > 3 else None)
            if isinstance(error, Exception):
                raise error
            raise urllib3.exceptions.ReadTimeoutError(
                kwargs.get("pool"),
                kwargs.get("url") or "",
                "Request deadline exceeded before retry",
            )
        return super().increment(*args, **kwargs)

    def sleep(self, response=None) -> None:
        deadline = _REQUEST_DEADLINE.get()
        if deadline is None:
            super().sleep(response=response)
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise urllib3.exceptions.ReadTimeoutError(None, "", "Request deadline exceeded before retry sleep")
        backoff = self.get_backoff_time()
        if backoff > 0:
            if backoff >= remaining:
                raise urllib3.exceptions.ReadTimeoutError(None, "", "Request deadline exceeded during retry backoff")
            time.sleep(backoff)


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
        max_len = (max_bytes - len(buf)) + 1 if max_bytes is not None else 0
        try:
            tail = self._decompressor.flush(max_len) if max_len > 0 else self._decompressor.flush()
            if self._deflate_undecided and self._deflate_prefix and not tail and not buf:
                raise zlib.error("Incomplete wrapped deflate stream")
        except zlib.error as exc:
            if self._mode == "deflate" and self._deflate_undecided and self._deflate_prefix:
                replay = bytes(self._deflate_prefix)
                self._deflate_undecided = False
                self._deflate_prefix.clear()
                self._decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
                try:
                    out = self._decompressor.decompress(replay, max_len)
                    if out:
                        buf.extend(out)
                    if max_bytes is not None and (len(buf) > max_bytes or self._decompressor.unconsumed_tail):
                        raise ResponseTooLargeError(max_bytes, actual_bytes=len(buf))
                    rem_len = (max_bytes - len(buf)) + 1 if max_bytes is not None else 0
                    tail = self._decompressor.flush(rem_len) if rem_len > 0 else self._decompressor.flush()
                except zlib.error as raw_exc:
                    raise requests.exceptions.ContentDecodingError(raw_exc) from raw_exc
            else:
                raise requests.exceptions.ContentDecodingError(exc) from exc
        if tail:
            buf.extend(tail)
        if max_bytes is not None and (len(buf) > max_bytes or self._decompressor.unconsumed_tail):
            raise ResponseTooLargeError(max_bytes, actual_bytes=len(buf))


class _RetryAdapter(HTTPAdapter):
    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _DeadlineHTTPConnectionPool,
            "https": _DeadlineHTTPSConnectionPool,
        }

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
        guarded = _REQUEST_GUARDED.get()
        if not _REQUEST_RETRIES.get():
            adapter = copy(self)
            adapter.max_retries = Retry(total=0)
        elif (deadline is not None or guarded) and isinstance(self.max_retries, Retry):
            adapter = copy(self)
            retry_cls = _DeadlineRetry if deadline is not None else Retry
            adapter.max_retries = retry_cls(
                total=self.max_retries.total,
                read=self.max_retries.read,
                connect=self.max_retries.connect,
                # Under bounded/deadline guard, disable urllib3 status retries so
                # intermediate 5xx bodies are never drained outside the byte/deadline cap;
                # guarded status retries are handled in HGraphSession.request() without draining.
                status=0 if guarded else self.max_retries.status,
                backoff_factor=self.max_retries.backoff_factor,
                status_forcelist=frozenset() if guarded else self.max_retries.status_forcelist,
                raise_on_status=self.max_retries.raise_on_status,
            )
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise requests.exceptions.ReadTimeout("Request deadline exceeded before dispatch", request=request)
            raw_timeout = kwargs.get("timeout")
            if isinstance(raw_timeout, tuple) and len(raw_timeout) == 2:
                connect_t = min(float(raw_timeout[0]), remaining)
                read_t = min(float(raw_timeout[1]), remaining)
            elif isinstance(raw_timeout, int | float):
                connect_t = min(float(raw_timeout), remaining)
                read_t = connect_t
            elif isinstance(raw_timeout, Urllib3Timeout):
                connect_t = (
                    min(float(raw_timeout.connect_timeout), remaining)
                    if isinstance(raw_timeout.connect_timeout, int | float)
                    else remaining
                )
                read_t = (
                    min(float(raw_timeout.read_timeout), remaining)
                    if isinstance(raw_timeout.read_timeout, int | float)
                    else remaining
                )
            else:
                connect_t = remaining
                read_t = remaining
            kwargs["timeout"] = Urllib3Timeout(total=remaining, connect=connect_t, read=read_t)
        return HTTPAdapter.send(adapter, request, *args, **kwargs)


def _status_retry_body_position(kwargs: dict[str, Any]) -> tuple[bool, int | None]:
    """A status retry prepares a new request, so its input must be replayable."""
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
        self._session = session if session else _GuardedSession()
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
        if max_response_bytes is not None and max_response_bytes <= 0:
            raise ValueError("max_response_bytes must be positive")
        if deadline_seconds is not None and deadline_seconds <= 0:
            raise ValueError("deadline_seconds must be positive")
        tokens: list[tuple[ContextVar[Any], Any]] = []
        if max_response_bytes is not None:
            existing_max = _REQUEST_MAX_RESPONSE_BYTES.get()
            tightened_max = max_response_bytes if existing_max is None else min(existing_max, max_response_bytes)
            tokens.append((_REQUEST_MAX_RESPONSE_BYTES, _REQUEST_MAX_RESPONSE_BYTES.set(tightened_max)))
        if deadline_seconds is not None:
            candidate_deadline = time.monotonic() + deadline_seconds
            existing_deadline = _REQUEST_DEADLINE.get()
            tightened_deadline = (
                candidate_deadline if existing_deadline is None else min(existing_deadline, candidate_deadline)
            )
            tokens.append((_REQUEST_DEADLINE, _REQUEST_DEADLINE.set(tightened_deadline)))
        if retries is not None:
            effective_retries = False if _REQUEST_RETRIES.get() is False else bool(retries)
            tokens.append((_REQUEST_RETRIES, _REQUEST_RETRIES.set(effective_retries)))
        try:
            yield
        finally:
            for var, token in reversed(tokens):
                var.reset(token)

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

        ctx_max_bytes = _REQUEST_MAX_RESPONSE_BYTES.get()
        if max_response_bytes is not None:
            if max_response_bytes <= 0:
                raise ValueError("max_response_bytes must be positive")
            effective_max_bytes: int | None = (
                max_response_bytes if ctx_max_bytes is None else min(ctx_max_bytes, max_response_bytes)
            )
        else:
            effective_max_bytes = ctx_max_bytes

        ctx_retries = _REQUEST_RETRIES.get()
        effective_retries = ctx_retries if retries is None else (False if ctx_retries is False else bool(retries))
        effective_deadline = _REQUEST_DEADLINE.get()
        if deadline_seconds is not None:
            if deadline_seconds <= 0:
                raise ValueError("deadline_seconds must be positive")
            candidate_deadline = time.monotonic() + deadline_seconds
            effective_deadline = (
                candidate_deadline if effective_deadline is None else min(effective_deadline, candidate_deadline)
            )

        if effective_deadline is not None:
            remaining = effective_deadline - time.monotonic()
            if remaining <= 0:
                raise requests.exceptions.ReadTimeout("Request deadline exceeded before dispatch")
            if isinstance(timeout, tuple) and len(timeout) == 2:
                timeout = (min(float(timeout[0]), remaining), min(float(timeout[1]), remaining))
            elif isinstance(timeout, int | float):
                timeout = min(float(timeout), remaining)
            elif timeout is None:
                timeout = remaining

        guarded = effective_max_bytes is not None or effective_deadline is not None
        if effective_max_bytes is not None and effective_max_bytes <= 0:
            raise ValueError("max_response_bytes must be positive")
        if guarded:
            if not any(k.lower() == "accept-encoding" for k in headers):
                headers["Accept-Encoding"] = "gzip, deflate"
            kwargs["stream"] = True
            kwargs["allow_redirects"] = False

        policy = _REQUEST_RETRIES.set(effective_retries)
        deadline_token = _REQUEST_DEADLINE.set(effective_deadline) if effective_deadline is not None else None
        guarded_token = _REQUEST_GUARDED.set(guarded)
        try:
            method_retryable = self._is_method_retryable(url, method) if (guarded and effective_retries) else False
            body_position = None
            if method_retryable:
                method_retryable, body_position = _status_retry_body_position(kwargs)
            max_status_attempts = (max(0, int(self._retries)) + 1) if method_retryable else 1
            retry_statuses = set(self._status_forcelist or ())
            response: requests.Response
            for status_attempt in range(max_status_attempts):
                if effective_deadline is not None:
                    remaining = effective_deadline - time.monotonic()
                    if remaining <= 0:
                        raise requests.exceptions.ReadTimeout("Request deadline exceeded before dispatch")
                    if isinstance(timeout, tuple) and len(timeout) == 2:
                        attempt_timeout: Any = (min(float(timeout[0]), remaining), min(float(timeout[1]), remaining))
                    elif isinstance(timeout, int | float):
                        attempt_timeout = min(float(timeout), remaining)
                    elif timeout is None:
                        attempt_timeout = remaining
                    else:
                        attempt_timeout = timeout
                else:
                    attempt_timeout = timeout

                if guarded and type(self._session) is requests.Session:
                    req_kwargs = {
                        k: kwargs[k] for k in ("params", "data", "json", "files", "cookies", "hooks") if k in kwargs
                    }
                    prep = self._session.prepare_request(
                        requests.Request(
                            method=method.upper(),
                            url=url,
                            headers=headers,
                            auth=auth,
                            **req_kwargs,
                        )
                    )
                    send_settings = self._session.merge_environment_settings(
                        prep.url,
                        kwargs.get("proxies") or {},
                        True,
                        kwargs.get("verify"),
                        kwargs.get("cert"),
                    )
                    adapter = self._session.get_adapter(prep.url)
                    response = adapter.send(prep, timeout=attempt_timeout, **send_settings)
                else:
                    response = getattr(self._session, method.lower())(
                        url,
                        auth=auth,
                        headers=headers,
                        timeout=attempt_timeout,
                        **kwargs,
                    )

                if (
                    method_retryable
                    and status_attempt + 1 < max_status_attempts
                    and response.status_code in retry_statuses
                ):
                    if body_position is not None:
                        try:
                            kwargs["data"].seek(body_position)
                        except (OSError, ValueError):
                            # Preserve the original response instead of replaying a consumed stream.
                            break
                    _close_response_without_draining(response)
                    backoff = float(self._backoff_factor) * (2**status_attempt) if self._backoff_factor else 0.0
                    if effective_deadline is not None:
                        rem = effective_deadline - time.monotonic()
                        if rem <= 0:
                            raise requests.exceptions.ReadTimeout("Request deadline exceeded before status retry")
                        if backoff > 0:
                            time.sleep(min(backoff, rem))
                    elif backoff > 0:
                        time.sleep(backoff)
                    continue
                break
            if guarded:
                try:
                    raw_headers = response.headers if hasattr(response, "headers") else {}
                    content_encoding = str(raw_headers.get("Content-Encoding") or "").strip().lower()
                    is_compressed = content_encoding not in {"", "identity"}
                    max_raw_bytes = (
                        None
                        if effective_max_bytes is None
                        else (
                            max(effective_max_bytes * 2, effective_max_bytes + 4096)
                            if is_compressed
                            else effective_max_bytes
                        )
                    )
                    if effective_max_bytes is not None:
                        raw_cl = raw_headers.get("Content-Length")
                        if raw_cl is not None:
                            try:
                                cl_val = int(raw_cl)
                            except (TypeError, ValueError):
                                cl_val = None
                            if cl_val is not None and max_raw_bytes is not None and cl_val > max_raw_bytes:
                                raise ResponseTooLargeError(effective_max_bytes, actual_bytes=cl_val)
                    buf = bytearray()
                    if effective_deadline is not None:
                        _tighten_response_socket_timeout(response, effective_deadline)
                    chunk_limit = min(16384, effective_max_bytes) if effective_max_bytes is not None else 16384
                    raw_stream = getattr(response, "raw", None)
                    read1_fn = getattr(raw_stream, "read1", None) if raw_stream is not None else None
                    if callable(read1_fn) and hasattr(raw_stream, "decode_content"):
                        decompressor = _BoundedStreamDecompressor(content_encoding)
                        raw_bytes_read = 0
                        while True:
                            if effective_deadline is not None:
                                _tighten_response_socket_timeout(response, effective_deadline)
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
                            if effective_deadline is not None and time.monotonic() > effective_deadline:
                                raise requests.exceptions.ReadTimeout("Response exceeded total deadline")
                            if not chunk:
                                break
                            raw_bytes_read += len(chunk)
                            if max_raw_bytes is not None and raw_bytes_read > max_raw_bytes:
                                raise ResponseTooLargeError(effective_max_bytes, actual_bytes=raw_bytes_read)
                            decompressor.feed(
                                chunk,
                                buf=buf,
                                max_bytes=effective_max_bytes,
                                deadline=effective_deadline,
                            )
                        decompressor.finish(
                            buf=buf,
                            max_bytes=effective_max_bytes,
                            deadline=effective_deadline,
                        )
                    else:
                        for chunk in response.iter_content(chunk_size=chunk_limit):
                            if effective_deadline is not None and time.monotonic() > effective_deadline:
                                raise requests.exceptions.ReadTimeout("Response exceeded total deadline")
                            if not chunk:
                                continue
                            buf.extend(chunk)
                            if effective_max_bytes is not None and len(buf) > effective_max_bytes:
                                raise ResponseTooLargeError(effective_max_bytes, actual_bytes=len(buf))
                            if effective_deadline is not None:
                                _tighten_response_socket_timeout(response, effective_deadline)
                    if effective_deadline is not None and time.monotonic() > effective_deadline:
                        raise requests.exceptions.ReadTimeout("Response exceeded total deadline")
                    response._content = bytes(buf)
                    response._content_consumed = True
                finally:
                    response.close()
        finally:
            _REQUEST_GUARDED.reset(guarded_token)
            if deadline_token is not None:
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
        return validator(response, method=method, path=path)
