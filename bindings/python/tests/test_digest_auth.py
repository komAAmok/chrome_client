"""Regression tests for Digest authentication.

``auth.py`` was the least covered module in the package (34% of its statements),
and two defects lived in the uncovered half. Both produced a plain ``401`` from
a correct-looking client, which is why neither looked like a client bug:

* **D1** -- with ``qop`` the response hash was ``HA1:nonce:nc:cnonce:HA2``,
  i.e. the ``qop`` value was missing from the KD input. Every RFC 7616 server
  computes ``HA1:nonce:nc:cnonce:qop:HA2``, so every modern server rejected the
  header while the client reported "401" as if the password were wrong.
* **D2** -- ``handle_401`` retried through ``session.send``, which re-runs the
  session's response hooks; the retried 401 therefore came back through the
  same handler. A server that kept rejecting drove 248 nested round trips and
  then ``RecursionError`` instead of returning the 401.

The tests below compute what a server computes, from the header the client
emitted, rather than restating the implementation: a change in the formula
fails here even if it stays self-consistent.
"""

import hashlib
import io
import re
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

import chrome_client
from chrome_client.auth import HTTPDigestAuth
from chrome_client.exceptions import UnrewindableBodyError, UnsupportedFeature

REALM = "test-realm"
USER = "Mufasa"
PASSWORD = "Circle Of Life"
NONCE = "7ypf/xlj9XXwfDPEoM4URrv/xwf94BcCAzFZH4GiTo0v"
OPAQUE = "FQhe/qaU925kfnzjCev0ciny7QMkPqMAFRtzCUYo5tdS"

#: RFC 2617 §3.5, the published worked example. Only used as evidence in the
#: comments: its cnonce is fixed, and this client derives its own per request.
RFC_VECTOR_RESPONSE = "6629fae49393a05397450978507c4ef1"


def md5(text):
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def parse_auth(header):
    """The digest directives of an ``Authorization`` header, unquoted."""
    fields = {}
    for match in re.finditer(r'(\w+)=(?:"([^"]*)"|([^,\s]+))', header):
        fields[match.group(1)] = (match.group(2) if match.group(2) is not None
                                  else match.group(3))
    return fields


class _Request:
    """The three attributes ``HTTPDigestAuth.__call__`` reads."""

    method = "GET"

    def __init__(self, url):
        self.url = url
        self.headers = {}


