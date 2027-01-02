"""Regression tests for the binding-layer changes merged as #7 and #10.

The suite already exercises this code end to end -- every non-streaming sync
request now goes through ``start_and_read``, and every request builds its
headers through the cache -- but nothing asserted the two failures that would
be silent:

* a cached header set answering for a *different* request.  The key has to
  carry the caller's header values, so a
  key built from field names alone would let one request's ``Referer`` reach
  another, and every existing response test would still pass.
* a learned cache ceiling overruling a mode the caller asked for.  The ceiling
  is a guess; ``cache_mode=`` is an instruction.

The ceiling tests call the two helpers directly: crossing it needs a response
larger than the ceiling, and the interesting part is the bookkeeping, not the
transfer.
"""

import http.server
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

import chrome_client
from chrome_client import Headers


class HeaderCacheTests(unittest.TestCase):
    """What ``_browser_headers`` must never do: answer for another request."""

    def setUp(self):
        self.session = chrome_client.Session(impersonate="chrome_155")

    def tearDown(self):
        self.session.close()

    def prepared(self, method="GET", **headers):
        request = chrome_client.Request(method, "https://example.com/page",
                                        headers=headers)
        return self.session.prepare_request(request)

    def test_repeating_a_request_gives_the_same_headers(self):
        first = self.prepared().headers.multi_items()
        second = self.prepared().headers.multi_items()
        self.assertEqual(first, second)

    def test_cached_headers_are_owned_by_the_prepared_request(self):
        first = self.prepared()
        first.headers["X-Local"] = "only-first"
        second = self.prepared()
        self.assertNotIn("X-Local", second.headers)
        self.assertNotIn("X-Local", self.session.headers)

    def test_cached_wire_pairs_do_not_escape_or_survive_mutation(self):
        original = self.prepared().wire_headers()
        request = self.prepared()
        request.wire_headers().clear()
        self.assertEqual(request.wire_headers(), original)
        request.headers.add("X-Extra", "one")
        request.headers.add("x-extra", "two")
        self.assertEqual(request.wire_headers()[-2:],
                         [("X-Extra", "one"), ("x-extra", "two")])
        request.headers["x-extra"] = "three"
        self.assertEqual(request.wire_headers(), original + [("x-extra", "three")])
        del request.headers["x-extra"]
        self.assertEqual(request.wire_headers(), original)
        self.assertEqual(self.prepared().wire_headers(), original)

    def test_add_restores_a_removed_header(self):
        headers = Headers({"X-Field": None})
        headers.add("X-FIELD", "present")
        self.assertNotIn("x-field", headers.deleted_names)
        self.assertEqual(headers.copy()["X-Field"], "present")
        request = chrome_client.Request("GET", "https://example.com/", headers=headers)
        prepared = self.session.prepare_request(request)
        self.assertIn(("X-FIELD", "present"), prepared.wire_headers())

    def test_ownership_marker_is_consumed_when_preparing(self):
        first = self.prepared()
        reused = chrome_client.PreparedRequest()
        reused.prepare(method="GET", url="https://example.com/other",
                       headers=first.headers)
        self.assertIsNot(reused.headers, first.headers)
        self.assertFalse(getattr(first.headers, "_isolated", False))

    def test_a_different_value_does_not_read_the_cached_entry(self):
        one = self.prepared(Referer="https://a.example/1").headers
        two = self.prepared(Referer="https://b.example/2").headers
        self.assertEqual(one["Referer"], "https://a.example/1")
        self.assertEqual(two["Referer"], "https://b.example/2")
        # The first entry is still there and still holds its own value.
        again = self.prepared(Referer="https://a.example/1").headers
        self.assertEqual(again["Referer"], "https://a.example/1")

    def test_query_variants_reuse_the_cached_header_plan(self):
        misses = []
        original = self.session._browser_headers_uncached

        def counting(request, prepared):
            misses.append(request.url)
            return original(request, prepared)

        self.session._browser_headers_uncached = counting
        try:
            first = self.session.prepare_request(chrome_client.Request(
                "GET", "https://example.com/api/items?request=one"))
            second = self.session.prepare_request(chrome_client.Request(
                "GET", "https://example.com/api/items?request=two"))
        finally:
            self.session._browser_headers_uncached = original

        self.assertEqual(len(misses), 1,
                         "query-only URL changes rebuilt identical headers")
        self.assertEqual(first.headers.multi_items(), second.headers.multi_items())

    def test_origin_is_left_to_core(self):
        with chrome_client.Session(impersonate="chrome_158", platform="windows",
                                   trust_env=False) as session:
            first = session.prepare_request(chrome_client.Request(
                "POST", "https://first.example/api/items?request=one",
                json={"value": 1}))
            second = session.prepare_request(chrome_client.Request(
                "POST", "https://second.example/api/items?request=two",
                json={"value": 1}))

        # Origin is now synthesized by the Core context plan from the final
        # request URL. The prepared block carries the ABI v19 marker rather
        # than a second Python copy of that protocol value.
        self.assertEqual(first._core_request_context, "auto")
        self.assertEqual(second._core_request_context, "auto")
        self.assertNotIn("Origin", first.headers)
        self.assertNotIn("Origin", second.headers)

    def test_body_content_type_stays_local_to_each_prepared_request(self):
        url = "https://example.com/page"
        get = self.prepared()
        form = self.session.prepare_request(chrome_client.Request(
            "POST", url, data={"a": "1"}))
        json_request = self.session.prepare_request(chrome_client.Request(
            "PUT", url, json={"a": "1"}))
        self.assertEqual(form.headers["Content-Type"],
                         "application/x-www-form-urlencoded")
        self.assertEqual(json_request.headers["Content-Type"], "application/json")
        self.assertNotIn("Content-Type", get.headers)
        self.assertNotIn("Content-Type", self.prepared().headers)
        self.assertEqual(len(self.session._header_cache), 1)

    def test_session_headers_changing_between_requests_is_seen(self):
        first = self.prepared().headers
        self.assertNotIn("X-Trace", first)
        self.session.headers["X-Trace"] = "one"
        second = self.prepared().headers
        self.assertEqual(second["X-Trace"], "one")

    def test_session_header_mutation_advances_the_cache_version(self):
        before = self.session.headers._version
        self.session.headers["X-Version"] = "one"
        self.assertGreater(self.session.headers._version, before)

    def test_static_request_shape_reuses_key_until_session_headers_change(self):
        calls = []
        original = self.session._header_cache_key

        def counting(request, prepared):
            calls.append(1)
            return original(request, prepared)

        self.session._header_cache_key = counting
        try:
            first = self.session.prepare_request(
                chrome_client.Request("GET", "https://example.com/page"))
            second = self.session.prepare_request(
                chrome_client.Request("GET", "https://example.com/other"))
            self.assertEqual(first.headers.multi_items(), second.headers.multi_items())
            self.assertEqual(len(calls), 1)

            self.session.headers["X-Version"] = "changed"
            self.session.prepare_request(
                chrome_client.Request("GET", "https://example.com/again"))
            self.assertEqual(len(calls), 2)
        finally:
            self.session._header_cache_key = original

    def test_concurrent_requests_cannot_read_a_partially_published_static_key(self):
        published = threading.Event()
        resume = threading.Event()

        class PausingSession(chrome_client.Session):
            def __setattr__(self, name, value):
                object.__setattr__(self, name, value)
                if (name.startswith("_static_header_cache")
                        and getattr(self, "pause_publication", False)):
                    self.pause_publication = False
                    published.set()
                    if not resume.wait(5):
                        raise AssertionError("header publication was not resumed")

        with PausingSession(impersonate="chrome_155",
                            headers={"X-Version": "old"}) as session:
            def prepare():
                return session.prepare_request(chrome_client.Request(
                    "GET", "https://example.com/page")).headers["X-Version"]

            self.assertEqual(prepare(), "old")
            # The mutation finishes before either concurrent request starts.
            session.headers["X-Version"] = "new"
            session.pause_publication = True
            with ThreadPoolExecutor(max_workers=1) as pool:
                first = pool.submit(prepare)
                try:
                    self.assertTrue(published.wait(5), "static memo was not published")
                    second = prepare()
                finally:
                    resume.set()
                self.assertEqual(first.result(timeout=5), "new")
            self.assertEqual(second, "new")

    def test_replacing_session_headers_cannot_reuse_the_old_cache_identity(self):
        first = self.prepared().headers
        self.session.headers = Headers({"X-Replaced": "yes"})
        second = self.prepared().headers
        self.assertNotIn("X-Replaced", first)
        self.assertEqual(second["X-Replaced"], "yes")

    def test_a_deletion_still_applies_on_a_repeat(self):
        for _ in range(3):
            headers = self.prepared(**{"Sec-Fetch-User": None}).headers
            self.assertNotIn("Sec-Fetch-User", headers)

    def test_the_cache_stays_bounded(self):
        for index in range(600):
            self.prepared(**{"X-Nonce": str(index)})
        self.assertLessEqual(len(self.session._header_cache), 512)

    def test_session_header_cache_survives_concurrent_lru_updates(self):
        def one(index):
            return self.prepared(**{"X-Nonce": str(index)}).headers["X-Nonce"]

        with ThreadPoolExecutor(max_workers=16) as pool:
            values = list(pool.map(one, range(2048)))
        self.assertEqual(values, [str(index) for index in range(2048)])
        self.assertLessEqual(len(self.session._header_cache), 512)

    def test_a_recently_used_entry_survives_eviction(self):
        # Fill the cache, touch the oldest entry, then overflow it by one. An
        # LRU keeps the touched entry and drops the next-oldest; a FIFO would
        # drop the touched one and make the next request for it a miss.
        for index in range(512):
            self.prepared(**{"X-Nonce": str(index)})
        misses = []

        def counting(request, prepared):
            misses.append(prepared.url)
            return original(request, prepared)

        original = self.session._browser_headers_uncached
        self.session._browser_headers_uncached = counting
        try:
            self.prepared(**{"X-Nonce": "0"})        # hit, moves to the end
            self.prepared(**{"X-Nonce": "512"})      # evicts the next-oldest
            before = len(misses)
            self.prepared(**{"X-Nonce": "0"})        # must still be a hit
            self.assertEqual(len(misses), before)
            self.prepared(**{"X-Nonce": "1"})        # was evicted
            self.assertEqual(len(misses), before + 1)
        finally:
            self.session._browser_headers_uncached = original

    def test_url_coercion_keeps_the_public_error_types(self):
        # Header planning runs before PreparedRequest.prepare(). It must not
        # parse the raw URL itself and turn build_url's documented handling of
        # bytes and invalid values into a TypeError/AttributeError.
        prepared = self.session.prepare_request(chrome_client.Request(
            "GET", b"https://example.test/page"))
        self.assertEqual(prepared.url, "https://example.test/page")
        for value in (None, 123):
            with self.assertRaises(chrome_client.MissingSchema):
                self.session.prepare_request(chrome_client.Request("GET", value))

    def test_global_header_caches_survive_concurrent_eviction(self):
        import chrome_client._python_impl.models as models
        import chrome_client._python_impl.sessions as sessions

        def one(index):
            headers = Headers({"X-Nonce-%d" % index: "1"})
            prepared = chrome_client.PreparedRequest()
            prepared.headers = headers
            prepared.header_order = ("X-Nonce-%d" % index,)
            ordered = prepared.wire_headers()
            cleaned = sessions._apply_header_policy(headers, "compat", {})
            return ordered, cleaned

        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(one, range(2048)))
        self.assertEqual(len(results), 2048)
        self.assertLessEqual(len(models._WIRE_HEADER_RANKINGS),
                           models._WIRE_HEADER_RANKING_LIMIT)
        self.assertLessEqual(len(sessions._HEADER_FLAGS_CACHE),
                           sessions._HEADER_FLAGS_CACHE_LIMIT)
        self.assertLessEqual(len(sessions._HEADER_POLICY_CLEAN_CACHE),
                           sessions._HEADER_POLICY_CLEAN_CACHE_LIMIT)

    def test_wire_header_order_preserves_duplicate_names_and_tail_order(self):
        prepared = chrome_client.PreparedRequest()
        prepared.headers = Headers([
            ("X-Tail", "tail"),
            ("accept", "first"),
            ("ACCEPT", "second"),
            ("X-Head", "head"),
        ])
        prepared.header_order = ("Accept", "X-Head")

        self.assertEqual(prepared.wire_headers(), [
            ("accept", "first"),
            ("ACCEPT", "second"),
            ("X-Head", "head"),
            ("X-Tail", "tail"),
        ])


