"""The two body buffers are measured separately.

``STREAM_BUFFER_LIMIT`` is a watermark in two places: the Python deque that the
async reader drains, and the Rust queue that pauses the Core read.  Neither
number is the strict RSS bound of a stream: the tail of a drain can overshoot by
one Core chunk, and the Rust queue can overshoot by one Core chunk.  These
assertions pin the shape that matters -- both buffers are observed, both pause
at least once, the Python tail is no longer a whole poll batch past the limit,
and the Rust queue stays near its ceiling.
"""

import asyncio
import unittest

import chrome_client
from chrome_client._python_impl.sessions import STREAM_BUFFER_LIMIT

from test_max_clients_gate import _Fixture


class _LargeFixture(_Fixture):
    """8 MiB body, fast enough for a regression test but larger than 1 MiB."""

    CHUNKS = 128
    CHUNK = 65536
    DELAY = 0.001


class StreamBufferStatsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = _LargeFixture()

    @classmethod
    def tearDownClass(cls):
        cls.fixture.stop()

    @staticmethod
    def run_async(coro):
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            return loop.run_until_complete(coro)
        finally:
            asyncio.set_event_loop(None)
            loop.close()

    def test_both_buffers_peak_and_pause(self):
        async def run():
            async with chrome_client.AsyncSession(
                    max_active_streams=1, trust_env=False,
                    http_version="v1") as session:
                response = await session.get(
                    self.fixture.base + "/large", stream=True, timeout=30)
                reader = response._async_body_reader
                total = 0
                async for chunk in response.aiter_content(65536):
                    total += len(chunk)
                    await asyncio.sleep(0.002)
                stats = reader.buffer_stats
                await response.aclose()
                return total, stats

        total, stats = self.run_async(run())
        self.assertEqual(total, 8 * 1024 * 1024)
        self.assertGreaterEqual(stats["python_peak"], STREAM_BUFFER_LIMIT,
                                stats)
        self.assertGreaterEqual(stats["python_pauses"], 1, stats)
        self.assertGreaterEqual(stats["native_pauses"], 1, stats)
        # A full poll batch used to add 64 chunks at once: with 64 KiB chunks
        # the Python peak measured 2,097,152 bytes for a 1 MiB watermark.  The
        # tail of a drain is now narrowed to one event, so the overshoot is
        # bounded by a few chunks rather than a whole batch.
        self.assertLessEqual(stats["python_peak"],
                             STREAM_BUFFER_LIMIT + 4 * 65536, stats)
        # Core reads can be 128 KiB even though this fixture writes 64 KiB at
        # a time. Pause crosses from the callback runner to the network
        # sequence, so allow one maximum Core read in flight.
        self.assertLessEqual(stats["native_peak"],
                             STREAM_BUFFER_LIMIT + 128 * 1024, stats)
        self.assertFalse(stats["native_paused"], stats)


if __name__ == "__main__":
    unittest.main()