class DigestHeaderTests(unittest.TestCase):
    """The header a Digest client emits, checked the way a server checks it."""

    def test_qop_auth_matches_the_server_side_formula(self):
        auth = HTTPDigestAuth(USER, PASSWORD)
        auth.parse_challenge(
            'Digest realm="%s", qop="auth", algorithm=MD5, nonce="%s", '
            'opaque="%s"' % (REALM, NONCE, OPAQUE))
        header = auth.build_header("GET", "http://www.example.com/dir/index.html?q=1")
        fields = parse_auth(header)

        self.assertTrue(header.startswith("Digest "))
        self.assertEqual(fields["username"], USER)
        self.assertEqual(fields["realm"], REALM)
        self.assertEqual(fields["uri"], "/dir/index.html?q=1")
        self.assertEqual(fields["qop"], "auth")
        self.assertEqual(fields["nc"], "00000001")
        self.assertEqual(fields["opaque"], OPAQUE)
        self.assertIn("cnonce", fields)

        ha1 = md5("%s:%s:%s" % (USER, REALM, PASSWORD))
        ha2 = md5("GET:/dir/index.html?q=1")
        # RFC 7616 §3.4.1. A server builds exactly this string; leaving the qop
        # value out was D1.
        expected = md5("%s:%s:%s:%s:%s:%s" % (
            ha1, fields["nonce"], fields["nc"], fields["cnonce"], "auth", ha2))
        self.assertEqual(fields["response"], expected)

    def test_rfc_2617_vector_is_reproduced_by_that_formula(self):
        # Guards the formula above against a typo that both sides of the
        # previous test would share. The vector's nc, cnonce and qop are fixed.
        ha1 = md5("%s:%s:%s" % (USER, "testrealm@host.com", PASSWORD))
        ha2 = md5("GET:/dir/index.html")
        self.assertEqual(
            md5("%s:%s:%s:%s:%s:%s" % (
                ha1, "dcd98b7102dd2f0e8b11d0f600bfb0c093", "00000001",
                "0a4f113b", "auth", ha2)),
            RFC_VECTOR_RESPONSE)

    def test_no_qop_uses_the_legacy_form(self):
        auth = HTTPDigestAuth(USER, PASSWORD)
        auth.parse_challenge('Digest realm="%s", nonce="%s"' % (REALM, NONCE))
        fields = parse_auth(
            auth.build_header("GET", "http://www.example.com/dir/index.html"))

        self.assertNotIn("qop", fields)
        ha1 = md5("%s:%s:%s" % (USER, REALM, PASSWORD))
        ha2 = md5("GET:/dir/index.html")
        self.assertEqual(fields["response"],
                         md5("%s:%s:%s" % (ha1, NONCE, ha2)))

    def test_qop_list_prefers_auth(self):
        auth = HTTPDigestAuth(USER, PASSWORD)
        auth.parse_challenge(
            'Digest realm="%s", qop="auth-int,auth", nonce="%s"' % (REALM, NONCE))
        fields = parse_auth(
            auth.build_header("GET", "http://www.example.com/dir/index.html"))

        self.assertEqual(fields["qop"], "auth")
        ha1 = md5("%s:%s:%s" % (USER, REALM, PASSWORD))
        ha2 = md5("GET:/dir/index.html")
        self.assertEqual(fields["response"], md5("%s:%s:%s:%s:%s:%s" % (
            ha1, fields["nonce"], fields["nc"], fields["cnonce"], "auth", ha2)))

    def test_qop_auth_int_only_is_refused(self):
        auth = HTTPDigestAuth(USER, PASSWORD)
        auth.parse_challenge(
            'Digest realm="%s", qop="auth-int", nonce="%s"' % (REALM, NONCE))
        with self.assertRaises(UnsupportedFeature):
            auth.build_header("GET", "http://www.example.com/dir/index.html")


    def test_preemptive_headers_need_the_challenged_origin(self):
        # RFC 7235 §2.2: a protection space is the server that asked, so the
        # pre-emptive header follows the challenge to the same scheme, host and
        # port, and nowhere else. Default ports and host case do not matter.
        # Before this check it followed the challenge to every URL.
        auth = HTTPDigestAuth(USER, PASSWORD)
        challenge = 'Digest realm="%s", nonce="%s", qop="auth"' % (REALM, NONCE)
        auth.parse_challenge(challenge, "https://Example.com:443/login")

        self.assertIn("Authorization", auth(_Request("https://example.com/other")).headers)
        self.assertIn("Authorization", auth(_Request("HTTPS://EXAMPLE.COM/other")).headers)
        self.assertNotIn("Authorization", auth(_Request("http://example.com/other")).headers)
        self.assertNotIn("Authorization",
                         auth(_Request("https://example.com:8443/other")).headers)
        self.assertNotIn("Authorization", auth(_Request("https://other.example/other")).headers)
        # Without the URL the challenge answered, the space is unknown: nothing.
        auth.parse_challenge(challenge)
        self.assertNotIn("Authorization", auth(_Request("https://example.com/other")).headers)


