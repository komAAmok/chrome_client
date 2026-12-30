#!/usr/bin/env python3
"""Records a throughput/concurrency baseline for the Core plus Python binding.

Everything runs against a local HTTP server in a separate process, so the
fixture does not compete for the client's GIL. Point the loader at the Core under test:

    LD_LIBRARY_PATH=core/binaries/linux-x86_64 \
    PYTHONPATH=bindings/python \
        tools/bench-core-baseline.py --out docs/baseline-linux-x86_64.json

The `stalled_consumer_isolation` case is the one that matters for the
backpressure work: it stalls one streaming consumer past the 1 MiB queue
ceiling and then measures whether unrelated requests still complete.

The concurrency cases give every request a distinct URL. Chromium's HttpCache
serializes transactions that share one cache key, so hammering a single URL
measures that serialization rather than client concurrency: at concurrency 128
throughput scales with the number of distinct URLs (492 req/s with one, 1,604
with eight) and then plateaus. Keep the `n=` disambiguator, or the concurrency
numbers stop describing concurrency. `--single-url-concurrency` reproduces the
contention deliberately.

`--max-sockets-per-group` selects the Core per-origin socket ceiling (0 keeps
Chromium's default). `--core-shards` sets `MINICRONET_CORE_SHARDS` before the
first Engine is created; each Engine is then assigned to one Core IO shard.
Use `--engines` to create multiple Engine instances so a shard comparison has
work on more than one sequence.
"""

import argparse
import asyncio
import json
import multiprocessing
import os
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import chrome_client


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # A keep-alive response split across several small writes costs ~40 ms per
    # request from the delayed-ACK timer, which would swamp every client-side
    # number measured here. Disable Nagle and emit each small response as one
    # write so the benchmark measures the client stack.
    disable_nagle_algorithm = True

    def handle(self):
        try:
            super().handle()
        except ConnectionError:
            # A streaming probe can cancel while the server is reading again.
            pass

    def do_GET(self):
        parts = urlsplit(self.path)
        query = parse_qs(parts.query)
        if parts.path == "/stream":
            chunk = b"x" * int(query.get("size", ["65536"])[0])
            count = int(query.get("chunks", ["1024"])[0])
            self.send_response(200)
            self.send_header("Content-Length", str(len(chunk) * count))
            self.end_headers()
            try:
                for _ in range(count):
                    self.wfile.write(chunk)
            except ConnectionError:
                pass
            return
        payload = b"x" * int(query.get("size", ["1024"])[0])
        head = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Length: %d\r\n"
            "Content-Type: application/octet-stream\r\n"
            "\r\n" % len(payload)
        ).encode("ascii")
        try:
            self.wfile.write(head + payload)
        except ConnectionError:
            pass

    def log_message(self, *_args):
        pass


def serve_fixture(ready):
    class Server(ThreadingHTTPServer):
        request_queue_size = 128

    with Server(("127.0.0.1", 0), Handler) as server:
        with ready:
            ready.send(server.server_port)
        server.serve_forever()


@contextmanager
def fixture():
    # Spawn even on Linux: the server must not share a GIL or inherit a Core.
    ctx = multiprocessing.get_context("spawn")
    receive, send = ctx.Pipe(duplex=False)
    process = ctx.Process(target=serve_fixture, args=(send,))
    with receive, send:
        process.start()
        send.close()
        try:
            if not receive.poll(10):
                raise RuntimeError("benchmark fixture failed to start")
            yield "http://127.0.0.1:%d" % receive.recv()
        finally:
            process.terminate()
            process.join(5)
            if process.is_alive():
                process.kill()
                process.join()
            process.close()


def percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))
    return ordered[index]


def sync_sequential(url, count, max_sockets_per_group):
    latencies = []
    with chrome_client.Client(
            max_sockets_per_group=max_sockets_per_group) as client:
        client.get(url)  # warm the connection pool and TLS/HTTP state
        start = time.perf_counter()
        for _ in range(count):
            begin = time.perf_counter()
            response = client.get(url)
            assert response.status_code == 200, response.status_code
            latencies.append((time.perf_counter() - begin) * 1000.0)
        elapsed = time.perf_counter() - start
    return {
        "requests": count,
        "seconds": round(elapsed, 3),
        "requests_per_second": round(count / elapsed, 1),
        "latency_ms_p50": round(statistics.median(latencies), 2),
        "latency_ms_p95": round(percentile(latencies, 0.95), 2),
    }


