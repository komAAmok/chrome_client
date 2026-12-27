"""Read real H2 framing; stream weight is independent of Priority headers."""

import asyncio
import json
from pathlib import Path
import shutil
import socket
import ssl
import struct
import subprocess
import tempfile
import threading
import unittest

import chrome_client


def _read_exact(stream, size):
    output = bytearray()
    while len(output) < size:
        chunk = stream.recv(size - len(output))
        if not chunk:
            raise EOFError('client closed before its H2 HEADERS')
        output.extend(chunk)
    return bytes(output)


def _captured_frames(profile):
    family, major = profile.split('_')
    root = Path(__file__).resolve().parents[3] / 'profiles'
    cell = root / profile if family == 'chrome' else root / 'family_captures' / family / major / 'windows'
    record = json.loads((cell / 'h2/captures.json').read_text().splitlines()[0])
    return record['http2']['sent_frames']


@unittest.skipUnless(ssl.HAS_ALPN and shutil.which('openssl'), 'local H2 fixture needs ALPN and openssl')
class H2ProfilePriorityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory(prefix='minicronet-h2-priority-')
        root = Path(cls.directory.name)
        key, cert = root / 'key.pem', root / 'cert.pem'
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                        '-keyout', str(key), '-out', str(cert), '-days', '2',
                        '-subj', '/CN=localhost'], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.context.load_cert_chain(str(cert), str(key))
        cls.context.set_alpn_protocols(['h2'])

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def capture(self, profile, priority=None, asynchronous=False):
        seen, errors = {}, []
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen(1)
            listener.settimeout(5)

            def serve():
                try:
                    raw, _ = listener.accept()
                    raw.settimeout(5)
                    with self.context.wrap_socket(raw, server_side=True) as stream:
                        self.assertEqual(stream.selected_alpn_protocol(), 'h2')
                        self.assertEqual(_read_exact(stream, 24), b'PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n')
                        stream.sendall(b'\x00\x00\x00\x04\x00\x00\x00\x00\x00')
                        while True:
                            frame = _read_exact(stream, 9)
                            size = int.from_bytes(frame[:3], 'big')
                            kind, flags = frame[3:5]
                            stream_id = int.from_bytes(frame[5:], 'big') & 0x7fffffff
                            payload = _read_exact(stream, size)
                            if kind == 4 and not flags & 1:
                                seen['settings'] = list(struct.iter_unpack('!HI', payload))
                            elif kind == 8 and stream_id == 0:
                                seen['window_increment'] = int.from_bytes(payload, 'big')
                            elif kind == 1:
                                self.assertTrue(flags & 0x20, 'HEADERS has no priority field')
                                offset = 1 if flags & 8 else 0
                                dependency = int.from_bytes(payload[offset:offset + 4], 'big')
                                seen['priority'] = {'weight': payload[offset + 4] + 1,
                                                    'depends_on': dependency & 0x7fffffff,
                                                    'exclusive': int(bool(dependency >> 31))}
                                # Indexed :status=200, END_HEADERS and END_STREAM.
                                stream.sendall(b'\x00\x00\x01\x01\x05' +
                                               stream_id.to_bytes(4, 'big') + b'\x88')
                                return
                except BaseException as error:
                    errors.append(error)

            worker = threading.Thread(target=serve, daemon=True)
            worker.start()
            url = 'https://127.0.0.1:%d/' % listener.getsockname()[1]
            try:
                if asynchronous:
                    async def run():
                        async with chrome_client.AsyncSession(impersonate=profile, verify=False,
                                                              trust_env=False, http_version='v2') as session:
                            return await session.get(url, priority=priority, timeout=5)
                    response = asyncio.run(run())
                else:
                    with chrome_client.Session(impersonate=profile, verify=False,
                                               trust_env=False, http_version='v2') as session:
                        response = session.get(url, priority=priority, timeout=5)
                self.assertEqual(response.status_code, 200)
            finally:
                worker.join(timeout=6)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
        return seen

    def test_default_stream_priority_matches_capture_across_families(self):
        for profile in ('chrome_86', 'chrome_123', 'chrome_159', 'edge_95',
                        'brave_97', 'brave_159', 'opera_76', 'opera_110', 'opera_142'):
            with self.subTest(profile=profile):
                expected = next(frame['priority'] for frame in _captured_frames(profile)
                                if frame['frame_type'] == 'HEADERS')
                actual = self.capture(profile)
                self.assertEqual(actual['priority'], expected)
                self.assertEqual(actual['window_increment'], 15663105)

    def test_async_defaults_match_the_same_captured_priority(self):
        for profile in ('chrome_86', 'edge_95', 'brave_97', 'opera_76', 'opera_142'):
            with self.subTest(profile=profile):
                expected = next(frame['priority'] for frame in _captured_frames(profile)
                                if frame['frame_type'] == 'HEADERS')
                self.assertEqual(self.capture(profile, asynchronous=True)['priority'], expected)

    def test_explicit_low_priority_overrides_the_profile(self):
        for profile in ('chrome_86', 'opera_76', 'opera_142'):
            with self.subTest(profile=profile):
                self.assertEqual(self.capture(profile, priority='low')['priority']['weight'], 183)

    def test_bare_transport_keeps_its_existing_default(self):
        self.assertEqual(self.capture('')['priority']['weight'], 147)


if __name__ == '__main__':
    unittest.main()