class Handler(BaseHTTPRequestHandler):
    """Digest-protected endpoint that validates the way a server does."""

    protocol_version = "HTTP/1.1"
    #: ``strict`` always challenges; the client must stop after one retry.
    strict = False
    #: Body of the 401, read back through ``history[0]`` in the streaming test.
    challenge_body = b"denied"
    hits = 0
    lock = threading.Lock()
    #: Paths whose AUTHORIZED request blocks for ``slow_delay`` seconds, so a
    #: test can observe, from another thread, a retry that is still in flight.
    slow_paths = frozenset()
    slow_delay = 1.0
    slow_seen = threading.Event()
    #: Paths challenged on their first AUTHORIZED request as well, so a client
    #: that already holds a challenge is still made to retry for them.
    challenge_first = frozenset()
    authorized_paths = set()

    def log_message(self, *_args):
        pass

    def _reply(self, code, body, extra=()):
        self.send_response(code)
        for name, value in extra:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _challenge(self):
        return self._reply(401, self.challenge_body, [(
            "WWW-Authenticate",
            'Digest realm="%s", nonce="%s", qop="auth", algorithm=MD5, '
            'opaque="%s"' % (REALM, NONCE, OPAQUE))])

    def do_GET(self):
        with self.lock:
            type(self).hits += 1
        if self.path.startswith("/open"):
            return self._reply(200, b"open")
        if (self.path in type(self).challenge_first
                and self.path not in type(self).authorized_paths):
            type(self).authorized_paths.add(self.path)
            return self._challenge()
        if self.strict:
            return self._challenge()
        header = self.headers.get("Authorization")
        if not header:
            return self._challenge()
        fields = parse_auth(header)
        ha1 = md5("%s:%s:%s" % (USER, REALM, PASSWORD))
        ha2 = md5("GET:%s" % fields.get("uri", ""))
        expected = md5("%s:%s:%s:%s:%s:%s" % (
            ha1, NONCE, fields.get("nc"), fields.get("cnonce"),
            fields.get("qop"), ha2))
        if fields.get("response") != expected:
            return self._challenge()
        if self.path in type(self).slow_paths:
            type(self).slow_seen.set()
            time.sleep(type(self).slow_delay)
        return self._reply(200, b"welcome")


