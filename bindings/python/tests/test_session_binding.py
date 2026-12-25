"""Regression tests for the transport-binding refactor.

Each test names the property the refactor exists to hold, so a future change
that reintroduces the old behaviour fails here rather than in the field:

* a binding is a value -- immutable, hashable, and the engine-cache key;
* a slot knows how many requests are using it, so an eviction is never
  mistaken for a free one;
* cookie resolution and mirroring are serialised, so concurrent caller edits
  cannot leave two requests on different store generations;
* the counters that make a per-request transport change visible stay honest.

Run with the audited Core available::

    LD_LIBRARY_PATH=core/binaries/linux-x86_64 \
    PYTHONPATH=bindings/python \
    python3 -m unittest bindings/python/tests/test_session_binding.py
"""

import asyncio
import gc
import threading
import warnings
import time
import unittest
import weakref

try:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
except ImportError:  # Python 3.6
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from socketserver import ThreadingMixIn

    class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
        daemon_threads = True

import chrome_client
from chrome_client import engine as engine_module
from chrome_client._python_impl.engine import (BINDING_DEFAULTS, BINDING_FIELDS,
                                               EngineCache, EngineConfig,
                                               EngineSlot, SessionBinding)
from unittest import mock


class Handler(BaseHTTPRequestHandler):
    """Cookie echo server, so the mirror and the jar can disagree on purpose."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def _send(self, body, extra=()):
        self.send_response(200)
        for name, value in extra:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith("/set"):
            name = self.path.split("=", 1)[-1] if "=" in self.path else "sid"
            return self._send(b"set", [("Set-Cookie", "%s=v-%s; Path=/" % (name, name))])
        if self.path.startswith("/echo"):
            return self._send(self.headers.get("Cookie", "").encode("utf-8"))
        return self._send(b"ok")


class BigHandler(BaseHTTPRequestHandler):
    """Serves one fixed-size body, for the graceful-close tests."""

    protocol_version = "HTTP/1.1"
    SIZE = 200000

    def log_message(self, *_args):
        pass

    def do_GET(self):
        body = b"z" * self.SIZE
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass


class BindingTests(unittest.TestCase):
    """A binding is a value, and it is the whole engine-cache key."""

    def test_a_binding_is_hashable_and_compares_by_value(self):
        left = SessionBinding(impersonate="chrome_151", proxy="http://h:1")
        right = SessionBinding(impersonate="chrome_151", proxy="http://h:1")
        self.assertEqual(left, right)
        self.assertEqual(hash(left), hash(right))
        self.assertEqual(len({left, right}), 1)

    def test_any_transport_field_separates_the_key(self):
        # A value of the right type that differs from the default: "v" for a
        # string field, and the opposite of the default for the typed ones.
        # Passing "v" for an int field raises from its constructor, which would
        # report a type error rather than the cache-key question this asks.
        base = SessionBinding()
        for field in BINDING_FIELDS:
            default = BINDING_DEFAULTS.get(field)
            if isinstance(default, bool):
                value = not default
            elif isinstance(default, int):
                value = default + 1
            else:
                value = "v"
            changed = base.replace(**{field: value})
            self.assertNotEqual(base.key, changed.key,
                                "%s did not participate in the cache key" % field)

    def test_replace_rejects_an_unknown_field(self):
        with self.assertRaises(TypeError):
            SessionBinding().replace(heade_order=["Host"])

    def test_replace_does_not_mutate_the_original(self):
        original = SessionBinding(impersonate="chrome_151")
        copy = original.replace(proxy="http://h:1")
        self.assertIsNone(original.proxy)
        self.assertEqual(copy.proxy, "http://h:1")

    def test_fingerprint_names_the_profile_in_use(self):
        self.assertEqual(SessionBinding().fingerprint, "chromium_current")
        self.assertEqual(SessionBinding(impersonate="chrome_151").fingerprint,
                         "chrome_151")

    def test_describe_lists_only_what_was_set(self):
        described = SessionBinding(impersonate="chrome_151").describe()
        self.assertEqual(described, {"impersonate": "chrome_151"})

    def test_repr_reports_the_fields_describe_reports(self):
        """The summary answers the same question as ``describe()``.

        "Was this field chosen?" is decided against ``BINDING_DEFAULTS``. The
        previous ``not in (None, False)`` test answered something else: it
        dropped every falsy value, so ``verify=False`` (whose default is
        ``True``, i.e. a real choice that forks the cache key) was missing from
        the summary, while ``verify=True``/``cache=True``/``platform='windows'``
        were listed for a caller who set none of them.
        """
        cases = (
            (EngineConfig(), ""),
            (EngineConfig(verify=False), "verify=False"),
            (EngineConfig(cache=False), "cache=False"),
            (EngineConfig(verify=True, cache=True, platform="windows",
                          dns_secure_mode=0), ""),
            (EngineConfig(max_sockets_per_group=0), ""),
            (EngineConfig(dns_secure_mode=3, max_sockets_per_group=4),
             "dns_secure_mode=3, max_sockets_per_group=4"),
        )
        for config, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(repr(config), "EngineConfig(%s)" % expected)
                body = repr(config)[len("EngineConfig("):-1]
                shown = sorted(part.split("=", 1)[0] for part in body.split(", ")
                               if part)
                self.assertEqual(shown, sorted(config.binding.describe()),
                                 "repr and describe disagree: %r" % (config,))

    def test_engine_config_exposes_its_binding(self):
        config = EngineConfig(impersonate="chrome_151", proxy="http://h:1")
        self.assertEqual(config.binding,
                         SessionBinding(impersonate="chrome_151", proxy="http://h:1"))

    def test_session_cache_key_uses_the_same_resolved_binding(self):
        target = "https://origin.test/"
        proxy = "http://proxy.test:8080"
        with chrome_client.Session(impersonate="chrome_151", proxy=proxy,
                                   proxy_auth=("test-user", "test-secret"),
                                   verify=False, trust_env=False) as session:
            for options in ((None, proxy, None, None),
                            ("CHROME-131", "http://other.test:8080", True, "h2")):
                with self.subTest(options=options):
                    binding = session._binding(*options, url=target)
                    config = session._engine_config(*options, url=target)
                    self.assertIsInstance(binding, SessionBinding)
                    self.assertIsInstance(config, EngineConfig)
                    self.assertEqual(config.key, binding.key)

    def test_the_engine_key_is_the_binding_and_nothing_else(self):
        # ABI v9 removed the cookie-store generation: the store can be read,
        # written and cleared in place, so a cookie edit no longer asks for a
        # structurally identical engine. The cache key is therefore exactly the
        # binding, and two configurations that describe the same transport share
        # one engine.
        config = EngineConfig(impersonate="chrome_151")
        twin = EngineConfig(impersonate="chrome_151")
        self.assertEqual(config.key, twin.key)
        self.assertEqual(config.binding, twin.binding)
        # A field that does change the transport still forks the key.
        other = EngineConfig(impersonate="chrome_151", proxy="http://h:1")
        self.assertNotEqual(config.key, other.key)


class LeaseTests(unittest.TestCase):
    """A slot knows whether it is in use."""

    def test_retired_engines_are_released_without_reading_stats(self):
        class Engine:
            pass

        cache = EngineCache(max_engines=1)
        retired = []
        with mock.patch.object(EngineConfig, 'build', side_effect=Engine):
            for i in range(32):
                with cache.acquire(EngineConfig(user_agent=str(i))) as active:
                    retired.append(weakref.ref(active.engine))
                    cache.get(EngineConfig(user_agent=str(i + 1)))
                    self.assertEqual(active.inflight, 1)
                del active
        gc.collect()
        # Reading inflight() used to be the only way to release these engines.
        self.assertEqual(sum(ref() is not None for ref in retired), 0)
        self.assertEqual(cache.stats['deferred'], len(retired))

    def test_seeding_publishes_only_after_last_cookie_write(self):
        with chrome_client.Session(cookies={'a': '1', 'b': '2'}) as session:
            slot = EngineSlot(object(), EngineConfig())
            during_write = []

            def write(cookie, source):
                during_write.append(slot in session._seeded_slots)

            with mock.patch.object(EngineSlot, 'write_cookie', side_effect=write):
                session._seed_store_from_jar(slot, 'https://example.test/')
                session._seed_store_from_jar(slot, 'https://example.test/')
            self.assertEqual(during_write, [False, False])
            self.assertIn(slot, session._seeded_slots)

    def test_a_lease_pins_and_releases(self):
        cache = EngineCache(max_engines=1)
        config = EngineConfig()
        with cache.acquire(config) as slot:
            self.assertEqual(slot.inflight, 1)
            self.assertEqual(cache.inflight(), 1)
        self.assertEqual(slot.inflight, 0)
        self.assertEqual(cache.inflight(), 0)

    def test_rebinding_moves_the_pin(self):
        cache = EngineCache(max_engines=4)
        first = EngineConfig(impersonate="chrome_151")
        second = EngineConfig(impersonate="chrome_152")
        lease = cache.acquire(first)
        lease.__enter__()
        try:
            replacement = cache.get(second)
            lease.rebind(replacement)
            self.assertEqual(lease.slot.inflight, 1)
            self.assertEqual(cache.get(first).inflight, 0)
        finally:
            lease.__exit__(None, None, None)
        self.assertEqual(cache.inflight(), 0)

    def test_an_eviction_of_a_pinned_slot_is_reported_as_deferred(self):
        cache = EngineCache(max_engines=1)
        pinned = EngineConfig(impersonate="chrome_151")
        lease = cache.acquire(pinned)
        lease.__enter__()
        try:
            cache.get(EngineConfig(impersonate="chrome_152"))
            self.assertEqual(cache.stats["evictions"], 1)
            self.assertEqual(cache.stats["deferred"], 1)
        finally:
            lease.__exit__(None, None, None)


class EngineBuildConcurrencyTests(unittest.TestCase):
    """A miss builds outside the cache lock, and once per key.

    ``EngineConfig.build()`` creates a whole Chromium ``URLRequestContext``;
    holding the cache lock across it made every other thread's hit and eviction
    queue behind that construction. These tests pin the two properties the fix
    buys: one build per key, and no serialisation between different keys. The
    real engine object is replaced with a stand-in, because what is under test
    is the lock discipline, not the Core.
    """

    def setUp(self):
        self.cache = EngineCache(max_engines=4)

    def _patch_build(self, build):
        return mock.patch.object(EngineConfig, "build", build)

    def test_one_key_is_built_once_for_every_thread_that_wanted_it(self):
        config = EngineConfig(impersonate="chrome_151")
        calls = []
        gate = threading.Barrier(4)

        def slow_build(self):
            calls.append(self.key)
            time.sleep(0.05)
            return object()

        slots = []
        errors = []

        def worker():
            gate.wait()
            try:
                slots.append(self.cache.get(config))
            except BaseException as error:
                errors.append(error)

        with self._patch_build(slow_build):
            threads = [threading.Thread(target=worker) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)

        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 1, "the same key was built %d times"
                         % len(calls))
        self.assertEqual(len(self.cache), 1)
        self.assertEqual(len(slots), 4)
        self.assertEqual(len({id(slot) for slot in slots}), 1,
                         "the threads were handed different slots")
        self.assertEqual(self.cache.stats["builds"], 1)
        self.assertEqual(self.cache.stats["hits"], 3)

    def test_two_keys_are_built_at_the_same_time(self):
        configs = (EngineConfig(impersonate="chrome_151"),
                   EngineConfig(impersonate="chrome_152"))
        gate = threading.Barrier(2)
        stamps = []

        def slow_build(self):
            time.sleep(0.020)
            return object()

        def worker(config):
            gate.wait()
            started = time.monotonic()
            self.cache.get(config)
            stamps.append((started, time.monotonic()))

        with self._patch_build(slow_build):
            threads = [threading.Thread(target=worker, args=(config,))
                       for config in configs]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)

        self.assertEqual(self.cache.stats["builds"], 2)
        self.assertEqual(len(stamps), 2)
        span = max(end for _, end in stamps) - min(start for start, _ in stamps)
        self.assertLess(span, 0.035,
                        "the second key waited for the first build: %.1f ms"
                        % (span * 1000.0))

    def test_a_failed_build_clears_its_claim_and_raises(self):
        config = EngineConfig(impersonate="chrome_151")

        def refuse(self):
            raise chrome_client.ImpersonateError("refused")

        with self._patch_build(refuse):
            with self.assertRaises(chrome_client.ImpersonateError):
                self.cache.get(config)
        self.assertEqual(self.cache._builds, {},
                         "a failed build left its claim registered")
        self.assertEqual(len(self.cache), 0)
        with self._patch_build(lambda self: object()):
            slot = self.cache.get(config)
        self.assertIsNotNone(slot)
        self.assertEqual(len(self.cache), 1)

    def test_a_clear_that_lands_mid_build_still_empties_the_cache(self):
        """``clear()`` means empty, not "empty except the in-flight build".

        The construction runs outside the lock now, so a ``clear()`` can land
        in the middle of one. Publishing that slot afterwards would put back
        the engine the caller just dropped.
        """
        config = EngineConfig(impersonate="chrome_151")
        started = threading.Event()
        release = threading.Event()

        def slow_build(self):
            started.set()
            release.wait(5)
            return object()

        result = []

        def worker():
            result.append(self.cache.get(config))

        with self._patch_build(slow_build):
            thread = threading.Thread(target=worker)
            thread.start()
            self.assertTrue(started.wait(5), "the build never started")
            self.cache.clear()
            release.set()
            thread.join(10)

        self.assertEqual(len(result), 1)
        self.assertIsNotNone(result[0], "the caller lost the slot it asked for")
        self.assertEqual(len(self.cache), 0,
                         "a clear() that landed during a build left an engine")


class CookieStoreRejectionIsAValueErrorTests(unittest.TestCase):
    """A cookie the Core refuses raises ValueError, never InvalidURL.

    The Core answers a cookie it will not store with InvalidArgument --
    measured: domain="not a domain" is refused by Chromium -- and
    map_native_error sends every InvalidArgument to InvalidURL, which reads
    "your URL is malformed" about a URL that was never the problem. ValueError
    is the type this package raises for a value it refuses, and it is the
    contract sessions._SessionJarSink is written around: a caller assignment
    re-raises it, a Set-Cookie on a response that already arrived absorbs it.
    """

    class _Refusing(object):
        """Stands in for the extension, whose refusal is a RuntimeError."""

        def set_cookie(self, *args):
            raise RuntimeError("InvalidArgument")

        def delete_cookie(self, *args):
            raise RuntimeError("InvalidArgument")

        def clear_cookies(self):
            raise RuntimeError("InvalidArgument")

    def _assert_rejected(self, call, *needles):
        slot = EngineSlot.__new__(EngineSlot)
        slot.engine = self._Refusing()
        with self.assertRaises(ValueError) as caught:
            call(slot)
        error = caught.exception
        self.assertNotIsInstance(error, chrome_client.InvalidURL,
                                 "a refused cookie was reported as a URL error")
        self.assertTrue(str(error).startswith("Cookie rejected by the Core:"),
                        str(error))
        for needle in needles:
            self.assertIn(needle, str(error))

    def test_a_refused_write_names_the_cookie(self):
        self._assert_rejected(
            lambda slot: slot.set_cookie(
                ("ctl", "v", "not a domain", "/", None, False, False, None),
                "http://example.com/"),
            "ctl", "not a domain")

    def test_a_refused_remove_names_the_cookie(self):
        self._assert_rejected(
            lambda slot: slot.remove_cookie("example.com", "/", "ctl"),
            "ctl", "example.com", "/")

    def test_a_refused_clear_says_what_was_cleared(self):
        self._assert_rejected(lambda slot: slot.clear_cookies(), "clearing")

    def test_the_real_core_refusal_takes_the_same_path(self):
        """Not a stubbed RuntimeError: the extension answer itself."""
        slot = EngineSlot(EngineConfig().build(), EngineConfig())
        with self.assertRaises(ValueError) as caught:
            slot.set_cookie(("a", "b", "not a domain", "/", None, False, False,
                             None), "http://example.com/")
        self.assertNotIsInstance(caught.exception, chrome_client.InvalidURL)
        self.assertIn("domain='not a domain'", str(caught.exception))


class SessionStatsTests(unittest.TestCase):
    """The counters describe what the session really did."""

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever)
        cls.thread.daemon = True
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def test_repeated_requests_build_one_engine(self):
        with chrome_client.Session() as session:
            for _ in range(4):
                self.assertEqual(session.get(self.base + "/ok").status_code, 200)
            stats = session.stats
        self.assertEqual(stats["builds"], 1)
        self.assertEqual(stats["hits"], 3)
        self.assertEqual(stats["live"], 1)

    def test_a_per_request_profile_shows_up_as_a_second_build(self):
        with chrome_client.Session() as session:
            session.get(self.base + "/ok")
            session.get(self.base + "/ok", impersonate="chrome_151")
            stats = session.stats
        self.assertEqual(stats["builds"], 2)

    def test_binding_answers_with_the_sessions_own_proxy(self):
        with chrome_client.Session(proxy="http://127.0.0.1:9") as session:
            self.assertEqual(session.binding("http://example.invalid/").proxy,
                             "http://127.0.0.1:9")

    def test_binding_without_a_url_fails_closed_on_a_proxy_mapping(self):
        with chrome_client.Session(proxies={"https": "http://127.0.0.1:9"}) as session:
            self.assertEqual(
                session.binding("https://example.invalid/").proxy,
                "http://127.0.0.1:9")
            with self.assertRaises(chrome_client.InvalidProxyURL):
                session.binding()

    def test_binding_is_the_engine_cache_key(self):
        with chrome_client.Session() as session:
            binding = session.binding("http://example.invalid/")
            config = session._engine_config(None, None, None, None)
            self.assertEqual(config.binding, binding)
            self.assertNotIn("generation", session.stats)

    def test_the_sync_path_rebinds_when_cookie_resolution_replaces_the_engine(self):
        """The sync call site must move the pin too -- same reason as async."""
        from chrome_client._python_impl.engine import _SlotLease

        calls = []
        original = _SlotLease.rebind

        def watched(self, slot):
            calls.append(slot.config.key)
            return original(self, slot)

        _SlotLease.rebind = watched
        try:
            with chrome_client.Session() as session:
                session.get(self.base + "/set=sid")
                session.cookies.clear()          # jar now disagrees with store
                session.get(self.base + "/echo")
        finally:
            _SlotLease.rebind = original
        self.assertTrue(calls, "the sync path never rebound the lease")

    def test_a_caller_jar_edit_does_not_rebuild_the_engine(self):
        # The measurement that started ABI v9's cookie work: twenty jar edits
        # used to build twenty engines (builds=20, generation=19) because the
        # only way to drop a cookie was a fresh store. The store is writable in
        # place now, so the engine survives the edits.
        with chrome_client.Session() as session:
            session.get(self.base + "/set=sid")
            for value in range(5):
                session.cookies.clear()
                session.cookies.set("sid", str(value), domain="127.0.0.1",
                                     path="/")
                session.get(self.base + "/echo")
            stats = session.stats
        self.assertEqual(stats["builds"], 1, stats)
        self.assertNotIn("generation", stats)

    def test_a_closed_session_still_reports_its_last_counters(self):
        session = chrome_client.Session()
        session.get(self.base + "/ok")
        session.close()
        self.assertEqual(session.stats["builds"], 1)


class ConcurrentCookieTests(unittest.TestCase):
    """Two threads editing the jar must not lose an edit or split generations."""

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever)
        cls.thread.daemon = True
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def test_concurrent_edits_do_not_lose_a_cookie(self):
        session = chrome_client.Session()
        try:
            session.get(self.base + "/set=sid")
            errors = []

            def edit(index):
                try:
                    for _ in range(3):
                        session.cookies.set("k%d" % index, "v%d" % index,
                                            domain="127.0.0.1", path="/")
                        session.get(self.base + "/echo")
                except Exception as error:  # pragma: no cover - reported below
                    errors.append(error)

            threads = [threading.Thread(target=edit, args=(index,))
                       for index in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
            self.assertEqual(errors, [])
            jar = session.cookies.get_dict()
            for index in range(4):
                self.assertEqual(jar.get("k%d" % index), "v%d" % index,
                                 "a concurrent edit lost k%d" % index)
        finally:
            session.close()

    def test_cookie_store_writes_never_overlap(self):
        """Two threads must not be inside a jar-to-store write at once.

        The write path is several store calls that only make sense together:
        retire the superseded scopes, then write the new one. ABI v9 removed
        the read-compare-replace this test used to guard, but the lock still
        has to cover the pair, so the probe moved to the write itself instead
        of disappearing with the code it watched.

        The probe sleeps rather than spins: a busy loop keeps the GIL, so two
        unsynchronised threads would still look serialised and this check
        would pass on a broken implementation. Sleeping releases the GIL, so a
        second thread reaches the probe if and only if nothing serialises the
        callers.
        """
        from chrome_client._python_impl import engine as engine_module

        state = {"active": 0, "peak": 0}
        original = engine_module.EngineSlot.write_cookie

        def watched(self, cookie, source_url):
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
            try:
                time.sleep(0.002)
                return original(self, cookie, source_url)
            finally:
                state["active"] -= 1

        engine_module.EngineSlot.write_cookie = watched
        session = chrome_client.Session()
        try:
            session.get(self.base + "/set=sid")
            threads = []
            for index in range(6):
                def work(index=index):
                    for _ in range(2):
                        session.cookies.set("c%d" % index, "v", domain="127.0.0.1",
                                            path="/")
                        session.get(self.base + "/echo")
                threads.append(threading.Thread(target=work))
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
        finally:
            engine_module.EngineSlot.write_cookie = original
            session.close()
        self.assertEqual(state["peak"], 1,
                         "cookie store writes overlapped in %d threads"
                         % state["peak"])


class ExportTests(unittest.TestCase):
    """The new surface is importable the way the stubs advertise it."""

    def test_session_binding_is_public(self):
        self.assertIs(chrome_client.SessionBinding, SessionBinding)
        self.assertIn("SessionBinding", chrome_client.__all__)

    def test_engine_module_keeps_its_historical_names(self):
        self.assertIs(engine_module.EngineConfig, EngineConfig)
        self.assertTrue(hasattr(engine_module, "EngineSlot"))
        self.assertTrue(hasattr(engine_module, "EngineCache"))


class BodyChunkingTests(unittest.TestCase):
    """The re-chunker copies each byte once and never loses a boundary."""

    class _Reader(object):
        """Feeds a fixed list of buffers, then stops."""

        def __init__(self, chunks):
            self._chunks = list(chunks)
            self.closed = False

        def __iter__(self):
            for chunk in self._chunks:
                yield chunk

        def close(self):
            self.closed = True

    def _blocks(self, chunks, size):
        from chrome_client._python_impl.models import Response

        response = Response()
        reader = self._Reader(chunks)
        blocks = list(response._stream_chunks(reader, size))
        self.assertTrue(reader.closed, "the reader must be closed even on success")
        return blocks

    def test_a_block_smaller_than_the_buffers_is_sliced(self):
        self.assertEqual(self._blocks([b"abcdefgh"], 3), [b"abc", b"def", b"gh"])

    def test_a_block_straddling_two_buffers_is_joined(self):
        self.assertEqual(self._blocks([b"ab", b"cd", b"ef"], 4), [b"abcd", b"ef"])

    def test_a_block_straddling_three_buffers_is_joined(self):
        self.assertEqual(self._blocks([b"a", b"b", b"c", b"d"], 3), [b"abc", b"d"])

    def test_the_whole_body_survives_rechunking(self):
        import os

        payload = os.urandom(5000)
        pieces = [payload[offset:offset + 7] for offset in range(0, len(payload), 7)]
        blocks = self._blocks(pieces, 512)
        self.assertEqual(b"".join(blocks), payload)

    def test_a_block_exactly_one_buffer_long_is_handed_out_whole(self):
        self.assertEqual(self._blocks([b"abcd", b"ef"], 4), [b"abcd", b"ef"])

    def test_an_aligned_buffer_is_handed_out_without_copying(self):
        """The whole point of the rewrite: an aligned block costs no copy.

        A behavioural assertion cannot see this -- a copying implementation
        returns equal bytes -- so the check is object identity.  Reintroducing
        the copy makes it fail, which is the only way the optimisation is
        actually load-bearing rather than decorative.
        """
        from chrome_client._python_impl.models import Response

        buffer = b"0123456789abcdef"
        reader = self._Reader([buffer])
        blocks = list(Response()._stream_chunks(reader, len(buffer)))
        self.assertEqual(blocks, [buffer])
        self.assertIs(blocks[0], buffer,
                      "an aligned buffer must be yielded as-is, not copied")

    def test_an_empty_body_yields_nothing(self):
        self.assertEqual(self._blocks([], 512), [])


class StreamLeaseServer(ThreadingHTTPServer):
    """Swallows the broken pipe a client close leaves behind."""

    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


class StreamLeaseTests(unittest.TestCase):
    """A body that is still readable keeps its engine pinned.

    The pin used to end with the response headers, so ``inflight`` reported 0
    while a streamed body was still being consumed and an eviction in that same
    window was counted as free (``deferred=0``).  Measured before the transfer:
    mid-body ``inflight=0``, and the slot evicted under the live stream showed
    ``evictions=1, deferred=0`` while the server was still sending.
    """

    @classmethod
    def setUpClass(cls):
        cls.server = StreamLeaseServer(("127.0.0.1", 0), BigHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever)
        cls.thread.daemon = True
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def test_a_streamed_body_holds_the_pin_until_close(self):
        session = chrome_client.Session()
        try:
            response = session.get(self.base + "/big", stream=True)
            chunks = iter(response.iter_content(chunk_size=4096))
            next(chunks)
            self.assertEqual(session.stats["inflight"], 1,
                             "a body the caller can still read is in flight")
            response.close()
            self.assertEqual(session.stats["inflight"], 0)
        finally:
            session.close()

    def test_an_eviction_while_streaming_is_not_counted_as_free(self):
        session = chrome_client.Session(max_engines=1)
        try:
            response = session.get(self.base + "/big", stream=True)
            chunks = iter(response.iter_content(chunk_size=4096))
            next(chunks)
            session.get(self.base + "/big", impersonate="chrome_151")
            stats = session.stats
            self.assertEqual(stats["evictions"], 1)
            self.assertEqual(stats["deferred"], 1,
                             "an eviction under a live body is not a free one")
            self.assertEqual(stats["inflight"], 1,
                             "the evicted slot still serves the streaming request")
            response.close()
            self.assertEqual(session.stats["inflight"], 0)
        finally:
            session.close()

    def test_a_dropped_stream_releases_the_pin(self):
        session = chrome_client.Session()
        try:
            response = session.get(self.base + "/big", stream=True)
            chunks = iter(response.iter_content(chunk_size=4096))
            next(chunks)
            self.assertEqual(session.stats["inflight"], 1)
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                del chunks, response
                gc.collect()
            self.assertEqual(
                sum(1 for w in caught if w.category is ResourceWarning), 1,
                "a dropped stream is the one case that warns")
            self.assertEqual(session.stats["inflight"], 0)
        finally:
            session.close()

    def test_closing_twice_releases_one_pin(self):
        session = chrome_client.Session()
        try:
            response = session.get(self.base + "/big", stream=True)
            chunks = iter(response.iter_content(chunk_size=4096))
            next(chunks)
            response.close()
            response.close()
            self.assertEqual(session.stats["inflight"], 0)
            self.assertEqual(session.stats["live"], 1,
                             "the engine itself is still cached")
        finally:
            session.close()

    def test_the_async_body_holds_the_pin_until_aclose(self):
        async def run():
            session = chrome_client.AsyncSession()
            try:
                response = await session.get(self.base + "/big", stream=True)
                reader = response._async_body_reader
                await reader.__anext__()
                mid = session.stats["inflight"]
                await response.aclose()
                return mid, session.stats["inflight"]
            finally:
                session.close()

        mid, after = asyncio.run(run())
        self.assertEqual(mid, 1)
        self.assertEqual(after, 0)


class AsyncParityTests(unittest.TestCase):
    """The async path must hold the same properties as the sync one."""

    class _AsyncReader(object):
        """Async twin of the sync reader: fixed buffers, then stop."""

        def __init__(self, chunks):
            self._chunks = list(chunks)
            self.closed = False

        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            for chunk in self._chunks:
                yield chunk

        async def aclose(self, cancel=False):
            self.closed = True

    def _blocks(self, chunks, size):
        import asyncio
        from chrome_client._python_impl.models import AsyncResponse

        async def run():
            response = AsyncResponse()
            reader = self._AsyncReader(chunks)
            blocks = [block async for block in
                      response._astream_blocks(reader, size)]
            return blocks

        return asyncio.run(run())

    def test_an_aligned_buffer_is_handed_out_without_copying(self):
        buffer = b"0123456789abcdef"
        blocks = self._blocks([buffer], len(buffer))
        self.assertEqual(blocks, [buffer])
        self.assertIs(blocks[0], buffer,
                      "the async path must not copy an aligned buffer either")

    def test_a_block_straddling_two_buffers_is_joined(self):
        self.assertEqual(self._blocks([b"ab", b"cd", b"ef"], 4), [b"abcd", b"ef"])

    def test_the_whole_body_survives_rechunking(self):
        import os

        payload = os.urandom(4096)
        pieces = [payload[offset:offset + 5] for offset in range(0, len(payload), 5)]
        self.assertEqual(b"".join(self._blocks(pieces, 512)), payload)

    def test_aiter_content_honours_the_requested_block_size(self):
        """The public async iterator must use the zero-copy path, not a copy loop.

        Asserting only on the private helper left the wiring uncovered: passing a
        different block size from the public entry point kept every direct test
        green.  This drives the public iterator, so the block size the caller
        asked for is the block size that comes out.
        """
        import asyncio

        async def run():
            async with chrome_client.AsyncSession() as session:
                response = await session.get(self.big_base + "/", stream=True)
                blocks = [block async for block in response.aiter_content(4096)]
                self.assertEqual(sum(len(b) for b in blocks), BigHandler.SIZE)
                # Every block but the final remainder is exactly the requested
                # size; the remainder is whatever the body left over.
                self.assertEqual({len(b) for b in blocks[:-1]}, {4096})
                self.assertLessEqual(len(blocks[-1]), 4096)

        self.run_async(run())

    def test_aiter_content_reports_the_remainder_last(self):
        import asyncio

        async def run():
            async with chrome_client.AsyncSession() as session:
                response = await session.get(self.big_base + "/", stream=True)
                blocks = [block async for block in response.aiter_content(65536)]
                self.assertEqual(len(blocks), BigHandler.SIZE // 65536 + 1)
                self.assertLess(len(blocks[-1]), 65536)
                self.assertEqual(b"".join(blocks), b"z" * BigHandler.SIZE)

        self.run_async(run())

    def test_the_async_path_rebinds_when_cookie_resolution_replaces_the_engine(self):
        """The async call site must move the pin to the engine it ends up on.

        A replacement engine is a different slot, so leaving the pin behind
        would report the request as running on an engine nobody is using while
        the one in use looked idle.  This forces a store/jar disagreement and
        asserts the call site actually rebinds, which no behavioural assertion
        about bytes can see.
        """
        import asyncio
        from chrome_client._python_impl.engine import _SlotLease

        calls = []
        original = _SlotLease.rebind

        def watched(self, slot):
            calls.append(slot.config.key)
            return original(self, slot)

        _SlotLease.rebind = watched
        try:
            async def run():
                async with chrome_client.AsyncSession() as session:
                    await session.get(self.base + "/set=sid")
                    session.cookies.clear()          # jar now disagrees with store
                    await session.get(self.base + "/echo")

            self.run_async(run())
        finally:
            _SlotLease.rebind = original
        self.assertTrue(calls, "the async path never rebound the lease")

    def test_async_max_clients_still_bounds_inflight(self):
        import asyncio

        async def run():
            async with chrome_client.AsyncSession(max_clients=4) as session:
                responses = await asyncio.gather(
                    *[session.get(self.base + "/ok") for _ in range(20)])
                self.assertEqual(len(responses), 20)
                self.assertEqual(session.stats["inflight"], 0)

        self.run_async(run())

    def test_the_async_path_pins_and_releases_the_engine(self):
        import asyncio

        async def run():
            async with chrome_client.AsyncSession() as session:
                await session.get(self.base + "/ok")
                self.assertEqual(session.stats["inflight"], 0)
                self.assertEqual(session.stats["builds"], 1)

        self.run_async(run())

    def test_async_cookie_resolution_is_serialised_too(self):
        import asyncio

        async def run():
            async with chrome_client.AsyncSession() as session:
                await session.get(self.base + "/set=sid")
                for index in range(4):
                    session.cookies.set("a%d" % index, "v", domain="127.0.0.1",
                                        path="/")
                    await session.get(self.base + "/echo")
                jar = session.cookies.get_dict()
                for index in range(4):
                    self.assertEqual(jar.get("a%d" % index), "v")

        self.run_async(run())

    def test_a_streaming_body_survives_async_close(self):
        import asyncio

        async def run():
            session = chrome_client.AsyncSession()
            response = await session.get(self.big_base + "/", stream=True)
            await session.aclose()
            total = 0
            async for block in response.aiter_content(4096):
                total += len(block)
            self.assertEqual(total, BigHandler.SIZE)

        self.run_async(run())

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever)
        cls.thread.daemon = True
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]
        big = ThreadingHTTPServer(("127.0.0.1", 0), BigHandler)
        cls.big = big
        cls.big_base = "http://127.0.0.1:%d" % big.server_address[1]
        cls.big_thread = threading.Thread(target=big.serve_forever)
        cls.big_thread.daemon = True
        cls.big_thread.start()

    @classmethod
    def tearDownClass(cls):
        for server, thread in ((cls.server, cls.thread), (cls.big, cls.big_thread)):
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    @staticmethod
    def run_async(coro):
        import asyncio

        return asyncio.run(coro)


class GracefulCloseTests(unittest.TestCase):
    """Closing a session ends the pool, not the work already running on it."""

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), BigHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever)
        cls.thread.daemon = True
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def test_a_streaming_body_survives_session_close(self):
        session = chrome_client.Session()
        response = session.get(self.base + "/", stream=True)
        self.assertEqual(response.status_code, 200)
        session.close()
        self.assertEqual(len(b"".join(response.iter_content(4096))), BigHandler.SIZE)

    def test_a_closed_session_refuses_a_new_request(self):
        session = chrome_client.Session()
        session.get(self.base + "/")
        session.close()
        with self.assertRaises(chrome_client.RequestException):
            session.get(self.base + "/")


if __name__ == "__main__":
    unittest.main()

