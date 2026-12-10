#!/usr/bin/env python3
"""Side-by-side concurrency benchmark: ``chrome_client`` against ``cycronet``.

Both libraries are Chromium's network stack behind Python bindings, so the
interesting number is not raw throughput on loopback -- any HTTP/1.1 client is
fast there -- but what each binding costs per in-flight request and whether the
sync and async surfaces scale the same way.

Two scenarios are measured:

``local``
    A loopback ``ThreadingHTTPServer`` serving a 4 KB body. No DNS, no TLS, no
    wide area. This is the comparison that isolates the binding itself.

``remote``
    A real HTTPS endpoint over HTTP/2, so the TLS handshake, the h2 multiplexing
    and the fingerprint layer are on the clock. Latency here is dominated by the
    network, which is why it is reported separately instead of averaged in.

Each scenario is run twice per library: once with ``ThreadPoolExecutor`` (the
sync API called from N threads) and once with ``asyncio.gather`` bounded by a
semaphore (the async API). A warmup pass precedes every timed run, because the
first request through either library pays for engine construction and a trust
store scan.

``cycronet`` is optional. When the wheel is missing or does not import on this
interpreter the script records ``available: false`` with the reason and keeps
going: the project's own numbers must still be produced. Only ``chrome_client``
failures set a non-zero exit status.
"""

import argparse
import asyncio
import json
import platform
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

PAYLOAD = b"x" * 4096


# --------------------------------------------------------------------------- #
# Local server
# --------------------------------------------------------------------------- #
class _LocalServer(object):
    """Loopback HTTP/1.1 server; keep-alive so sockets are reused."""

    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.lock = threading.Lock()
        self.served = 0
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                nonce = self.headers.get("X-Nonce", "")
                with fixture.lock:
                    fixture.served += 1
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(PAYLOAD)))
                    self.send_header("X-Nonce", nonce)
                    self.end_headers()
                    self.wfile.write(PAYLOAD)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:%d/ok" % self.server.server_address[1]

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


# --------------------------------------------------------------------------- #
# Libraries
# --------------------------------------------------------------------------- #
class Adapter(object):
    """Wraps one binding behind the two call shapes the benchmark needs."""

    name = "?"
    available = False
    reason = ""

    def sync_factory(self):
        raise NotImplementedError

    def async_session(self, concurrency):
        raise NotImplementedError

    def check(self, response, nonce):
        """True when the response belongs to this request."""
        if response.status_code != 200:
            return False
        headers = getattr(response, "headers", None)
        try:
            return headers.get("X-Nonce") == nonce
        except Exception:  # noqa: BLE001 - some bindings return a list of pairs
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
        except Exception as error:  # noqa: BLE001 - reported as unavailable
            self.reason = "import failed: %r" % (error,)
            return
        self.mod = cycronet
        self.available = True
        self.version = getattr(cycronet, "__version__", "?")
        try:
            probe = self.sync_factory()  # smoke: the constructor may need system libs
            _close(probe)
        except Exception as error:  # noqa: BLE001
            self.available = False
            self.reason = "construction failed: %r" % (error,)
            return
        try:
            self._async_class = cycronet.AsyncCronetClient
        except AttributeError as error:
            self.available = False
            self.reason = "no AsyncCronetClient: %r" % (error,)

    def sync_factory(self):
        return self.mod.CronetClient(verify=False)

    def async_session(self, concurrency):
        return self._async_class(verify=False)


def _close(client):
    closer = getattr(client, "close", None)
    if callable(closer):
        try:
            closer()
        except Exception:  # noqa: BLE001 - teardown is best effort
            pass


# --------------------------------------------------------------------------- #
# Measurement
# --------------------------------------------------------------------------- #
def _percentile(sorted_values, fraction):
    if not sorted_values:
        return float("nan")
    index = int(len(sorted_values) * fraction)
    return sorted_values[min(index, len(sorted_values) - 1)]


