#!/usr/bin/env python3
"""Import endpoint samples for a specific family/platform; never rewrite Chrome."""
import argparse
import hashlib
import json
import tempfile
import shutil
from family_profiles import CAPTURES, PROTOCOLS, analyze, headers, require


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input-dir', type=__import__('pathlib').Path, required=True)
    parser.add_argument('--family', required=True)
    parser.add_argument('--product-ua-token',
                        help='literal product UA token, including the trailing slash (Edge: Edg/)')
    parser.add_argument('--major-source', choices=['product', 'chromium'], default='product',
                        help='number profiles by the product version or the captured Chrome/ major')
    parser.add_argument('--majors', type=int, nargs='+',
                        help='import only these majors; every selected cell must pass the capture gate')
    parser.add_argument('--brave-language-randomization', action='store_true',
                        help='validate observed language q variation against the Brave source rules')
    parser.add_argument('--platform', choices=['windows', 'linux', 'macos'], required=True)
    args = parser.parse_args()
    documents = {}
    hashes = {}
    for proto in PROTOCOLS:
        raw = (args.input_dir / ('%s-tls-results-%s.json' % (args.family, proto))).read_bytes()
        documents[proto] = json.loads(raw)
        hashes[proto] = hashlib.sha256(raw).hexdigest()
    require(all(set(d) == set(documents['h1']) for d in documents.values()), 'protocol major sets differ')
    if args.majors is not None:
        require(set(map(str, args.majors)) <= set(documents['h1']), 'requested major missing from input')
        documents = {proto: {key: value for key, value in rows.items()
                             if int(key) in args.majors}
                     for proto, rows in documents.items()}
    with tempfile.TemporaryDirectory() as temporary:
        staging = __import__('pathlib').Path(temporary)
        import_cells(args, documents, hashes, staging)
        for source in staging.glob('*/*/*'):
            target = CAPTURES / source.relative_to(staging)
            if target.exists():
                require({str(p.relative_to(source)): p.read_bytes() for p in source.rglob('*') if p.is_file()} == {str(p.relative_to(target)): p.read_bytes() for p in target.rglob('*') if p.is_file()}, 'refusing to overwrite different input')
            else:
                shutil.copytree(source, target)


def import_cells(args, documents, hashes, staging):
    for major in sorted(documents['h1'], key=int):
        cell = staging / args.family / major / args.platform
        require(not cell.exists(), 'refusing to overwrite ' + str(cell))
        token = args.product_ua_token or ('Edg/' if args.family == 'edge' else None)
        require(token or args.major_source == 'chromium',
                '--product-ua-token is required when the major comes from the product')
        meta = dict(schema=1 if args.major_source == 'product' else 2,
                    family=args.family, major=int(major), platform=args.platform,
                    product_ua_token=token,
                    product_version=documents['h1'][major]['version'], input_sha256=hashes, captures_sha256={})
        if args.major_source == 'chromium':
            meta['major_source'] = 'chromium'
        if args.brave_language_randomization:
            values = [value for proto in ('h1', 'h2')
                      for sample in documents[proto][major]['samples']
                      for name, value in headers(sample['data'], proto)
                      if name.lower() == 'accept-language']
            if len(set(values)) > 1:
                meta['accept_language_randomization'] = ('brave-base-v2' if ',' in values[0]
                                                         else 'brave-single-v1')
        for proto in PROTOCOLS:
            row = documents[proto][major]
            require(row['major'] == int(major) and row['version'] == meta['product_version'], 'input identity mismatch')
            raw = ''.join(json.dumps(s['data'], separators=(',', ':'), ensure_ascii=True) + '\n' for s in row['samples']).encode()
            path = cell / proto / 'captures.json'
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
            meta['captures_sha256'][proto] = hashlib.sha256(raw).hexdigest()
        (cell / 'meta.json').write_text(json.dumps(meta, indent=2) + '\n')
        result = analyze(cell)
        print(result['id'], args.platform, 'H1/H2 available; H3', 'available' if result['h3_supported'] else 'unavailable')


if __name__ == '__main__':
    main()
