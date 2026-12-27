"""WebSocket wrappers.

Both classes expose the curl_cffi method names (``send_str``, ``recv_str``,
``send_json``, ``recv_json``, ``ping``, ``terminate``) and the shorter
``send``/``recv`` pair this package shipped earlier.
"""

import asyncio
import json as _json
import threading
import time
import weakref
from collections import deque

from .exceptions import (WebSocketClosed, WebSocketError, WebSocketTimeout,
                         map_native_error, name_net_error)

#: Close code the ``close()`` default sends, matching ``WsCloseCode.OK``.
OK = 1000

#: Bounds on the queue an async socket buffers before it refuses more frames.
MAX_QUEUED_EVENTS = 1024
MAX_QUEUED_BYTES = 4 * 1024 * 1024


def _decode_text(value):
    """Decodes one Core string field, which may already be text or absent."""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if value is None:
        return ""
    return str(value)


class _SyncEventBuffer(object):
    """Bounded hand-off for legacy sockets without a timed receive.

    Current extensions wait on the Rust queue directly. Older extensions and
    caller-provided sockets with only a blocking recv need a separate reader.
    """

    def __init__(self, max_events, max_bytes):
        self._events = deque()
        self._bytes = 0
        self._max_events = max(1, int(max_events))
        self._max_bytes = max(1, int(max_bytes))
        self._closed = False
        self._condition = threading.Condition()

    @staticmethod
    def _size(event):
        return len(event[1]) if event is not None else 0

    def put(self, event):
        """Queues one event, waiting while the consumer is behind."""
        size = self._size(event)
        with self._condition:
            while not self._closed and self._events and (
                    len(self._events) >= self._max_events or
                    self._bytes + size > self._max_bytes):
                self._condition.wait()
            if self._closed:
                return False
            self._events.append(event)
            self._bytes += size
            self._condition.notify_all()
            return True

    def get(self, timeout=None):
        """Pops one event, or ``None`` once the reader has finished."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._condition:
            while not self._events:
                if self._closed:
                    return None
                if deadline is None:
                    self._condition.wait()
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise WebSocketTimeout("WebSocket receive timed out")
                self._condition.wait(remaining)
            event = self._events.popleft()
            self._bytes = max(0, self._bytes - self._size(event))
            self._condition.notify_all()
            return event

    def close(self):
        """Wakes both sides; queued events remain readable."""
        with self._condition:
            self._closed = True
            self._condition.notify_all()


class _AsyncWebSocketConnector(object):
    """The object ``AsyncSession.websocket()`` returns.

    It is both awaitable and an async context manager, so both spellings work::

        socket = await session.websocket(url)
        async with session.websocket(url) as socket:

    Connection is lazy: constructing the connector only records the call, so a
    coroutine that is never awaited does not create an engine.
    The first await binds this connector and its socket to that event loop.
    Another loop must create its own connector from the shared session.
    """

    def __init__(self, opener):
        self._opener = opener
        self._socket = None
        self._lock = threading.Lock()
        self._opening = None
        self._loop = None

    def __await__(self):
        return self._open().__await__()

    async def _open(self):
        get_running_loop = getattr(asyncio, "get_running_loop", None)
        loop = get_running_loop() if get_running_loop is not None \
            else asyncio.get_event_loop()
        with self._lock:
            if self._loop is None:
                self._loop = loop
            elif self._loop is not loop:
                raise RuntimeError(
                    "AsyncWebSocketConnector is bound to the event loop where "
                    "it was first awaited; create a new connector for another loop")
            if self._socket is not None:
                return self._socket
            opening = self._opening
            owner = opening is None
            if owner:
                # The opener and resulting AsyncWebSocket own loop-specific
                # Futures and native wakeups; other loops are rejected above.
                opening = loop.create_future()
                self._opening = opening

        if not owner:
            return await asyncio.shield(opening)

        try:
            socket = await self._opener()
        except BaseException as error:
            with self._lock:
                if self._opening is opening:
                    self._opening = None
                if isinstance(error, asyncio.CancelledError):
                    opening.cancel()
                else:
                    opening.set_exception(error)
                    # An owner may have no followers. Mark the exception read
                    # while preserving it for every awaiting follower.
                    opening.exception()
            raise

        with self._lock:
            self._socket = socket
            self._opening = None
            opening.set_result(socket)
            return socket

    async def __aenter__(self):
        return await self._open()

    async def __aexit__(self, *_exc):
        if self._socket is not None:
            await self._socket.close()


#: Public name of the lazy connector returned by ``AsyncSession.websocket``.
AsyncWebSocketConnector = _AsyncWebSocketConnector


def _native(method, *args):
    """Calls one Core socket method, mapping a native failure onto the hierarchy.

    PyO3 surfaces a Core error as a bare ``RuntimeError`` (``'InvalidState'`` for a
    terminal socket). Only ``recv()`` mapped it, so ``send``/``close``/``ping``/``terminate``
    leaked that bare error past every ``except RequestException`` a caller writes.
    Everything that crosses the ABI goes through here.
    """
    try:
        return method(*args)
    except RuntimeError as error:
        raise map_native_error(error)


class WsCloseCode(object):
    OK = 1000
    GOING_AWAY = 1001
    PROTOCOL_ERROR = 1002
    UNSUPPORTED = 1003
    NO_STATUS = 1005
    ABNORMAL = 1006
    INVALID_DATA = 1007
    POLICY_VIOLATION = 1008
    TOO_LARGE = 1009
    MISSING_EXTENSION = 1010
    INTERNAL_ERROR = 1011
    SERVICE_RESTART = 1012
    TRY_AGAIN_LATER = 1013
    BAD_GATEWAY = 1014
    TLS_HANDSHAKE_ERROR = 1015


class CurlWsFrame(object):
    """Frame-type flags reported alongside a received payload."""

    TEXT = "text"
    BINARY = "binary"
    CLOSE = "closed"
    PING = "ping"


def _restore_fragments(queue, fragments):
    # A receive can be interrupted after taking several events. Leave their
    # order, Core-provided type and boundaries intact for either receive API.
    queue.extendleft(reversed(fragments))


class WebSocket(object):
    """Blocking WebSocket.

    ``WebSocket(url=...)`` connects in the constructor. ``WebSocket()`` followed
    by :meth:`connect` is the two-step spelling; both return only after the
    handshake has completed.
    """

    def __init__(self, socket=None, url=None, session=None, impersonate=None,
                 proxy=None, proxies=None, verify=None, origin="", headers=None,
                 timeout=None, protocols=None, await_open=False,
                 max_send_queue_bytes=None, close_timeout=None):
        self._socket = None
        self._owned_session = None
        self._opened = False
        self._pending = deque()
        self._closed = True
        self._close_code = None
        self._close_reason = None
        self._subprotocol = None
        self._reader = None
        self._buffer = None
        self._recv_lock = threading.Lock()
        self._defaults = {
            "session": session,
            "impersonate": impersonate,
            "proxy": proxy,
            "proxies": proxies,
            "verify": verify,
            "origin": origin,
            "headers": headers,
            "timeout": timeout,
            "protocols": protocols,
            # ABI 18. Kept in the defaults dict, not as direct arguments to
            # connect(): the two-step spelling re-runs connect() with overrides,
            # and a value passed to the constructor has to survive that call.
            "max_send_queue_bytes": max_send_queue_bytes,
            "close_timeout": close_timeout,
        }
        if socket is not None:
            self._socket = socket
            self._closed = False
            if await_open:
                self._await_open(timeout)
        elif url is not None:
            self.connect(url)

    def connect(self, url="", **kwargs):
        """Connects this socket, or returns it when already connected.

        The constructor form ``WebSocket(url=...)`` and the two-step form
        ``WebSocket().connect(url, ...)`` are both supported. Options passed to
        the constructor are used as defaults; ``connect`` overrides them.
        """
        if self._socket is not None:
            return self
        if not url:
            raise ValueError("WebSocket.connect() needs a url")
        options = dict(self._defaults)
        options.update(kwargs)
        options.pop("await_open", None)
        session = options.pop("session", None)
        impersonate = options.pop("impersonate", None)
        proxy = options.pop("proxy", None)
        proxies = options.pop("proxies", None)
        verify = options.pop("verify", None)
        origin = options.pop("origin", "")
        headers = options.pop("headers", None)
        timeout = options.pop("timeout", None)
        protocols = options.pop("protocols", None)
        # ABI 18. Popped here like the rest so an unknown keyword still raises
        # the TypeError below; without these two the constructor spelling simply
        # could not use the send bound at all.
        max_send_queue_bytes = options.pop("max_send_queue_bytes", None)
        close_timeout = options.pop("close_timeout", None)
        if options:
            raise TypeError("unexpected WebSocket.connect() options: %s"
                            % ", ".join(sorted(options)))
        from .sessions import Session
        owned = session is None
        session = session or Session(impersonate=impersonate, proxy=proxy,
                                    proxies=proxies, verify=verify)
        try:
            inner = session.websocket(url, origin, headers, timeout, proxy,
                                      proxies, impersonate, protocols, verify,
                                      max_send_queue_bytes=max_send_queue_bytes,
                                      close_timeout=close_timeout)
        except BaseException:
            if owned:
                session.close()
            raise
        self._socket = inner._socket
        self._opened = inner._opened
        self._pending = inner._pending
        # A legacy timed handshake may already have its one reader running.
        self._reader = inner._reader
        self._buffer = inner._buffer
        self._subprotocol = inner.subprotocol
        self._closed = False
        self._owned_session = session if owned else None
        return self

    def _ensure_connected(self):
        if self._socket is None:
            raise WebSocketError(
                "WebSocket is not connected; call connect(url) first")

    def _set_close(self, code, reason):
        if code is not None:
            self._close_code = code
        text = _decode_text(reason)
        if text:
            self._close_reason = text

    def _await_open(self, timeout):
        """Consumes events until the handshake opens.

        `send()` and `close()` are rejected by the Core before the socket is
        open, so a synchronous constructor has to block here. Frames that arrive
        with or before the open event are queued rather than dropped.
        """
        self._ensure_connected()
        deadline = None if not timeout else time.monotonic() + timeout
        while not self._opened:
            remaining = None if deadline is None else deadline - time.monotonic()
            try:
                if remaining is not None and remaining <= 0:
                    raise WebSocketTimeout("WebSocket handshake timed out")
                event = self._read_event(remaining)
            except WebSocketTimeout:
                self._closed = True
                if self._buffer is not None:
                    self._buffer.close()
                _cancel_quietly(self._socket)
                raise WebSocketTimeout("WebSocket handshake timed out") from None
            if event is None:
                self._closed = True
                raise WebSocketClosed(
                    "WebSocket closed before the handshake completed")
            kind, data, code, error, _final = event
            if kind == "open":
                self._opened = True
                self._subprotocol = _decode_text(data) or None
                return
            if kind == "error":
                self._closed = True
                raise WebSocketError(
                    name_net_error(error) if error else "WebSocket handshake failed")
            if kind in ("closed", "closing"):
                self._closed = True
                if kind == "closed":
                    self._set_close(code, error)
                raise WebSocketClosed(
                    "WebSocket closed before the handshake completed",
                    code, self._close_reason)
            self._pending.append(event)

    def _start_reader(self):
        """Bridges older or injected sockets without native timed reads."""
        if self._reader is not None:
            return
        self._buffer = _SyncEventBuffer(MAX_QUEUED_EVENTS, MAX_QUEUED_BYTES)
        thread = threading.Thread(target=self._read_loop,
                                  name="chrome-client-websocket",
                                  daemon=True)
        self._reader = thread
        thread.start()

    def _read_loop(self):
        buffer = self._buffer
        try:
            while True:
                event = _native(self._socket.recv)
                if not buffer.put(event):
                    return
                if event is None or event[0] in ("closed", "error"):
                    return
        except BaseException as error:
            # Five fields like every Core event: the consumers unpack
            # ``kind, data, code, error, final`` positionally. A four-field
            # tuple turned a reader failure into "ValueError: not enough values
            # to unpack (expected 5, got 4)" from recv(timeout=...), which is
            # not a RequestException and hides the real failure.
            buffer.put(("error", b"", None, str(error), True))
        finally:
            buffer.close()

    def _read_event(self, timeout):
        if self._reader is None:
            if timeout is None:
                return _native(self._socket.recv)
            timed_recv = getattr(self._socket, "recv_timeout", None)
            if timed_recv is not None:
                try:
                    return _native(timed_recv, max(timeout, 0.0))
                except TimeoutError as error:
                    raise WebSocketTimeout(str(error)) from None
            self._start_reader()
        return self._buffer.get(timeout)

    # -- sending ------------------------------------------------------------
    def send(self, data):
        self._ensure_connected()
        if isinstance(data, str):
            return _native(self._socket.send_text, data)
        return _native(self._socket.send_bytes, data if type(data) is bytes else bytes(data))

    def send_str(self, text):
        self._ensure_connected()
        return _native(self._socket.send_text, text)

    def send_bytes(self, data):
        self._ensure_connected()
        return _native(self._socket.send_bytes, data if type(data) is bytes else bytes(data))

    send_binary = send_bytes

    def send_json(self, value, dumps=_json.dumps):
        self._ensure_connected()
        return _native(self._socket.send_text, dumps(value))

    def ping(self, payload=b""):
        """Sends an application-level empty text frame, not a control ping.

        The Core answers protocol-level ping frames itself, so there is no
        control-frame ping to expose here. With no payload this sends an empty
        text frame; a non-empty payload follows ``send()``'s normal rule (text
        for ``str``, binary for bytes). Do not use it as a keepalive unless the
        server's protocol treats that message that way; it is not a substitute
        for ``websockets``' ``ping_interval``/``ping_timeout``.
        """
        self._ensure_connected()
        if payload:
            return self.send(payload)
        return self.send_str("")

    # -- receiving ----------------------------------------------------------
    def _next(self, timeout=None):
        self._ensure_connected()
        while True:
            event = self._pending.popleft() if self._pending \
                else self._read_event(timeout)
            if event is None:
                self._closed = True
                return None
            kind, data, code, error, _final = event
            if kind == "error":
                self._closed = True
                raise WebSocketError(
                    name_net_error(error) if error else "WebSocket failure")
            if kind == "closed":
                self._closed = True
                self._set_close(code, error)
                raise WebSocketClosed("WebSocket closed", code,
                                      self._close_reason)
            if kind == "closing":
                # The Core reports Closing before Closed. Waiting for the
                # terminal event is what makes close_code/close_reason reliable.
                self._closed = True
                continue
            return event

    def recv_fragment(self, timeout=None):
        """Returns one frame as ``(payload, kind)``, without reassembling.

        A fragmented message arrives as several frames; each one is returned
        separately. ``recv()`` is the call that joins them.
        """
        with self._recv_lock:
            result = self._next(timeout)
        if result is None:
            return b"", CurlWsFrame.CLOSE
        return result[1], result[0]

    def recv(self, timeout=None):
        """Returns one complete message, joining fragmented frames.

        A message may arrive as several frames (RFC 6455 5.4): the first has
        FIN=0 and the rest are continuations until one has FIN=1. Before the
        FIN bit reached this layer, recv() returned the first frame and dropped
        the rest -- measured, a "Hel" + "lo" fragmented message returned
        b"Hel". Joining here is what makes the method match its name.
        """
        with self._recv_lock:
            while True:
                result = self._next(timeout)
                if result is None:
                    return None
                kind, data, _code, _error, final = result
                if kind == "open":
                    continue
                if final:
                    return (data.decode("utf-8", "replace")
                            if kind == "text" else data)
                # A fragment: keep reading until the frame that ends the
                # message. The timeout applies per read, which is what a caller
                # waiting on a stalled peer expects.
                parts = [result]
                while not final:
                    try:
                        result = self._next(timeout)
                    except WebSocketTimeout:
                        _restore_fragments(self._pending, parts)
                        raise
                    if result is None:
                        return None
                    if result[0] != "open":
                        parts.append(result)
                        final = result[4]
                joined = b"".join(part[1] for part in parts)
                return (joined.decode("utf-8", "replace")
                        if kind == "text" else joined)

    def recv_str(self, timeout=None):
        value = self.recv(timeout)
        return value if isinstance(value, str) else (value or b"").decode("utf-8", "replace")

    def recv_bytes(self, timeout=None):
        value = self.recv(timeout)
        return value.encode("utf-8") if isinstance(value, str) else value

    def recv_json(self, loads=_json.loads, timeout=None):
        return loads(self.recv_str(timeout))

    def run_forever(self, url="", on_message=None, on_error=None, on_open=None,
                    on_close=None, **_kwargs):
        """Dispatches events to callbacks until the socket closes."""
        if on_open is not None:
            on_open(self)
        try:
            while True:
                try:
                    message = self.recv()
                except WebSocketClosed:
                    break
                except WebSocketError as error:
                    if on_error is not None:
                        on_error(self, error)
                    break
                if message is None:
                    break
                if on_message is not None:
                    on_message(self, message)
        finally:
            if on_close is not None:
                on_close(self)
            self.close()

    def close(self, code=OK, message=b""):
        if self._socket is None:
            self._closed = True
            self._release_owned_session()
            return None
        if self._closed:
            self._release_owned_session()
            return None
        reason = message.decode("utf-8", "replace") if isinstance(message, bytes) \
            else (message or "")
        # Ask the Core first, as terminate() does: setting _closed before a call
        # that can raise left this object reporting a state the native socket
        # never reached, and turned every later close() into a silent no-op, so
        # a failed close could never be retried. Measured on a terminal socket:
        # close() raised RequestException while _closed was already True.
        try:
            result = _native(self._socket.close, code, reason)
        finally:
            # The Session is released even when the close fails: the C++
            # WebSocket holds its own scoped_refptr<Engine>
            # (core/source/websocket.cc), so dropping the Python owner cannot
            # tear down a context the socket still uses.
            self._release_owned_session()
        if self._buffer is not None:
            self._buffer.close()
        self._closed = True
        if self._close_code is None:
            self._close_code = code
            self._close_reason = reason or None
        return result

    def terminate(self):
        if self._socket is None:
            self._closed = True
            self._release_owned_session()
            return None
        # The Core is asked first: marking the socket closed before a call that
        # raises left this object claiming a state the native socket never
        # reached.
        result = _native(self._socket.cancel)
        if self._buffer is not None:
            self._buffer.close()
        self._closed = True
        if self._close_code is None:
            self._close_code = WsCloseCode.ABNORMAL
        # close() released the Session this socket owns; terminate() did not,
        # so `WebSocket(url=...)` followed by terminate() leaked a whole
        # Chromium Engine. Released only after the Core accepted the cancel, so
        # a failed terminate never tears down an Engine still in use.
        self._release_owned_session()
        return result

    def _release_owned_session(self):
        """Drops the Session this socket created for itself, if any.

        A Session owns a whole Chromium ``URLRequestContext``, so a
        ``WebSocket(url=...)`` that never releases it leaks one Engine per
        socket. The native socket keeps its own reference to the context, so
        the in-flight close is unaffected.
        """
        session, self._owned_session = self._owned_session, None
        if session is not None:
            session.close()

    @property
    def closed(self):
        if self._socket is None:
            return True
        return self._closed or self._socket.is_finished()

    @property
    def close_code(self):
        """The close code reported by the peer, or the one this side sent."""
        return self._close_code

    @property
    def close_reason(self):
        """The close reason, decoded as UTF-8; ``None`` when none was sent."""
        return self._close_reason

    @property
    def subprotocol(self):
        """The subprotocol selected by the server, or ``None``."""
        return self._subprotocol

    def __iter__(self):
        while True:
            try:
                message = self.recv()
            except WebSocketClosed:
                return
            if message is None:
                return
            yield message

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


def _cancel_quietly(socket):
    try:
        socket.cancel()
    except RuntimeError:
        # A terminal event can race with dropping the Python wrapper.
        pass


class AsyncWebSocket(object):
    """Asyncio WebSocket.

    The Core wakes the loop and this drains a batch of frames per wakeup, so a
    chatty socket does not cost one loop round trip per frame. ``max_queue_events``
    and ``max_queue_bytes`` bound the Python-side queue; exceed either and the
    socket is closed with an error rather than growing without limit.
    """

    def __init__(self, socket, loop, max_queue_events=MAX_QUEUED_EVENTS,
                 max_queue_bytes=MAX_QUEUED_BYTES):
        self._socket = socket
        self._loop = loop
        self._events = deque()
        self._queued_bytes = 0
        self._waiter = None
        self._finalizer = None
        self._closed = False
        self._opened = False
        self._owned_session = None
        self._subprotocol = None
        self._close_code = None
        self._close_reason = None
        self._max_queue_events = max(1, int(max_queue_events))
        self._max_queue_bytes = max(1, int(max_queue_bytes))

    @classmethod
    async def open(cls, socket, timeout=None,
                   max_queue_events=MAX_QUEUED_EVENTS,
                   max_queue_bytes=MAX_QUEUED_BYTES):
        """Starts the socket and waits for the handshake to open.

        Same reason as the synchronous path: the Core rejects `send()` and
        `close()` until the socket is open.
        """
        loop = asyncio.get_running_loop() if hasattr(asyncio, "get_running_loop") \
            else asyncio.get_event_loop()
        instance = cls(socket, loop, max_queue_events, max_queue_bytes)
        # A bound method stored by the native callback would keep the Python
        # wrapper alive until the peer closes, even after its last owner left.
        receiver = weakref.ref(instance)

        def notify():
            owner = receiver()
            if owner is not None:
                owner._drain()

        try:
            socket.start_async(loop, notify)
            await instance._await_open(timeout)
        except BaseException:
            if not instance._closed or not instance._opened:
                _cancel_quietly(socket)
            raise
        if not instance._closed:
            instance._finalizer = weakref.finalize(instance, _cancel_quietly, socket)
            instance._finalizer.atexit = False
        return instance

    @classmethod
    def connect(cls, url, session=None, impersonate=None, proxy=None,
                proxies=None, verify=None, origin="", headers=None,
                timeout=None, protocols=None,
                max_queue_events=MAX_QUEUED_EVENTS,
                max_queue_bytes=MAX_QUEUED_BYTES,
                max_send_queue_bytes=None, close_timeout=None):
        """Creates a lazy connector for ``url``.

        Both spellings work::

            socket = await AsyncWebSocket.connect(url)
            async with AsyncWebSocket.connect(url) as socket:

        When ``session`` is omitted the connector owns a private
        :class:`AsyncSession` and closes it with the socket.
        """
        return AsyncWebSocketConnector(
            lambda: cls._connect(url, session, impersonate, proxy, proxies,
                                 verify, origin, headers, timeout, protocols,
                                 max_queue_events, max_queue_bytes,
                                 max_send_queue_bytes, close_timeout))

    @classmethod
    async def _from_session(cls, session, url, origin="", headers=None,
                            timeout=None, proxy=None, proxies=None,
                            impersonate=None, protocols=None, verify=None,
                            max_queue_events=MAX_QUEUED_EVENTS,
                            max_queue_bytes=MAX_QUEUED_BYTES,
                            max_send_queue_bytes=None, close_timeout=None):
        socket, deadline = session._open_websocket(
            url, origin, headers, timeout, proxy, proxies, impersonate,
            protocols, verify, max_send_queue_bytes=max_send_queue_bytes,
            close_timeout=close_timeout)
        return await cls.open(
            socket, timeout=deadline,
            max_queue_events=max_queue_events,
            max_queue_bytes=max_queue_bytes)

    @classmethod
    async def _connect(cls, url, session=None, impersonate=None, proxy=None,
                       proxies=None, verify=None, origin="", headers=None,
                       timeout=None, protocols=None,
                       max_queue_events=MAX_QUEUED_EVENTS,
                       max_queue_bytes=MAX_QUEUED_BYTES,
                       max_send_queue_bytes=None, close_timeout=None):
        from .sessions import AsyncSession
        owned = session is None
        session = session or AsyncSession(impersonate=impersonate, proxy=proxy,
                                          proxies=proxies, verify=verify)
        try:
            instance = await cls._from_session(
                session, url, origin, headers, timeout, proxy, proxies,
                impersonate, protocols, verify, max_queue_events,
                max_queue_bytes,
                max_send_queue_bytes=max_send_queue_bytes,
                close_timeout=close_timeout)
        except BaseException:
            if owned:
                await session.aclose()
            raise
        instance._owned_session = session if owned else None
        return instance

    def _set_close(self, code, reason):
        if code is not None:
            self._close_code = code
        text = _decode_text(reason)
        if text:
            self._close_reason = text

    async def _await_open(self, timeout):
        deadline = None if not timeout else self._loop.time() + timeout
        while not self._opened:
            if self._events:
                # Only an explicit open completes the handshake. Data arriving
                # earlier stays queued, including when it precedes a failure.
                kind, data, code, error, _final = self._events[-1]
                if kind == "error":
                    self._mark_closed()
                    raise WebSocketError(
                        name_net_error(error) if error else "WebSocket handshake failed")
                if kind in ("closed", "closing"):
                    self._mark_closed()
                    if kind == "closed":
                        self._set_close(code, error)
                    raise WebSocketClosed(
                        "WebSocket closed before the handshake completed",
                        code, self._close_reason)
            if self._closed:
                raise WebSocketClosed("WebSocket closed before the handshake completed")
            remaining = None if deadline is None else deadline - self._loop.time()
            if remaining is not None and remaining <= 0:
                raise WebSocketTimeout("WebSocket handshake timed out")
            try:
                await self._wait(remaining)
            except asyncio.TimeoutError:
                raise WebSocketTimeout("WebSocket handshake timed out")

    # ``_open`` was the historical name.
    _open = open

    def _mark_closed(self):
        self._closed = True
        if self._finalizer is not None:
            self._finalizer.detach()
            self._finalizer = None

    def _signal(self):
        waiter = self._waiter
        if waiter is not None and not waiter.done():
            waiter.set_result(None)

    async def _wait(self, timeout=None):
        # One consumer per socket. Register before yielding so an event cannot
        # arrive between the queue check and installation of the waiter.
        self._waiter = self._loop.create_future()
        try:
            if timeout is None:
                await self._waiter
            else:
                await asyncio.wait_for(self._waiter, timeout)
        finally:
            self._waiter = None

    def _drain(self):
        if self._closed:
            return
        try:
            events = self._socket.poll_events(64)
        except RuntimeError as error:
            self._mark_closed()
            _cancel_quietly(self._socket)
            self._events.append(("error", b"", None, str(error), True))
            self._signal()
            return
        for event in events:
            self._enqueue(event)
            if self._closed:
                return
        if len(events) == 64:
            self._loop.call_soon(self._drain)

    def _enqueue(self, event):
        if self._closed:
            return
        kind, data, code, error, _final = event
        if kind == "open":
            # The handshake has its own waiter. Neither its subprotocol nor
            # its event consumes the queue reserved for incoming messages.
            self._opened = True
            self._subprotocol = _decode_text(data) or None
            self._signal()
            return
        if kind == "closing" and self._opened:
            # Only the subsequent terminal event carries the close details.
            return
        if kind in ("closed", "error"):
            # One terminal marker after any already accepted messages. No
            # further polls can append data or repeat the error after this.
            if kind == "closed":
                self._set_close(code, error)
            self._mark_closed()
            self._events.append(event)
            self._signal()
            return
        was_empty = not self._events
        size = len(data)
        if len(self._events) >= self._max_queue_events or \
                self._queued_bytes + size > self._max_queue_bytes:
            self._overflow()
        else:
            self._events.append(event)
            self._queued_bytes += size
        # An early frame may already occupy the queue when a handshake fails
        # or overflows. Wake the handshake waiter in both cases.
        if was_empty or not self._opened:
            self._signal()

    def _overflow(self):
        self._mark_closed()
        _cancel_quietly(self._socket)
        self._events.append(("error", b"", None,
                             "WebSocket event buffer limit exceeded", True))

    async def _next(self):
        if self._waiter is not None:
            raise WebSocketError("concurrent recv() is not supported")
        while True:
            while not self._events:
                if self._closed:
                    return None
                await self._wait()
            event = self._events.popleft()
            kind, data, code, error, _final = event
            if kind == "error":
                self._mark_closed()
                raise WebSocketError(
                    name_net_error(error) if error else "WebSocket failure")
            if kind == "closed":
                self._mark_closed()
                self._set_close(code, error)
                raise WebSocketClosed("WebSocket closed", code,
                                      self._close_reason)
            self._queued_bytes -= len(data)
            if kind == "closing":
                # Wait for the terminal event so close metadata is complete.
                continue
            return event

    async def recv_fragment(self):
        """Returns one frame as ``(payload, kind)``, without reassembling."""
        result = await self._next()
        if result is None:
            return b"", CurlWsFrame.CLOSE
        return result[1], result[0]

    async def recv(self):
        """Returns one complete message, joining fragmented frames.

        Same contract as the synchronous path: a message spread over several
        frames is returned once, not once per frame.
        """
        while True:
            result = await self._next()
            if result is None:
                return None
            kind, data, _code, _error, final = result
            if kind == "open":
                continue
            if final:
                return (data.decode("utf-8", "replace")
                        if kind == "text" else data)
            parts = [result]
            while not final:
                try:
                    result = await self._next()
                except asyncio.CancelledError:
                    # A wakeup and cancellation can race. Restore ahead of any
                    # newly arrived events, respecting both queue limits.
                    size = sum(len(part[1]) for part in parts)
                    queued = len(self._events)
                    if queued and self._events[-1][0] in ("closed", "error"):
                        queued -= 1
                    if (queued + len(parts) > self._max_queue_events
                            or self._queued_bytes + size > self._max_queue_bytes):
                        self._events.clear()
                        self._queued_bytes = 0
                        self._overflow()
                    else:
                        _restore_fragments(self._events, parts)
                        self._queued_bytes += size
                    raise
                if result is None:
                    return None
                parts.append(result)
                final = result[4]
            joined = b"".join(part[1] for part in parts)
            return (joined.decode("utf-8", "replace")
                    if kind == "text" else joined)

    async def recv_str(self):
        value = await self.recv()
        return value if isinstance(value, str) else (value or b"").decode("utf-8", "replace")

    async def recv_bytes(self):
        value = await self.recv()
        return value.encode("utf-8") if isinstance(value, str) else value

    async def recv_json(self, loads=_json.loads):
        return loads(await self.recv_str())

    async def send(self, data):
        if isinstance(data, str):
            return _native(self._socket.send_text, data)
        return _native(self._socket.send_bytes, data if type(data) is bytes else bytes(data))

    async def send_str(self, text):
        return _native(self._socket.send_text, text)

    async def send_bytes(self, data):
        return _native(self._socket.send_bytes, data if type(data) is bytes else bytes(data))

    send_binary = send_bytes

    async def send_json(self, value, dumps=_json.dumps):
        return _native(self._socket.send_text, dumps(value))

    async def ping(self, payload=b""):
        """Sends an application-level empty text frame, not a control ping.

        See :meth:`WebSocket.ping`; with no payload this is an empty text frame,
        and a non-empty payload follows ``send()``'s normal text/binary rule.
        This is not a substitute for protocol-level keepalive.
        """
        if payload:
            return await self.send(payload)
        return await self.send_str("")

    async def close(self, code=OK, message=b""):
        if self._closed:
            await self._release_owned_session()
            return None
        # Same order as the synchronous path: the Core is asked first, so a
        # failed close leaves _closed reporting the state the socket is really
        # in and the caller can retry, instead of the socket silently claiming
        # to be closed while the Core never closed it.
        reason = message.decode("utf-8", "replace") if isinstance(message, bytes) \
            else (message or "")
        try:
            result = _native(self._socket.close, code, reason)
            # Publish the accepted close before session teardown can suspend
            # or be cancelled. A rejected close must retain its callback.
            self._mark_closed()
            self._signal()
            if self._close_code is None:
                self._close_code = code
                self._close_reason = reason or None
            try:
                self._socket.detach_callback()
            except RuntimeError:
                pass
            return result
        finally:
            await self._release_owned_session()

    aclose = close

    async def terminate(self):
        # Same order as the synchronous path: the Core is asked first, so a
        # failure leaves _closed reporting the state the socket is really in.
        result = _native(self._socket.cancel)
        self._mark_closed()
        self._signal()
        if self._close_code is None:
            self._close_code = WsCloseCode.ABNORMAL
        await self._release_owned_session()
        return result

    async def _release_owned_session(self):
        session, self._owned_session = self._owned_session, None
        if session is not None:
            await session.aclose()

    @property
    def closed(self):
        return self._closed

    @property
    def close_code(self):
        """The close code reported by the peer, or the one this side sent."""
        return self._close_code

    @property
    def close_reason(self):
        """The close reason, decoded as UTF-8; ``None`` when none was sent."""
        return self._close_reason

    @property
    def subprotocol(self):
        """The subprotocol selected by the server, or ``None``."""
        return self._subprotocol

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            message = await self.recv()
        except WebSocketClosed:
            raise StopAsyncIteration
        if message is None:
            raise StopAsyncIteration
        return message

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        await self.close()
