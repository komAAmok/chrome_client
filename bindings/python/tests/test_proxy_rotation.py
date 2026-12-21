"""Engine-cache and connection reuse under fixed and rotating proxies.

The counters in ``session.stats`` describe the engine cache, not the wire. A
slot can be a cache hit while its TCP connection was closed, and a cache miss
can still reuse a connection if Chromium already had one for that proxy. These
tests therefore record both sides: ``builds/hits/evictions/live`` from the
facade and accepted connections from each local proxy.

The proxy answers the absolute-form request itself, so the target host never
has to resolve. It is deliberately not loopback: Chromium adds an implicit
bypass for loopback targets, which would make a proxy test silently go direct.
"""

import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import chrome_client


class _ProxyEchoHandler(BaseHTTPRequestHandler):
    """One HTTP/1.1 proxy listener that echoes the absolute request target."""

    protocol_version = "HTTP/1.1"

    def setup(self):
        self.server.connections += 1
        super().setup()

    def do_GET(self):
        self.server.seen.append(self.path)
        body = b"proxied:" + self.path.encode("latin-1")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class _ProxyServer(object):
    def __init__(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyEchoHandler)
        self.server.daemon_threads = True
        self.server.connections = 0
        self.server.seen = []
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]

    def reset(self):
        self.server.connections = 0
        self.server.seen = []

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class ProxyRotationTests(unittest.TestCase):
    """The pool is a cache of transports; the wire is measured separately."""

    @classmethod
    def setUpClass(cls):
        cls.proxies = [_ProxyServer() for _ in range(20)]
        cls.target = "http://proxy-target.test/hello"

    @classmethod
    def tearDownClass(cls):
        for proxy in cls.proxies:
            proxy.stop()

    def setUp(self):
        for proxy in self.proxies:
            proxy.reset()

    def test_a_fixed_binding_reuses_the_engine_and_the_connection(self):
        """Four serial requests: one build, three hits, one accepted socket."""
        with chrome_client.Session(proxy=self.proxies[0].url, max_engines=1,
                                   http_version="v1", trust_env=False) as session:
            for _ in range(4):
                response = session.get(self.target, timeout=10)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.text, "proxied:" + self.target)
            stats = session.stats

        self.assertEqual(stats["builds"], 1, stats)
        self.assertEqual(stats["hits"], 3, stats)
        self.assertEqual(stats["live"], 1, stats)
        self.assertEqual(self.proxies[0].server.connections, 1,
                         "an engine hit did not reuse the proxy connection")
        self.assertEqual(len(self.proxies[0].server.seen), 4)

    def test_a_pool_wider_than_the_cache_rebuilds_and_reconnects(self):
        """Four proxies, max_engines=1: every proxy is a fresh build and socket."""
        with chrome_client.Session(max_engines=1, http_version="v1",
                                   trust_env=False) as session:
            for proxy in self.proxies[:4]:
                response = session.get(
                    self.target, proxies={"http": proxy.url}, timeout=10)
                self.assertEqual(response.status_code, 200)
            stats = session.stats

        self.assertEqual(stats["builds"], 4, stats)
        self.assertEqual(stats["hits"], 0, stats)
        self.assertEqual(stats["evictions"], 3, stats)
        self.assertEqual(stats["live"], 1, stats)
        self.assertEqual([proxy.server.connections for proxy in self.proxies[:4]],
                         [1, 1, 1, 1])

    def test_a_pool_that_fits_the_cache_reuses_each_engine_and_socket(self):
        """Four proxies, two rounds, max_engines=4: four builds and four hits."""
        with chrome_client.Session(max_engines=4, http_version="v1",
                                   trust_env=False) as session:
            for _ in range(2):
                for proxy in self.proxies[:4]:
                    response = session.get(
                        self.target, proxies={"http": proxy.url}, timeout=10)
                    self.assertEqual(response.status_code, 200)
            stats = session.stats

        self.assertEqual(stats["builds"], 4, stats)
        self.assertEqual(stats["hits"], 4, stats)
        self.assertEqual(stats["evictions"], 0, stats)
        self.assertEqual(stats["live"], 4, stats)
        self.assertEqual([proxy.server.connections for proxy in self.proxies[:4]],
                         [1, 1, 1, 1],
                         "a hot working set did not keep one socket per proxy")
        self.assertEqual([len(proxy.server.seen) for proxy in self.proxies[:4]],
                         [2, 2, 2, 2])

    def test_the_default_budget_keeps_a_twenty_proxy_pool_warm(self):
        """The default covers the measured pool size without explicit tuning."""
        with chrome_client.Session(http_version="v1", trust_env=False) as session:
            for _ in range(2):
                for proxy in self.proxies:
                    response = session.get(
                        self.target, proxies={"http": proxy.url}, timeout=10)
                    self.assertEqual(response.status_code, 200)
            stats = session.stats

        self.assertEqual(stats["max_engines"], 20, stats)
        self.assertEqual(stats["builds"], 20, stats)
        self.assertEqual(stats["hits"], 20, stats)
        self.assertEqual(stats["evictions"], 0, stats)
        self.assertEqual([proxy.server.connections for proxy in self.proxies],
                         [1] * 20)


if __name__ == "__main__":
    unittest.main()
