#!/usr/bin/env python3
"""Run the C ABI WebSocket smoke program against a local scripted peer."""

import base64
import hashlib
import socket
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor


CRLF = bytes((13, 10))
BINARY = bytes((0, 1, 2, 255))
CLOSE = (1000).to_bytes(2, 'big')


def read_frame(stream):
    first, second = stream.read(2)
    size = second & 127
    if not second & 128 or size > 125:
        raise ValueError('expected a short masked client frame')
    mask = stream.read(4)
    payload = stream.read(size)
    if len(mask) != 4 or len(payload) != size:
        raise ValueError('incomplete client frame')
    return first, bytes(value ^ mask[i % 4] for i, value in enumerate(payload))


def frame(first, data):
    return bytes((first, len(data))) + data


def serve(listener, mode, finished):
    if mode == 'cancel':
        return
    connection, _ = listener.accept()
    with connection, connection.makefile('rb') as stream:
        connection.settimeout(5)
        if mode == 'timeout':
            finished.wait(5)
            return
        if not stream.readline().startswith(b'GET / HTTP/1.1'):
            raise ValueError('missing upgrade request')
        fields = {}
        for line in stream:
            if line == CRLF:
                break
            name, value = line.split(b':', 1)
            fields[name.lower()] = value.strip()
        if mode == 'failure':
            connection.sendall(CRLF.join([b'HTTP/1.1 403 Forbidden', b'Content-Length: 0', b'', b'']))
            return
        if (fields.get(b'x-test') != b'minicronet' or
                fields.get(b'sec-websocket-protocol') != b'chat'):
            raise ValueError('missing request header or subprotocol')
        key = fields[b'sec-websocket-key'] + b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
        accept = base64.b64encode(hashlib.sha1(key).digest())
        connection.sendall(CRLF.join([b'HTTP/1.1 101 Switching Protocols', b'Upgrade: websocket',
                                      b'Connection: Upgrade', b'Sec-WebSocket-Protocol: chat',
                                      b'Sec-WebSocket-Accept: ' + accept, b'', b'']))
        if mode == 'server-close':
            connection.sendall(frame(0x88, CLOSE + b'server'))
            if read_frame(stream)[0] != 0x88:
                raise ValueError('missing close reply')
            return
        if (read_frame(stream) != (0x81, b'client-text') or
                read_frame(stream) != (0x82, BINARY)):
            raise ValueError('wrong outbound message or order')
        connection.sendall(frame(0x01, b'frag') + frame(0x80, b'ment') +
                           frame(0x82, bytes((9, 8, 7, 0))) +
                           frame(0x81, b'client-text') + frame(0x82, BINARY))
        if read_frame(stream) != (0x88, CLOSE + b'done'):
            raise ValueError('missing client close')
        connection.sendall(frame(0x88, CLOSE + b'done'))


def main(program):
    for mode in ('success', 'server-close', 'failure', 'cancel', 'timeout'):
        finished = threading.Event()
        with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as pool:
            listener.bind(('127.0.0.1', 0))
            listener.listen(1)
            listener.settimeout(5)
            url = 'ws://127.0.0.1:%d/' % listener.getsockname()[1]
            peer = pool.submit(serve, listener, mode, finished)
            try:
                subprocess.run([program, mode, url], check=True, timeout=20)
            finally:
                finished.set()
            peer.result(timeout=5)
            print('WebSocket %s smoke passed' % mode)


if __name__ == '__main__':
    main(sys.argv[1])
