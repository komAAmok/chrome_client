"""Read real H2 framing; stream weight is independent of Priority headers."""

import asyncio
import ctypes
import ctypes.util
import importlib.util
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

ROOT = Path(__file__).resolve().parents[3]


def _hpack_decoder():
    """Use an independent decoder on the test server, with one table per connection."""
    try:
        from hpack import Decoder
    except ImportError:
        pass
    else:
        return lambda block: Decoder().decode(block)

    library = ctypes.util.find_library('nghttp2')
    if not library:
        raise unittest.SkipTest('HPACK readback needs system libnghttp2 or Python hpack')
    lib = ctypes.CDLL(library)

    class NameValue(ctypes.Structure):
        _fields_ = [('name', ctypes.c_void_p), ('value', ctypes.c_void_p),
                    ('namelen', ctypes.c_size_t), ('valuelen', ctypes.c_size_t),
                    ('flags', ctypes.c_uint8)]

    lib.nghttp2_hd_inflate_new.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
    lib.nghttp2_hd_inflate_hd2.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(NameValue), ctypes.POINTER(ctypes.c_int),
        ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int]
    lib.nghttp2_hd_inflate_hd2.restype = ctypes.c_ssize_t
    lib.nghttp2_hd_inflate_del.argtypes = [ctypes.c_void_p]
    lib.nghttp2_hd_inflate_del.restype = None

    def decode(block):
        inflater = ctypes.c_void_p()
        if lib.nghttp2_hd_inflate_new(ctypes.byref(inflater)) != 0:
            raise RuntimeError('could not allocate HPACK decoder')
        fields = []
        try:
            while True:
                pair, flags = NameValue(), ctypes.c_int()
                consumed = lib.nghttp2_hd_inflate_hd2(
                    inflater, ctypes.byref(pair), ctypes.byref(flags), block, len(block), 1)
                if consumed < 0 or (not consumed and not flags.value):
                    raise ValueError('HPACK decoding failed (%d)' % consumed)
                if flags.value & 2:  # NGHTTP2_HD_INFLATE_EMIT
                    fields.append((ctypes.string_at(pair.name, pair.namelen).decode(),
                                   ctypes.string_at(pair.value, pair.valuelen).decode()))
                block = block[consumed:]
                if flags.value & 1:  # NGHTTP2_HD_INFLATE_FINAL
                    if block:
                        raise ValueError('trailing bytes in HPACK block')
                    return fields
        finally:
            lib.nghttp2_hd_inflate_del(inflater)

    return decode


def _read_exact(stream, size):
    output = bytearray()
    while len(output) < size:
        chunk = stream.recv(size - len(output))
        if not chunk:
            raise EOFError('client closed before its H2 HEADERS')
        output.extend(chunk)
    return bytes(output)


def _profile_directory(profile):
    family, major = profile.split('_')
    root = ROOT / 'profiles'
    return root / profile if family == 'chrome' else root / 'family_captures' / family / major / 'windows'


def _captured_h2(profile):
    path = _profile_directory(profile) / 'h2/captures.json'
    return [json.loads(line)['http2'] for line in path.read_text().splitlines() if line.strip()]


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
                                self.assertTrue(flags & 4, 'navigation capture fits one HEADERS frame')
                                self.assertTrue(flags & 1, 'navigation GET should end at HEADERS')
                                offset = 1 if flags & 8 else 0
                                end = len(payload) - (payload[0] if offset else 0)
                                seen['block'] = payload[offset + 5:end]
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
            # Brave scopes its Accept-Language weight to a registrable domain.
            # An IP literal would select the no-site fallback in Engine::ProfileAcceptLanguage.
            seen['authority'] = 'h2-readback.test:%d' % listener.getsockname()[1]
            url = 'https://%s/' % seen['authority']
            options = dict(impersonate=profile, verify=False, trust_env=False,
                           host_mapping='MAP h2-readback.test 127.0.0.1', http_version='v2')
            try:
                if asynchronous:
                    async def run():
                        async with chrome_client.AsyncSession(**options) as session:
                            return await session.get(url, priority=priority, timeout=5)
                    response = asyncio.run(run())
                else:
                    with chrome_client.Session(**options) as session:
                        response = session.get(url, priority=priority, timeout=5)
                self.assertEqual(response.status_code, 200)
            finally:
                worker.join(timeout=6)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
        return seen

    def assert_navigation(self, seen, actual, reference, suffixes):
        frames = reference['sent_frames']
        frame = next(f for f in frames if f['frame_type'] == 'HEADERS')
        window = next(f for f in frames if f['frame_type'] == 'WINDOW_UPDATE')
        self.assertEqual(seen['window_increment'], window['increment'])
        self.assertEqual(seen['priority'], frame['priority'])
        # The collector also records ordered numeric SETTINGS in its fingerprint.
        self.assertEqual(';'.join('%d:%d' % pair for pair in seen['settings']),
                         reference['akamai_fingerprint'].split('|', 1)[0])
        self.assertEqual(len(actual), len(frame['headers']))
        expected = []
        for line in frame['headers']:
            name, value = line.split(': ', 1)
            # The loopback navigation has a different destination. Keep every
            # slot, including pseudo-fields and Priority, in capture order.
            if name == ':authority':
                value = seen['authority']
            elif name == ':path':
                value = '/'
            elif name == 'accept-language' and suffixes:
                base = value.partition(';q=')[0]
                value = actual[len(expected)][1]
                self.assertIn(value, [base + suffix for suffix in suffixes])
            expected.append((name, value))
        self.assertEqual(actual, expected)

    def test_ordered_hpack_headers_match_each_available_profile(self):
        decode = _hpack_decoder()
        spec = importlib.util.spec_from_file_location('family_profiles', ROOT / 'tools/family_profiles.py')
        family = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(family)
        profiles = chrome_client.available_profiles()
        self.assertTrue(profiles)
        for profile in profiles:
            references = _captured_h2(profile)
            self.assertEqual(len(references), 6, profile)
            suffixes = None
            if profile.startswith('brave_'):
                meta = json.loads((_profile_directory(profile) / 'meta.json').read_text())
                if 'accept_language_randomization' in meta:
                    suffixes = family.LANGUAGE_SUFFIXES[meta['accept_language_randomization']]
            for asynchronous in (False, True):
                with self.subTest(profile=profile, asynchronous=asynchronous):
                    seen = self.capture(profile, asynchronous=asynchronous)
                    actual = decode(seen['block'])
                    for reference in references:
                        self.assert_navigation(seen, actual, reference, suffixes)

    def test_default_stream_priority_matches_capture_across_families(self):
        for profile in ('chrome_86', 'chrome_123', 'chrome_159', 'edge_95',
                        'brave_97', 'brave_159', 'opera_76', 'opera_110', 'opera_142'):
            with self.subTest(profile=profile):
                expected = next(frame['priority'] for frame in _captured_h2(profile)[0]['sent_frames']
                                if frame['frame_type'] == 'HEADERS')
                actual = self.capture(profile)
                self.assertEqual(actual['priority'], expected)
                self.assertEqual(actual['window_increment'], 15663105)

    def test_async_defaults_match_the_same_captured_priority(self):
        for profile in ('chrome_86', 'edge_95', 'brave_97', 'opera_76', 'opera_142'):
            with self.subTest(profile=profile):
                expected = next(frame['priority'] for frame in _captured_h2(profile)[0]['sent_frames']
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