def concurrent_requests(url, count, concurrency, share_cache_key=False, *,
                        asynchronous, max_sockets_per_group, engines,
                        verify=True, protocol=None):
    latencies = [0.0] * count
    expected = b"x" * 1024
    workers = min(concurrency, count)
    engine_count = min(engines, workers)

    def target(index):
        return url if share_cache_key else "%s&n=%d" % (url, index)

    def record(index, started, response):
        if response.status_code != 200 or response.content != expected:
            raise RuntimeError("unexpected benchmark response: %s, %d bytes"
                               % (response.status_code, len(response.content)))
        if protocol is not None and response.http_version != protocol:
            raise RuntimeError("expected %s, got %s" % (protocol, response.http_version))
        if protocol == "HTTP/2" and response.headers.get("X-Bench-Index") != str(index):
            raise RuntimeError("HTTP/2 response did not match its stream")
        latencies[index] = (time.perf_counter() - started) * 1000

    async def run_async():
        clients = []
        try:
            for _ in range(engine_count):
                client = chrome_client.AsyncSession(
                    trust_env=False, verify=verify,
                    max_sockets_per_group=max_sockets_per_group)
                await client.__aenter__()
                clients.append(client)
            for client in clients:
                await client.get(url)

            async def worker(worker_index):
                client = clients[worker_index % engine_count]
                for index in range(worker_index, count, workers):
                    started = time.perf_counter()
                    record(index, started, await client.get(target(index)))

            started, cpu = time.perf_counter(), time.process_time()
            await asyncio.gather(*(worker(i) for i in range(workers)))
            return time.perf_counter() - started, time.process_time() - cpu
        finally:
            for client in reversed(clients):
                await client.__aexit__(None, None, None)

    def run_sync():
        with ExitStack() as stack, \
                ThreadPoolExecutor(max_workers=workers) as pool:
            clients = [stack.enter_context(chrome_client.Session(
                trust_env=False, verify=verify,
                max_sockets_per_group=max_sockets_per_group))
                       for _ in range(engine_count)]
            for client in clients:
                client.get(url)

            def worker(worker_index):
                client = clients[worker_index % engine_count]
                for index in range(worker_index, count, workers):
                    started = time.perf_counter()
                    record(index, started, client.get(target(index)))

            started, cpu = time.perf_counter(), time.process_time()
            list(pool.map(worker, range(workers)))
            return time.perf_counter() - started, time.process_time() - cpu

    elapsed, cpu = asyncio.run(run_async()) if asynchronous else run_sync()
    return {
        "requests": count,
        "concurrency": workers,
        "engines": engine_count,
        "distinct_cache_keys": 1 if share_cache_key else count,
        "seconds": round(elapsed, 3),
        "requests_per_second": round(count / elapsed, 1),
        "cpu_ms_per_request": round(cpu * 1000 / count, 3),
        "latency_ms_p50": round(statistics.median(latencies), 2),
        "latency_ms_p99": round(percentile(latencies, 0.99), 2),
    }


def stream_throughput(url, chunk_size, max_sockets_per_group):
    with chrome_client.Client(
            max_sockets_per_group=max_sockets_per_group) as client:
        start = time.perf_counter()
        response = client.get(url, stream=True)
        total = 0
        try:
            for chunk in response.iter_content(chunk_size):
                total += len(chunk)
        finally:
            response.close()
        elapsed = time.perf_counter() - start
    return {
        "bytes": total,
        "seconds": round(elapsed, 3),
        "mib_per_second": round(total / elapsed / (1024 * 1024), 1),
        "read_chunk_bytes": chunk_size,
    }


