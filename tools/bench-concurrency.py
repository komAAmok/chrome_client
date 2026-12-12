#!/usr/bin/env python3
"""Side-by-side concurrency benchmark: ``chrome_client`` against ``cycronet``.

Both libraries are Chromium's network stack behind Python bindings, so the
interesting number is not throughput on loopback -- any HTTP/1.1 client is fast
there -- but what each binding costs per in-flight request and whether the sync
and async surfaces scale the same way.

Two scenarios:

``local``
    A loopback HTTP/1.1 fixture serving a 4 KB body. No DNS, no TLS, no wide
    area. This isolates the binding.

``remote``
    A real HTTPS endpoint over HTTP/2, so the handshake, the h2 multiplexing and
    the fingerprint layer are on the clock. Network latency dominates, which is
    why it is reported separately instead of averaged in.

Each scenario runs twice per library: ``ThreadPoolExecutor`` for the sync API and
``asyncio.gather`` bounded by a semaphore for the async one. A warmup pass
precedes every timed run, because the first request through either library pays
for engine construction and a trust store scan.

Two things this harness learned the hard way and now does on purpose:

*Every cell runs in its own process.* Loading ``cycronet`` and ``chrome_client``
into one interpreter and then opening a TLS connection kills the process: both
bundles carry Chromium's NSS state, and the second initialisation dies with
``crypto/nss_util.cc:146 FATAL`` (run 48485679780). Process isolation also means
a crash costs one cell instead of the whole table.

*The fixture is a raw socket server, not ``BaseHTTPRequestHandler``.* The stock
handler writes the status line, each header and the body as separate small
writes; on loopback that lands on delayed ACK and every response costs ~210 ms,
which made all four libraries measure an identical 147 rps. One ``sendall`` per
response removes the fixture as the bottleneck.

``cycronet`` is optional: when its wheel is missing or does not import, the cell
records ``available: false`` with the reason and the run continues. Only
``chrome_client`` failures set a non-zero exit status.

``--sweep 1,8,32,64,128`` replaces the single-point profiles with a local
scaling curve: one point says which library is faster, the curve says where each
one stops scaling.
"""

import argparse
import asyncio
import http.client
import json
import multiprocessing
import os
import platform
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

PAYLOAD = b"x" * 4096


# -----------------------------------------------------------------          #
# Local fixture
# --------------------------------------------------------------------------- #
class LocalServer(object):
    """Raw-socket HTTP/1.1 responder: one ``sendall`` per response.

    Keep-alive, so a client with N threads holds N sockets rather than
    reconnecting per request. The listener can be shared by several forked
    workers through ``SO_REUSEPORT`` -- one GIL caps a single Python process near
    3k responses/second, which is the same order as cycronet, so a single-process
    fixture would have been measuring itself.
    """

    def __init__(self, sock=None):
        self._stop = threading.Event()
        self.sock = sock or _make_listener()
        self.url = "http://127.0.0.1:%d/ok" % self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def _accept(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        buffer = b""
        head_prefix = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/octet-stream\r\n"
            b"Content-Length: " + str(len(PAYLOAD)).encode() + b"\r\n"
            b"X-Nonce: "
        )
        tail = b"\r\nConnection: keep-alive\r\n\r\n"
        try:
            while True:
                while b"\r\n\r\n" not in buffer:
                    chunk = conn.recv(16384)
                    if not chunk:
                        return
                    buffer += chunk
                head, buffer = buffer.split(b"\r\n\r\n", 1)
                lowered = head.lower()
                position = lowered.find(b"x-nonce:")
                nonce = b""
                if position >= 0:
                    end = lowered.find(b"\r\n", position)
                    if end < 0:
                        end = len(head)
                    nonce = head[position + 8:end].strip()
                conn.sendall(head_prefix + nonce + tail + PAYLOAD)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self.thread.join(timeout=3)


