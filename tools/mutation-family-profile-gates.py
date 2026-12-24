#!/usr/bin/env python3
"""Mutates family evidence and requires the capture gate to reject each case."""
import hashlib
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
from family_profiles import generate, load_cells

ROOT = pathlib.Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'profiles/family_captures/edge/159/windows'
GATE = ROOT / 'tools/audit-family-profiles.py'


def read_rows(cell, proto):
    path = cell / proto / 'captures.json'
    return path, [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def write_rows(cell, proto, path, rows):
    raw = ''.join(json.dumps(row, separators=(',', ':'), ensure_ascii=True) + '\n'
                  for row in rows).encode()
    path.write_bytes(raw)
    meta_path = cell / 'meta.json'
    meta = json.loads(meta_path.read_text())
    meta['captures_sha256'][proto] = hashlib.sha256(raw).hexdigest()
    meta_path.write_text(json.dumps(meta, indent=2) + '\n')


def mutate_cell(kind, cell):
    meta_path = cell / 'meta.json'
    meta = json.loads(meta_path.read_text())
    if kind == 'wrong-family':
        meta['family'] = 'other'
        meta_path.write_text(json.dumps(meta, indent=2) + '\n')
    elif kind == 'wrong-platform':
        meta['platform'] = 'linux'
        meta_path.write_text(json.dumps(meta, indent=2) + '\n')
    elif kind == 'wrong-major':
        meta['major'] = 158
        meta_path.write_text(json.dumps(meta, indent=2) + '\n')
    elif kind == 'missing-protocol':
        shutil.rmtree(cell / 'h3')
    elif kind == 'five-captures':
        path, rows = read_rows(cell, 'h1')
        write_rows(cell, 'h1', path, rows[:5])
    elif kind == 'duplicate-capture':
        path, rows = read_rows(cell, 'h1')
        rows[-1] = rows[0]
        write_rows(cell, 'h1', path, rows)
    elif kind == 'repeated-random-field':
        path, rows = read_rows(cell, 'h1')
        rows[-1]['tls']['client_random'] = rows[0]['tls']['client_random']
        write_rows(cell, 'h1', path, rows)
    elif kind == 'stable-tls-drift':
        path, rows = read_rows(cell, 'h1')
        rows[-1]['tls']['ciphers'].reverse()
        write_rows(cell, 'h1', path, rows)
    elif kind == 'header-order-drift':
        path, rows = read_rows(cell, 'h1')
        headers = rows[-1]['http1']['headers']
        headers[2], headers[3] = headers[3], headers[2]
        write_rows(cell, 'h1', path, rows)
    elif kind == 'h1-h2-header-mismatch':
        path, rows = read_rows(cell, 'h2')
        for row in rows:
            headers = next(f['headers'] for f in row['http2']['sent_frames']
                           if f['frame_type'] == 'HEADERS')
            for index, line in enumerate(headers):
                if line.lower().startswith('accept-language: '):
                    headers[index] = 'accept-language: en-US'
                    break
            else:
                raise AssertionError('H2 capture has no Accept-Language header')
        write_rows(cell, 'h2', path, rows)
    elif kind == 'false-scid-observation':
        path, rows = read_rows(cell, 'h3')
        for row in rows:
            row['quic']['scid'] = row['quic']['dcid']
        write_rows(cell, 'h3', path, rows)
    elif kind == 'wrong-product-token':
        meta['product_ua_token'] = 'NotCaptured/'
        meta_path.write_text(json.dumps(meta, indent=2) + '\n')
    else:
        raise AssertionError(kind)


def main():
    baseline = subprocess.run(
        [sys.executable, str(GATE), '--root', str(SOURCE.parents[2]),
         '--captures-only'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        universal_newlines=True)
    # The source root has multiple cells; the full baseline also confirms that
    # the current repository data is valid before temporary mutations begin.
    if baseline.returncode != 0:
        raise SystemExit('unmutated family gate failed:\n' + baseline.stdout)
    kinds = ('wrong-family', 'wrong-platform', 'wrong-major', 'missing-protocol',
             'five-captures', 'duplicate-capture', 'repeated-random-field',
             'stable-tls-drift', 'header-order-drift', 'h1-h2-header-mismatch',
             'false-scid-observation',
             'wrong-product-token', 'stale-generated-table')
    for kind in kinds:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory) / 'captures'
            cell = root / 'edge/159/windows'
            cell.parent.mkdir(parents=True)
            shutil.copytree(SOURCE, cell)
            header = None
            if kind == 'stale-generated-table':
                header = pathlib.Path(directory) / 'family_profiles_generated.h'
                header.write_text(generate(load_cells(root)))
                header.write_text(header.read_text() + '// stale\n')
            else:
                mutate_cell(kind, cell)
            command = [sys.executable, str(GATE), '--root', str(root)]
            if header is None:
                command.append('--captures-only')
            else:
                command.extend(['--header', str(header)])
            result = subprocess.run(
                command,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
            if result.returncode == 0:
                raise SystemExit('family mutation escaped gate: ' + kind)
        print('rejected: ' + kind)
    print('family gate mutation tests passed (%d mutations)' % len(kinds))


if __name__ == '__main__':
    main()
