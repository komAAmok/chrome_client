#!/usr/bin/env python3
"""Consumer-side type-check fixture for the ``chrome_client`` stubs.

The ``.pyi`` files can be internally consistent and still fail a user: hover
showing ``Any``, completion missing a keyword, ``bytes`` where ``str`` was asked
for. This file exercises the public surface the way a caller does, and every
``reveal_type`` below is an assertion on what an IDE would show.

Run it with::

    MYPYPATH=bindings/python python -m mypy tools/typecheck-consumer.py \\
        --python-version 3.10 --ignore-missing-imports --warn-unused-ignores

Expected: ``Success: no issues found``. The two deliberate mistakes at the end
carry ``# type: ignore`` codes, and ``--warn-unused-ignores`` turns them into an
assertion -- if ``impersonate="chrome_200"`` or an unknown keyword ever stops
being an error, the ignore becomes unused and this fixture fails.

Not collected by the test suite: it needs a type checker, not an interpreter.
"""

import asyncio
from typing import Any

import chrome_client

from chrome_client import (
    AsyncSession,
    AsyncWebSocket,
    ExtraFingerprints,
    Headers,
    HttpVersion,
    Impersonate,
    Response,
    RetryStrategy,
    Session,
    WebSocket,
    codes,
)
from chrome_client.requests import AsyncSession as RequestsAsyncSession
from chrome_client.requests import get as requests_get


def sync_use() -> None:
    with Session(impersonate="chrome_155", http_version="v2", retry=3) as session:
        response = session.get(
            "https://example.com", params={"page": 1}, impersonate="chrome152"
        )
        chrome_client.get("https://example.com", request_context="image")
        chrome_client.request("GET", "https://example.com",
                              request_context="fetch_cors")
        reveal_type(response)  # Response

        reveal_type(response.json())  # Any
        reveal_type(response.text)  # str
        reveal_type(response.headers.get_list("set-cookie"))  # list[str]
        reveal_type(response.content)  # bytes
        reveal_type(response.status_code)  # int | None
        reveal_type(session.cookies.get_dict(domain="example.com"))  # dict[str, str]

        # ``decode_unicode`` picks the yielded type through @overload.
        for chunk in response.iter_content(65536):
            reveal_type(chunk)  # bytes
        for line in response.iter_content(65536, decode_unicode=True):
            reveal_type(line)  # str

        # Body shapes: what the call accepts matters as much as what it returns.
        session.post("https://example.com", json={"a": 1})
        session.post("https://example.com", files={"f": ("a.txt", b"...", "text/plain")})
        session.put("https://example.com", data=b"x", json={"a": 1})
        session.get("https://example.com", headers=Headers({"Accept": "application/json"}))
        session.get("https://example.com", timeout=(5, 15), stream=True)
        session.get(
            "https://example.com",
            cookies={"sid": "1"},
            proxies={"https": "http://127.0.0.1:8080"},
            verify=False,
            extra_fp=ExtraFingerprints(header_order=["accept", "cookie"]),
        )

        # files= is the only multipart spelling; the curl_cffi CurlMime /
        # multipart= pair was removed (same bytes, second API shape).
        session.post("https://example.com",
                     files={"photo": ("p.jpg", b"\x01\x02", "image/jpeg")})

        socket = session.websocket("wss://echo.example.com", protocols=["chat"])
        reveal_type(socket)  # WebSocket
        socket.send_str("ping")
        reveal_type(socket.recv_str())  # str
        reveal_type(socket.recv(timeout=10))  # str | bytes | None
        reveal_type(socket.close_code)  # int | None
        reveal_type(socket.close_reason)  # str | None
        reveal_type(socket.subprotocol)  # str | None
        for message in socket:
            reveal_type(message)  # str | bytes

        connecting = WebSocket()
        connecting.connect("wss://echo.example.com")
        connecting.close()

        # ``session.stream`` is both a flag and a curl_cffi-style helper.
        with session.stream("GET", "https://example.com") as streamed:
            reveal_type(streamed)  # Response

        reveal_type(ExtraFingerprints(header_order=["accept"]).as_dict())  # dict[str, Any]
        reveal_type(RetryStrategy(2, backoff="exponential"))  # RetryStrategy
        reveal_type(codes.not_found)  # Any
        reveal_type(session.proxies)  # Mapping[str, str | None]


async def async_use() -> None:
    async with AsyncSession(impersonate="chrome_155", max_clients=32) as session:
        response = await session.get("https://example.com")
        reveal_type(response)  # AsyncResponse

        reveal_type(await response.acontent())  # bytes
        reveal_type(await response.atext())  # str
        reveal_type(await response.ajson())  # Any

        async for chunk in response.aiter_content(65536):
            reveal_type(chunk)  # bytes
        async for line in response.aiter_lines(decode_unicode=True):
            reveal_type(line)  # str
        async for item in response.aiter_bytes(65536):
            reveal_type(item)  # bytes

        # The async flag resolves to the *async* context manager, not the sync one.
        async with session.stream("GET", "https://example.com") as streamed:
            reveal_type(streamed)  # AsyncResponse

        socket = await session.websocket("wss://echo.example.com")
        reveal_type(socket)  # AsyncWebSocket
        await socket.send_json({"op": "ping"})
        reveal_type(await socket.recv_json())  # Any
        reveal_type(socket.close_code)  # int | None
        reveal_type(socket.close_reason)  # str | None
        reveal_type(socket.subprotocol)  # str | None
        async with socket:
            await socket.ping()

        async with session.websocket("wss://echo.example.com") as contextual:
            reveal_type(contextual)  # AsyncWebSocket
            await contextual.send_str("ping")

        standalone = await AsyncWebSocket.connect(
            "wss://echo.example.com", max_queue_events=32,
            max_queue_bytes=65536)
        await standalone.close()
        await session.upkeep()
        await session.aclose()


def facade_use() -> None:
    """The ``chrome_client.requests`` namespace carries the same types."""
    reveal_type(requests_get("https://example.com", impersonate="chrome_155"))  # Response
    reveal_type(RequestsAsyncSession(impersonate="chrome_155", max_clients=4))  # AsyncSession
    asyncio.run(async_use())


def annotations() -> None:
    """The exported aliases must be usable in a user's own annotations."""
    profile: Impersonate = "chrome_155"
    version: HttpVersion = "v2"
    headers = Headers({"Accept": "application/json"})
    response: Response | None = None
    socket: WebSocket | None = None
    del profile, version, headers, response, socket


def deliberate_mistakes() -> None:
    """Two errors an IDE must flag while typing; see the module docstring."""
    with Session(impersonate="chrome_155") as session:
        session.get("https://example.com", impersonate="chrome_200")  # type: ignore[arg-type]  # outside chrome_99..chrome_155
        session.get("https://example.com", unknowable_option=True)  # type: ignore[call-arg]  # not a request option


unused: Any = None
