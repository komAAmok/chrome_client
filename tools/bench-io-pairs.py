#!/usr/bin/env python3
"""Compare two release builds on the same local fixtures, one workload at a time.

Run from the candidate tree with PYTHONPATH=bindings/python and the matching
Core on the loader path. Both source trees need a release extension. Each arm
has its own process. On Linux the worker verifies the loaded Core against its
own tree before timing. All TLS fixtures use a local, verified test CA.
"""

import argparse
import asyncio
import hashlib
import importlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

import chrome_client

binary = importlib.import_module('bench-binary-io')
core = importlib.import_module('bench-core-baseline')
PAYLOAD = bytes(range(256))
UPLOAD = PAYLOAD * 1024
ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def h2_fixture():
    # Share the local certificate factory with the WSS integration suite.
    with tempfile.TemporaryDirectory() as temp:
        sys.path.insert(0, str(ROOT / 'bindings/python/tests'))
        try:
            from test_stability import _make_wss_context
            _, ca = _make_wss_context(temp)
        finally:
            sys.path.pop(0)
        script = Path(__file__).with_name('bench-h2-server.cjs')
        with subprocess.Popen(['node', str(script), os.path.join(temp, 'wss-key.pem'),
                               os.path.join(temp, 'wss-cert.pem')],
                              stdout=subprocess.PIPE, text=True) as server:
            try:
                port = int(server.stdout.readline())
                yield 'https://127.0.0.1:%d' % port, ca
            finally:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()


def preparation():
    """Process CPU microseconds for preparation, policy and field emission."""
    result = {}
    with chrome_client.Session(trust_env=False) as session:
        for method in ('GET', 'POST'):
            req = chrome_client.Request(method, 'http://127.0.0.1/api',
                                        data=UPLOAD if method == 'POST' else None)
            for count in (200, 20000):
                started = time.process_time_ns()
                for _ in range(count):
                    obj = session.prepare_request(req)
                    obj.headers = session._apply_header_policy(obj.headers)
                    obj.wire_headers()
                elapsed = time.process_time_ns() - started
            result['prepare_' + method] = round(elapsed / (1000 * count), 3)
    return result


def measure(method, url, mode, verify=True):
    if method in ('get', 'h2_get'):
        return core.concurrent_requests(url, 1536, 64 if mode == 'sync' else 128,
                                        asynchronous=mode == 'async',
                                        max_sockets_per_group=0, engines=1, verify=verify,
                                        protocol='HTTP/2' if method == 'h2_get' else 'HTTP/1.1')
    rounds, window = {'post': (8, 1), 'ws': (64, 1), 'burst': (4, 16),
                      'push': (8, 64)}[method]
    args = (url, UPLOAD if method == 'post' else PAYLOAD, 64, rounds,
            method != 'post', window, method == 'push', verify)
    if mode == 'sync':
        return binary.sync_run(*args)
    return asyncio.run(asyncio.wait_for(binary.async_run(*args), 120))


def linux_core(root):
    machine = platform.machine().lower()
    arch = {'amd64': 'x86_64', 'aarch64': 'arm64', 'armv7l': 'armv7',
            'i386': 'x86', 'i686': 'x86'}.get(machine, machine)
    return root / 'core/binaries' / ('linux-' + arch) / 'libminicronet.so'


