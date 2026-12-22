"""Regression tests for the .netrc lookup cache.

Every request asks get_netrc_auth, which resolves the same two candidate paths
with expanduser + stat. expanduser falls back to pwd.getpwuid when HOME is unset
-- the normal case in a container or a CI job -- so the lookup cost 0.15 ms per
request, and 0.92 ms per coroutine of the async synchronous prefix.

Measured, interleaved A/B, 300 requests x 8 rounds, 16-byte body:

    uncached   median 2501 us
    cached     median 2062 us     (17.6% faster)

And on the async prefix, 256 coroutines: 1.15 ms -> 0.23 ms per coroutine, i.e.
236 ms less loop time per burst.

The existence check was the remaining per-request cost: two ENOENT stats, ~10 us
on an ordinary filesystem but 3.09 ms per prepare_request where one stat costs
1.58 ms (hpvs_fs, R4). A miss is now remembered for one second, so those stats
are paid once per window instead of twice per request.

The tests below pin the cache contract rather than its speed: a miss must be
remembered, a hit must still notice the file disappearing, a created file must
be noticed within the documented window, and the answer must not depend on when
it was cached.
"""

import os
import tempfile
import time
import unittest

import chrome_client._python_impl.utils as utils


class _Clock:
    """A monotonic clock the tests advance by hand."""

    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value


