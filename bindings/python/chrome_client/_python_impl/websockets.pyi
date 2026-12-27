"""Type surface of :mod:`chrome_client.websockets`.

Both classes expose the curl_cffi method names (``send_str``, ``recv_str``,
``send_json``, ``recv_json``, ``ping``, ``terminate``) and the shorter
``send``/``recv`` pair this package shipped earlier.

The handshake is complete by the time a constructor or ``AsyncSession.websocket``
returns: the Core rejects ``send()`` and ``close()`` on a socket that is not open
yet, so returning earlier would hand back an unusable object.  That is why
``WebSocket(...)`` can raise instead of deferring the failure.
"""

import asyncio
from typing import (
    Any,
    Callable,
    Generator,
    Iterator,
    Optional,
    Sequence,
    Tuple,
    Type,
    TYPE_CHECKING,
    Union,
)

from typing_extensions import Literal, TypeAlias

from ._types import HeadersLike, Proxies, Timeout, Verify
from .impersonate import Impersonate

if TYPE_CHECKING:  # cyclic: sessions imports this module at runtime
    from .sessions import AsyncSession, Session

#: Close code ``close()`` sends by default, matching :attr:`WsCloseCode.OK`.
OK: int

#: Maximum frames an async socket buffers before it refuses more.
MAX_QUEUED_EVENTS: int
#: Maximum bytes an async socket buffers before it refuses more.
MAX_QUEUED_BYTES: int

#: Frame kinds a receive can report, matching :class:`CurlWsFrame`.
FrameKind: TypeAlias = Literal["text", "binary", "closed", "ping"]

#: One received message: text as ``str``, binary as ``bytes``.
Message: TypeAlias = Union[str, bytes]

#: Callback signatures for :meth:`WebSocket.run_forever`.
OnMessage: TypeAlias = Callable[["WebSocket", Message], Any]
OnError: TypeAlias = Callable[["WebSocket", BaseException], Any]
OnOpen: TypeAlias = Callable[["WebSocket"], Any]
OnClose: TypeAlias = Callable[["WebSocket"], Any]


class WsCloseCode:
    """WebSocket close codes, spelled as curl_cffi spells them.

    Example:
        >>> socket.close(WsCloseCode.GOING_AWAY, b"bye")
        >>> WsCloseCode.OK
        1000
    """

    OK: Literal[1000]
    GOING_AWAY: Literal[1001]
    PROTOCOL_ERROR: Literal[1002]
    UNSUPPORTED: Literal[1003]
    NO_STATUS: Literal[1005]
    ABNORMAL: Literal[1006]
    INVALID_DATA: Literal[1007]
    POLICY_VIOLATION: Literal[1008]
    TOO_LARGE: Literal[1009]
    MISSING_EXTENSION: Literal[1010]
    INTERNAL_ERROR: Literal[1011]
    SERVICE_RESTART: Literal[1012]
    TRY_AGAIN_LATER: Literal[1013]
    BAD_GATEWAY: Literal[1014]
    TLS_HANDSHAKE_ERROR: Literal[1015]


class CurlWsFrame:
    """Frame-type flags reported alongside a received payload.

    ``recv_fragment()`` returns one of these as its second element, which is how
    a caller tells a text frame from a close or ping without decoding.

    Example:
        >>> data, kind = socket.recv_fragment()
        >>> kind == CurlWsFrame.CLOSE
        False
    """

    TEXT: Literal["text"]
    BINARY: Literal["binary"]
    CLOSE: Literal["closed"]
    PING: Literal["ping"]


