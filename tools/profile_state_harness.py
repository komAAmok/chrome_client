#!/usr/bin/env python3
"""HTTP/HTTPS harness for ``profile_state_isolation_probe``.

The C++ probe drives a small, fixed protocol:

  HTTP  /cache, /etag, /cookie-redirect, /cookie-read,
        /connection/a1, /connection/a2, /connection/b1
  HTTPS /tls-close/1, /tls-close/2, /tls-close/3, /alt-svc, /alt-svc-expired

The assertions are about client-side state (HTTP cache, cookies, connection
pools, TLS session cache and Alt-Svc) rather than about the server.  This file
therefore implements only enough server behaviour to make those client-side
observations distinguishable:

* ``/cache`` returns a profile-specific body with a long-lived cache entry.  The
  second request from the same engine must be served from the client cache.
* ``/etag`` returns an ETag and honours ``If-None-Match`` with 304, so the
  probe's ``LOAD_VALIDATE_CACHE`` request exercises the conditional path.
* ``/cookie-redirect`` sets ``isolated=<profile>`` and redirects to
  ``/cookie-read``, which echoes the cookie.  A second engine must start empty.
* ``/connection/*`` reports the peer port so a harness log can show whether the
  two profiles shared a socket; the probe itself checks the C++ socket pools.
* ``/tls-close/*`` serves TLS 1.2 and closes the connection, leaving a session
  ticket cached on the client.  The second request is expected to resume; the
  third, from a different engine, must be a full handshake.
* ``/alt-svc`` advertises an HTTP/3 alternative and ``/alt-svc-expired`` expires
  it.  The probe checks the per-engine ``HttpServerProperties``.

TLS certificates are generated locally with ``openssl``.  They are self-signed,
so the probe must be run with ``--insecure-tls`` when this harness auto-starts;
that flag is test-only and does not weaken any product path.  Certificate
validation itself is covered by the dedicated certificate-error tests.
"""

import argparse
import json
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from http.client import HTTPConnection, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


def _profile_version(headers):
    """Returns 122/123 for a profile-shaped request, or None.

    The C++ probe deliberately constructs its engines with an empty user agent,
    so the harness cannot rely on ``User-Agent`` alone.  Client hints, when
    present, carry the same release number; otherwise the connection-order
    fallback in ``_State.profile_for`` identifies the first pool as chrome_122
    and the second as chrome_123.
    """
    match = re.search(r"Chrome/(\d+)", headers.get("User-Agent") or "")
    if match:
        return match.group(1)
    hints = headers.get("sec-ch-ua") or ""
    versions = [int(value) for value in re.findall(r'v="(\d+)"', hints)]
    versions = [value for value in versions if value >= 100]
    if versions:
        return str(max(versions))
    return None


def _certificate(directory):
    """Creates a self-signed certificate valid for localhost and 127.0.0.1."""
    key = os.path.join(directory, "server.key")
    cert = os.path.join(directory, "server.crt")
    command = [
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
        "-keyout", key, "-out", cert, "-days", "2",
        "-subj", "/CN=localhost",
        "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
    ]
    try:
        subprocess.check_output(command, stderr=subprocess.STDOUT)
    except (OSError, subprocess.CalledProcessError) as error:
        raise RuntimeError(
            "could not generate the harness certificate with openssl: %s"
            % (getattr(error, "output", b"") or error))
    return cert, key