def stalled_consumer_isolation(base_url, probes, timeout, max_sockets_per_group):
    """Stalls one streaming consumer and times unrelated requests.

    Reading a single chunk and then stopping leaves the Rust body queue above its
    1 MiB ceiling, so the Core callback thread blocks inside `on_body`. Requests
    on the same Engine and on a second Engine are then timed separately: a
    process-wide callback runner stalls both, a per-request runner stalls neither.
    """
    small = base_url + "/small?size=1024"
    stream = base_url + "/stream?chunks=1024&size=65536"
    result = {"probes": probes, "timeout_seconds": timeout}

    with chrome_client.Client(
            max_sockets_per_group=max_sockets_per_group) as stalled_client, \
            chrome_client.Client(
                max_sockets_per_group=max_sockets_per_group) as other_client:
        stalled = stalled_client.get(stream, stream=True)
        chunks = stalled.iter_content(65536)
        next(iter(chunks))  # take one chunk, then stop draining
        time.sleep(1.0)  # let the queue reach its ceiling

        for label, client in (("same_engine", stalled_client),
                              ("other_engine", other_client)):
            completed, failures, latencies = 0, 0, []
            for _ in range(probes):
                begin = time.perf_counter()
                try:
                    response = client.get(small, timeout=timeout)
                    assert response.status_code == 200, response.status_code
                    completed += 1
                except Exception:  # noqa: BLE001 - any failure is a stall signal
                    failures += 1
                latencies.append((time.perf_counter() - begin) * 1000.0)
            result[label] = {
                "completed": completed,
                "failed": failures,
                "latency_ms_p50": round(statistics.median(latencies), 2),
                "latency_ms_max": round(max(latencies), 2),
            }
        try:
            stalled.close()
        except Exception:  # noqa: BLE001 - close races with a blocked callback
            pass
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", help="write the JSON report to this path")
    parser.add_argument("--requests", type=int, default=200)
    parser.add_argument("--mode", choices=("both", "sync", "async"),
                        default="both",
                        help="concurrency mode(s) to measure; each invocation"
                             " can isolate one mode in its own process")
    parser.add_argument("--sync-levels", type=int, default=[8, 32], nargs="+")
    parser.add_argument("--async-levels", type=int, default=[32, 128], nargs="+")
    parser.add_argument("--stream-chunks", type=int, default=1024)
    parser.add_argument("--probes", type=int, default=20)
    parser.add_argument("--probe-timeout", type=float, default=5.0)
    parser.add_argument("--max-sockets-per-group", type=int, default=0,
                        help="per-origin Core socket cap; 0 keeps Chromium's default")
    parser.add_argument("--core-shards", type=int, default=1,
                        help="number of Core network shards (1..16)")
    parser.add_argument("--engines", type=int, default=1,
                        help="number of Engine instances used by concurrency cases")
    parser.add_argument("--skip-isolation", action="store_true")
    parser.add_argument("--concurrency-only", action="store_true",
                        help="skip sequential and stream cases; run only the"
                             " configured sync/async concurrency levels")
    parser.add_argument("--single-url-concurrency", action="store_true",
                        help="point every concurrent request at one URL to "
                             "measure HttpCache same-key serialization")
    args = parser.parse_args()
    if min(args.requests, *args.sync_levels, *args.async_levels) <= 0:
        parser.error("request counts and concurrency levels must be positive")
    if not 0 <= args.max_sockets_per_group <= 256:
        parser.error("--max-sockets-per-group must be 0 or in the range 1..256")
    if not 1 <= args.core_shards <= 16:
        parser.error("--core-shards must be in the range 1..16")
    if args.engines < 1:
        parser.error("--engines must be positive")
    # The Core reads this once, when its process-wide Runtime is first built.
    # chrome_client import is side-effect free with respect to Engine creation,
    # so setting it here keeps the benchmark self-contained and reproducible.
    os.environ["MINICRONET_CORE_SHARDS"] = str(args.core_shards)

    try:
        load_average = list(os.getloadavg())
    except (AttributeError, OSError):
        load_average = None
    report = {
        "native_module": chrome_client._python_impl._native.__name__,
        "python": sys.version.split()[0],
        "native_path": chrome_client._python_impl._native.__file__,
        "facade_path": chrome_client.__file__,
        "core_version": chrome_client.core_version(),
        "abi_version": chrome_client.abi_version(),
        "fixture_process": True,
        "core_shards": args.core_shards,
        "max_sockets_per_group": args.max_sockets_per_group,
        "engines": args.engines,
        "mode": args.mode,
        "machine": {
            "logical_cpus": os.cpu_count(),
            "load_average_1m_5m_15m": load_average,
            "affinity_cpus": (
                len(os.sched_getaffinity(0))
                if hasattr(os, "sched_getaffinity") else None),
        },
    }
    with fixture() as base_url:
        report["server"] = base_url
        small = base_url + "/small?size=1024"
        if not args.concurrency_only:
            report["sync_sequential_1kib"] = sync_sequential(
                small, args.requests, args.max_sockets_per_group)
        modes = (("sync", args.sync_levels), ("async", args.async_levels))
        if args.mode != "both":
            modes = tuple(item for item in modes if item[0] == args.mode)
        for mode, levels in modes:
            for level in levels:
                report["%s_concurrency_%d" % (mode, level)] = concurrent_requests(
                    small, args.requests, level, args.single_url_concurrency,
                    asynchronous=mode == "async",
                    max_sockets_per_group=args.max_sockets_per_group,
                    engines=args.engines)
        if not args.concurrency_only:
            report["stream_throughput_64mib"] = stream_throughput(
                base_url + "/stream?chunks=%d&size=65536" % args.stream_chunks,
                64 * 1024, args.max_sockets_per_group)
        if not args.skip_isolation:
            report["stalled_consumer_isolation"] = stalled_consumer_isolation(
                base_url, args.probes, args.probe_timeout,
                args.max_sockets_per_group)

    text = json.dumps(report, indent=2, sort_keys=True)
    print(text)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