class RecordingHandler(BaseHTTPRequestHandler):
    """A second server: records every ``Authorization`` header it receives.

    ``challenge`` set makes it answer 401 with that ``WWW-Authenticate`` value
    instead of 200, so a test can tell "was sent credentials" from "asked for
    them" on a server that is not the one the challenge came from.
    """

    protocol_version = "HTTP/1.1"
    challenge = None
    authorization = []

    def log_message(self, *_args):
        pass

    def do_GET(self):
        type(self).authorization.append(self.headers.get("Authorization"))
        body = b"recorded"
        self.send_response(401 if type(self).challenge else 200)
        if type(self).challenge:
            self.send_header("WWW-Authenticate", type(self).challenge)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class DigestRoundTripTests(unittest.TestCase):
    """``handle_401`` end to end, against a server that enforces RFC 7616."""

    def setUp(self):
        Handler.hits = 0
        Handler.strict = False
        Handler.challenge_body = b"denied"
        Handler.slow_paths = frozenset()
        Handler.slow_seen = threading.Event()
        Handler.challenge_first = frozenset()
        Handler.authorized_paths = set()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.daemon = True
        self.thread.start()
        self.url = "http://127.0.0.1:%d/protected" % self.server.server_address[1]
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.session = chrome_client.Session()

    def tearDown(self):
        self.session.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    def _get(self, **kwargs):
        auth = HTTPDigestAuth(USER, PASSWORD)
        return self.session.get(
            self.url, auth=auth,
            hooks={"response": lambda response: auth.handle_401(response, self.session)},
            **kwargs)

    def test_challenge_is_answered_and_the_retry_wins(self):
        response = self._get()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"welcome")
        self.assertEqual([hop.status_code for hop in response.history], [401])
        self.assertEqual(Handler.hits, 2)
        self.assertIn('qop="auth"', response.request.headers["Authorization"])

    def test_streamed_challenge_body_survives_in_history(self):
        response = self._get(stream=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"welcome")
        # Drained before the retry, so the history hop still answers, and closed
        # so its connection is not held alive by the history list.
        self.assertEqual(response.history[0].content, b"denied")

    def test_a_server_that_keeps_rejecting_returns_instead_of_recursing(self):
        Handler.strict = True

        response = self._get()

        self.assertEqual(response.status_code, 401)
        self.assertEqual([hop.status_code for hop in response.history], [401])
        # One challenge plus exactly one retry: the retried 401 is the answer,
        # not a new challenge. Before the guard this reached 248 and died with
        # RecursionError.
        self.assertEqual(Handler.hits, 2)

    def test_a_retry_in_flight_does_not_swallow_another_threads_challenge(self):
        # The recursion guard is per handler, and one handler is shared by a
        # whole session. While it was a plain attribute, a 401 arriving on
        # another thread during a retry came back as the final answer: the
        # second thread saw the first thread's "I am retrying" and gave up.
        # Pinned by holding the first thread's retry open on the server until
        # the second thread's challenge has been answered.
        Handler.slow_paths = frozenset({"/slow"})
        Handler.challenge_first = frozenset({"/protected"})
        auth = HTTPDigestAuth(USER, PASSWORD)
        hooks = {"response": lambda response: auth.handle_401(response, self.session)}
        outcomes = {}

        def first():
            outcomes["slow"] = self.session.get(self.base + "/slow", auth=auth,
                                                hooks=hooks)

        worker = threading.Thread(target=first)
        worker.start()
        self.assertTrue(Handler.slow_seen.wait(5),
                        "the first thread never sent its retry")
        # Its retry is now held by the server for slow_delay seconds, and this
        # challenge arrives inside that window. /protected is challenged even
        # with a pre-emptive header, as a server with a fresh nonce would do.
        second = self.session.get(self.url, auth=auth, hooks=hooks)
        worker.join(10)

        self.assertEqual(outcomes["slow"].status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual([hop.status_code for hop in second.history], [401])
        self.assertIn('qop="auth"', second.request.headers["Authorization"])

    def _second_server(self, challenge=None):
        """A second server on another port; returns a URL on it."""
        RecordingHandler.challenge = challenge
        RecordingHandler.authorization = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), RecordingHandler)
        thread = threading.Thread(target=server.serve_forever)
        thread.daemon = True
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        return "http://127.0.0.1:%d/probe" % server.server_address[1]

    def _auth_with_hooks(self):
        auth = HTTPDigestAuth(USER, PASSWORD)
        return auth, {"response": lambda response: auth.handle_401(response, self.session)}

    def test_preemptive_headers_stay_inside_the_challenged_origin(self):
        # Once one server had asked, the next request of the session carried
        # the Digest header wherever it went -- measured: a plain 200 endpoint
        # on another port received it. The header follows the challenge to the
        # server that issued it, and to nowhere else.
        auth, hooks = self._auth_with_hooks()
        self.assertEqual(self.session.get(self.url, auth=auth, hooks=hooks).status_code, 200)
        other = self._second_server()

        response = self.session.get(other, auth=auth, hooks=hooks)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(RecordingHandler.authorization, [None],
                         "the other server was sent credentials")
        # The server that asked still gets them without asking again.
        again = self.session.get(self.url, auth=auth, hooks=hooks)
        self.assertEqual(again.status_code, 200)
        self.assertEqual([hop.status_code for hop in again.history], [])

    def test_another_servers_basic_401_is_not_retried_with_the_digest(self):
        auth, hooks = self._auth_with_hooks()
        self.assertEqual(self.session.get(self.url, auth=auth, hooks=hooks).status_code, 200)
        other = self._second_server(challenge='Basic realm="elsewhere"')

        response = self.session.get(other, auth=auth, hooks=hooks)

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.history, [])
        # Asked once, never answered: not on the first request, and the kept
        # Digest challenge is not this server's, so there was no retry either.
        self.assertEqual(RecordingHandler.authorization, [None])

    def test_a_new_thread_starts_without_the_challenge(self):
        # The state is per thread, as in requests: the nonce count describes
        # one conversation, and a thread that has not been challenged does not
        # send the header another thread earned. Shared, a fresh thread's
        # first request went out pre-authorised and counted the same nonce
        # again.
        auth, hooks = self._auth_with_hooks()
        self.assertEqual(self.session.get(self.url, auth=auth, hooks=hooks).status_code, 200)
        outcomes = {}

        def fresh():
            outcomes["response"] = self.session.get(self.url, auth=auth, hooks=hooks)

        worker = threading.Thread(target=fresh)
        worker.start()
        worker.join(10)

        response = outcomes["response"]
        self.assertEqual(response.status_code, 200)
        self.assertEqual([hop.status_code for hop in response.history], [401])
        self.assertEqual(
            parse_auth(response.request.headers["Authorization"])["nc"], "00000001")
        # The main thread keeps its own count: one header, the retry above.
        self.assertEqual(auth.nonce_count, 1)

    def test_a_non_401_is_returned_untouched(self):
        auth = HTTPDigestAuth(USER, PASSWORD)
        response = self.session.get(self.base + "/open")

        same = auth.handle_401(response, self.session)
        self.assertIs(same, response)
        self.assertEqual(same.status_code, 200)