def worker(root):
    extension = Path(chrome_client._python_impl._native.__file__).resolve()
    if extension.parent != (root / 'target/release').resolve() or not (
            root / 'bindings/python') in Path(chrome_client.__file__).resolve().parents:
        raise RuntimeError('worker loaded the wrong native extension or facade')
    info = {'sha256': hashlib.sha256(extension.read_bytes()).hexdigest(),
            'python': sys.version.split()[0], 'abi': chrome_client.abi_version()}
    if sys.platform.startswith('linux'):
        library = linux_core(root).resolve()
        mappings = {Path(line.split(maxsplit=5)[5]).resolve() for line in
                    Path('/proc/self/maps').read_text().splitlines()
                    if line.endswith('/libminicronet.so')}
        if mappings != {library}:
            raise RuntimeError('worker loaded unexpected Core: %s' % mappings)
        info['core_sha256'] = hashlib.sha256(library.read_bytes()).hexdigest()
    facade = hashlib.sha256()
    package = root / 'bindings/python/chrome_client'
    for path in sorted(package.rglob('*.py')):
        facade.update(path.relative_to(package).as_posix().encode() + b'\0')
        facade.update(path.read_bytes() + b'\0')
    info['facade_sha256'] = facade.hexdigest()
    print(json.dumps(info), flush=True)
    for line in sys.stdin:
        job = json.loads(line)
        print(json.dumps(measure(*job) if job else preparation()), flush=True)


@contextmanager
def client(root):
    env = dict(os.environ, PYTHONPATH=str(root / 'bindings/python'))
    if sys.platform.startswith('linux'):
        env['LD_LIBRARY_PATH'] = os.pathsep.join(filter(None, [
            str(linux_core(root).parent), env.get('LD_LIBRARY_PATH')]))
    with subprocess.Popen([sys.executable, __file__, '--worker', str(root)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                          env=env) as process:
        def receive():
            line = process.stdout.readline()
            if not line:
                raise RuntimeError('benchmark worker exited without a result')
            return json.loads(line)

        def request(*job):
            print(json.dumps(job), file=process.stdin, flush=True)
            return receive()

        try:
            yield receive(), request
        finally:
            process.stdin.close()
            if process.poll() is None:
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', type=Path)
    parser.add_argument('--pairs', type=int, default=6)
    parser.add_argument('--push', action='store_true', help='measure server pushes only')
    parser.add_argument('--wss', action='store_true', help='measure verified WSS only')
    parser.add_argument('--h2', action='store_true',
                        help='measure multiplexed TLS GETs using a local Node HTTP/2 fixture')
    parser.add_argument('--worker', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        return worker(args.worker)
    if not args.baseline or args.pairs < 1:
        parser.error('supply --baseline and a positive pair count')
    if args.h2 and (args.push or args.wss):
        parser.error('--h2 cannot be combined with a WebSocket workload')
    os.environ['MINICRONET_CORE_SHARDS'] = '1'
    with ExitStack() as stack:
        clients = {name: stack.enter_context(client(path)) for name, path in
                   [('base', args.baseline.resolve()), ('candidate', ROOT)]}
        if args.h2:
            base, ca = stack.enter_context(h2_fixture())
            workloads = [('h2_get', base + '/small?size=1024')]
        else:
            http, ws, ca = stack.enter_context(binary.fixture(UPLOAD, 64 if args.push else 0,
                                                             args.wss))
            if args.push:
                workloads = [('push', ws)]
            elif args.wss:
                workloads = [('ws', ws), ('burst', ws)]
            else:
                base = stack.enter_context(core.fixture())
                workloads = [('get', base + '/small?size=1024'), ('ws', ws),
                             ('post', http), ('burst', ws)]
        arms = list(clients)
        for index in range(args.pairs):
            pair = {name: info.copy() for name, (info, _) in clients.items()}
            if not args.push and not args.wss and not args.h2:
                for arm in arms if index % 2 == 0 else arms[::-1]:
                    pair[arm].update(clients[arm][1]())
            for j, (method, url) in enumerate(workloads):
                for mode in ('sync', 'async'):
                    reverse = (index + j + (mode == 'async')) % 2
                    for arm in arms[::-1] if reverse else arms:
                        name = method
                        if args.wss:
                            name = 'wss' if method == 'ws' else 'wss_' + method
                        pair[arm][mode + '_' + name] = clients[arm][1](
                            method, url, mode, ca or True)
            print(json.dumps(pair), flush=True)


if __name__ == '__main__':
    main()