class WebSocket:
    """Blocking WebSocket.

    ``WebSocket(url=...)`` connects in the constructor. ``WebSocket()`` followed
    by :meth:`connect` is the two-step spelling; both return only after the
    handshake completed.

    Attributes:
        closed: ``True`` once the socket has been closed, terminated, or finished
            by the peer.
        close_code: The close code reported by the peer, or the one this side
            sent.
        close_reason: The close reason, decoded as UTF-8.
        subprotocol: The subprotocol selected by the server, or ``None``.

    Example:
        >>> with WebSocket(url="wss://echo.example.com",
        ...                impersonate="chrome_155") as socket:
        ...     socket.send_str("ping")
        ...     print(socket.recv_str())
    """

    def __init__(
        self,
        socket: Any = None,
        url: Optional[str] = None,
        session: Optional[Session] = None,
        impersonate: Optional[Impersonate] = None,
        proxy: Optional[str] = None,
        proxies: Optional[Proxies] = None,
        verify: Optional[Verify] = None,
        origin: str = "",
        headers: Optional[HeadersLike] = None,
        timeout: Timeout = None,
        protocols: Optional[Sequence[str]] = None,
        await_open: bool = False,
        max_send_queue_bytes: Optional[int] = None,
        close_timeout: Optional[float] = None,
    ) -> None:
        """Connects, or wraps an already-connected native socket.

        Args:
            socket: An existing native socket. When given, every other argument
                is ignored except ``timeout``.
            url: ``ws://`` or ``wss://`` URL to connect to. Omit it to create an
                unconnected socket and call :meth:`connect` later.
            session: An existing session to borrow. When ``None``, a private
                session is created for this socket and closed with it, so
                ``WebSocket(url=...)`` does not leak a Chromium engine.
            impersonate: Profile for the handshake; only used when this
                constructor creates the session.
            proxy: Proxy URL for the handshake.
            proxies: Proxy mapping for the handshake.
            verify: Verification setting for ``wss://``.
            origin: Handshake ``Origin``; defaults to the URL's own origin.
            headers: Extra handshake headers. ``Host``, ``Origin``,
                ``Connection``, ``Upgrade``, ``User-Agent`` and
                ``Sec-WebSocket-*`` are rejected because Chromium derives them
                itself and the UA's placement is part of the fingerprint.
            timeout: Handshake deadline.
            protocols: Subprotocols to offer in ``Sec-WebSocket-Protocol``.
            await_open: Accepted for source compatibility. The handshake is
                always awaited here; passing ``True`` simply states the intent.
            max_send_queue_bytes: Cap on bytes admitted but not yet written to
                the socket. ``send`` raises ``WebSocketBackpressure`` instead
                of queueing past it. ``None`` and ``0`` both disable the bound,
                which is the pre-ABI-18 behaviour.
            close_timeout: Seconds to wait for the peer's close frame before the
                connection is torn down. ``None`` keeps the Core default.

        Raises:
            UnsupportedFeature: A forbidden handshake header was supplied.
            WebSocketTimeout: The handshake did not complete in time.
            WebSocketError: The handshake failed at the network or TLS layer.
            WebSocketClosed: The peer closed before the handshake completed.
        """
        ...

    def connect(
        self,
        url: str = "",
        session: Optional[Session] = None,
        impersonate: Optional[Impersonate] = None,
        proxy: Optional[str] = None,
        proxies: Optional[Proxies] = None,
        verify: Optional[Verify] = None,
        origin: str = ...,
        headers: Optional[HeadersLike] = ...,
        timeout: Timeout = ...,
        protocols: Optional[Sequence[str]] = ...,
        max_send_queue_bytes: Optional[int] = None,
        close_timeout: Optional[float] = None,
    ) -> "WebSocket":
        """Connects an unconnected socket, or returns this socket.

        ``WebSocket(url=...)`` already connected; calling ``connect()`` again is
        a no-op. ``WebSocket()`` followed by ``connect(url, ...)`` performs the
        handshake and returns this socket. Options passed here override the
        defaults recorded by the constructor.

        Args:
            url: ``ws://`` or ``wss://`` URL. Required when not connected.
            session: An existing session to borrow.
            impersonate: Profile for the handshake.
            proxy: Proxy URL for the handshake.
            proxies: Proxy mapping for the handshake.
            verify: Verification setting for ``wss://``.
            origin: Handshake ``Origin``.
            headers: Extra handshake headers.
            timeout: Handshake deadline.
            protocols: Subprotocols to offer.
            max_send_queue_bytes: Cap on bytes admitted but not yet written.
            close_timeout: Seconds to wait for the peer's close frame.

        Returns:
            The connected socket.

        Raises:
            ValueError: No URL was given and the socket is not connected.
            UnsupportedFeature: A forbidden handshake header was supplied.
            WebSocketTimeout: The handshake did not complete in time.
            WebSocketError: The handshake failed.
        """
        ...

    # -- sending ------------------------------------------------------------
    def send(self, data: Union[str, bytes, bytearray, memoryview]) -> None:
        """Sends ``str`` as a text frame and anything else as binary.

        Args:
            data: The payload. ``str`` goes out as text; bytes-like values are
                sent as binary.

        Raises:
            WebSocketError: The socket is closed or the Core rejected the frame.

        Example:
            >>> socket.send("hello")      # text frame
            >>> socket.send(b"\\x00\\x01")  # binary frame
        """
        ...

    def send_str(self, text: str) -> None:
        """Sends a text frame.

        Args:
            text: The text payload; encoded as UTF-8 by the Core.

        Raises:
            WebSocketError: The socket is closed or the frame was rejected.
        """
        ...

    def send_bytes(self, data: Any) -> None:
        """Sends a binary frame.

        Args:
            data: The payload; anything buffer-protocol compatible.

        Raises:
            WebSocketError: The socket is closed or the frame was rejected.
        """
        ...

    def send_binary(self, data: Any) -> None:
        """Alias of :meth:`send_bytes`.

        Args:
            data: The payload.
        """
        ...

    def send_json(self, value: Any, dumps: Callable[[Any], str] = ...) -> None:
        """Serialises ``value`` and sends it as one text frame.

        Args:
            value: Any JSON-serialisable object.
            dumps: Serialiser, ``json.dumps`` by default.

        Raises:
            TypeError: ``value`` is not serialisable by ``dumps``.
            WebSocketError: The socket is closed or the frame was rejected.

        Example:
            >>> socket.send_json({"op": "ping", "id": 1})
        """
        ...

    def ping(self, payload: Any = b"") -> None:
        """Sends an application-level empty text frame, not a control ping.

        The Core answers protocol-level ping frames itself; ``ping()`` with no
        payload sends an empty text frame, and a non-empty payload follows
        ``send()``'s normal text/binary rule. Do not use it as a keepalive
        unless the server's protocol treats that message that way.

        Args:
            payload: Optional text or bytes to send.
        """
        ...

    # -- receiving ----------------------------------------------------------
    def recv_fragment(self, timeout: Optional[float] = None) -> Tuple[bytes, str]:
        """Receives one raw frame without decoding it.

        Args:
            timeout: Seconds to wait for one event; ``None`` blocks forever.
                A timeout does not consume the event or close the socket.

        Returns:
            ``(data, kind)`` where ``kind`` is a :class:`CurlWsFrame` value.
            ``(b"", "closed")`` when the peer closed the socket.

        Raises:
            WebSocketTimeout: No event arrived within ``timeout``.
            WebSocketError: The socket failed.
            WebSocketClosed: The peer closed the connection.

        Example:
            >>> data, kind = socket.recv_fragment()
        """
        ...

    def recv(self, timeout: Optional[float] = None) -> Optional[Message]:
        """Receives one message, decoded when it is text.

        Each wait has its own timeout. If a wait expires mid-message, the
        next receive starts at the first fragment of the unfinished message.

        Args:
            timeout: Seconds to wait for one event; ``None`` blocks forever.
                A timeout does not consume the event or close the socket.

        Returns:
            ``str`` for a text frame, ``bytes`` for a binary frame, and ``None``
            when the socket ended cleanly.

        Raises:
            WebSocketTimeout: No event arrived within ``timeout``.
            WebSocketClosed: The peer closed the connection.
            WebSocketError: The socket failed.

        Example:
            >>> message = socket.recv(timeout=10)
        """
        ...

    def recv_str(self, timeout: Optional[float] = None) -> str:
        """Receives one message and decodes it to text.

        Args:
            timeout: Seconds to wait for one event; ``None`` blocks forever.

        Returns:
            The message as ``str``; binary payloads are decoded as UTF-8 with
            invalid sequences replaced.

        Raises:
            WebSocketTimeout: No event arrived within ``timeout``.
            WebSocketClosed: The peer closed the connection.
            WebSocketError: The socket failed.
        """
        ...

    def recv_bytes(self, timeout: Optional[float] = None) -> bytes:
        """Receives one message and returns it as bytes.

        Args:
            timeout: Seconds to wait for one event; ``None`` blocks forever.

        Returns:
            The message as ``bytes``; text payloads are UTF-8 encoded.

        Raises:
            WebSocketTimeout: No event arrived within ``timeout``.
            WebSocketClosed: The peer closed the connection.
            WebSocketError: The socket failed.
        """
        ...

    def recv_json(self, loads: Callable[[Union[str, bytes]], Any] = ...,
                  timeout: Optional[float] = None) -> Any:
        """Receives one message and parses it as JSON.

        Args:
            loads: Deserialiser, ``json.loads`` by default.
            timeout: Seconds to wait for one event; ``None`` blocks forever.

        Returns:
            The decoded value.

        Raises:
            ValueError: The payload is not valid JSON.
            WebSocketTimeout: No event arrived within ``timeout``.
            WebSocketClosed: The peer closed the connection.

        Example:
            >>> socket.recv_json()["op"]
            'pong'
        """
        ...

    def run_forever(
        self,
        url: str = "",
        on_message: Optional[OnMessage] = None,
        on_error: Optional[OnError] = None,
        on_open: Optional[OnOpen] = None,
        on_close: Optional[OnClose] = None,
        **_kwargs: Any,
    ) -> None:
        """Dispatches events to callbacks until the socket closes.

        Args:
            url: Ignored; the socket is already connected.
            on_message: Called with ``(socket, message)`` per message. ``message``
                is ``str`` for text frames and ``bytes`` for binary ones.
            on_error: Called with ``(socket, error)`` when the socket fails.
            on_open: Called once with ``(socket)`` before the read loop starts.
            on_close: Called once with ``(socket)`` in a ``finally`` block; the
                socket is closed afterwards.
            **_kwargs: Ignored, for curl_cffi parity.

        Example:
            >>> socket.run_forever(
            ...     on_message=lambda ws, msg: print(msg),
            ...     on_close=lambda ws: print("closed"))
        """
        ...

    def close(self, code: int = ..., message: Union[str, bytes] = b"") -> None:
        """Closes the socket with a status code and reason.

        When this socket created its own session, that session's Chromium engine
        is released here -- which is what keeps ``WebSocket(url=...)`` from
        leaking one. Calling it twice is a no-op.

        Args:
            code: Close code, e.g. :attr:`WsCloseCode.OK`. ``1000`` by default.
            message: Reason string; bytes are decoded as UTF-8.

        Raises:
            WebSocketError: The Core rejected the close frame, e.g. because
                the socket already reached a terminal state.

        Example:
            >>> socket.close(WsCloseCode.GOING_AWAY, "shutdown")
        """
        ...

    def terminate(self) -> None:
        """Cancels the socket without a close handshake.

        Use this when the peer is unresponsive: no close frame is sent, the
        connection is torn down immediately. The Core is asked first, so a
        failure leaves :attr:`closed` reporting the state the socket is
        really in.

        Raises:
            WebSocketError: The Core rejected the cancellation, e.g. because
                the socket already reached a terminal state.
        """
        ...

    @property
    def closed(self) -> bool:
        """Reports whether the socket is finished.

        Returns:
            ``True`` once closed, terminated or finished by the peer."""
        ...

    @property
    def close_code(self) -> Optional[int]:
        """Reports the WebSocket close code.

        Returns:
            The peer or local close code, or ``None`` if unavailable.
        """
        ...

    @property
    def close_reason(self) -> Optional[str]:
        """Reports the WebSocket close reason.

        Returns:
            The decoded reason, or ``None`` if no reason was supplied.
        """
        ...

    @property
    def subprotocol(self) -> Optional[str]:
        """Reports the negotiated WebSocket subprotocol.

        Returns:
            The protocol selected by the server, or ``None`` if absent.
        """
        ...

    def __iter__(self) -> Iterator[Message]:
        """Iterates incoming messages until the socket closes.

        Yields:
            ``str`` for text frames and ``bytes`` for binary ones."""
        ...

    def __enter__(self) -> "WebSocket":
        """Returns the socket, so ``with WebSocket(...) as socket:`` works.

        Returns:
            This socket."""
        ...
    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]] = ...,
        exc: Optional[BaseException] = ...,
        tb: Any = ...,
    ) -> None:
        """Closes the socket on the way out.

        Args:
            exc_type: Exception type, if any.
            exc: Exception instance, if any.
            tb: Traceback, if any."""
        ...


