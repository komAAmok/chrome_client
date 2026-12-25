#!/usr/bin/env python3
"""Measure fixed HTTP uploads and timed WebSocket echoes on warm connections.

Run with PYTHONPATH pointing at the facade under test. Both loopback servers
run in a separate process. Report only client CPU and Python reader threads.
"""

import argparse
import asyncio
import json
import multiprocessing
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import chrome_client


def serve(ready, upload):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bindings/python/tests'))
    from test_stability import WebSocketEchoServer

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        disable_nagle_algorithm = True

        def do_POST(self):
            if self.rfile.read(int(self.headers['Content-Length'])) != upload:
                self.send_error(400)
                return
            self.wfile.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok')

    class Server(ThreadingHTTPServer):
        request_queue_size = 128

    echoes = WebSocketEchoServer()
    with Server(('127.0.0.1', 0), Handler) as server:
        with ready:
            ready.send(('http://127.0.0.1:%d/' % server.server_port, echoes.url))
        server.serve_forever()


@contextmanager
def fixture(upload):
    ctx = multiprocessing.get_context('spawn')
    receive, send = ctx.Pipe(duplex=False)
    process = ctx.Process(target=serve, args=(send, upload))
    with receive, send:
        process.start()
        send.close()
        try:
            if not receive.poll(10):
                raise RuntimeError('loopback servers failed to start')
            yield receive.recv()
        finally:
            process.terminate()
            process.join()
            process.close()


def check(data, expected):
    if data != expected:
        raise RuntimeError('unexpected response payload')


def result(start, cpu, operations, payload):
    elapsed = time.perf_counter() - start
    return dict(operations=operations, payload_bytes=len(payload),
                ops_per_second=round(operations / elapsed, 1),
                cpu_us_per_op=round(1e6 * (time.process_time() - cpu) / operations, 2),
                reader_threads=sum(t.name == 'chrome-client-websocket'
                                   for t in threading.enumerate()))


def sync_run(url, payload, workers, rounds, ws):
    with ExitStack() as stack:
        session = stack.enter_context(chrome_client.Session(trust_env=False, timeout=10))
        clients = [stack.enter_context(session.websocket(url)) if ws else session
                   for _ in range(workers)]
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=workers))

        def worker(client, n):
            for _ in range(n):
                if ws:
                    client.send(payload)
                    check(client.recv(timeout=5), payload)
                else:
                    check(client.post(url, data=payload).content, b'ok')

        list(pool.map(worker, clients, [1] * workers))
        start, cpu = time.perf_counter(), time.process_time()
        list(pool.map(worker, clients, [rounds] * workers))
        return result(start, cpu, workers * rounds, payload)


async def async_run(url, payload, workers, rounds, ws):
    async with AsyncExitStack() as stack:
        session = await stack.enter_async_context(
            chrome_client.AsyncSession(trust_env=False, timeout=10))
        clients = [await stack.enter_async_context(session.websocket(url)) if ws else session
                   for _ in range(workers)]

        async def worker(client, n):
            for _ in range(n):
                if ws:
                    await client.send(payload)
                    check(await client.recv(), payload)
                else:
                    check((await client.post(url, data=payload)).content, b'ok')

        await asyncio.gather(*(worker(client, 1) for client in clients))
        start, cpu = time.perf_counter(), time.process_time()
        await asyncio.gather(*(worker(client, rounds) for client in clients))
        return result(start, cpu, workers * rounds, payload)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workers', type=int, default=16)
    parser.add_argument('--post-rounds', type=int, default=16)
    parser.add_argument('--ws-rounds', type=int, default=128)
    args = parser.parse_args()
    if min(vars(args).values()) < 1:
        parser.error('worker and round counts must be positive')
    payload = bytes(range(256))
    upload = payload * 1024
    rows = dict(workers=args.workers)
    with fixture(upload) as (http_url, ws_url):
        for name, url, data, rounds in [('post', http_url, upload, args.post_rounds),
                                        ('ws', ws_url, payload, args.ws_rounds)]:
            params = (url, data, args.workers, rounds, name == 'ws')
            rows['sync_' + name] = sync_run(*params)
            rows['async_' + name] = asyncio.run(asyncio.wait_for(async_run(*params), 120))
    print(json.dumps(rows, indent=2))


if __name__ == '__main__':
    main()