class _State(object):
    def __init__(self, https_port):
        self.https_port = https_port
        self.lock = threading.Lock()
        self.requests = 0
        self.tls_sessions = []
        self.profiles = {}

    def record(self):
        with self.lock:
            self.requests += 1

    def remember(self, port, version):
        """Records the first profile version observed on a peer port."""
        with self.lock:
            self.profiles.setdefault(port, version)

    def profile_for(self, port):
        """Assigns the first pool chrome_122 and the second chrome_123.

        The probe creates e122 before e123 and never shares their pools, so the
        order is stable.  The mapping is kept per peer port because each engine
        may keep one HTTP/1.1 connection alive across several probe requests.
        """
        with self.lock:
            if port in self.profiles:
                return self.profiles[port]
            used = set(self.profiles.values())
            version = "122" if "122" not in used else (
                "123" if "123" not in used else "122")
            self.profiles[port] = version
            return version

    def record_tls(self, reused):
        with self.lock:
            self.tls_sessions.append(bool(reused))

    def snapshot(self):
        with self.lock:
            return {
                "requests": self.requests,
                "tls_sessions": list(self.tls_sessions),
            }


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "profile-state-harness"

    def log_message(self, *_args):
        pass

    def do_GET(self):
        if isinstance(self.connection, ssl.SSLSocket):
            self.server.state.record_tls(self.connection.session_reused)
        path = urlsplit(self.path).path
        if path == "/stats":
            body = json.dumps(self.server.state.snapshot()).encode("ascii")
            self._send(200, body, [("Content-Type", "application/json")])
            return

        self.server.state.record()
        observed = _profile_version(self.headers)
        if observed is not None:
            self.server.state.remember(self.client_address[1], observed)
            version = observed
        else:
            version = self.server.state.profile_for(self.client_address[1])
        if path == "/cache":
            # Vary makes the profile-specific body explicit instead of relying
            # on each engine having a private cache.  The probe's engines do
            # have private caches; this header keeps the fixture honest.
            body = ("cache-%s" % ("1" if version == "122" else "2")).encode()
            self._send(200, body, [
                ("Cache-Control", "public, max-age=3600"),
                ("Vary", "User-Agent"),
                ("Content-Type", "text/plain"),
            ])
            return
        if path == "/etag":
            tag = '"etag-%s"' % version
            if self.headers.get("If-None-Match") == tag:
                self._send(304, b"", [("ETag", tag)])
            else:
                self._send(200, ("etag-%s" % version).encode(), [
                    ("ETag", tag),
                    ("Cache-Control", "public, max-age=3600"),
                    ("Content-Type", "text/plain"),
                ])
            return
        if path == "/cookie-redirect":
            self._send(302, b"redirect", [
                ("Location", "/cookie-read"),
                ("Set-Cookie", "isolated=%s; Path=/" % version),
                ("Content-Type", "text/plain"),
            ])
            return
        if path == "/cookie-read":
            cookie = self.headers.get("Cookie", "")
            value = ""
            for item in cookie.split(";"):
                name, _, candidate = item.strip().partition("=")
                if name == "isolated":
                    value = candidate
                    break
            self._send(200, ("isolated=%s" % value if value else "").encode(),
                       [("Content-Type", "text/plain")])
            return
        if path in ("/connection/a1", "/connection/a2", "/connection/b1"):
            body = ("connection-%s" % self.client_address[1]).encode("ascii")
            self._send(200, body, [
                ("X-Peer-Port", str(self.client_address[1])),
                ("Content-Type", "text/plain"),
            ])
            return
        if path in ("/tls-close/1", "/tls-close/2", "/tls-close/3"):
            self._send(200, b"tls-close", [("Content-Type", "text/plain")],
                       close=True)
            return
        if path == "/alt-svc":
            self._send(200, b"alt-svc", [
                ("Alt-Svc", 'h3=":%d"; ma=3600' % self.server.state.https_port),
                ("Content-Type", "text/plain"),
            ])
            return
        if path == "/alt-svc-expired":
            # ma=1, not ma=0.  RFC 7838 spells "remove this entry" as ma=0, but
            # Chromium's parser never accepts it: SpdyAltSvcWireFormat's
            # ParsePositiveIntegerImpl ends with `*value > 0`
            # (quiche/http2/core/spdy_alt_svc_wire_format.cc:36), so ma=0 fails
            # the parse, ParseHeaderFieldValue returns false, and
            # ProcessAlternativeServices returns before SetAlternativeServices
            # is ever called -- the previously advertised entry would survive
            # and the probe would assert on a state the wire cannot produce.
            # A one-second lifetime is what this parser can actually express;
            # the probe waits for it to lapse.
            self._send(200, b"alt-svc-expired", [
                ("Alt-Svc", 'h3=":%d"; ma=1' % self.server.state.https_port),
                ("Content-Type", "text/plain"),
            ])
            return
        self._send(404, b"not found", [("Content-Type", "text/plain")])

    def _send(self, status, body, headers=(), close=False):
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, state, tls_context=None):
        self.state = state
        self.tls_context = tls_context
        ThreadingHTTPServer.__init__(self, address, handler)

    def get_request(self):
        sock, address = ThreadingHTTPServer.get_request(self)
        if self.tls_context is None:
            return sock, address
        try:
            return self.tls_context.wrap_socket(sock, server_side=True), address
        except Exception:
            sock.close()
            raise


