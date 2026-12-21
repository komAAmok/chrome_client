"""Body handoffs must preserve bytes, EOF and errors on both native extensions."""

import asyncio
import http.server
import threading
import time
import unittest

import chrome_client
from chrome_client._python_impl.engine import EngineConfig

_PATTERN = bytes(range(256))


def payload(size):
    return (_PATTERN * ((size + 255) // 256))[:size]


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def do_GET(self):
        size = int(self.path.split("?", 1)[0].strip("/") or "0")
        body = payload(size)
        self.send_response(200)
        self.send_header("Content-Length", str(size))
        self.end_headers()
        try:
            self.wfile.write(body)
        except ConnectionError:
            pass

    def log_message(self, *args):
        pass


class NativeBodyBufferTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.server.daemon_threads = True
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(5)

    def request(self, engine, size, take):
        return engine.request("GET", self.base + "/%d" % size,
                              take_body_buffers=take, timeout=10.0)

    def test_combined_sync_read_preserves_empty_small_and_large_bodies(self):
        engine = EngineConfig().build()
        for take in (False, True):
            for size in (0, 19, 2 * 1024 * 1024 + 37):
                with self.subTest(take=take, size=size):
                    request = self.request(engine, size, take)
                    head, body = request.start_and_read()
                    self.assertEqual(head.status_code, 200)
                    self.assertIsInstance(body, bytes)
                    self.assertEqual(body, payload(size))

    def test_sync_stream_chunks_and_remaining_body_are_bytes(self):
        engine = EngineConfig().build()
        for take in (False, True):
            for size in (0, 19, 2 * 1024 * 1024 + 37):
                with self.subTest(take=take, size=size):
                    request = self.request(engine, size, take)
                    request.start_stream()
                    first = request.next_body()
                    if first is not None:
                        self.assertIsInstance(first, bytes)
                    rest = request.read_body()
                    self.assertIsInstance(rest, bytes)
                    self.assertEqual((first or b"") + rest, payload(size))
                    self.assertIsNone(request.next_body())
                    self.assertEqual(request.read_body(), b"")

    def test_poll_events_converts_chunks_without_losing_eof(self):
        engine = EngineConfig().build()
        for take in (False, True):
            for size in (0, 19, 2 * 1024 * 1024 + 37):
                with self.subTest(take=take, size=size):
                    request = self.request(engine, size, take)
                    request.start()
                    chunks, kinds = [], []
                    deadline = time.monotonic() + 10
                    while not kinds or kinds[-1] != "done":
                        self.assertLess(time.monotonic(), deadline, "body stalled")
                        events = request.poll_events(3)
                        for kind, status, headers, chunk, message, fields in events:
                            kinds.append(kind)
                            self.assertIsInstance(chunk, bytes)
                            self.assertNotEqual(kind, "error", message)
                            if kind == "body":
                                chunks.append(chunk)
                        if not events:
                            time.sleep(0.001)
                    self.assertEqual(kinds[0], "response")
                    self.assertEqual(kinds.count("done"), 1)
                    self.assertEqual(b"".join(chunks), payload(size))
                    self.assertEqual(request.poll_events(), [])

    def test_async_taken_buffers_preserve_concurrent_response_bodies(self):
        async def run(take):
            async with chrome_client.AsyncSession(
                    trust_env=False, take_body_buffers=take, max_clients=16) as client:
                async def one(index, stream):
                    size = 256 * 1024 + index
                    response = await client.get(
                        self.base + "/%d?n=%d" % (size, index), stream=stream)
                    if stream:
                        body = b"".join([
                            chunk async for chunk in response.aiter_content(64 * 1024)])
                    else:
                        body = response.content
                    self.assertEqual(body, payload(size))
                for stream in (False, True):
                    await asyncio.gather(*(
                        one(index, stream) for index in range(32)))
        for take in (False, True):
            with self.subTest(take=take):
                asyncio.run(run(take))


if __name__ == "__main__":
    unittest.main()
