"""Regression tests for the profile-driven request header set.

``impersonate=`` used to own only the ``User-Agent`` version string, so a
``chrome_155`` session sent four headers where that release sends twelve.  The
set now comes from ``profiles/chrome_<major>/h1/captures.json`` -- six
independent captures of that release's own build, all identical -- so these
tests assert against the evidence itself rather than against a copy of it.

Two properties matter beyond "the headers are there":

* the default platform is Windows, the platform the captures came from, so the
  wire is the capture with nothing rewritten; naming ``"linux"`` overlays that
  release's Linux identity instead, which is why a ``"Windows"`` hint beside an
  ``X11; Linux`` User-Agent can no longer be produced by accident;
* omitting ``impersonate`` selects the newest pinned major, while a blank
  ``impersonate=""`` still selects the bare transport -- "no value" and "no
  profile" are two different requests and both must stay reachable.

Run with the audited Core available::

    LD_LIBRARY_PATH=core/binaries/linux-x86_64 \
    PYTHONPATH=bindings/python \
    python3 -m unittest bindings/python/tests/test_client_hints.py
"""

import asyncio
import json
import pathlib
import threading
import unittest

try:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
except ImportError:  # Python 3.6
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from socketserver import ThreadingMixIn

    class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
        daemon_threads = True

import chrome_client
from chrome_client._python_impl import browser_headers as hints
from chrome_client._python_impl.impersonate import LATEST_CHROME, OLDEST_CHROME
from chrome_client._python_impl.client_hints import CAPTURED_HEADERS

PROFILES = pathlib.Path(__file__).resolve().parents[3] / "profiles"


def captured_lines(major):
    """Returns the raw header lines of one profile's first capture.

    Args:
        major: The Chrome major version.

    Returns:
        A list of ``"Name: value"`` strings.
    """
    path = PROFILES / ("chrome_%d" % major) / "h1" / "captures.json"
    first = json.loads([line for line in path.read_text().splitlines()
                        if line.strip()][0])
    block = first.get("http1")
    return list(block.get("headers") if isinstance(block, dict) else block)


def edge_captured_lines(major):
    """Returns one Edge Windows H1 capture without retyping its header block."""
    path = (PROFILES / "family_captures" / "edge" / str(major) / "windows" /
            "h1" / "captures.json")
    first = json.loads([line for line in path.read_text().splitlines()
                        if line.strip()][0])
    return list(first["http1"]["headers"])


def expected_edge_pairs(major, port):
    pairs = []
    for line in edge_captured_lines(major):
        name, _, value = line.partition(":")
        name, value = name.strip(), value.strip()
        if name.lower() == "host":
            value = "127.0.0.1:%d" % port
        pairs.append((name, value))
    return pairs


def expected_pairs(major, port):
    """Returns what this profile should send to a server on *port*.

    The capture's ``Host`` and the two platform fields are rewritten the way the
    runtime rewrites them; everything else must match byte for byte.  The
    runtime defaults to the captured (Windows) platform, so the rewrite is
    spelled out against ``"windows"`` rather than against the host running this
    test: on a Linux runner the host answer is not what the session sends.

    Args:
        major: The Chrome major version.
        port: The local server port, for the ``Host`` field.

    Returns:
        A list of (name, value) tuples in emission order.
    """
    token = hints._platform_token("windows")
    platform_hint = hints._sec_ch_ua_platform("windows")
    pairs = []
    for line in captured_lines(major):
        name, _, value = line.partition(":")
        name, value = name.strip(), value.strip()
        if name == "Host":
            value = "127.0.0.1:%d" % port
        elif name == "User-Agent":
            head, _, rest = value.partition("(")
            _group, _, tail = rest.partition(")")
            value = "%s(%s)%s" % (head, token, tail)
        elif name == "sec-ch-ua-platform":
            value = platform_hint
        pairs.append((name, value))
    return pairs


class Server(BaseHTTPRequestHandler):
    """Records the request headers it received, one list per request."""

    protocol_version = "HTTP/1.1"
    seen = []
    lock = threading.Lock()

    def log_message(self, *_args):
        pass

    def do_GET(self):
        with self.lock:
            self.seen.append(list(self.headers.items()))
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Server)
        cls.thread = threading.Thread(target=cls.server.serve_forever)
        cls.thread.daemon = True
        cls.thread.start()
        cls.port = cls.server.server_address[1]
        cls.url = "http://127.0.0.1:%d/x" % cls.port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def headers_of(self, **session_kwargs):
        """Sends one request and returns the headers the server saw."""
        Server.seen = []
        with chrome_client.Session(**session_kwargs) as session:
            session.get(self.url)
        return Server.seen[0]