class AsyncWebSocketConnector:
    """Lazy async WebSocket connection.

    The connection is opened by the first ``await`` or ``__aenter__``, so the
    same object supports ``socket = await session.websocket(url)`` and
    ``async with session.websocket(url) as socket``.  The connector is
    single-use: after one successful open it returns that same socket.
    The first await binds it to that event loop. Reuse from another loop
    raises RuntimeError; create another connector from the shared session.
    """

    def __await__(self) -> Generator[Any, None, "AsyncWebSocket"]:
        """Connects and returns the open socket."""
        ...

    async def __aenter__(self) -> "AsyncWebSocket":
        """Connects and returns the open socket."""
        ...

    async def __aexit__(self, *_exc: Any) -> None:
        """Closes the socket."""
        ...


class AsyncWebSocket:
    """Asyncio WebSocket.

    The Core wakes the loop and this drains a batch of frames per wakeup, so a
    chatty socket does not cost one loop round trip per frame.  A socket that
    produces frames faster than they are consumed is capped at
    ``max_queue_events`` frames or ``max_queue_bytes`` bytes, after which the
    connection is closed with an error rather than growing without bound.

    Attributes:
        closed: ``True`` once the socket has been closed or terminated.
        close_code: The close code reported by the peer, or the one this side
            sent.
        close_reason: The close reason, decoded as UTF-8.
        subprotocol: The subprotocol selected by the server.

    Example:
        >>> socket = await session.websocket("wss://echo.example.com")
        >>> async with socket:
        ...     await socket.send_json({"op": "ping"})
        ...     print(await socket.recv_json())
    """

    def __init__(
        self,
        socket: Any,
        loop: asyncio.AbstractEventLoop,
        max_queue_events: int = ...,
        max_queue_bytes: int = ...,
    ) -> None:
        """Wraps a native socket.

        Prefer :meth:`open`, :meth:`connect` or :meth:`AsyncSession.websocket`,
        which start the socket and wait for the handshake.

        Args:
            socket: The native socket to wrap.
            loop: The running event loop the Core will wake.
            max_queue_events: Maximum queued events before the socket errors.
            max_queue_bytes: Maximum queued payload bytes before the socket
                errors.
        """
        ...

    @classmethod
    async def open(
        cls,
        socket: Any,
        timeout: Timeout = None,
        max_queue_events: int = ...,
        max_queue_bytes: int = ...,
    ) -> "AsyncWebSocket":
        """Starts the socket and waits for the handshake to open.

        Args:
            socket: The native socket to drive.
            timeout: Handshake deadline. On failure the native socket is
                cancelled before the exception propagates.
            max_queue_events: Maximum queued events before the socket errors.
            max_queue_bytes: Maximum queued payload bytes before the socket
                errors.

        Returns:
            The open :class:`AsyncWebSocket`.

        Raises:
            WebSocketTimeout: The handshake did not complete in time.
            WebSocketError: The handshake failed.
            WebSocketClosed: The peer closed before the handshake completed.
        """
        ...

    @classmethod
    def connect(
        cls,
        url: str,
        session: Optional[AsyncSession] = None,
        impersonate: Optional[Impersonate] = None,
        proxy: Optional[str] = None,
        proxies: Optional[Proxies] = None,
        verify: Optional[Verify] = None,
        origin: str = ...,
        headers: Optional[HeadersLike] = ...,
        timeout: Timeout = ...,
        protocols: Optional[Sequence[str]] = ...,
        max_queue_events: int = ...,
        max_queue_bytes: int = ...,
        max_send_queue_bytes: Optional[int] = None,
        close_timeout: Optional[float] = None,
    ) -> "AsyncWebSocketConnector":
        """Creates a lazy connector for ``url``.

        Both spellings are supported::

            socket = await AsyncWebSocket.connect(url)
            async with AsyncWebSocket.connect(url) as socket:

        Args:
            url: ``ws://`` or ``wss://`` URL.
            session: An existing session to borrow. When ``None``, a private
                session is created and released with the socket.
            impersonate: Profile for the handshake.
            proxy: Proxy URL for the handshake.
            proxies: Proxy mapping for the handshake.
            verify: Verification setting for ``wss://``.
            origin: Handshake ``Origin``.
            headers: Extra handshake headers.
            timeout: Handshake deadline.
            protocols: Subprotocols to offer.
            max_queue_events: Maximum queued events before the socket errors.
            max_queue_bytes: Maximum queued payload bytes before the socket
                errors.
            max_send_queue_bytes: Cap on bytes admitted but not yet written to
                the socket; sending past it raises ``WebSocketBackpressure``.
            close_timeout: Seconds to wait for the peer's close frame.

        Returns:
            A connector that is both awaitable and an async context manager.
        """
        ...

    # ``_open`` was the historical name.
    _open: Any

    async def recv_fragment(self) -> Tuple[bytes, str]:
        """Receives one raw frame without decoding it.

        Returns:
            ``(data, kind)`` with ``kind`` a :class:`CurlWsFrame` value;
            ``(b"", "closed")`` when the socket ended.

        Raises:
            WebSocketError: Concurrent ``recv`` calls, or a socket failure.
            WebSocketClosed: The peer closed the connection.
        """
        ...

    async def recv(self) -> Optional[Message]:
        """Receives one message, decoded when it is text.

        Cancelling this await preserves partial fragments for the next receive.
        If restoring them would exceed either queue limit, the socket is
        cancelled and the next receive raises ``WebSocketError``.

        Returns:
            ``str`` for text, ``bytes`` for binary, ``None`` when the socket
            ended cleanly.

        Raises:
            WebSocketError: Another ``recv`` is already awaiting, or the socket
                failed.
            WebSocketClosed: The peer closed the connection.

        Example:
            >>> message = await socket.recv()
        """
        ...

    async def recv_str(self) -> str:
        """Receives one message and decodes it to text.

        Returns:
            The message as ``str``.

        Raises:
            WebSocketClosed: The peer closed the connection.
            WebSocketError: The socket failed.
        """
        ...

    async def recv_bytes(self) -> bytes:
        """Receives one message and returns it as bytes.

        Returns:
            The message as ``bytes``.
        """
        ...

    async def recv_json(self, loads: Callable[[Union[str, bytes]], Any] = ...) -> Any:
        """Receives one message and parses it as JSON.

        Args:
            loads: Deserialiser, ``json.loads`` by default.

        Returns:
            The decoded value.

        Raises:
            ValueError: The payload is not valid JSON.
        """
        ...

    async def send(self, data: Union[str, bytes, bytearray, memoryview]) -> None:
        """Sends ``str`` as a text frame and anything else as binary.

        Args:
            data: The payload.

        Raises:
            WebSocketError: The socket is closed.
        """
        ...

    async def send_str(self, text: str) -> None:
        """Sends a text frame.

        Args:
            text: The text payload.
        """
        ...

    async def send_bytes(self, data: Any) -> None:
        """Sends a binary frame.

        Args:
            data: The payload.
        """
        ...

    async def send_binary(self, data: Any) -> None:
        """Alias of :meth:`send_bytes`.

        Args:
            data: The payload.
        """
        ...

    async def send_json(self, value: Any, dumps: Callable[[Any], str] = ...) -> None:
        """Serialises ``value`` and sends it as one text frame.

        Args:
            value: Any JSON-serialisable object.
            dumps: Serialiser, ``json.dumps`` by default.

        Raises:
            TypeError: ``value`` is not serialisable.
        """
        ...

    async def ping(self, payload: Any = b"") -> None:
        """Sends an application-level empty text frame, not a control ping.

        With no payload this is an empty text frame; a non-empty payload follows
        ``send()``'s normal text/binary rule. See :meth:`WebSocket.ping`.

        Args:
            payload: Optional text or bytes to send.
        """
        ...

    async def close(self, code: int = ..., message: Union[str, bytes] = b"") -> None:
        """Closes the socket with a status code and reason.

        Args:
            code: Close code; ``1000`` by default.
            message: Reason string; bytes are decoded as UTF-8.
        """
        ...

    async def aclose(self, code: int = ..., message: Union[str, bytes] = b"") -> None:
        """Alias of :meth:`close`.

        Args:
            code: Close code.
            message: Reason string.
        """
        ...

    async def terminate(self) -> None:
        """Cancels the socket without a close handshake.

        The Core is asked first, so a failure leaves :attr:`closed` reporting
        the state the socket is really in.

        Raises:
            WebSocketError: The Core rejected the cancellation, e.g. because
                the socket already reached a terminal state.
        """
        ...

    @property
    def closed(self) -> bool:
        """Reports whether the socket is finished.

        Returns:
            ``True`` once closed or terminated."""
        ...

    @property
    def close_code(self) -> Optional[int]:
        """Reports the WebSocket close code.

        Returns:
            The peer or local close code, or ``None`` if unavailable.
        """
        ...

    @property
    def close_reason(self) -> Optional[str]:
        """Reports the WebSocket close reason.

        Returns:
            The decoded reason, or ``None`` if no reason was supplied.
        """
        ...

    @property
    def subprotocol(self) -> Optional[str]:
        """Reports the negotiated WebSocket subprotocol.

        Returns:
            The protocol selected by the server, or ``None`` if absent.
        """
        ...

    def __aiter__(self) -> "AsyncWebSocket":
        """Returns the socket itself, which is its own async iterator.

        Returns:
            This socket."""
        ...

    async def __anext__(self) -> Message:
        """Returns the next message, or ends iteration when the socket closes.

        Returns:
            The next message: ``str`` for text, ``bytes`` for binary.

        Raises:
            StopAsyncIteration: The socket closed cleanly or ended."""
        ...

    async def __aenter__(self) -> "AsyncWebSocket":
        """Returns the socket, so ``async with socket:`` works.

        Returns:
            This socket."""
        ...
    async def __aexit__(
        self,
        exc_type: Optional[Type[BaseException]] = ...,
        exc: Optional[BaseException] = ...,
        tb: Any = ...,
    ) -> None:
        """Awaits :meth:`AsyncWebSocket.close` on the way out.

        Args:
            exc_type: Exception type, if any.
            exc: Exception instance, if any.
            tb: Traceback, if any."""
        ...