def _make_listener():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(512)
    sock.settimeout(0.5)
    return sock


def _accept_forever(sock):
    server = LocalServer(sock)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        server.close()

    @property
    def served(self):
        return sum(self._totals)

    def close(self):
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self.thread.join(timeout=3)


# --------------------------------------------------------------------------- #
# Libraries
# --------------------------------------------------------------------------- #
class Adapter(object):
    name = "?"
    available = False
    reason = ""
    #: Set to False when the binding rejects a ``headers`` keyword, in which
    #: case the nonce echo is dropped and only the status is checked.
    supports_headers = True
    #: Per-cell switch: only the loopback fixture echoes the nonce back.
    check_nonce = True

    def sync_factory(self):
        raise NotImplementedError

    def async_session(self, concurrency):
        raise NotImplementedError

    def kwargs(self, nonce):
        if not self.supports_headers:
            return {}
        return {"headers": {"X-Nonce": nonce}}

    def check(self, response, nonce):
        if response.status_code != 200:
            return False
        if not (self.check_nonce and self.supports_headers):
            # The remote endpoint does not echo a nonce; a 200 is all there is
            # to assert there.
            return True
        headers = getattr(response, "headers", None)
        try:
            return headers.get("X-Nonce") == nonce
        except Exception:  # noqa: BLE001 - header containers are not all dicts
            try:
                for key, value in headers:
                    if str(key).lower() == "x-nonce":
                        return value == nonce
            except Exception:  # noqa: BLE001
                return False
        return False


class ChromeClientAdapter(Adapter):
    name = "chrome_client"

    def __init__(self):
        import chrome_client

        self.mod = chrome_client
        self.available = True
        self.version = getattr(chrome_client, "__version__", "?")
        try:
            self.core = chrome_client.core_version()
        except Exception:  # noqa: BLE001 - informational only
            self.core = "?"

    def sync_factory(self):
        return self.mod.Session()

    def async_session(self, concurrency):
        return self.mod.AsyncSession(max_clients=concurrency)


class CycronetAdapter(Adapter):
    name = "cycronet"

    def __init__(self):
        try:
            import cycronet
        except Exception as error:  # noqa: BLE001
            self.reason = "import failed: %r" % (error,)
            return
        self.mod = cycronet
        self.version = getattr(cycronet, "__version__", "?")
        try:
            probe = self.sync_factory()
            _close(probe)
        except Exception as error:  # noqa: BLE001
            self.reason = "construction failed: %r" % (error,)
            return
        if not hasattr(cycronet, "AsyncCronetClient"):
            self.reason = "no AsyncCronetClient"
            return
        self.available = True

    def sync_factory(self):
        return self.mod.CronetClient(verify=False)

    def async_session(self, concurrency):
        return self.mod.AsyncCronetClient(verify=False)


def _close(client):
    closer = getattr(client, "close", None)
    if callable(closer):
        try:
            closer()
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass


def _adapter(name):
    if name == "chrome_client":
        return ChromeClientAdapter()
    if name == "cycronet":
        return CycronetAdapter()
    raise SystemExit("unknown library %r" % (name,))


# --------------------------------------------------------------------------- #
# Measurement
# --------------------------------------------------------------------------- #
def _percentile(ordered, fraction):
    if not ordered:
        return float("nan")
    return ordered[min(int(len(ordered) * fraction), len(ordered) - 1)]


def _summarise(name, latencies, errors, wall, requests):
    ordered = sorted(latencies)
    return {
        "library": name,
        "requests": requests,
        "ok": len(latencies),
        "errors": errors["count"],
        "error_sample": errors["sample"],
        "wall_s": round(wall, 3),
        "rps": round(requests / wall, 1) if wall > 0 else 0.0,
        "p50_ms": round(_percentile(ordered, 0.50) * 1000, 2),
        "p95_ms": round(_percentile(ordered, 0.95) * 1000, 2),
        "p99_ms": round(_percentile(ordered, 0.99) * 1000, 2),
    }


