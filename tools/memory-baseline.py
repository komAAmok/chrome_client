#!/usr/bin/env python3
"""Measure total memory for concurrent large responses, non-streaming vs streaming.

The per-response knob is not a process budget: four 8 MiB bodies at
``max_response_bytes = 9 MiB`` all succeed and occupy about 32 MiB of body
storage.  This harness measures what that costs in RSS and CPU, with one
server process and one client process so the server's buffers are not counted
in the client's number.

Examples::

    python tools/memory-baseline.py --mode nonstream --concurrency 4
    python tools/memory-baseline.py --mode stream --concurrency 8 --take
    python tools/memory-baseline.py --mode nonstream --concurrency 4 --runs 3

The server is this same file launched with ``--server``; it prints its port on
stdout, and the parent uses it for the measured child.  Each invocation is one
fresh client process, which is what makes RSS growth comparable across runs.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import resource
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

CHUNK = 64 * 1024
DEFAULT_SIZE = 8 * 1024 * 1024
DEFAULT_CONCURRENCY = 4


class BodyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
        parsed = urlsplit(self.path)
        if parsed.path != "/big":
            self.send_error(404)
            return
        try:
            size = int(parse_qs(parsed.query).get("size", [DEFAULT_SIZE])[0])
        except ValueError:
            self.send_error(400)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        sent = 0
        try:
            while sent < size:
                block = b"x" * min(CHUNK, size - sent)
                self.wfile.write(block)
                self.wfile.flush()
                sent += len(block)
                # Slow enough that the reader is exercised, fast enough that
                # the measurement is about buffers rather than the wall clock.
                time.sleep(0.0005)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *_args):
        pass


def serve():
    server = ThreadingHTTPServer(("127.0.0.1", 0), BodyHandler)
    server.daemon_threads = True
    print("PORT=%d" % server.server_address[1], flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def rss_kib():
    try:
        with open("/proc/self/status", "r", encoding="ascii") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except OSError:
        return 0
    return 0


class RssSampler(object):
    """Samples VmRSS while requests run, so a short peak is not missed."""

    def __init__(self, interval=0.002):
        self.interval = interval
        self.peak = rss_kib()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self._stop.wait(self.interval):
            self.peak = max(self.peak, rss_kib())

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=2.0)
        return self.peak


async def run_client(base, args):
    import chrome_client

    timeout = 120
    urls = ["%s/big?size=%d&n=%d" % (base, args.size, index)
            for index in range(args.concurrency)]
    expected = hashlib.sha256(b"x" * args.size).hexdigest()
    latencies = []
    totals = []

    async def one(url):
        begin = time.perf_counter()
        response = await session.get(url, timeout=timeout,
                                     stream=args.mode == "stream")
        digest = hashlib.sha256()
        total = 0
        if args.mode == "stream":
            async for chunk in response.aiter_content(CHUNK):
                total += len(chunk)
                digest.update(chunk)
            await response.aclose()
        else:
            body = response.content
            total = len(body)
            digest.update(body)
        latencies.append((time.perf_counter() - begin) * 1000.0)
        totals.append((total, digest.hexdigest()))
        return total

    session = chrome_client.AsyncSession(
        max_clients=args.concurrency,
        max_active_streams=args.concurrency,
        max_sockets_per_group=max(8, args.concurrency),
        max_response_bytes=args.size + 1024 * 1024,
        http_version="v1", take_body_buffers=args.take, trust_env=False)
    async with session:
        begin = time.perf_counter()
        usage0 = resource.getrusage(resource.RUSAGE_SELF)
        await asyncio.gather(*[one(url) for url in urls])
        elapsed = time.perf_counter() - begin
        usage1 = resource.getrusage(resource.RUSAGE_SELF)

    cpu = (usage1.ru_utime + usage1.ru_stime) - (usage0.ru_utime + usage0.ru_stime)
    latencies.sort()
    def percentile(values, p):
        if not values:
            return None
        return round(values[min(len(values) - 1,
                                int(round((len(values) - 1) * p / 100.0)))], 3)
    ok = all(total == args.size and digest == expected
             for total, digest in totals)
    return {
        "mode": args.mode,
        "take_body_buffers": args.take,
        "concurrency": args.concurrency,
        "requests": len(totals),
        "size": args.size,
        "elapsed_s": round(elapsed, 3),
        "cpu_s": round(cpu, 3),
        "cpu_ms_per_mib": round(cpu * 1000.0 / (args.size * len(totals) / (1024.0 * 1024.0)), 3),
        "latency_p50_ms": percentile(latencies, 50),
        "latency_p99_ms": percentile(latencies, 99),
        "checksum": totals[0][1] if totals else None,
        "ok": ok,
    }


def run_parent(args):
    script = os.path.abspath(__file__)
    server = subprocess.Popen(
        [sys.executable, script, "--server"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        line = server.stdout.readline().strip()
        if not line.startswith("PORT="):
            raise RuntimeError("server did not report a port: %r" % line)
        base = "http://127.0.0.1:%s" % line.split("=", 1)[1]
        for _ in range(args.runs):
            command = [
                sys.executable, script, "--client", "--base", base,
                "--mode", args.mode, "--concurrency", str(args.concurrency),
                "--size", str(args.size),
            ]
            if args.take:
                command.append("--take")
            child = subprocess.run(command, capture_output=True, text=True)
            if child.returncode != 0:
                raise RuntimeError("client failed: %s" % (child.stderr or child.stdout))
            print(child.stdout.strip(), flush=True)
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()


def client_main(args):
    args.rss_start = rss_kib()
    sampler = RssSampler().start()
    try:
        result = asyncio.run(run_client(args.base, args))
    finally:
        peak = sampler.stop()
    result["rss_start_kib"] = args.rss_start
    result["rss_peak_kib"] = peak
    result["rss_growth_kib"] = peak - args.rss_start
    result["maxrss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    print(json.dumps(result, sort_keys=True), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", action="store_true",
                        help=argparse.SUPPRESS)
    parser.add_argument("--client", action="store_true",
                        help=argparse.SUPPRESS)
    parser.add_argument("--base", help=argparse.SUPPRESS)
    parser.add_argument("--mode", choices=("nonstream", "stream"),
                        default="nonstream")
    parser.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    parser.add_argument("--size", type=int, default=DEFAULT_SIZE)
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--take", action="store_true",
                        help="set take_body_buffers=True on the session")
    args = parser.parse_args(argv)
    if args.server:
        serve()
        return 0
    if args.client:
        if not args.base:
            parser.error("--client requires --base")
        client_main(args)
        return 0
    if args.concurrency < 1 or args.size < 1 or args.runs < 1:
        parser.error("concurrency, size and runs must be positive")
    run_parent(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