class Harness(object):
    def __init__(self, http_port=0, https_port=0, cert_dir=None):
        self._owns_cert_dir = cert_dir is None
        self.cert_dir = cert_dir or tempfile.mkdtemp(prefix="profile-state-")
        cert, key = _certificate(self.cert_dir)
        self._state = _State(https_port)
        self._tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._tls_context.minimum_version = ssl.TLSVersion.TLSv1_2
        self._tls_context.maximum_version = ssl.TLSVersion.TLSv1_2
        self._tls_context.options |= ssl.OP_NO_COMPRESSION
        self._tls_context.load_cert_chain(cert, key)
        self.httpd = _Server(("127.0.0.1", http_port), _Handler, self._state)
        https_state = self._state
        self.httpsd = _Server(("127.0.0.1", https_port), _Handler, https_state,
                              tls_context=self._tls_context)
        # The Alt-Svc advertisement must name the actual HTTPS port, which is
        # only known after bind(0).
        self._state.https_port = self.httpsd.server_address[1]
        self.http_base = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        self.https_base = "https://127.0.0.1:%d" % self.httpsd.server_address[1]
        self.ca_file = cert
        self._threads = []

    def start(self):
        for server in (self.httpd, self.httpsd):
            thread = threading.Thread(target=server.serve_forever)
            thread.daemon = True
            thread.start()
            self._threads.append(thread)

    def stop(self):
        for server in (self.httpd, self.httpsd):
            try:
                server.shutdown()
            except Exception:
                pass
        for server in (self.httpd, self.httpsd):
            try:
                server.server_close()
            except Exception:
                pass
        for thread in self._threads:
            thread.join(timeout=2.0)
        if self._owns_cert_dir:
            shutil.rmtree(self.cert_dir, ignore_errors=True)


def _read(connection, path, headers=None):
    connection.request("GET", path, headers=headers or {})
    response = connection.getresponse()
    body = response.read()
    return response, body