def bench_sync(adapter, url, requests, concurrency, timeout=30.0):
    errors = {"count": 0, "sample": ""}

    def worker(nonce, client):
        started = time.perf_counter()
        try:
            response = client.get(url, timeout=timeout, **adapter.kwargs(nonce))
        except Exception as error:  # noqa: BLE001 - counted and sampled
            errors["count"] += 1
            if not errors["sample"]:
                errors["sample"] = "%s: %s" % (type(error).__name__, error)
            return None
        if not adapter.check(response, nonce):
            errors["count"] += 1
            if not errors["sample"]:
                errors["sample"] = "status=%s" % response.status_code
            return None
        return time.perf_counter() - started

    for attempt in range(8):  # warmup: engine + trust store
        try:
            warm = adapter.sync_factory()
            try:
                warm.get(url, timeout=timeout, **adapter.kwargs("w%d" % attempt))
            except TypeError as error:
                if "headers" in str(error):
                    adapter.supports_headers = False
            _close(warm)
        except Exception:  # noqa: BLE001
            break

    client = adapter.sync_factory()
    latencies = []
    started = time.perf_counter()
    try:
        with ThreadPoolExecutor(concurrency) as pool:
            for value in pool.map(lambda n: worker("s%d" % n, client), range(requests)):
                if value is not None:
                    latencies.append(value)
    finally:
        _close(client)
    return _summarise(adapter.name, latencies, errors,
                      time.perf_counter() - started, requests)


async def bench_async(adapter, url, requests, concurrency, timeout=30.0):
    errors = {"count": 0, "sample": ""}
    latencies = []
    semaphore = asyncio.Semaphore(concurrency)

    async def worker(nonce, session):
        async with semaphore:
            started = time.perf_counter()
            try:
                response = await session.get(url, timeout=timeout, **adapter.kwargs(nonce))
            except Exception as error:  # noqa: BLE001
                errors["count"] += 1
                if not errors["sample"]:
                    errors["sample"] = "%s: %s" % (type(error).__name__, error)
                return
            if not adapter.check(response, nonce):
                errors["count"] += 1
                if not errors["sample"]:
                    errors["sample"] = "status=%s" % response.status_code
                return
            latencies.append(time.perf_counter() - started)

    session = adapter.async_session(concurrency)
    # Probe once: a binding that rejects ``headers`` would otherwise score every
    # request in the timed loop as a failure.
    try:
        await session.get(url, timeout=timeout, **adapter.kwargs("probe"))
    except TypeError as error:
        if "headers" in str(error):
            adapter.supports_headers = False
    except Exception:  # noqa: BLE001 - a real failure shows up in the loop
        pass
    started = time.perf_counter()
    try:
        await asyncio.gather(*[worker("a%d" % n, session) for n in range(requests)])
    finally:
        closer = getattr(session, "aclose", None) or getattr(session, "close", None)
        if callable(closer):
            result = closer()
            if asyncio.iscoroutine(result):
                await result
    return _summarise(adapter.name, latencies, errors,
                      time.perf_counter() - started, requests)