class TableTests(unittest.TestCase):
    """The generated table is the captures, not a retyped copy."""

    def test_every_pinned_profile_has_a_table_entry(self):
        majors = sorted(int(d.name.split("_")[1]) for d in PROFILES.glob("chrome_*"))
        self.assertEqual(sorted(CAPTURED_HEADERS), majors)

    def test_the_table_matches_the_first_capture_of_each_profile(self):
        for major, pairs in sorted(CAPTURED_HEADERS.items()):
            wanted = []
            for line in captured_lines(major):
                name, _, value = line.partition(":")
                name, value = name.strip(), value.strip()
                if name in ("Host", "Connection"):
                    continue
                wanted.append((name, value))
            self.assertEqual(list(pairs), wanted,
                             "chrome_%d: table drifted from the capture" % major)

    def test_a_profile_without_evidence_gets_no_headers(self):
        self.assertEqual(hints.browser_headers(None), [])
        self.assertEqual(hints.browser_headers("chrome_1"), [])
        self.assertEqual(hints.browser_headers("not_a_profile"), [])

    def test_the_platform_token_comes_from_the_core(self):
        """The token is read out of the Core, not derived in Python.

        This used to assert a prefix and the absence of parentheses, which is a
        shape check: it passed for any string that looked plausible and could not
        see the Core disagree. What matters is that the value the facade sends is
        the value the artifact reports, because the Core decides it from
        BUILDFLAG(IS_WIN/IS_MAC) plus ARCH_CPU_* while Python can only see the
        host -- on one x86_64 machine serving the 32-bit Core those differ.
        """
        from chrome_client._python_impl._native import native

        for platform in ("auto", "windows", "macos", "linux"):
            group, hint = hints._platform_identity(platform)
            self.assertEqual(native.PyEngine.platform_identity(platform),
                             (group, hint), platform)
            self.assertEqual(hints._platform_token(platform), group)
            self.assertEqual(hints._sec_ch_ua_platform(platform), hint)
            self.assertNotIn("(", group)
            self.assertTrue(hint.startswith(chr(34)) and hint.endswith(chr(34)), hint)

    def test_the_derivation_matches_the_cores_string_table(self):
        """The three platform strings obey the same rules the Core documents."""
        token = hints._platform_token()
        self.assertTrue(token.startswith(("Windows NT", "Macintosh", "X11")), token)
        self.assertNotIn(")", token)

    def test_no_constant_here_restates_a_table_fact(self):
        """``PLATFORM_HEADERS`` and ``ZSTD_FIRST_MAJOR`` were dead second copies.

        Nothing imported either name, and the second one had already drifted:
        its comment claimed "72 captured profiles ... 123..157 add zstd", while
        the table holds 73 profiles (86..158) and adds ``zstd`` from 123 (the
        last profile without it is 122).  A constant that restates a field list
        or a release boundary of ``CAPTURED_HEADERS`` is a second source, and a
        second source is what drifts; the boundary is asserted from the table
        in the test below instead.
        """
        for name in ("PLATFORM_HEADERS", "ZSTD_FIRST_MAJOR"):
            self.assertFalse(
                hasattr(hints, name),
                "%s restates what CAPTURED_HEADERS already carries" % name)

    def test_accept_encoding_gains_zstd_from_123(self):
        """The boundary the deleted constant recorded, read from the table.

        Asserted against the generated table rather than a literal in the
        module, so a re-captured profile shows up here instead of in a comment
        nobody re-measures.
        """
        encodings = dict((major, dict(pairs)["Accept-Encoding"])
                         for major, pairs in CAPTURED_HEADERS.items())
        without = sorted(major for major, value in encodings.items()
                         if "zstd" not in value)
        with_zstd = sorted(major for major, value in encodings.items()
                           if "zstd" in value)
        self.assertEqual(without[-1], 122, "last profile without zstd")
        self.assertEqual(with_zstd[0], 123, "first profile with zstd")
        self.assertEqual(with_zstd[-1], max(encodings))
        for major, value in sorted(encodings.items()):
            self.assertEqual(
                value,
                "gzip, deflate, br" if major < 123 else "gzip, deflate, br, zstd",
                "chrome_%d" % major)