def self_test(harness):
    """Checks the fixture independently of the C++ probe."""
    http_port = harness.httpd.server_address[1]
    https_port = harness.httpsd.server_address[1]

    connection = HTTPConnection("127.0.0.1", http_port, timeout=5)
    response, body = _read(connection, "/cache",
                           {"User-Agent": "Mozilla/5.0 Chrome/122.0.0.0"})
    assert response.status == 200 and body == b"cache-1", (response.status, body)
    response, body = _read(connection, "/cache",
                           {"User-Agent": "Mozilla/5.0 Chrome/123.0.0.0"})
    assert response.status == 200 and body == b"cache-2", (response.status, body)

    # The real probe sends no User-Agent (Engine::Create gets ""), so the
    # connection-order fallback must distinguish the two engines too.  A fresh
    # connection is the second pool and must get cache-2.
    fallback = HTTPConnection("127.0.0.1", http_port, timeout=5)
    response, body = _read(fallback, "/cache")
    assert response.status == 200 and body == b"cache-2", (
        response.status, body)
    fallback.close()

    response, body = _read(connection, "/etag",
                           {"User-Agent": "Mozilla/5.0 Chrome/122.0.0.0"})
    tag = response.getheader("ETag")
    assert response.status == 200 and body == b"etag-122" and tag, (
        response.status, body, tag)
    response, body = _read(connection, "/etag",
                           {"User-Agent": "Mozilla/5.0 Chrome/122.0.0.0",
                            "If-None-Match": tag})
    assert response.status == 304 and body == b"", (response.status, body)

    response, body = _read(connection, "/cookie-redirect")
    assert response.status == 302, response.status
    cookie = response.getheader("Set-Cookie") or ""
    assert "isolated=122" in cookie, cookie
    response, body = _read(connection, "/cookie-read",
                           {"Cookie": "isolated=122"})
    assert body == b"isolated=122", body

    context = ssl._create_unverified_context()
    context.check_hostname = False
    session = None

    def tls_get(path, resume=None):
        sock = context.wrap_socket(
            socket.create_connection(("127.0.0.1", https_port), timeout=5),
            server_hostname="localhost", session=resume)
        try:
            sock.sendall(("GET %s HTTP/1.1\r\nHost: localhost\r\n"
                          "Connection: close\r\n\r\n" % path).encode("ascii"))
            # Read the status line and headers only.  Python's SSLSession is
            # invalidated when the peer's close_notify is consumed, while the
            # Chromium session cache is populated by the handshake and does not
            # depend on how much of the body the caller reads.  Closing here
            # keeps this fixture's resumption check representative of Chromium
            # without changing what the probe sees.
            first = sock.recv(4096)
            return first, sock.session
        finally:
            sock.close()

    response, session = tls_get("/tls-close/1")
    assert b"200 OK" in response, response[:80]
    response, _ = tls_get("/tls-close/2", resume=session)
    assert b"200 OK" in response, response[:80]
    stats = harness._state.snapshot()
    assert stats["tls_sessions"][:2] == [False, True], stats

    response, body = _read(HTTPConnection("127.0.0.1", http_port, timeout=5),
                           "/alt-svc")
    assert response.status == 200
    header = response.getheader("Alt-Svc") or ""
    assert 'ma=3600' in header and (":%d" % https_port) in header, header
    response, body = _read(HTTPConnection("127.0.0.1", http_port, timeout=5),
                           "/alt-svc-expired")
    header = response.getheader("Alt-Svc") or ""
    assert 'ma=0' in header and (":%d" % https_port) in header, header
    connection.close()
    print("profile state harness self-test passed")


def _write_ready(path, harness):
    payload = {
        "pid": os.getpid(),
        "http_base": harness.http_base,
        "https_base": harness.https_base,
        "ca_file": harness.ca_file,
    }
    temporary = path + ".tmp"
    with open(temporary, "w") as handle:
        json.dump(payload, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--http-port", type=int, default=0)
    parser.add_argument("--https-port", type=int, default=0)
    parser.add_argument("--ready-file", help="writes http_base/https_base JSON here")
    parser.add_argument("--log-file", help="redirects harness output to this file")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)

    if args.log_file:
        log = open(args.log_file, "a", buffering=1)
        sys.stdout = log
        sys.stderr = log

    harness = Harness(args.http_port, args.https_port)
    harness.start()
    stopping = threading.Event()

    def stop(_signum, _frame):
        stopping.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        if args.ready_file:
            _write_ready(args.ready_file, harness)
        print("http=%s https=%s" % (harness.http_base, harness.https_base))
        if args.self_test:
            self_test(harness)
            return 0
        while not stopping.wait(0.2):
            pass
        return 0
    finally:
        harness.stop()


if __name__ == "__main__":
    sys.exit(main())