class FromPairsTests(unittest.TestCase):
    """The fast constructor must produce what ``Headers(pairs)`` produces."""

    PAIRS = [("Accept", "text/html"), ("accept", "application/json"),
             ("X-Thing", "1")]

    def test_matches_the_replaying_constructor(self):
        fast = Headers._from_pairs(self.PAIRS)
        slow = Headers(self.PAIRS)
        self.assertEqual(fast.multi_items(), slow.multi_items())
        self.assertEqual(fast["Accept"], slow["Accept"])
        self.assertEqual(fast.get_list("accept"), slow.get_list("accept"))

    def test_records_the_deletions_it_is_given(self):
        headers = Headers._from_pairs([("A", "1")], deleted=["x-thing"])
        self.assertIn("x-thing", headers.deleted_names)
        self.assertEqual(headers.multi_items(), [("A", "1")])

    def test_converts_bytes_like_the_slow_path(self):
        fast = Headers._from_pairs([(b"X-Raw", b"value")])
        slow = Headers([(b"X-Raw", b"value")])
        self.assertEqual(fast.multi_items(), slow.multi_items())

    def test_isolated_from_pairs_marks_a_private_header_block(self):
        isolated = Headers._from_pairs(self.PAIRS, isolated=True)
        shared = Headers._from_pairs(self.PAIRS)
        self.assertTrue(getattr(isolated, "_isolated", False))
        self.assertFalse(getattr(shared, "_isolated", False))