# --------------------------------------------------------------------------- #
# Fixture calibration
# --------------------------------------------------------------------------- #
def bench_http_client(url, requests, concurrency, timeout=30.0):
    """How fast the fixture answers stdlib ``http.client``.

    This is the ceiling every client number is read against: a library that
    matches it is fixture-bound, not client-bound.
    """
    parsed = urllib.parse.urlsplit(url)
    local = threading.local()
    errors = {"count": 0, "sample": ""}
    latencies = []

    def connection():
        conn = getattr(local, "connection", None)
        if conn is None:
            conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
            local.connection = conn
        return conn

    def worker(nonce):
        started = time.perf_counter()
        try:
            conn = connection()
            conn.request("GET", parsed.path, headers={"X-Nonce": "c%d" % nonce})
            response = conn.getresponse()
            response.read()
        except Exception as error:  # noqa: BLE001
            errors["count"] += 1
            if not errors["sample"]:
                errors["sample"] = "%s: %s" % (type(error).__name__, error)
            local.connection = None
            return
        if response.status != 200 or response.getheader("X-Nonce") != "c%d" % nonce:
            errors["count"] += 1
            if not errors["sample"]:
                errors["sample"] = "status=%s nonce=%s" % (
                    response.status, response.getheader("X-Nonce"))
            return
        latencies.append(time.perf_counter() - started)

    started = time.perf_counter()
    with ThreadPoolExecutor(concurrency) as pool:
        list(pool.map(worker, range(requests)))
    return _summarise("fixture", latencies, errors, time.perf_counter() - started, requests)



def run_cell(library, scenario, mode, url, requests, concurrency, timeout, check_nonce):
    adapter = _adapter(library)
    if not adapter.available:
        return {"library": library, "available": False, "reason": adapter.reason}
    adapter.check_nonce = check_nonce
    if mode == "sync":
        stats = bench_sync(adapter, url, requests, concurrency, timeout)
    else:
        stats = asyncio.run(bench_async(adapter, url, requests, concurrency, timeout))
    stats["available"] = True
    stats["nonce_check"] = check_nonce and adapter.supports_headers
    return stats