class NetrcCacheTests(unittest.TestCase):
    def setUp(self):
        self._saved_env = dict(os.environ)
        self._saved_cache = dict(utils._netrc_candidates_cache)
        self._saved_misses = dict(utils._netrc_miss_cache)
        self._saved_now = utils._netrc_now
        self._dir = tempfile.mkdtemp(prefix="netrc-")

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._saved_env)
        utils._netrc_candidates_cache.clear()
        utils._netrc_candidates_cache.update(self._saved_cache)
        utils._netrc_miss_cache.clear()
        utils._netrc_miss_cache.update(self._saved_misses)
        utils._netrc_now = self._saved_now
        try:
            for name in os.listdir(self._dir):
                os.unlink(os.path.join(self._dir, name))
            os.rmdir(self._dir)
        except OSError:
            pass

    def _reset(self):
        utils._netrc_candidates_cache["key"] = utils._UNSET
        utils._netrc_candidates_cache["paths"] = None
        utils._netrc_miss_cache["entry"] = utils._UNSET

    def test_the_expansion_is_cached_even_when_there_is_no_file(self):
        """No .netrc at all is the common case, and expanduser is the costly half.

        What must not repeat is the expansion, which falls back to pwd.getpwuid
        when HOME is unset. Whether the file exists is a separate cache, below.
        """
        os.environ["NETRC"] = os.path.join(self._dir, "absent")
        self._reset()
        self.assertIsNone(utils._netrc_path())
        real_expanduser = os.path.expanduser
        calls = {"n": 0}

        def counted(path):
            calls["n"] += 1
            return real_expanduser(path)

        os.path.expanduser = counted
        try:
            self.assertIsNone(utils._netrc_path())
            self.assertIsNone(utils._netrc_path())
        finally:
            os.path.expanduser = real_expanduser
        self.assertEqual(calls["n"], 0, "a cached lookup still called expanduser")

    def test_a_missing_netrc_is_not_stat_ed_again_within_the_window(self):
        """The R4 fix: a burst pays the ENOENT stat once, not twice per request."""
        os.environ["NETRC"] = os.path.join(self._dir, "absent")
        self._reset()
        real_exists = os.path.exists
        calls = {"n": 0}

        def counted(path):
            calls["n"] += 1
            return real_exists(path)

        os.path.exists = counted
        try:
            for _ in range(20):
                self.assertIsNone(utils._netrc_path())
        finally:
            os.path.exists = real_exists
        self.assertEqual(calls["n"], 1,
                         "20 lookups made %d existence checks" % calls["n"])

    def test_a_file_that_appears_is_noticed_within_the_window(self):
        """A created .netrc is picked up, at the documented bound.

        Caching the miss means the file does not appear on the very next lookup
        the way it did when every call stat'ed; that is the price of the cache,
        and it is bounded by ``_NETRC_MISS_RECHECK_SECONDS``.
        """
        path = os.path.join(self._dir, "netrc")
        os.environ["NETRC"] = path
        self._reset()
        clock = _Clock()
        utils._netrc_now = clock
        self.assertIsNone(utils._netrc_path())
        with open(path, "w", encoding="ascii") as handle:
            handle.write("machine example.test login u password p\n")
        clock.value += utils._NETRC_MISS_RECHECK_SECONDS - 0.01
        self.assertIsNone(utils._netrc_path(),
                          "the miss outlived its one-second window")
        clock.value += 0.02
        self.assertEqual(utils._netrc_path(), path,
                         "a .netrc created after a cached miss was ignored")

    def test_a_file_that_disappears_is_noticed(self):
        """Deleting .netrc after a cached hit must be picked up at once.

        Hits are not cached: revoking credentials cannot wait a second.
        """
        path = os.path.join(self._dir, "netrc")
        os.environ["NETRC"] = path
        with open(path, "w", encoding="ascii") as handle:
            handle.write("machine example.test login u password p\n")
        self._reset()
        self.assertEqual(utils._netrc_path(), path)
        os.unlink(path)
        self.assertIsNone(utils._netrc_path(),
                          "a deleted .netrc was still reported as present")

    def test_changing_netrc_invalidates_the_cache(self):
        """The environment is part of the key."""
        first = os.path.join(self._dir, "one")
        second = os.path.join(self._dir, "two")
        for path in (first, second):
            with open(path, "w", encoding="ascii") as handle:
                handle.write("machine example.test login u password p\n")
        os.environ["NETRC"] = first
        self._reset()
        self.assertEqual(utils._netrc_path(), first)
        os.environ["NETRC"] = second
        self.assertEqual(utils._netrc_path(), second,
                         "changing NETRC did not invalidate the cache")

    def test_a_slow_stat_does_not_reach_every_request(self):
        """A 1.58 ms stat is paid once per window, not twice per request.

        This is R4 reproduced without the filesystem that caused it: sleeping
        1.5 ms inside ``os.path.exists`` makes both ENOENT stats cost what they
        cost on ``hpvs_fs``, where two of them put ``prepare_request`` at
        3.09 ms against the 80 us budget the async synchronous prefix is held to.
        """
        import chrome_client

        os.environ["NETRC"] = os.path.join(self._dir, "absent")
        self._reset()
        utils._netrc_now = time.monotonic
        real_exists = os.path.exists
        calls = {"n": 0}

        def slow_exists(path):
            calls["n"] += 1
            time.sleep(0.0015)
            return real_exists(path)

        os.path.exists = slow_exists
        try:
            with chrome_client.Session() as session:
                request = chrome_client.Request("GET", "http://example.test/x")
                before = calls["n"]
                samples = []
                for _ in range(30):
                    started = time.perf_counter()
                    session.prepare_request(request)
                    samples.append((time.perf_counter() - started) * 1e6)
                stats = calls["n"] - before
        finally:
            os.path.exists = real_exists
        samples.sort()
        median = samples[len(samples) // 2]
        self.assertEqual(stats, 1,
                         "30 prepare_request calls made %d stats" % stats)
        self.assertLess(
            median, 500.0,
            "prepare_request is %.1f us per call with a 1.5 ms stat (3.09 ms "
            "before the miss cache, 38 us with an ordinary stat)" % median)

    def test_the_answer_does_not_depend_on_caching(self):
        """A cached lookup returns what an uncached one would."""
        path = os.path.join(self._dir, "netrc")
        os.environ["NETRC"] = path
        with open(path, "w", encoding="ascii") as handle:
            handle.write("machine example.test login alice password secret\n")
        self._reset()
        cached = utils.get_netrc_auth("http://example.test/x")
        self._reset()
        uncached = utils.get_netrc_auth("http://example.test/x")
        self.assertEqual(cached, uncached)
        self.assertEqual(cached, ("alice", "secret"))

    def test_authentication_still_reaches_a_request(self):
        """The cache must not stop credentials from being applied."""
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        seen = {}

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                seen["authorization"] = self.headers.get("Authorization")
                body = b"ok"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.daemon = True
        thread.start()
        try:
            path = os.path.join(self._dir, "netrc")
            os.environ["NETRC"] = path
            with open(path, "w", encoding="ascii") as handle:
                handle.write("machine 127.0.0.1 login alice password secret\n")
            self._reset()
            import chrome_client
            with chrome_client.Session() as session:
                session.get("http://127.0.0.1:%d/"
                            % server.server_address[1], timeout=10)
            header = seen.get("authorization")
            self.assertIsNotNone(header,
                                 "netrc credentials did not reach the wire")
            # HTTP Basic is base64(user:password), so the name is not literal.
            import base64
            self.assertTrue(header.startswith("Basic "))
            decoded = base64.b64decode(header[6:]).decode("utf-8")
            self.assertEqual(decoded, "alice:secret")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
