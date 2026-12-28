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
BRAVE = ROOT / 'profiles/family_captures/brave/97/windows'
RANDOMIZED = ROOT / 'profiles/family_captures/brave/159/windows'
OPERA = ROOT / 'profiles/family_captures/opera/142/windows'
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
    elif kind in ('alps-flag-drift', 'runtime-admission-drift'):
        raise AssertionError(kind + ' mutates the generated header directly')
    elif kind == 'h2-extra-extension':
        path, rows = read_rows(cell, 'h2')
        for row in rows:
            row['tls']['extensions'].append({'name': 'unregistered (65000)'})
        write_rows(cell, 'h2', path, rows)
    elif kind == 'h2-priority-drift':
        path, rows = read_rows(cell, 'h2')
        for row in rows:
            frame = next(frame for frame in row['http2']['sent_frames']
                         if frame['frame_type'] == 'HEADERS')
            frame['priority']['weight'] = 147
        write_rows(cell, 'h2', path, rows)
    elif kind in ('h3-order-repeat', 'h3-order-fixed', 'h3-user-agent-drift'):
        path, rows = read_rows(cell, 'h3')
        if kind == 'h3-user-agent-drift':
            params = rows[-1]['reproduction']['quic']['transport_params']
            if any(p['id'] == 0x3129 for p in params):
                params[:] = [p for p in params if p['id'] != 0x3129]
            else:
                params.append({'id': 0x3129})
        else:
            order = {e['id']: i for i, e in enumerate(rows[0]['tls']['extensions'])}
            for row in (rows[1:] if kind == 'h3-order-fixed' else rows[-1:]):
                row['tls']['extensions'].sort(key=lambda e: order[e['id']])
        write_rows(cell, 'h3', path, rows)
    elif kind in ('h2-priority-value', 'h2-priority-position', 'h2-priority-duplicate',
                  'h2-pseudo-order', 'h2-frame-order'):
        path, rows = read_rows(cell, 'h2')
        for row in rows:
            frames = row['http2']['sent_frames']
            block = next(f['headers'] for f in frames if f['frame_type'] == 'HEADERS')
            if kind == 'h2-pseudo-order':
                block[1], block[2] = block[2], block[1]
            elif kind == 'h2-frame-order':
                frames[0], frames[1] = frames[1], frames[0]
            elif kind == 'h2-priority-value':
                block[-1] = 'priority: u=1'
            elif kind == 'h2-priority-position':
                block[-2], block[-1] = block[-1], block[-2]
            else:
                block.append(block[-1])
        write_rows(cell, 'h2', path, rows)
    elif kind == 'h2-priority-header-drift':
        path, rows = read_rows(cell, 'h2')
        frame = next(frame for frame in rows[-1]['http2']['sent_frames']
                     if frame['frame_type'] == 'HEADERS')
        headers = frame['headers']
        for index, line in enumerate(headers):
            if line.partition(':')[0].strip().lower() == 'priority':
                headers[index] = 'priority: u=1'
                break
        else:
            headers.append('priority: u=1')
        write_rows(cell, 'h2', path, rows)
    elif kind in ('trust-anchor-drift', 'missing-trust-anchor-payload'):
        path, rows = read_rows(cell, 'h2')
        for row in rows:
            entry = next(extension for extension in row['tls']['extensions']
                         if extension.get('id') == 51764 or '51764' in extension.get('name', ''))
            if kind == 'trust-anchor-drift':
                entry['trust_anchors'].append('99999.1.1')
            else:
                del entry['trust_anchors']
        write_rows(cell, 'h2', path, rows)
    elif kind == 'false-scid-observation':
        path, rows = read_rows(cell, 'h3')
        for row in rows:
            row['quic']['scid'] = row['quic']['dcid']
        write_rows(cell, 'h3', path, rows)
    elif kind == 'wrong-product-token':
        meta['product_ua_token'] = 'NotCaptured/'
        meta_path.write_text(json.dumps(meta, indent=2) + '\n')
    elif kind == 'wrong-major-source':
        meta['major_source'] = 'product'
        meta_path.write_text(json.dumps(meta, indent=2) + '\n')
    elif kind == 'invalid-product-version':
        meta['product_version'] = 'unknown'
        meta_path.write_text(json.dumps(meta, indent=2) + '\n')
    elif kind in ('all-h3-settings-missing', 'unsupported-h3-settings'):
        path, rows = read_rows(cell, 'h3')
        for row in rows:
            if kind == 'all-h3-settings-missing':
                row['http3'] = [f for f in row['http3'] if f.get('name') != 'SETTINGS']
            else:
                for frame in row['http3']:
                    if frame.get('name') == 'SETTINGS':
                        for setting in frame['settings']:
                            if setting['id'] == 1:
                                setting['value'] = 1
        write_rows(cell, 'h3', path, rows)
    elif kind == 'missing-h3-settings':
        path, rows = read_rows(cell, 'h3')
        del rows[-1]['http3']
        write_rows(cell, 'h3', path, rows)
    elif kind in ('randomized-q-outside-range', 'randomized-language-drift'):
        path, rows = read_rows(cell, 'h1')
        for index, line in enumerate(rows[-1]['http1']['headers']):
            if line.lower().startswith('accept-language: '):
                rows[-1]['http1']['headers'][index] = (
                    'Accept-Language: zh-CN,zh;q=0.1' if kind == 'randomized-q-outside-range'
                    else 'Accept-Language: en-US,en;q=0.6')
                break
        else:
            raise AssertionError('missing randomized header')
        write_rows(cell, 'h1', path, rows)
    elif kind == 'missing-randomization-policy':
        del meta['accept_language_randomization']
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
             'h2-extra-extension', 'h2-priority-drift', 'h2-priority-header-drift',
             'false-scid-observation',
             'wrong-product-token', 'stale-generated-table')
    cases = [(source, kind) for source in
             (SOURCE, BRAVE, RANDOMIZED, OPERA, OPERA.parents[1] / '76' / 'windows')
             for kind in kinds]
    cases.extend((BRAVE, kind) for kind in
                 ('wrong-major-source', 'invalid-product-version', 'missing-h3-settings'))
    cases.extend((RANDOMIZED, kind) for kind in
                 ('randomized-q-outside-range', 'randomized-language-drift', 'missing-randomization-policy'))
    cases.extend((OPERA, kind) for kind in
                 ('trust-anchor-drift', 'missing-trust-anchor-payload'))
    cases.append((OPERA.parents[1] / '76' / 'windows', 'alps-flag-drift'))
    cases.append((SOURCE.parents[1] / '105' / 'windows', 'runtime-admission-drift'))
    cases.append((BRAVE.parents[1] / '121' / 'windows', 'missing-h3-settings'))
    cases.extend((source, kind) for source in (SOURCE, RANDOMIZED, BRAVE.parents[1] / '121' / 'windows')
                 for kind in ('all-h3-settings-missing', 'unsupported-h3-settings'))
    cases.extend((source, kind) for source in (SOURCE, RANDOMIZED, OPERA)
                 for kind in ('h2-priority-value', 'h2-priority-position', 'h2-priority-duplicate',
                              'h2-pseudo-order', 'h2-frame-order', 'h3-order-repeat', 'h3-user-agent-drift'))
    cases.extend((source, 'h3-order-fixed') for source in (SOURCE, BRAVE, OPERA.parents[1] / '86' / 'windows'))
    for source, kind in cases:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory) / 'captures'
            cell = root.joinpath(*source.parts[-3:])
            cell.parent.mkdir(parents=True)
            shutil.copytree(source, cell)
            header = None
            if kind in ('stale-generated-table', 'alps-flag-drift', 'runtime-admission-drift'):
                header = pathlib.Path(directory) / 'family_profiles_generated.h'
                header.write_text(generate(load_cells(root)))
                if kind == 'stale-generated-table':
                    header.write_text(header.read_text() + '// stale\n')
                elif kind == 'alps-flag-drift':
                    content = header.read_text()
                    assert content.count('.network_feature_flags = 0') == 1
                    header.write_text(content.replace('.network_feature_flags = 0',
                                                      '.network_feature_flags = 1'))
                else:
                    content = header.read_text()
                    assert content.count('nullptr, {}, false},') == 1
                    header.write_text(content.replace('nullptr, {}, false},',
                                                      'nullptr, {}, true},'))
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
            expected_reason = {
                'h2-priority-value': 'H2 Priority value outside Core capability',
                'h2-priority-position': 'H2 Priority must be last',
                'h2-priority-duplicate': 'duplicate H2 Priority header',
                'h2-pseudo-order': 'H2 pseudo-header order',
                'h2-frame-order': 'H2 frame order',
                'h3-order-fixed': 'Core QUIC requires randomized H3 extension order',
                'h3-order-repeat': 'h3: repeated partial extension permutation',
                'h3-user-agent-drift': 'QUIC user_agent presence differs between connections',
                'h2-priority-drift': 'H2 HEADERS priority outside Core profile default capability',
                'h2-priority-header-drift': 'H2 Priority header differs between connections',
                'trust-anchor-drift': 'H1/H2 trust-anchor IDs differ beyond Core capability',
                'missing-trust-anchor-payload': 'H1/H2 trust-anchor payload is unobserved',
            }.get(kind)
            if expected_reason is not None and expected_reason not in result.stdout:
                raise SystemExit('family mutation failed at an unexpected check: ' +
                                 kind + '\n' + result.stdout)
        print('rejected: ' + source.parts[-3] + ': ' + kind)
    print('family gate mutation tests passed (%d mutations)' % len(cases))


if __name__ == '__main__':
    main()
