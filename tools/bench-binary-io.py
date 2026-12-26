#!/usr/bin/env python3
"""Measure fixed HTTP uploads and timed WebSocket echoes on warm connections.

Run with PYTHONPATH pointing at the facade under test. Both loopback servers
run in a separate process. Report only client CPU and Python reader threads.
"""

import argparse
import asyncio
import json
import multiprocessing
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import AsyncExitStack, ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import chrome_client


def serve(ready, upload, push_window, tls):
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

        def log_message(self, *_args):
            pass

    class Server(ThreadingHTTPServer):
        request_queue_size = 128

    class EchoServer(WebSocketEchoServer):
        def _session(self, client):
            # A delayed ACK on the fixture can dominate a short echo burst.
            client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            super()._session(client)

    if push_window:
        # Reuse the fixture's framing. One client trigger releases a window
        # in a single write so the server's per-frame work stays out of it.
        class Frames:
            def __init__(self):
                self.data = bytearray()

            def sendall(self, frame):
                self.data.extend(frame)

        frames = Frames()
        for message in ws_messages(bytes(range(256)), push_window):
            WebSocketEchoServer._send_frame(frames, 2, message)
        burst = bytes(frames.data)

        class PushServer(EchoServer):
            @staticmethod
            def _send_frame(client, opcode, payload):
                if opcode == 2:
                    client.sendall(burst)
                else:
                    WebSocketEchoServer._send_frame(client, opcode, payload)

        echoes = PushServer(tls=tls)
    else:
        echoes = EchoServer(tls=tls)
    try:
        with Server(('127.0.0.1', 0), Handler) as server, ready:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            ready.send(('http://127.0.0.1:%d/' % server.server_port,
                        echoes.url, echoes.verify_path))
            try:
                ready.recv()
            except EOFError:
                pass
            finally:
                server.shutdown()
                thread.join()
    finally:
        echoes.close()


@contextmanager
def fixture(upload, push_window=0, tls=False):
    ctx = multiprocessing.get_context('spawn')
    parent, child = ctx.Pipe()
    process = ctx.Process(target=serve, args=(child, upload, push_window, tls))
    with parent, child:
        process.start()
        child.close()
        try:
            if not parent.poll(10):
                raise RuntimeError('loopback servers failed to start')
            yield parent.recv()
        finally:
            # Let the server remove its temporary CA and key even on failure.
            parent.close()
            process.join(timeout=5)
            if process.is_alive():
                process.terminate()
                process.join()
            process.close()


def check(data, expected):
    if data != expected:
        raise RuntimeError('unexpected response payload')


def result(start, cpu, operations, payload, timings):
    elapsed = time.perf_counter() - start
    cpu_elapsed = time.process_time() - cpu
    # One timing spans the whole window, including all sends and receives.
    samples = sorted(ns for worker in timings for ns in worker)
    row = dict(operations=operations, payload_bytes=len(payload),
               ops_per_second=round(operations / elapsed, 1),
               cpu_us_per_op=round(1e6 * cpu_elapsed / operations, 2),
               reader_threads=sum(t.name == 'chrome-client-websocket'
                                  for t in threading.enumerate()))
    for q in (50, 95, 99):
        row['round_ms_p%d' % q] = round(samples[(len(samples) * q - 1) // 100] / 1e6, 3)
    return row


def ws_messages(payload, window):
    if window == 1:
        return (payload,)
    # Check ordering within each burst without encoding in the timed loop.
    return tuple(i.to_bytes(4, 'big') + payload[4:] for i in range(window))


def sync_run(url, payload, workers, rounds, ws, window=1, push=False, verify=True):
    messages = ws_messages(payload, window) if ws else ()
    outgoing = (payload,) if push else messages
    with ExitStack() as stack:
        session = stack.enter_context(chrome_client.Session(trust_env=False, timeout=10, verify=verify))
        clients = [stack.enter_context(session.websocket(url)) if ws else session
                   for _ in range(workers)]
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=workers))

        def worker(client, n):
            timings = []
            for _ in range(n):
                then = time.perf_counter_ns()
                if ws and window > 1:
                    for message in outgoing:
                        client.send(message)
                    for message in messages:
                        check(client.recv(timeout=5), message)
                elif ws:
                    client.send(payload)
                    check(client.recv(timeout=5), payload)
                else:
                    check(client.post(url, data=payload).content, b'ok')
                timings.append(time.perf_counter_ns() - then)
            return timings

        list(pool.map(worker, clients, [1] * workers))
        start, cpu = time.perf_counter(), time.process_time()
        timings = list(pool.map(worker, clients, [rounds] * workers))
        return result(start, cpu, workers * rounds * (window if ws else 1), payload, timings)


async def async_run(url, payload, workers, rounds, ws, window=1, push=False, verify=True):
    messages = ws_messages(payload, window) if ws else ()
    outgoing = (payload,) if push else messages
    async with AsyncExitStack() as stack:
        session = await stack.enter_async_context(
            chrome_client.AsyncSession(trust_env=False, timeout=10, verify=verify))
        clients = [await stack.enter_async_context(session.websocket(url)) if ws else session
                   for _ in range(workers)]

        async def worker(client, n):
            timings = []
            for _ in range(n):
                then = time.perf_counter_ns()
                if ws and window > 1:
                    for message in outgoing:
                        await client.send(message)
                    for message in messages:
                        check(await client.recv(), message)
                elif ws:
                    await client.send(payload)
                    check(await client.recv(), payload)
                else:
                    check((await client.post(url, data=payload)).content, b'ok')
                timings.append(time.perf_counter_ns() - then)
            return timings

        await asyncio.gather(*(worker(client, 1) for client in clients))
        start, cpu = time.perf_counter(), time.process_time()
        timings = await asyncio.gather(*(worker(client, rounds) for client in clients))
        return result(start, cpu, workers * rounds * (window if ws else 1), payload, timings)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workers', type=int, default=16)
    parser.add_argument('--post-rounds', type=int, default=16)
    parser.add_argument('--ws-rounds', type=int, default=128)
    parser.add_argument('--ws-window', type=int, default=1,
                        help='messages received by each socket per round')
    parser.add_argument('--wss', action='store_true', help='use WSS with a local test CA')
    parser.add_argument('--ws-push', action='store_true',
                        help='one client trigger per window instead of one echo per send')
    args = parser.parse_args()
    if min(args.workers, args.post_rounds, args.ws_rounds, args.ws_window) < 1:
        parser.error('workers, rounds and window must be positive')
    payload = bytes(range(256))
    upload = payload * 1024
    rows = dict(workers=args.workers, ws_window=args.ws_window, ws_push=args.ws_push, wss=args.wss)
    with fixture(upload, args.ws_window if args.ws_push else 0, args.wss) as urls:
        http_url, ws_url, ca = urls
        for name, url, data, rounds in [('post', http_url, upload, args.post_rounds),
                                        ('ws', ws_url, payload, args.ws_rounds)]:
            params = (url, data, args.workers, rounds, name == 'ws', args.ws_window,
                      args.ws_push, ca if name == 'ws' and ca else True)
            rows['sync_' + name] = sync_run(*params)
            rows['async_' + name] = asyncio.run(asyncio.wait_for(async_run(*params), 120))
    print(json.dumps(rows, indent=2))


if __name__ == '__main__':
    main()