class SyncWireTests(Base):
    """The synchronous path sends the captured set, in capture order."""

    def test_chrome_155_sends_the_captured_header_set(self):
        self.assertEqual(self.headers_of(impersonate="chrome_155"),
                         expected_pairs(155, self.port))

    def test_a_profile_that_never_sent_client_hints_sends_none(self):
        """chrome_86..89 predate client hints; inventing one would be a lie."""
        names = [name for name, _value in self.headers_of(impersonate="chrome_86")]
        self.assertNotIn("sec-ch-ua", names)
        self.assertNotIn("sec-ch-ua-platform", names)
        self.assertIn("Sec-Fetch-Site", names)

    def test_every_pinned_profile_reproduces_its_capture(self):
        """Every profile the ENGINE serves, byte for byte, in capture order.

        The table can be ahead of the Core: profiles/chrome_<major>/ and this
        table gain a release as soon as its captures are imported, while the
        Core only serves it after a rebuild raises its kLastProfileMajor.
        Those are two different facts and the test has to state which one it
        covers. A profile in the table but outside the engine range is
        asserted to be REFUSED, so the gap cannot silently widen: if the
        engine starts accepting it, this test fails and the loop above this
        line is what has to change.
        """
        served = {major for major in CAPTURED_HEADERS
                  if OLDEST_CHROME <= major <= LATEST_CHROME}
        pending = sorted(set(CAPTURED_HEADERS) - served)
        self.assertTrue(served, "no profile in the table is within the engine range")
        for major in sorted(served):
            self.assertEqual(self.headers_of(impersonate="chrome_%d" % major),
                             expected_pairs(major, self.port),
                             "chrome_%d did not reproduce its capture" % major)
        for major in pending:
            with self.assertRaises(chrome_client.ImpersonateError):
                chrome_client.Session(impersonate="chrome_%d" % major)
            self.assertGreater(major, LATEST_CHROME,
                               "chrome_%d is below the engine floor yet was "
                               "treated as pending" % major)

    def test_omitting_impersonate_uses_the_newest_profile(self):
        """No value is not "no browser": the default is the newest pinned major.

        The Core's ``chromium_current`` answered with the revision the binary
        was built from (Chrome/156.0.0.0) and a four-field block, so a
        session that simply did not name a profile sent an identity older than
        the newest release this build captures.
        """
        self.assertEqual(self.headers_of(), expected_pairs(LATEST_CHROME, self.port))

    def test_a_blank_impersonate_keeps_the_bare_transport(self):
        """The escape hatch: "" means no profile, and nothing is injected."""
        names = [name for name, _value in self.headers_of(impersonate="")]
        self.assertEqual(names, ["Host", "Connection", "User-Agent", "Accept-Encoding"])

    def test_default_headers_false_opts_out_even_with_a_profile(self):
        names = [name for name, _value in
                 self.headers_of(impersonate="chrome_155", default_headers=False)]
        self.assertEqual(names, ["Host", "Connection", "User-Agent", "Accept-Encoding"])

    def test_edge_159_sends_its_own_capture_block(self):
        self.assertEqual(self.headers_of(impersonate="edge_159"),
                         expected_edge_pairs(159, self.port))

    def test_edge_profile_headers_can_be_disabled_and_deleted(self):
        names = [name.lower() for name, _value in self.headers_of(
            impersonate="edge_159", default_headers=False)]
        self.assertEqual(names, ["host", "connection", "user-agent", "accept-encoding"])
        Server.seen = []
        with chrome_client.Session(impersonate="edge_159") as session:
            session.get(self.url, headers={"Sec-Fetch-User": None})
        names = [name.lower() for name, _value in Server.seen[0]]
        self.assertNotIn("sec-fetch-user", names)
        self.assertIn("sec-fetch-site", names)

    def test_edge_profile_policy_uses_core_catalog_names(self):
        Server.seen = []
        with chrome_client.Session(impersonate="edge_159", header_policy="profile") as session:
            session.get(self.url, headers={"X-Uncaptured": "drop-me"})
            self.assertEqual(session.dropped_headers.get("x-uncaptured"), 1)
        names = [name.lower() for name, _value in Server.seen[0]]
        self.assertNotIn("x-uncaptured", names)