def _serve_main(workers):
    """Server process: print the URL, then serve until the parent kills us."""
    sock = _make_listener()
    url = "http://127.0.0.1:%d/ok" % sock.getsockname()[1]
    if workers > 1 and os.name == "posix":
        children = []
        for _ in range(workers):
            child = multiprocessing.Process(target=_accept_forever, args=(sock,))
            child.daemon = True
            child.start()
            children.append(child)
        # The parent is stopped with SIGTERM. Without this handler it dies
        # without unwinding, and the forked workers would keep the port and the
        # CPU for the rest of the job.
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        print(json.dumps({"url": url, "workers": workers}), flush=True)
        try:
            for child in children:
                child.join()
        except KeyboardInterrupt:
            pass
        finally:
            for child in children:
                child.terminate()
        return
    server = LocalServer(sock)
    print(json.dumps({"url": server.url, "workers": 1}), flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        server.close()


def _cell_main(argv):
    library, scenario, mode, out_path = argv[0], argv[1], argv[2], argv[3]
    requests, concurrency, timeout = int(argv[4]), int(argv[5]), float(argv[6])
    url = argv[7]
    check_nonce = argv[8] == "1"
    result = run_cell(library, scenario, mode, url, requests, concurrency, timeout, check_nonce)
    result["scenario"] = scenario
    result["mode"] = mode
    result["concurrency"] = concurrency
    with open(out_path, "w", encoding="utf-8") as handle:
        json.dump(result, handle)
    return 0


def _spawn_calibration(url, requests, concurrency):
    out_path = tempfile.mktemp(suffix=".json")
    command = [sys.executable, os.path.abspath(__file__), "--calibrate", url, out_path,
               str(requests), str(concurrency)]
    try:
        completed = subprocess.run(command, capture_output=True, text=True,
                                   timeout=240, env=os.environ.copy())
    except subprocess.TimeoutExpired:
        # A hung calibration used to escape as a traceback and take the whole
        # table with it.  It is one cell: it gets one error row, and the table
        # still gets written.
        return {"library": "fixture", "scenario": "fixture", "mode": "http.client",
                "concurrency": concurrency, "error": "calibration timed out after 240s"}
    if completed.returncode != 0 or not os.path.exists(out_path):
        return {"library": "fixture", "scenario": "fixture", "mode": "http.client",
                "concurrency": concurrency,
                "error": "exit %d" % completed.returncode,
                "stderr_tail": "\n".join((completed.stderr or "").strip().splitlines()[-6:])}
    with open(out_path, encoding="utf-8") as handle:
        result = json.load(handle)
    os.unlink(out_path)
    result["scenario"] = "fixture"
    result["mode"] = "http.client"
    result["concurrency"] = concurrency
    return result


def _spawn(library, scenario, mode, args, url, timeout_s, requests=None, concurrency=None):
    out_path = tempfile.mktemp(suffix=".json")
    if requests is None:
        requests = args.requests if scenario == "local" else args.remote_requests
    if concurrency is None:
        concurrency = args.concurrency if scenario == "local" else args.remote_concurrency
    command = [
        sys.executable, os.path.abspath(__file__), "--cell",
        library, scenario, mode, out_path,
        str(requests), str(concurrency), str(args.timeout), url,
        "1" if scenario == "local" else "0",
    ]
    started = time.time()
    try:
        completed = subprocess.run(command, capture_output=True, text=True,
                                   timeout=timeout_s, env=os.environ.copy())
    except subprocess.TimeoutExpired:
        return {"library": library, "scenario": scenario, "mode": mode,
                "error": "cell timed out after %ds" % timeout_s,
                "stderr_tail": ""}
    if completed.returncode != 0 or not os.path.exists(out_path):
        tail = "\n".join((completed.stderr or "").strip().splitlines()[-8:])
        return {
            "library": library,
            "scenario": scenario,
            "mode": mode,
            "error": "exit %d after %.1fs" % (completed.returncode, time.time() - started),
            "stderr_tail": tail,
        }
    with open(out_path, encoding="utf-8") as handle:
        result = json.load(handle)
    os.unlink(out_path)
    result["scenario"] = scenario
    result["mode"] = mode
    result["concurrency"] = concurrency
    return result


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #
HEADER = ("| scenario | library | mode | inflight | requests | ok | errors | "
          "wall (s) | rps | p50 (ms) | p95 (ms) | p99 (ms) |")
RULE = "| " + " | ".join(["---"] * 12) + " |"


def markdown(rows):
    lines = [HEADER, RULE]
    for row in rows:
        label = "%s/%s" % (row.get("scenario", "?"), row.get("mode", "?"))
        if row.get("available") is False:
            lines.append("| %s | %s | n/a | - | - | - | - | - | - | - | - | - |"
                         % (row.get("scenario", "?"), row["library"]))
            continue
        if "error" in row:
            lines.append("| %s | %s | %s | %d | - | - | - | - | - | - | - | - |"
                         % (row.get("scenario", "?"), row["library"], row.get("mode", "?"),
                            row.get("concurrency") or 0))
            continue
        lines.append(
            "| %s | %s | %s | %d | %d | %d | %d | %.3f | %.1f | %.2f | %.2f | %.2f |"
            % (row["scenario"], row["library"], row["mode"], row["concurrency"],
               row["requests"], row["ok"], row["errors"], row["wall_s"], row["rps"],
               row["p50_ms"], row["p95_ms"], row["p99_ms"])
        )
    return "\n".join(lines) + "\n"


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == "--cell":
        return _cell_main(argv[1:])
    if argv and argv[0] == "--serve":
        _serve_main(int(argv[1]) if len(argv) > 1 else 1)
        return 0
    if argv and argv[0] == "--calibrate":
        result = bench_http_client(argv[1], int(argv[3]), int(argv[4]))
        with open(argv[2], "w", encoding="utf-8") as handle:
            json.dump(result, handle)
        return 0

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=600)
    parser.add_argument("--concurrency", type=int, default=32)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--remote-url", default="https://tls.peet.ws/api/all")
    parser.add_argument("--remote-requests", type=int, default=120)
    parser.add_argument("--remote-concurrency", type=int, default=24)
    parser.add_argument("--skip-remote", action="store_true")
    parser.add_argument("--only", default="", help="comma-separated libraries to run")
    parser.add_argument("--sweep", default="",
                        help="comma-separated in-flight values: local scaling curve instead "
                             "of the single-point profiles")
    parser.add_argument("--fixture-workers", type=int, default=4,
                        help="forked fixture processes sharing the listener (posix only)")
    parser.add_argument("--no-calibrate", action="store_true",
                        help="skip the http.client ceiling measurement")
    parser.add_argument("--json-out")
    parser.add_argument("--markdown-out")
    args = parser.parse_args(argv)

    if args.only:
        libraries = [name.strip() for name in args.only.split(",") if name.strip()]
    else:
        libraries = ["chrome_client", "cycronet"]
    concurrencies = [int(value) for value in args.sweep.split(",") if value.strip()]
    if concurrencies and args.requests < 1:
        parser.error("--requests must be positive")

    rows = []
    server_proc = None
    local_url = ""
    try:
        scenarios = ["local"] if concurrencies else (
            ["local"] + ([] if args.skip_remote else ["remote"]))
        if "local" in scenarios:
            # The fixture runs in its own process. In-process it competed with
            # the client for the GIL and capped every library at ~3.4k rps,
            # which is the fixture's ceiling, not the client's.
            server_proc = subprocess.Popen(
                [sys.executable, os.path.abspath(__file__), "--serve",
                 str(args.fixture_workers)],
                stdout=subprocess.PIPE, text=True, env=os.environ.copy(),
            )
            local_url = json.loads(server_proc.stdout.readline())["url"]
            print("fixture: %s" % local_url, flush=True)
            if not args.no_calibrate:
                ceiling = _spawn_calibration(local_url, args.requests, args.concurrency)
                rows.append(ceiling)
                if "error" in ceiling:
                    print("  ceiling measurement failed: %s" % ceiling["error"], flush=True)
                else:
                    print("  ceiling (http.client, %d in flight): rps=%.1f p50=%.2fms"
                          % (args.concurrency, ceiling["rps"], ceiling["p50_ms"]), flush=True)

        for scenario in scenarios:
            url = local_url if scenario == "local" else args.remote_url
            for library in libraries:
                for mode in ("sync", "async"):
                    points = concurrencies or [None]
                    for point in points:
                        print("running %s / %s / %s%s ..."
                              % (library, scenario, mode,
                                 "" if point is None else " @ %d" % point), flush=True)
                        row = _spawn(library, scenario, mode, args, url, timeout_s=240,
                                     concurrency=point)
                        rows.append(row)
                        if "error" in row:
                            print("  FAILED: %s" % row["error"], flush=True)
                            if row.get("stderr_tail"):
                                print("  stderr: %s" % row["stderr_tail"].replace("\n", " | "),
                                      flush=True)
                        elif row.get("available") is False:
                            print("  unavailable: %s" % row.get("reason"), flush=True)
                        else:
                            print("  rps=%.1f p50=%.2fms p95=%.2fms errors=%d"
                                  % (row["rps"], row["p50_ms"], row["p95_ms"], row["errors"]),
                                  flush=True)
    finally:
        if server_proc is not None:
            server_proc.terminate()
            try:
                server_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server_proc.kill()

    payload = {
        "python": platform.python_version(),
        "platform": platform.platform(),
        # ``platform.machine()`` alone is the CPU architecture -- identical on
        # every runner of that architecture, so base and head measured hours
        # apart on different machines compared as "the same".  The node name is
        # what lets the comparison refuse that.
        "machine": "%s/%s" % (platform.node() or "?", platform.machine()),
        "profile": {"requests": args.requests, "concurrency": args.concurrency},
        "rows": rows,
    }
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
    if args.markdown_out:
        with open(args.markdown_out, "w", encoding="utf-8") as handle:
            handle.write(markdown(rows))

    print()
    print(markdown(rows))

    failures = [row for row in rows
                if row.get("library") == "chrome_client" and "error" in row]
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
