#!/usr/bin/env python3
"""Compare body handoff costs against an optional saved native extension.

The fixture runs in another process and every request has a distinct URL.
Responses are checked byte for byte, with a ten-second request deadline.
Use --native to select a saved baseline extension, or omit it for the current
build. --legacy selects the cp36 build. Output includes all samples and medians;
CPU time covers the client process, including response validation.
"""

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
import importlib
import importlib.util
import json
import pathlib
import statistics
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "bindings/python"), str(ROOT / "tools")]


def load_native(path, legacy):
    name = "chrome_client_native36" if legacy else "chrome_client_native"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load native extension: %s" % path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.modules["chrome_client_native"] = module
    sys.modules[name] = module


def run(base, count, size, concurrency, asynchronous, stream, take):
    import chrome_client

    workers = min(count, concurrency)
    expected = b"x" * size

    def url(index):
        return "%s/small?size=%d&n=%d" % (base, size, index)

    def check(response, body):
        if response.status_code != 200 or body != expected:
            raise RuntimeError("unexpected response status or body")

    async def async_run():
        async with chrome_client.AsyncSession(
                trust_env=False, take_body_buffers=take) as client:
            await client.get(url(-1), timeout=10)

            async def worker(index):
                for number in range(index, count, workers):
                    response = await client.get(url(number), stream=stream, timeout=10)
                    if stream:
                        chunks = [chunk async for chunk in response.aiter_content(None)]
                        body = b"".join(chunks)
                    else:
                        body = response.content
                    check(response, body)

            start, cpu = time.perf_counter(), time.process_time()
            await asyncio.gather(*(worker(index) for index in range(workers)))
            return time.perf_counter() - start, time.process_time() - cpu

    def sync_run():
        with chrome_client.Session(trust_env=False, take_body_buffers=take) as client, \
                ThreadPoolExecutor(max_workers=workers) as pool:
            client.get(url(-1), timeout=10)

            def worker(index):
                for number in range(index, count, workers):
                    response = client.get(url(number), stream=stream, timeout=10)
                    body = (b"".join(response.iter_content(None)) if stream
                            else response.content)
                    check(response, body)

            start, cpu = time.perf_counter(), time.process_time()
            list(pool.map(worker, range(workers)))
            return time.perf_counter() - start, time.process_time() - cpu

    elapsed, cpu = asyncio.run(async_run()) if asynchronous else sync_run()
    return {
        "rps": count / elapsed,
        "mib_s": count * size / 1048576 / elapsed,
        "cpu_ms": cpu * 1000 / count,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--native", help="saved native extension to load")
    parser.add_argument("--legacy", action="store_true")
    parser.add_argument("--out", required=True)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--cell", action="append", help="named cell (repeatable)")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    if args.native:
        load_native(args.native, args.legacy)
    elif args.legacy:
        directory = ROOT / "bindings/python36/target/release"
        candidates = [directory / name for name in (
            "libchrome_client_native36.so", "chrome_client_native36.so",
            "chrome_client_native36.pyd", "libchrome_client_native36.dylib")]
        path = next((path for path in candidates if path.is_file()), None)
        if path is None:
            parser.error("no legacy build found; pass --native or build it first")
        load_native(path, True)
    harness = importlib.import_module("bench-core-baseline")
    # name, requests, body bytes, concurrency, async, stream, take Core buffers
    cells = [
        ("sync-small", 512, 1024, 64, False, False, False),
        ("async-small", 512, 1024, 64, True, False, False),
        ("sync-large", 64, 2097152, 8, False, False, False),
        ("async-large", 64, 2097152, 8, True, False, False),
        ("async-taken", 64, 2097152, 8, True, False, True),
        ("sync-stream", 64, 2097152, 8, False, True, False),
        ("async-stream-taken", 64, 2097152, 8, True, True, True),
    ]
    if args.cell:
        unknown = set(args.cell) - {cell[0] for cell in cells}
        if unknown:
            parser.error("unknown cells: %s" % ", ".join(sorted(unknown)))
        cells = [cell for cell in cells if cell[0] in args.cell]
    report = {}
    with harness.fixture() as base:
        for name, count, size, concurrency, asynchronous, stream, take in cells:
            samples = [run(base, count, size, concurrency, asynchronous, stream, take)
                       for _ in range(args.repeats)]
            median = {key: statistics.median(sample[key] for sample in samples)
                      for key in samples[0]}
            report[name] = {
                "requests": count, "body_bytes": size, "concurrency": concurrency,
                "asynchronous": asynchronous, "stream": stream,
                "take_body_buffers": take, "samples": samples, "median": median,
            }
            print(name, json.dumps(median), flush=True)
    pathlib.Path(args.out).write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