def _summarise(name, latencies, errors, wall, requests):
    ordered = sorted(latencies)
    stats = {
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
    return stats


def bench_sync(adapter, url, requests, concurrency, timeout=30.0):
    """N requests from a pool of ``concurrency`` threads, one client object."""
    errors = {"count": 0, "sample": ""}

    def worker(nonce, client):
        started = time.perf_counter()
        try:
            response = client.get(url, headers={"X-Nonce": nonce}, timeout=timeout)
        except Exception as error:  # noqa: BLE001 - counted, sampled
            errors["count"] += 1
            if not errors["sample"]:
                errors["sample"] = "%s: %s" % (type(error).__name__, error)
            return None
        if not adapter.check(response, nonce):
            errors["count"] += 1
            if not errors["sample"]:
                errors["sample"] = "status=%s body mismatch" % response.status_code
            return None
        return time.perf_counter() - started

    for _ in range(8):  # warmup: engine + trust store
        try:
            warm = adapter.sync_factory()
            warm.get(url, timeout=timeout)
            _close(warm)
        except Exception:  # noqa: BLE001
            break

    client = adapter.sync_factory()
    latencies = []
    started = time.perf_counter()
    try:
        with ThreadPoolExecutor(concurrency) as pool:
            for value in pool.map(
                lambda n: worker("s%d" % n, client), range(requests), chunksize=1
            ):
                if value is not None:
                    latencies.append(value)
    finally:
        _close(client)
    wall = time.perf_counter() - started
    return _summarise(adapter.name, latencies, errors, wall, requests)


async def bench_async(adapter, url, requests, concurrency, timeout=30.0):
    """N coroutines, at most ``concurrency`` in flight, one session."""
    errors = {"count": 0, "sample": ""}
    latencies = []
    semaphore = asyncio.Semaphore(concurrency)

    async def worker(nonce, session):
        async with semaphore:
            started = time.perf_counter()
            try:
                response = await session.get(
                    url, headers={"X-Nonce": nonce}, timeout=timeout
                )
            except Exception as error:  # noqa: BLE001
                errors["count"] += 1
                if not errors["sample"]:
                    errors["sample"] = "%s: %s" % (type(error).__name__, error)
                return
            if not adapter.check(response, nonce):
                errors["count"] += 1
                if not errors["sample"]:
                    errors["sample"] = "status=%s body mismatch" % response.status_code
                return
            latencies.append(time.perf_counter() - started)

    session = adapter.async_session(concurrency)
    started = time.perf_counter()
    try:
        await asyncio.gather(*[worker("a%d" % n, session) for n in range(requests)])
    finally:
        closer = getattr(session, "aclose", None) or getattr(session, "close", None)
        if callable(closer):
            result = closer()
            if asyncio.iscoroutine(result):
                await result
    wall = time.perf_counter() - started
    return _summarise(adapter.name, latencies, errors, wall, requests)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def _run_scenario(label, url, adapters, requests, concurrency, timeout):
    rows = []
    for adapter in adapters:
        if not adapter.available:
            rows.append({"library": adapter.name, "mode": "skipped",
                         "scenario": label, "reason": adapter.reason})
            continue
        for mode in ("sync", "async"):
            try:
                if mode == "sync":
                    stats = bench_sync(adapter, url, requests, concurrency, timeout)
                else:
                    stats = asyncio.run(
                        bench_async(adapter, url, requests, concurrency, timeout)
                    )
            except Exception as error:  # noqa: BLE001 - one mode must not kill the run
                rows.append({
                    "library": adapter.name,
                    "mode": mode,
                    "scenario": label,
                    "error": "%s: %s" % (type(error).__name__, error),
                    "traceback": traceback.format_exc(limit=3),
                })
                continue
            stats["mode"] = mode
            stats["scenario"] = label
            stats["concurrency"] = concurrency
            rows.append(stats)
            print(
                "%-14s %-5s rps=%8.1f p50=%7.2fms p95=%7.2fms errors=%d"
                % (
                    adapter.name,
                    mode,
                    stats["rps"],
                    stats["p50_ms"],
                    stats["p95_ms"],
                    stats["errors"],
                ),
                flush=True,
            )
    return rows


def _markdown(rows, args):
    lines = [
        "| scenario | library | mode | concurrency | requests | ok | errors | wall (s) | rps | p50 (ms) | p95 (ms) | p99 (ms) |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        if row.get("mode") == "skipped":
            lines.append(
                "| %s | %s | skipped | - | - | - | - | - | - | - | - | - |"
                % (row.get("scenario", "local"), row["library"])
            )
            continue
        if "error" in row:
            lines.append(
                "| %s | %s | %s | - | - | - | - | - | - | - | - | - |"
                % (row.get("scenario", "local"), row["library"], row["mode"])
            )
            continue
        lines.append(
            "| %s | %s | %s | %d | %d | %d | %d | %.3f | %.1f | %.2f | %.2f | %.2f |"
            % (
                row["scenario"],
                row["library"],
                row["mode"],
                row["concurrency"],
                row["requests"],
                row["ok"],
                row["errors"],
                row["wall_s"],
                row["rps"],
                row["p50_ms"],
                row["p95_ms"],
                row["p99_ms"],
            )
        )
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=600)
    parser.add_argument("--concurrency", type=int, default=32)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--remote-url", default="https://tls.peet.ws/api/all")
    parser.add_argument("--remote-requests", type=int, default=120)
    parser.add_argument("--remote-concurrency", type=int, default=24)
    parser.add_argument("--skip-remote", action="store_true")
    parser.add_argument("--json-out")
    parser.add_argument("--markdown-out")
    args = parser.parse_args(argv)

    adapters = []
    try:
        adapters.append(ChromeClientAdapter())
    except Exception as error:  # noqa: BLE001 - the project itself failed to import
        print("chrome_client unavailable: %r" % (error,), file=sys.stderr)
        return 2
    adapters.append(CycronetAdapter())

    server = _LocalServer()
    rows = []
    try:
        print("local: %s (%d requests, %d in flight)" % (server.url, args.requests, args.concurrency))
        rows += _run_scenario("local", server.url, adapters, args.requests,
                              args.concurrency, args.timeout)
        if not args.skip_remote:
            print("remote: %s (%d requests, %d in flight)"
                  % (args.remote_url, args.remote_requests, args.remote_concurrency))
            rows += _run_scenario("remote", args.remote_url, adapters,
                                  args.remote_requests, args.remote_concurrency,
                                  args.timeout)
    finally:
        server.close()

    payload = {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "libraries": {
            adapter.name: {
                "available": adapter.available,
                "version": getattr(adapter, "version", "?"),
                "reason": adapter.reason,
                "core": getattr(adapter, "core", None),
            }
            for adapter in adapters
        },
        "rows": rows,
    }
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
    if args.markdown_out:
        with open(args.markdown_out, "w", encoding="utf-8") as handle:
            handle.write(_markdown(rows, args))

    print()
    print(_markdown(rows, args))

    project_errors = [
        row for row in rows
        if row.get("library") == "chrome_client" and row.get("errors")
    ]
    return 1 if project_errors else 0


if __name__ == "__main__":
    sys.exit(main())