class OverrideTests(Base):
    """A caller overrides one field without losing the other eleven."""

    def test_profile_merge_is_preordered_once(self):
        """Known fields keep their capture slot and custom fields append.

        Chromium seeds one ordered header vector and ``SetHeader`` replaces a
        named field in place. The facade should hand that already ordered vector
        to the Core instead of sorting it again in ``wire_headers``.
        """
        with chrome_client.Session(impersonate="chrome_155") as session:
            prepared = session.prepare_request(chrome_client.Request(
                "GET", self.url,
                headers={"User-Agent": "Mine/1.0",
                         "X-Signature": "sig"}))
            names = [name for name, _value in prepared.wire_headers()]

        captured_names = [name for name, _value in CAPTURED_HEADERS[155]]
        self.assertIsNone(prepared.header_order)
        self.assertEqual(names, captured_names + ["X-Signature"])
        self.assertEqual(names.index("User-Agent"),
                         captured_names.index("User-Agent"))

    def test_a_subresource_fetch_can_replace_the_sec_fetch_triplet(self):
        Server.seen = []
        with chrome_client.Session(impersonate="chrome_155") as session:
            session.get(self.url, headers={"Sec-Fetch-Site": "same-origin",
                                           "Sec-Fetch-Mode": "no-cors",
                                           "Sec-Fetch-Dest": "image"})
        seen = dict(Server.seen[0])
        self.assertEqual(seen["Sec-Fetch-Site"], "same-origin")
        self.assertEqual(seen["Sec-Fetch-Mode"], "no-cors")
        self.assertEqual(seen["Sec-Fetch-Dest"], "image")
        # The fields the caller did not touch keep their captured values.
        self.assertEqual(seen["Accept"], dict(expected_pairs(155, self.port))["Accept"])
        self.assertIn("sec-ch-ua", seen)

    def test_a_none_value_removes_an_injected_header(self):
        Server.seen = []
        with chrome_client.Session(impersonate="chrome_155") as session:
            session.get(self.url, headers={"Sec-Fetch-User": None})
        names = [name for name, _value in Server.seen[0]]
        self.assertNotIn("Sec-Fetch-User", names)
        self.assertIn("Sec-Fetch-Site", names)

    def test_a_none_value_removes_a_session_header(self):
        """Measured before the fix: this sent the literal "X-Gone: None"."""
        Server.seen = []
        with chrome_client.Session(headers={"X-Keep": "1", "X-Gone": "yes"}) as session:
            session.get(self.url, headers={"X-Gone": None})
        seen = dict(Server.seen[0])
        self.assertNotIn("X-Gone", seen)
        self.assertEqual(seen["X-Keep"], "1")

    def test_a_user_agent_override_is_not_duplicated(self):
        Server.seen = []
        with chrome_client.Session(impersonate="chrome_155") as session:
            session.get(self.url, headers={"User-Agent": "Mine/1.0"})
        agents = [value for name, value in Server.seen[0]
                  if name.lower() == "user-agent"]
        self.assertEqual(agents, ["Mine/1.0"])

    def test_accept_language_follows_the_session_setting(self):
        seen = dict(self.headers_of(impersonate="chrome_155",
                                   accept_language="de-DE,de;q=0.9"))
        self.assertEqual(seen["Accept-Language"], "de-DE,de;q=0.9")


class AsyncWireTests(Base):
    """The asynchronous path shares one implementation and must agree."""

    def headers_async(self, **session_kwargs):
        """Sends one request through AsyncSession; returns what was seen."""
        Server.seen = []

        async def run():
            async with chrome_client.AsyncSession(**session_kwargs) as session:
                await session.get(self.url)

        asyncio.run(run())
        return Server.seen[0]

    def test_the_async_path_sends_the_same_set(self):
        self.assertEqual(self.headers_async(impersonate="chrome_155"),
                         expected_pairs(155, self.port))

    def test_the_async_path_defaults_to_the_newest_profile(self):
        self.assertEqual(self.headers_async(), expected_pairs(LATEST_CHROME, self.port))

    def test_the_async_path_keeps_a_blank_profile_bare(self):
        names = [name for name, _value in self.headers_async(impersonate="")]
        self.assertEqual(names, ["Host", "Connection", "User-Agent", "Accept-Encoding"])

    def test_the_async_path_honours_default_headers_false(self):
        names = [name for name, _value in
                 self.headers_async(impersonate="chrome_155", default_headers=False)]
        self.assertEqual(names, ["Host", "Connection", "User-Agent", "Accept-Encoding"])

    def test_the_async_path_sends_edge_capture_headers(self):
        self.assertEqual(self.headers_async(impersonate="edge_159"),
                         expected_edge_pairs(159, self.port))


if __name__ == "__main__":
    unittest.main()