class CacheCeilingTests(unittest.TestCase):
    """``cache_max_bytes`` is a hint; an explicit ``cache_mode`` is an order."""

    def test_rejects_a_ceiling_that_is_not_a_positive_integer(self):
        for bad in (0, -1, 1.5, "1024"):
            with self.assertRaises(ValueError):
                chrome_client.Session(cache_max_bytes=bad)

    def test_an_oversized_endpoint_is_fetched_without_storing(self):
        with chrome_client.Session(cache_max_bytes=1024) as session:
            url = "https://example.com/big"
            self.assertIsNone(session._effective_cache_mode(url, None))
            session._note_body_size(url, 4096)
            self.assertEqual(session._effective_cache_mode(url, None), "no_store")

    def test_the_query_string_does_not_fork_the_hint(self):
        with chrome_client.Session(cache_max_bytes=1024) as session:
            session._note_body_size("https://example.com/big", 4096)
            self.assertEqual(
                session._effective_cache_mode("https://example.com/big?page=2", None),
                "no_store")

    def test_size_hints_are_scoped_to_the_serving_origin(self):
        with chrome_client.Session(cache_max_bytes=1024) as session:
            session._note_body_size("https://example.com/big", 4096)
            for url in ("http://example.com/big", "https://example.com:8443/big"):
                with self.subTest(url=url):
                    self.assertIsNone(session._effective_cache_mode(url, None))
            self.assertEqual(session._effective_cache_mode(
                "https://EXAMPLE.com:443/big?q=1", None), "no_store")

    def test_a_small_endpoint_keeps_its_mode(self):
        with chrome_client.Session(cache_max_bytes=1024) as session:
            session._note_body_size("https://example.com/small", 512)
            self.assertIsNone(session._effective_cache_mode(
                "https://example.com/small", None))

    def test_an_explicit_mode_is_never_overruled(self):
        with chrome_client.Session(cache_max_bytes=1024) as session:
            url = "https://example.com/big"
            session._note_body_size(url, 4096)
            self.assertEqual(session._effective_cache_mode(url, "default"), "default")

    def test_no_ceiling_leaves_the_hint_alone(self):
        with chrome_client.Session() as session:
            session._note_body_size("https://example.com/big", 4096)
            self.assertIsNone(session._body_size_hint)
            self.assertIsNone(session._effective_cache_mode(
                "https://example.com/big", None))


