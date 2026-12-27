"""Linux x86_64 Python regression checks for the public chrome_client API.

Run with the audited Core available, for example:
MINICRONET_CORE_DIR=... LD_LIBRARY_PATH=... PYTHONPATH=bindings/python:target/debug \
python -m unittest bindings/python/tests/test_stability.py
"""

import asyncio
import base64
import datetime
import hashlib
import inspect
import os
import shutil
import socket
import ssl
import struct
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

try:
    from http.server import ThreadingHTTPServer
except ImportError:  # Python 3.6
    class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
        daemon_threads = True

try:
    import cryptography  # noqa: F401
    _HAS_CRYPTOGRAPHY = True
except ImportError:  # the WSS fixture generates its own certificate
    _HAS_CRYPTOGRAPHY = False

import chrome_client
from chrome_client._python_impl import _proxy_from_proxies


class Handler(BaseHTTPRequestHandler):
    active = 0
    active_lock = threading.Lock()

    def do_GET(self):
        if self.path.startswith("/slow"):
            time.sleep(1.0)
        if self.path.startswith("/stream"):
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.end_headers()
            try:
                for _ in range(100):
                    self.wfile.write(b"x" * 32768)
                    self.wfile.flush()
                    time.sleep(0.001)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if self.path.startswith("/echo-cookie"):
            payload = self.headers.get("Cookie", "").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if self.path.startswith("/infinite"):
            with self.active_lock:
                type(self).active += 1
            self.send_response(200)
            self.end_headers()
            try:
                while True:
                    self.wfile.write(b"x" * 4096)
                    self.wfile.flush()
                    time.sleep(0.005)
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                with self.active_lock:
                    type(self).active -= 1
            return
        size = int(self.headers.get("X-Size", "32"))
        payload = (b"x" * size)
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        try:
            self.wfile.write(payload)
        except BrokenPipeError:
            pass

    def log_message(self, *_args):
        pass


def _make_wss_context(directory):
    """Creates a throwaway CA/leaf pair for the local WSS endpoint.

    Reusing ``test_compat``'s certificate factory keeps one trust policy for
    test certificates instead of introducing a second, weaker one here.
    """
    from cryptography.hazmat.primitives import serialization

    from test_compat import _issue_certificate, _tls_authority, _utc_now

    authority = _tls_authority(directory)
    now = _utc_now()
    key, certificate = _issue_certificate(
        authority, "127.0.0.1",
        now - datetime.timedelta(days=1),
        now + datetime.timedelta(days=365))
    key_path = os.path.join(directory, "wss-key.pem")
    cert_path = os.path.join(directory, "wss-cert.pem")
    with open(key_path, "wb") as handle:
        handle.write(key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption()))
    with open(cert_path, "wb") as handle:
        handle.write(certificate.public_bytes(serialization.Encoding.PEM))

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    return context, authority["path"]


class WebSocketEchoServer(object):
    """Local WebSocket endpoint that echoes text/binary frames.

    ``test_compat.WebSocketServer`` only asserts the handshake and sends a fixed
    greeting.  This fixture stays open, decodes client frames and echoes them,
    so the sync and async WebSocket data paths run without an external
    ``MINICRONET_WS_URL``; ``tls=True`` wraps the same endpoint for ``wss://``.
    """

    GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    def __init__(self, tls=False):
        self._tls_context = None
        self._tls_directory = None
        self.verify_path = None
        self.handshakes = []
        if tls:
            self._tls_directory = tempfile.mkdtemp(prefix="chrome-client-wss-")
            try:
                self._tls_context, self.verify_path = _make_wss_context(
                    self._tls_directory)
            except BaseException:
                shutil.rmtree(self._tls_directory, ignore_errors=True)
                raise
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._socket.bind(("127.0.0.1", 0))
        self._socket.listen(8)
        self.port = self._socket.getsockname()[1]
        self._stop = False
        self._thread = threading.Thread(target=self._serve)
        self._thread.daemon = True
        self._thread.start()

    @property
    def url(self):
        scheme = "wss" if self._tls_context is not None else "ws"
        return "%s://127.0.0.1:%d/" % (scheme, self.port)

    def _serve(self):
        while not self._stop:
            try:
                client, _address = self._socket.accept()
            except OSError:
                return
            worker = threading.Thread(target=self._session, args=(client,))
            worker.daemon = True
            worker.start()

    def _session(self, client):
        try:
            if self._tls_context is not None:
                client = self._tls_context.wrap_socket(client, server_side=True)
            client.settimeout(5.0)
            raw = b""
            while b"\r\n\r\n" not in raw:
                chunk = client.recv(4096)
                if not chunk:
                    return
                raw += chunk
            headers = {}
            for line in raw.split(b"\r\n\r\n", 1)[0].split(b"\r\n")[1:]:
                if b":" in line:
                    name, value = line.split(b":", 1)
                    headers[name.strip().lower()] = value.strip()
            self.handshakes.append(headers)
            key = headers.get(b"sec-websocket-key", b"")
            accept = base64.b64encode(
                hashlib.sha1(key + self.GUID.encode()).digest()).decode()
            client.sendall(("HTTP/1.1 101 Switching Protocols\r\n"
                            "Upgrade: websocket\r\n"
                            "Connection: Upgrade\r\n"
                            "Sec-WebSocket-Accept: %s\r\n\r\n" % accept).encode())
            while True:
                frame = self._read_frame(client)
                if frame is None:
                    return
                opcode, payload = frame
                if opcode == 0x8:
                    self._send_frame(client, 0x8, payload)
                    return
                if opcode == 0x9:
                    self._send_frame(client, 0xA, payload)
                    continue
                if opcode in (0x1, 0x2):
                    self._send_frame(client, opcode, payload)
        except (OSError, ValueError):
            return
        finally:
            try:
                client.close()
            except OSError:
                pass

    @staticmethod
    def _read_exact(client, size):
        chunks = []
        remaining = size
        while remaining:
            chunk = client.recv(remaining)
            if not chunk:
                return None
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _read_frame(self, client):
        header = self._read_exact(client, 2)
        if header is None:
            return None
        first, second = header[0], header[1]
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            extra = self._read_exact(client, 2)
            if extra is None:
                return None
            length = struct.unpack("!H", extra)[0]
        elif length == 127:
            extra = self._read_exact(client, 8)
            if extra is None:
                return None
            length = struct.unpack("!Q", extra)[0]
        mask = self._read_exact(client, 4) if masked else None
        if masked and mask is None:
            return None
        payload = self._read_exact(client, length)
        if payload is None:
            return None
        if mask is not None:
            payload = bytes(value ^ mask[index % 4]
                            for index, value in enumerate(payload))
        return opcode, payload

    @staticmethod
    def _send_frame(client, opcode, payload):
        header = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header.append(length)
        elif length < 65536:
            header.append(126)
            header += struct.pack("!H", length)
        else:
            header.append(127)
            header += struct.pack("!Q", length)
        client.sendall(bytes(header) + payload)

    def close(self):
        self._stop = True
        try:
            self._socket.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)
        if self._tls_directory:
            shutil.rmtree(self._tls_directory, ignore_errors=True)


class StabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = "http://127.0.0.1:%d/" % cls.server.server_port
        cls.ws_server = WebSocketEchoServer()
        cls.wss_server = WebSocketEchoServer(tls=True) if _HAS_CRYPTOGRAPHY else None

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.ws_server.close()
        if cls.wss_server is not None:
            cls.wss_server.close()

    @staticmethod
    def run_async(coro):
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            return loop.run_until_complete(coro)
        finally:
            asyncio.set_event_loop(None)
            loop.close()

    def test_session_defaults_and_header_case(self):
        with chrome_client.Session(headers={"X-Size": "7"}) as session:
            response = session.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.content), 7)
        self.assertEqual(response.headers["Content-Length"], "7")

    def test_async_close_or_replacement_stops_buffered_stream_slices(self):
        async def run():
            async with chrome_client.AsyncSession(trust_env=False) as session:
                for replace in (False, True):
                    response = await session.get(self.url, stream=True)
                    iterator = response.aiter_content(1)
                    self.assertEqual(await iterator.__anext__(), b'x')
                    if replace:
                        response.content = b'replacement'
                    else:
                        await response.aclose()
                    try:
                        with self.assertRaises(chrome_client.StreamConsumedError):
                            await iterator.__anext__()
                    finally:
                        await iterator.aclose()
                    if replace:
                        self.assertEqual(await response.acontent(), b'replacement')

        self.run_async(run())

    def test_async_stream_iterators_close_their_inner_generators(self):
        async def run():
            async with chrome_client.AsyncSession(trust_env=False) as session:
                response = await session.get(self.url, stream=True)
                # Keep a reference so GC cannot close the inner iterator for us.
                blocks = response._astream_blocks(response._async_body_reader, 1)
                response._astream_blocks = lambda reader, size: blocks
                chunks = response.aiter_content(1)
                try:
                    self.assertEqual(await chunks.__anext__(), b'x')
                    await chunks.aclose()
                    with self.assertRaises(StopAsyncIteration):
                        await blocks.__anext__()
                finally:
                    await blocks.aclose()
                    await response.aclose()

                response = await session.get(self.url + 'infinite', stream=True)
                lines = response.aiter_lines(chunk_size=1, delimiter=b'x')
                try:
                    self.assertEqual(await lines.__anext__(), b'')
                    await lines.aclose()
                    self.assertIsNone(response._claimed_async_reader)
                finally:
                    await response.aclose()

        self.run_async(run())

    def test_raw_read_discards_lookahead_after_close_or_replacement(self):
        with chrome_client.Session(trust_env=False) as session:
            for replace in (False, True):
                response = session.get(self.url, stream=True)
                raw = response.raw
                self.assertEqual(raw.read(1), b'x')
                if replace:
                    response.content = b'new'
                else:
                    response.close()
                self.assertEqual(raw.read(1), b'')
                self.assertTrue(raw.closed)
                self.assertEqual(session.stats['inflight'], 0)
                if replace:
                    fresh = response.raw
                    raw.close()
                    self.assertEqual(fresh.read(), b'new')

    def test_invalid_read_amount_does_not_advance_the_cursor(self):
        response = chrome_client.Response()
        response.content = b'0123456789'
        raw = response.raw
        for expected in (b'0', b'1'):
            with self.assertRaises(TypeError):
                raw.read(1.5)
            self.assertEqual(raw.read(1), expected)
        self.assertEqual(raw.read(-1), b'23456789')

    def test_raw_mixed_read_sizes_preserve_boundaries_and_short_eof(self):
        payload = bytes(range(251)) * 1300
        response = chrome_client.Response()
        response.content = payload
        raw = response.raw
        offset = 0
        for size in (0, 1, 2, 4096, 6141, 0, 111777, 500000):
            data = raw.read(size)
            self.assertEqual(data, payload[offset:offset + size])
            offset += len(data)
        self.assertEqual(offset, len(payload))
        self.assertEqual(raw.read(), b'')
        self.assertTrue(raw.closed)

    def test_acontent_has_exclusive_ownership_and_never_caches_partial_data(self):
        async def run():
            async with chrome_client.AsyncSession(
                    trust_env=False, max_active_streams=1) as session:
                response = await session.get(self.url + 'infinite', stream=True)
                first = asyncio.ensure_future(response.acontent())
                await asyncio.sleep(0)
                try:
                    with self.assertRaises(chrome_client.StreamConsumedError):
                        await asyncio.wait_for(response.acontent(), 1)
                finally:
                    await response.aclose()
                    outcome, = await asyncio.gather(first, return_exceptions=True)
                self.assertIsInstance(outcome, chrome_client.StreamConsumedError)
                with self.assertRaises(chrome_client.StreamConsumedError):
                    await response.acontent()
                self.assertEqual(session.stats['inflight'], 0)

        self.run_async(run())

    def test_cancelled_acontent_cannot_turn_into_an_empty_success(self):
        async def run():
            async with chrome_client.AsyncSession(trust_env=False) as session:
                response = await session.get(self.url + 'infinite', stream=True)
                read = asyncio.ensure_future(response.acontent())
                await asyncio.sleep(0)
                read.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await read
                with self.assertRaises(chrome_client.StreamConsumedError):
                    await response.acontent()
                self.assertEqual(session.stats['inflight'], 0)

        self.run_async(run())

    def test_session_cookies_get_dict_and_request_merge(self):
        with chrome_client.Session(cookies={"session": "abc"}) as session:
            self.assertIsInstance(session.cookies, chrome_client.CookieJar)
            self.assertEqual(session.cookies.get_dict(), {"session": "abc"})

            session.cookies["extra"] = "1"
            self.assertEqual(session.cookies.get_dict(), {"session": "abc", "extra": "1"})

            body = session.get(self.url + "echo-cookie").text
            self.assertIn("session=abc", body)
            self.assertIn("extra=1", body)

            # Per-request cookies apply to that request only.
            body = session.get(self.url + "echo-cookie", cookies={"extra": "2"}).text
            self.assertIn("extra=2", body)
            self.assertEqual(session.cookies.get_dict(), {"session": "abc", "extra": "1"})

            # Domain and path filters now answer from real cookie metadata rather
            # than rejecting the call.
            self.assertEqual(session.cookies.get_dict(domain="example.com"), {})

    def test_streaming_and_response_limit(self):
        with chrome_client.Client() as client:
            response = client.get(self.url, headers={"X-Size": "4096"}, stream=True,
                                  max_response_bytes=8192)
            self.assertEqual(sum(len(chunk) for chunk in response.iter_content(257)), 4096)
            with self.assertRaises(chrome_client.ResponseTooLarge):
                client.get(self.url, headers={"X-Size": "4096"}, max_response_bytes=1024)

        async def run():
            async with chrome_client.AsyncClient() as client:
                response = await client.get(self.url, headers={"X-Size": "4096"}, stream=True,
                                             max_response_bytes=8192)
                total = 0
                async for chunk in response.aiter_bytes(257):
                    total += len(chunk)
                self.assertEqual(total, 4096)
                with self.assertRaises(chrome_client.ResponseTooLarge):
                    await client.get(self.url, headers={"X-Size": "4096"}, max_response_bytes=1024)
                response = await client.get(self.url, headers={"X-Size": "4096"}, stream=True,
                                             max_response_bytes=1024)
                with self.assertRaises(chrome_client.ResponseTooLarge):
                    async for _chunk in response.aiter_bytes():
                        pass

        self.run_async(run())

    def test_async_multichunk_stream_completes(self):
        async def run():
            async with chrome_client.AsyncClient() as client:
                response = await client.get(self.url + "stream", stream=True)
                total = 0
                async for chunk in response.aiter_bytes(8192):
                    total += len(chunk)
                self.assertEqual(total, 100 * 32768)

        self.run_async(run())

    def test_stalled_stream_does_not_block_other_requests(self):
        """A stalled consumer must pause only its own request.

        Reading one chunk and then stopping leaves the Rust body queue at its
        1 MiB ceiling. Before ABI v8 that blocked a Core callback thread, and
        because callbacks shared one process-wide sequenced runner every later
        request on the Engine stopped returning -- timeouts included, since the
        timeout's completion callback queued behind the blocked one. ABI v8
        answers on_body with MN_READ_PAUSE instead, so nothing blocks.
        """
        with chrome_client.Client() as stalled_client, \
                chrome_client.Client() as other_client:
            stalled = stalled_client.get(self.url + "infinite", stream=True)
            chunks = stalled.iter_content(65536)
            next(iter(chunks))
            time.sleep(0.5)  # let the queue reach the ceiling

            try:
                for client in (stalled_client, other_client):
                    for _ in range(3):
                        begin = time.time()
                        response = client.get(self.url, headers={"X-Size": "16"},
                                              timeout=5)
                        self.assertEqual(response.status_code, 200)
                        self.assertLess(time.time() - begin, 5.0)
            finally:
                stalled.close()

    def test_internationalized_host_is_canonicalized(self):
        """An internationalized hostname must reach the network like its punycode form.

        The Core embeds an IDNA-only ICU dataset and initializes ICU at Engine
        creation. Before that it linked ICU without initializing it, so Chromium's
        URL canonicalizer CHECK-failed and killed the interpreter with SIGTRAP on
        any non-ASCII host.
        """
        with chrome_client.Client() as client:
            # Both spellings of the same host must be treated as the same
            # request: the Unicode form is canonicalized to the punycode form
            # before any I/O, so neither may be rejected as a bad argument.
            #
            # The assertion is about *how* they fail, not which class they
            # raise: the host does not resolve, and whether the resolver reports
            # that as ERR_NAME_NOT_RESOLVED (DNSError) or as a connect timeout
            # (Timeout) depends on the machine's resolver timing. Requiring one
            # exact class made this test flaky, and a flaky gate is worse than
            # no gate because it trains people to ignore failures.
            for url in ("http://例え.テスト/", "http://xn--r8jz45g.xn--zckzah/"):
                with self.assertRaises(chrome_client.RequestException) as caught:
                    client.get(url, timeout=5)
                self.assertNotIsInstance(
                    caught.exception, (ValueError, chrome_client.InvalidURL),
                    "%s was rejected as an invalid URL instead of being sent" % url)
                # A canonicalization failure would surface as ERR_INVALID_URL.
                self.assertNotIn("ERR_INVALID_URL", str(caught.exception))

            # A URL with no scheme is rejected before any I/O, with requests'
            # exception type rather than a native error string.
            with self.assertRaises(chrome_client.MissingSchema):
                client.get("not-a-url", timeout=2)

            response = client.get(self.url + "path/路径?q=值", timeout=5)
            self.assertEqual(response.status_code, 200)

    def test_response_close_cancels_stream(self):
        with chrome_client.Client() as client:
            response = client.get(self.url + "infinite", stream=True)
            response.close()
        deadline = time.time() + 2.0
        while time.time() < deadline:
            with Handler.active_lock:
                if Handler.active == 0:
                    break
            time.sleep(0.01)
        self.assertEqual(Handler.active, 0)

        async def run():
            async with chrome_client.AsyncClient() as client:
                response = await client.get(self.url + "infinite", stream=True)
                await response.aclose()

        self.run_async(run())
        deadline = time.time() + 2.0
        while time.time() < deadline:
            with Handler.active_lock:
                if Handler.active == 0:
                    break
            time.sleep(0.01)
        self.assertEqual(Handler.active, 0)

    def test_sync_timeout_maps_public_type(self):
        with chrome_client.Client() as client:
            with self.assertRaises(chrome_client.Timeout):
                client.get(self.url + "slow", timeout=0.01)

    def test_close_is_idempotent(self):
        client = chrome_client.Client()
        client.close()
        client.close()
        with self.assertRaises(chrome_client.RequestException):
            client.get(self.url)

        async def run():
            client = chrome_client.AsyncClient()
            await client.aclose()
            await client.aclose()
            with self.assertRaises(chrome_client.RequestException):
                await client.get(self.url)

        self.run_async(run())

    def test_public_api_surface(self):
        exported = set(chrome_client.__all__)
        # Names every release has published.
        self.assertLessEqual(
            {"Client", "Session", "AsyncClient", "AsyncSession", "Response",
             "AsyncResponse", "WebSocket", "AsyncWebSocket", "CaseInsensitiveDict",
             "CookieJar", "ResponseTooLarge", "RequestException", "Timeout", "requests",
             "async_session",
             "get", "options", "head", "post", "put", "patch", "delete"},
            exported)
        # requests-shaped names callers port code against.
        self.assertLessEqual(
            {"HTTPError", "ConnectionError", "SSLError", "ProxyError", "TooManyRedirects",
             "JSONDecodeError", "ConnectTimeout", "ReadTimeout", "MissingSchema",
             "InvalidURL", "ChunkedEncodingError", "Request", "PreparedRequest",
             "HTTPAdapter", "HTTPBasicAuth", "codes", "cookiejar_from_dict"},
            exported)
        # curl_cffi-shaped names.
        self.assertLessEqual(
            {"ExtraFingerprints", "CurlHttpVersion", "Headers", "Cookies",
             "RetryStrategy", "WsCloseCode"},
            exported)
        self.assertNotIn("minicronet", dir(chrome_client))
        self.assertNotIn("_all", dir(chrome_client))
        self.assertNotIn("_native_module", dir(chrome_client))
        self.assertNotIn("chrome_client_native36", dir(chrome_client))

        parameters = list(inspect.signature(chrome_client.Session.request).parameters)
        async_parameters = list(
            inspect.signature(chrome_client.AsyncSession.request).parameters)
        self.assertEqual(parameters, async_parameters)
        self.assertEqual(parameters[:5], ["self", "method", "url", "params", "data"])
        async_constructor = inspect.signature(chrome_client.AsyncSession).parameters
        self.assertIn("impersonate", async_constructor)
        self.assertIn("max_clients", async_constructor)
        self.assertIs(chrome_client.Client, chrome_client.Session)
        self.assertIs(chrome_client.AsyncClient, chrome_client.AsyncSession)
        self.assertTrue(callable(chrome_client.async_session))
        for name in ("headers", "cookies", "files", "auth", "timeout", "allow_redirects",
                     "proxies", "hooks", "stream", "verify", "cert", "json", "content",
                     "impersonate", "proxy", "http_version",
                     "max_response_bytes"):
            self.assertIn(name, parameters)
        # Removed in 0.3.0 with the rest of the curl_cffi surface: an unknown
        # keyword must stay unknown, not come back as an ignored one.
        for name in ("ja3", "akamai", "perk", "interface", "doh_url", "curl_options",
                     "max_recv_speed", "max_redirects", "dns_over_tls", "dns_padding",
                     "quote", "thread", "debug", "referer", "multipart"):
            self.assertNotIn(name, parameters)
        with self.assertRaises(TypeError):
            chrome_client.Session().request("GET", self.url, legacy_field=True)

    def test_proxies_selects_scheme_and_is_mutable(self):
        proxies = {"http": "http://proxy-http", "https": "http://proxy-https", "all": "http://proxy-all"}
        client = chrome_client.Client(proxies=proxies)
        self.assertEqual(client.proxies, proxies)
        # `session.proxies` is an ordinary mutable mapping, as in requests.
        client.proxies["http"] = "http://replaced"
        self.assertEqual(_proxy_from_proxies("http://example.com", client.proxies),
                         "http://replaced")
        client.proxies.clear()
        self.assertEqual(client.proxies, {})
        self.assertEqual(chrome_client.Client().proxies, {})
        self.assertEqual(_proxy_from_proxies("https://example.com", proxies), "http://proxy-https")
        self.assertEqual(_proxy_from_proxies("ws://example.com", proxies), "http://proxy-http")

    def test_async_concurrency_matrix(self):
        async def run():
            async with chrome_client.AsyncSession() as session:
                for count in (32, 128, 1000):
                    responses = await asyncio.wait_for(
                        asyncio.gather(*[session.get(self.url) for _ in range(count)]), 30
                    )
                    self.assertEqual(len(responses), count)
                    self.assertTrue(all(response.status_code == 200 for response in responses))

        self.run_async(run())

    def test_async_cancel_timeout_and_large_body(self):
        async def run():
            async with chrome_client.AsyncClient() as session:
                cancelled = asyncio.ensure_future(session.get(self.url + "slow"))
                await asyncio.sleep(0.02)
                cancelled.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await cancelled
                with self.assertRaises(chrome_client.Timeout):
                    await session.get(self.url + "slow", timeout=0.02)
                response = await session.get(self.url, headers={"X-Size": "4194304"})
                self.assertEqual(len(response.content), 4194304)

        self.run_async(run())

    def test_sync_releases_gil(self):
        counter = [0]
        running = [True]

        def worker():
            while running[0]:
                counter[0] += 1

        thread = threading.Thread(target=worker)
        thread.start()
        try:
            with chrome_client.Client() as client:
                client.get(self.url + "slow")
        finally:
            running[0] = False
            thread.join()
        self.assertGreater(counter[0], 1000)

    def test_event_loop_can_close_after_cancel(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        task = asyncio.ensure_future(chrome_client.AsyncClient().get(self.url + "slow"), loop=loop)
        loop.run_until_complete(asyncio.sleep(0.01))
        task.cancel()
        loop.run_until_complete(asyncio.gather(task, return_exceptions=True))
        loop.close()

    def _assert_websocket_echo(self, url, verify=None):
        kwargs = {"url": url}
        if verify is not None:
            kwargs["verify"] = verify
        with chrome_client.WebSocket(**kwargs) as socket_:
            socket_.send("ping")
            self.assertEqual(socket_.recv(), "ping")

        async def run():
            client_kwargs = {}
            if verify is not None:
                client_kwargs["verify"] = verify
            async with chrome_client.AsyncClient(**client_kwargs) as client:
                async with await client.websocket(url) as socket_:
                    await socket_.send("ping")
                    self.assertEqual(await socket_.recv(), "ping")

        self.run_async(run())

    def test_parallel_websocket_profiles_over_ws_and_wss(self):
        from concurrent.futures import ThreadPoolExecutor
        profiles = ('chrome_97', 'edge_159', 'brave_121', 'opera_76', 'opera_142') * 4
        servers = [self.ws_server]
        if self.wss_server is not None:
            servers.append(self.wss_server)
        for server in servers:
            with self.subTest(url=server.url):
                server.handshakes[:] = []
                verify = server.verify_path or True
                with chrome_client.Session(verify=verify, trust_env=False) as session:
                    def run_sync(profile):
                        with session.websocket(server.url, impersonate=profile) as socket_:
                            socket_.send(profile)
                            self.assertEqual(socket_.recv(timeout=2), profile)
                    with ThreadPoolExecutor(max_workers=4) as pool:
                        list(pool.map(run_sync, profiles))

                async def run_async():
                    async with chrome_client.AsyncSession(verify=verify, trust_env=False) as session:
                        async def exchange(profile):
                            async with session.websocket(server.url, impersonate=profile) as socket_:
                                await socket_.send(profile)
                                self.assertEqual(await asyncio.wait_for(socket_.recv(), 2), profile)
                        await asyncio.gather(*[exchange(p) for p in profiles])
                self.run_async(run_async())
                agents = [headers[b'user-agent'] for headers in server.handshakes]
                self.assertEqual(len(agents), 2 * len(profiles))
                self.assertEqual(sum(b'Chrome/97.' in agent for agent in agents), 8)
                self.assertEqual(sum(b'Edg/159.' in agent for agent in agents), 8)
                self.assertEqual(sum(b'Chrome/121.' in agent for agent in agents), 8)
                self.assertEqual(sum(b'OPR/76.' in agent for agent in agents), 8)
                self.assertEqual(sum(b'OPR/142.' in agent for agent in agents), 8)

    def test_sync_timed_receive_survives_rejected_close(self):
        for server in filter(None, (self.ws_server, self.wss_server)):
            with self.subTest(url=server.url), chrome_client.Session(
                    verify=server.verify_path or True, trust_env=False) as session:
                socket_ = session.websocket(server.url)
                try:
                    with self.assertRaises(chrome_client.WebSocketTimeout):
                        socket_.recv(timeout=0.01)
                    with self.assertRaises(chrome_client.RequestException):
                        socket_.close(code=1006)
                    self.assertFalse(socket_.closed)
                    socket_.send(b'after-invalid-close')
                    self.assertEqual(socket_.recv(timeout=2), b'after-invalid-close')
                finally:
                    socket_.terminate()

    def test_sync_timed_receive_needs_no_reader_thread(self):
        with chrome_client.Session(trust_env=False) as session:
            with session.websocket(self.ws_server.url) as socket_:
                with self.assertRaises(chrome_client.WebSocketTimeout):
                    socket_.recv(timeout=0)
                socket_.send('still open')
                self.assertEqual(socket_.recv(timeout=2), 'still open')
                self.assertIsNone(getattr(socket_, '_reader', None))

    def test_websocket_handshake_uses_normalized_timeout(self):
        with chrome_client.Session(trust_env=False) as session:
            with session.websocket(self.ws_server.url, timeout=(2, 2)) as ws:
                ws.send(b'\x00\xff')
                self.assertEqual(ws.recv(timeout=2), b'\x00\xff')

    def test_async_websocket_handshake_uses_normalized_timeout(self):
        async def run():
            async with chrome_client.AsyncSession(timeout=(2, 2), trust_env=False) as session:
                async with session.websocket(self.ws_server.url) as ws:
                    await ws.send(b'\x00\xff')
                    self.assertEqual(await asyncio.wait_for(ws.recv(), 2), b'\x00\xff')
        self.run_async(run())

    def test_async_handshake_does_not_consume_receive_budget(self):
        # Deliver both events in a single poll to force the race with open().
        class Socket:
            def start_async(self, loop, notify):
                loop.call_soon(notify)

            def poll_events(self, limit):
                return [('open', b'chat', None, None, True),
                        ('binary', b'data', None, None, True)]

            def cancel(self):
                pass

        async def run():
            ws = await chrome_client.AsyncWebSocket.open(
                Socket(), timeout=1, max_queue_events=1, max_queue_bytes=4)
            self.assertEqual(ws.subprotocol, 'chat')
            self.assertEqual(await asyncio.wait_for(ws.recv(), 1), b'data')
        self.run_async(run())

    def test_websocket_delete_only_headers_override_the_session(self):
        server = self.ws_server
        server.handshakes[:] = []
        options = dict(headers={'X-Client': 'default'}, trust_env=False)
        removals = chrome_client.Headers({'X-Client': None})
        with chrome_client.Session(**options) as session:
            with session.websocket(server.url, headers=removals):
                pass

        async def run():
            async with chrome_client.AsyncSession(**options) as session:
                async with session.websocket(server.url, headers=removals):
                    pass

        self.run_async(run())
        self.assertEqual(len(server.handshakes), 2)
        for headers in server.handshakes:
            self.assertNotIn(b'x-client', headers)

    def test_graceful_close_follows_already_accepted_sends(self):
        # No echo/read between the burst and close. Verify ordering at the
        # peer, since send() only means the Core has accepted the message.
        class RecordingServer(WebSocketEchoServer):
            def _send_frame(self, client, opcode, payload):
                if opcode == 8:
                    self.finished.set()
                    super()._send_frame(client, opcode, payload)
                else:
                    self.received.append((opcode, payload))

        frames = [(1, ('text-%d' % i).encode()) if i % 2 else
                  (2, i.to_bytes(4, 'big')) for i in range(512)]
        server = RecordingServer()
        server.finished = threading.Event()
        server.received = []

        def messages():
            for opcode, data in frames:
                yield data.decode() if opcode == 1 else data

        async def run():
            async with chrome_client.AsyncSession(trust_env=False) as session:
                async with session.websocket(server.url, timeout=5) as ws:
                    for item in messages():
                        await ws.send(item)

        try:
            for mode in ('sync', 'async'):
                with self.subTest(mode=mode):
                    server.finished.clear()
                    server.received.clear()
                    if mode == 'sync':
                        with chrome_client.Session(trust_env=False) as session:
                            with session.websocket(server.url, timeout=5) as ws:
                                for item in messages():
                                    ws.send(item)
                    else:
                        self.run_async(run())
                    self.assertTrue(server.finished.wait(5), 'no close frame')
                    self.assertEqual(len(server.received), len(frames))
                    self.assertEqual(server.received, frames)
        finally:
            server.close()

    def test_native_websocket_overflow_closes_the_transport(self):
        # Do not consume until the Rust queue reports the overflow. The peer
        # stays open so EOF can only come from the client cancelling its Core.
        disconnected = threading.Event()

        class BurstServer(WebSocketEchoServer):
            def _session(self, client):
                try:
                    super()._session(client)
                finally:
                    disconnected.set()

            def _send_frame(self, client, opcode, payload):
                if opcode == 2:
                    client.sendall(b'\x82\x01x' * 1025)
                else:
                    super()._send_frame(client, opcode, payload)

        server = BurstServer()
        try:
            with chrome_client.Session(trust_env=False) as session:
                ws = session.websocket(server.url, timeout=10)
                try:
                    ws.send(b'go')
                    deadline = time.monotonic() + 2
                    while not ws._socket.is_finished() and time.monotonic() < deadline:
                        time.sleep(0.005)
                    self.assertTrue(ws._socket.is_finished())
                    with self.assertRaises(chrome_client.WebSocketError):
                        ws.recv(timeout=1)
                    self.assertTrue(disconnected.wait(1), 'peer is still connected')
                finally:
                    if not disconnected.is_set():
                        ws._socket.cancel()
        finally:
            server.close()

    def test_async_terminal_event_does_not_overflow_the_receive_queue(self):
        # Force a complete message and the closing handshake into one poll.
        class Socket:
            def start_async(self, loop, notify):
                loop.call_soon(notify)

            def poll_events(self, limit):
                return [('open', b'', None, None, True),
                        ('binary', b'last', None, None, True),
                        ('closing', b'', None, None, True),
                        ('closed', b'', 1000, 'done', True)]

            def cancel(self):
                pass

        async def run():
            ws = await chrome_client.AsyncWebSocket.open(
                Socket(), timeout=1, max_queue_events=1, max_queue_bytes=4)
            self.assertTrue(ws.closed)
            self.assertEqual((ws.close_code, ws.close_reason), (1000, 'done'))
            self.assertEqual(await ws.recv(), b'last')
            with self.assertRaises(chrome_client.WebSocketClosed) as caught:
                await ws.recv()
            self.assertEqual(caught.exception.code, 1000)
            self.assertEqual(ws.close_reason, 'done')
            self.assertIsNone(await ws.recv())

        self.run_async(run())

    def test_async_poll_failure_terminates_once(self):
        class Socket:
            cancellations = 0

            def poll_events(self, limit):
                raise RuntimeError('failed poll')

            def cancel(self):
                self.cancellations += 1

        async def run():
            native = Socket()
            ws = chrome_client.AsyncWebSocket(native, asyncio.get_event_loop())
            for _ in range(32):
                ws._drain()
            self.assertEqual(len(ws._events), 1)
            self.assertEqual(native.cancellations, 1)
            with self.assertRaisesRegex(chrome_client.WebSocketError, 'failed poll'):
                await ws.recv()
            self.assertIsNone(await ws.recv())

        self.run_async(run())

    def test_async_close_wakes_receiver_before_owned_session_cleanup(self):
        class Socket:
            def close(self, code, reason):
                pass

            def detach_callback(self):
                pass

        class Session:
            async def aclose(self):
                raise asyncio.CancelledError()

        async def run():
            ws = chrome_client.AsyncWebSocket(Socket(), asyncio.get_event_loop())
            ws._owned_session = Session()
            pending = asyncio.ensure_future(ws.recv())
            await asyncio.sleep(0)
            try:
                with self.assertRaises(asyncio.CancelledError):
                    await ws.close(message=b'done')
                self.assertTrue(ws.closed)
                self.assertEqual((ws.close_code, ws.close_reason), (1000, 'done'))
                self.assertIsNone(await asyncio.wait_for(pending, 1))
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

        self.run_async(run())

    def test_async_early_data_waits_for_open_close_or_overflow(self):
        class Socket:
            def __init__(self, second):
                self.second = second
                self.cancelled = False

            def start_async(self, loop, notify):
                self.loop, self.notify = loop, notify
                loop.call_soon(notify)

            def poll_events(self, limit):
                if self.notify is not None:
                    self.loop.call_soon(self.notify)
                    self.notify = None
                    return [('binary', b'early', None, None, True)]
                return [self.second]

            def cancel(self):
                self.cancelled = True

        async def run():
            native = Socket(('closed', b'', 1001, 'gone', True))
            with self.assertRaises(chrome_client.WebSocketClosed) as caught:
                await chrome_client.AsyncWebSocket.open(native, timeout=1)
            self.assertEqual(caught.exception.code, 1001)
            self.assertTrue(native.cancelled)
            ws = await chrome_client.AsyncWebSocket.open(
                Socket(('open', b'chat', None, None, True)), timeout=1)
            self.assertEqual(ws.subprotocol, 'chat')
            self.assertEqual(await asyncio.wait_for(ws.recv(), 1), b'early')
            await ws.terminate()
            with self.assertRaisesRegex(chrome_client.WebSocketError, 'buffer limit'):
                await chrome_client.AsyncWebSocket.open(
                    Socket(('binary', b'extra', None, None, True)),
                    max_queue_events=1, timeout=1)
        self.run_async(run())

    def test_streaming_cache_hint_waits_for_body_eof(self):
        with chrome_client.Session(cache_max_bytes=8, trust_env=False) as session:
            with session.get(self.url, stream=True) as response:
                self.assertEqual(session.stats['inflight'], 1)
                self.assertFalse(session._body_size_hint)
                self.assertEqual(b''.join(response.iter_content(7)), b'x' * 32)
            self.assertEqual(session._effective_cache_mode(self.url, None), 'no_store')
            with session.get(self.url + 'abandoned', stream=True):
                pass
            self.assertIsNone(session._effective_cache_mode(self.url + 'abandoned', None))

    def test_async_streaming_cache_hint_waits_for_body_eof(self):
        async def run():
            async with chrome_client.AsyncSession(
                    cache_max_bytes=8, max_active_streams=1, trust_env=False) as session:
                response = await session.get(self.url, stream=True)
                self.assertFalse(session._body_size_hint)
                self.assertEqual(session.stats['inflight'], 1)
                self.assertEqual(await response.acontent(), b'x' * 32)
                self.assertEqual(session._effective_cache_mode(self.url, None), 'no_store')
                response = await session.get(self.url + 'abandoned', stream=True)
                await response.aclose()
                self.assertIsNone(session._effective_cache_mode(self.url + 'abandoned', None))
                self.assertEqual(session.stats['inflight'], 0)
        self.run_async(run())

    def test_per_request_encoding_does_not_get_reset_on_completion(self):
        with chrome_client.Session(default_encoding='utf-8') as session:
            response = session.get(self.url, default_encoding='latin-1')
            self.assertEqual(response.default_encoding, 'latin-1')
            self.assertEqual(session.get(self.url).default_encoding, 'utf-8')

    def test_async_per_request_encoding_is_isolated(self):
        async def run():
            async with chrome_client.AsyncSession(default_encoding='utf-8') as session:
                a, b = await asyncio.gather(
                    session.get(self.url, default_encoding='latin-1'),
                    session.get(self.url + 'other'))
                self.assertEqual((a.default_encoding, b.default_encoding),
                                 ('latin-1', 'utf-8'))
        self.run_async(run())

    def test_abandoned_async_websocket_releases_native_callback(self):
        import gc
        import weakref

        async def run():
            async with chrome_client.AsyncSession(trust_env=False) as session:
                ws = await session.websocket(self.ws_server.url)
                ref = weakref.ref(ws)
                native = ws._socket
                try:
                    del ws
                    await asyncio.sleep(0)
                    gc.collect()
                    self.assertIsNone(ref())
                    for _ in range(100):
                        if native.is_finished():
                            break
                        await asyncio.sleep(0.01)
                    self.assertTrue(native.is_finished())
                finally:
                    if ref() is not None:
                        await ref().terminate()
        self.run_async(run())

    def test_async_cancelled_receive_does_not_consume_next_event(self):
        async def run():
            async with chrome_client.AsyncSession(trust_env=False) as session:
                async with session.websocket(self.ws_server.url) as ws:
                    pending = asyncio.ensure_future(ws.recv())
                    await asyncio.sleep(0)
                    with self.assertRaises(chrome_client.WebSocketError):
                        await ws.recv()
                    pending.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await pending
                    await ws.send(b'after cancellation')
                    self.assertEqual(await asyncio.wait_for(ws.recv(), 2), b'after cancellation')
        self.run_async(run())

    def test_sync_handshake_uses_the_remaining_read_timeout(self):
        class Native:
            cancelled = False
            limits = []

            def recv(self):
                raise AssertionError('unbounded handshake read')

            def recv_timeout(self, timeout):
                self.limits.append(timeout)
                if len(self.limits) == 1:
                    return ('binary', b'early', None, None, True)
                raise TimeoutError('timed out')

            def cancel(self):
                self.cancelled = True

        native = Native()
        with self.assertRaisesRegex(chrome_client.WebSocketTimeout, 'handshake'):
            chrome_client.WebSocket(socket=native, await_open=True, timeout=1)
        self.assertTrue(native.cancelled)
        self.assertEqual(len(native.limits), 2)
        self.assertTrue(0 < native.limits[1] <= native.limits[0] <= 1)

    def test_sync_timeout_keeps_fragments_for_the_next_receive(self):
        class Native:
            events = iter([('text', b'he', None, None, False), None,
                           ('text', b'llo', None, None, True)])

            def recv_timeout(self, timeout):
                event = next(self.events)
                if event is None:
                    raise TimeoutError('timed out')
                return event

        ws = chrome_client.WebSocket(socket=Native())
        with self.assertRaises(chrome_client.WebSocketTimeout):
            ws.recv(timeout=1)
        self.assertEqual(ws.recv(timeout=1), 'hello')

    def test_async_cancelled_receive_preserves_fragment_boundaries(self):
        async def run():
            ws = chrome_client.AsyncWebSocket(object(), asyncio.get_event_loop())
            ws._enqueue(('binary', b'one', None, None, False))
            ws._enqueue(('binary', b'two', None, None, False))
            pending = asyncio.ensure_future(ws.recv())
            await asyncio.sleep(0)
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
            ws._enqueue(('binary', b'three', None, None, True))
            self.assertEqual(await ws.recv_fragment(), (b'one', 'binary'))
            self.assertEqual(await asyncio.wait_for(ws.recv(), 1), b'twothree')
        self.run_async(run())

    def test_failed_async_websocket_close_keeps_notifications(self):
        async def run(url, verify):
            async with chrome_client.AsyncSession(verify=verify, trust_env=False) as session:
                socket_ = await session.websocket(url)
                try:
                    with self.assertRaises(chrome_client.RequestException):
                        await socket_.close(code=1006)
                    self.assertFalse(socket_.closed)
                    await socket_.send('after-invalid-close')
                    self.assertEqual(await asyncio.wait_for(socket_.recv(), 2),
                                     'after-invalid-close')
                finally:
                    await socket_.terminate()

        self.run_async(run(self.ws_server.url, True))
        if self.wss_server is not None:
            self.run_async(run(self.wss_server.url, self.wss_server.verify_path))

    def test_websocket_sync_and_async(self):
        urls = [value for value in (os.environ.get("MINICRONET_WS_URL"),
                                    os.environ.get("MINICRONET_WSS_URL")) if value]
        if not urls:
            urls = [self.ws_server.url]
        for url in urls:
            self._assert_websocket_echo(url)

    @unittest.skipUnless(_HAS_CRYPTOGRAPHY, "needs the cryptography package")
    def test_websocket_over_tls_echo(self):
        self.assertIsNotNone(self.wss_server)
        self._assert_websocket_echo(self.wss_server.url, self.wss_server.verify_path)


if __name__ == "__main__":
    unittest.main()