class UploadHandler(BaseHTTPRequestHandler):
    """Digest-protected POST endpoint that actually consumes the body."""

    protocol_version = "HTTP/1.1"
    bodies = []
    lock = threading.Lock()

    def log_message(self, *_args):
        pass

    def _reply(self, code, body, extra=()):
        self.send_response(code)
        for name, value in extra:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            chunks = []
            while True:
                line = self.rfile.readline()
                if not line:
                    break
                size = int((line.split(b";", 1)[0].strip() or b"0"), 16)
                if size == 0:
                    # Consume the trailer line so the connection stays
                    # aligned for the retry.
                    self.rfile.readline()
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
            return b"".join(chunks)
        length = int(self.headers.get("Content-Length", "0") or 0)
        return self.rfile.read(length)

    def do_POST(self):
        body = self._read_body()
        with type(self).lock:
            type(self).bodies.append(body)
        header = self.headers.get("Authorization", "")
        if not header.startswith("Digest "):
            self._reply(401, b"challenge", [(
                "WWW-Authenticate",
                'Digest realm="%s", nonce="%s", qop="auth", algorithm=MD5'
                % (REALM, NONCE))])
            return
        fields = parse_auth(header)
        ha1 = md5("%s:%s:%s" % (USER, REALM, PASSWORD))
        ha2 = md5("POST:%s" % fields.get("uri", ""))
        expected = md5("%s:%s:%s:%s:%s:%s" % (
            ha1, NONCE, fields.get("nc"), fields.get("cnonce"),
            fields.get("qop"), ha2))
        if fields.get("response") != expected:
            self._reply(401, b"bad digest", [(
                "WWW-Authenticate",
                'Digest realm="%s", nonce="%s", qop="auth", algorithm=MD5'
                % (REALM, NONCE))])
            return
        self._reply(200, b"ok:" + body)


class DigestStreamBodyTests(unittest.TestCase):
    """A 401 retry must resend the same bytes, not the remainder of a stream."""

    def setUp(self):
        UploadHandler.bodies = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), UploadHandler)
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.daemon = True
        self.thread.start()
        self.session = chrome_client.Session()
        self.url = "http://127.0.0.1:%d/upload" % self.server.server_address[1]

    def tearDown(self):
        self.session.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    def _post(self, body):
        auth = HTTPDigestAuth(USER, PASSWORD)
        return self.session.post(
            self.url, data=body, auth=auth, timeout=5,
            hooks={"response": lambda response: auth.handle_401(
                response, self.session)})

    def test_a_seekable_body_is_rewound_for_the_retry(self):
        payload = b"payload-" + b"x" * 4096
        response = self._post(io.BytesIO(payload))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"ok:" + payload)
        self.assertEqual(UploadHandler.bodies, [payload, payload])

    def test_a_non_seekable_body_is_refused(self):
        stream = (chunk for chunk in [b"payload"])

        with self.assertRaises(UnrewindableBodyError):
            self._post(stream)

        # The first request did reach the server; the refusal is about the
        # retry, not about silently sending an empty second body.
        self.assertEqual(UploadHandler.bodies, [b"payload"])


if __name__ == "__main__":
    unittest.main()