class _RedirectingHandler(http.server.BaseHTTPRequestHandler):
    """``/jump`` answers 302 to ``/big``, which serves 100 KB."""

    protocol_version = "HTTP/1.1"

    def do_GET(self):
        if self.path.startswith("/jump"):
            self.send_response(302)
            self.send_header("Location", "/big")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b"x" * 100000
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class RedirectCeilingTests(unittest.TestCase):
    """The learned size belongs to the endpoint that served the body."""

    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), _RedirectingHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_the_size_is_recorded_against_the_final_hop(self):
        with chrome_client.Session(cache_max_bytes=1024) as session:
            response = session.get(self.base + "/jump")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.content), 100000)
            hints = dict(session._body_size_hint)
            self.assertEqual(hints, {session._cache_hint_key(self.base + "/big"): 100000})
            self.assertIsNone(session._effective_cache_mode(self.base + "/jump", None))
            self.assertEqual(
                session._effective_cache_mode(self.base + "/big", None),
                "no_store")


class _CountingHandler(http.server.BaseHTTPRequestHandler):
    """Serves a cacheable 4 KB body and counts how many times it was asked."""

    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    hits = 0

    def do_GET(self):
        type(self).hits += 1
        body = b"y" * 4096
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=3600")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class ModuleLevelCacheTests(unittest.TestCase):
    """The module-level shorthand is the requests shape: one call, no cache."""

    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), _CountingHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      daemon=True)
        cls.thread.start()
        cls.url = "http://127.0.0.1:%d/cache" % cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _CountingHandler.hits = 0

    def test_module_level_calls_do_not_reuse_the_cache(self):
        chrome_client.close_shared_session()
        try:
            for _ in range(2):
                self.assertEqual(
                    chrome_client.get(self.url, timeout=5).status_code, 200)
        finally:
            chrome_client.close_shared_session()
        self.assertEqual(_CountingHandler.hits, 2)

    def test_a_session_built_by_hand_keeps_the_cache(self):
        with chrome_client.Session(cache=True) as session:
            for _ in range(2):
                self.assertEqual(session.get(self.url, timeout=5).status_code, 200)
        self.assertEqual(_CountingHandler.hits, 1)


if __name__ == "__main__":
    unittest.main()
