#!/usr/bin/env python3
"""Pins the shipping size of every cargo artifact this repository builds.

The Core has had size ceilings since docs/CORE_BINARY_SIZE_PLAN.md; the Rust
side had neither ceilings nor a profile. maturin and cargo both build with
--release, and cargo's default release profile keeps the symbol table, uses 16
codegen units and inlines only inside a crate -- measured on linux-x86_64,
dropping the [profile.release] section takes the cp39 extension from 536,448 to
1,036,760 bytes and an example binary from 360,248 to 589,024, with no other
gate noticing.

Two things are checked, because either one alone is a hole:

  1. Every workspace root must carry the size-oriented profile. Discovery walks
     the tree instead of listing the two manifests that exist today, so a new
     crate cannot ship with the default profile by simply not being named here.
  2. Each artifact, when it has been built on this machine, must stay under a
     ceiling derived from its recorded baseline with the Core's 2% rule. A
     checkout with no release build skips that half and says so rather than
     passing silently.

    python3 tools/audit-binding-size.py
    python3 tools/audit-binding-size.py --json
"""

import argparse
import json
import math
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]

#: artifact -> (manifest that builds it, bytes it had with the committed profile).
ARTIFACTS = {
    'target/release/libchrome_client_native.so':
        ('Cargo.toml', 536448),
    'bindings/python36/target/release/libchrome_client_native36.so':
        ('bindings/python36/Cargo.toml', 504640),
    # The example binaries are not shipped, but they are cargo artifacts built
    # from the same profile, and a 39% regression in them is the same defect.
    'target/release/examples/request_smoke': ('Cargo.toml', 360248),
    'target/release/examples/websocket_smoke': ('Cargo.toml', 320608),
    'target/release/examples/websocket_churn': ('Cargo.toml', 316768),
    'target/release/examples/fingerprint_probe': ('Cargo.toml', 319080),
}

REQUIRED = {
    'opt-level': {'"s"', '"z"'},
    'lto': {'"fat"', '"thin"', 'true'},
    'codegen-units': {'1'},
    'strip': {'"symbols"', '"debuginfo"', 'true'},
}

BLOCK = re.compile(r'^\[profile\.release\]\s*$(.*?)(?=^\[|\Z)', re.M | re.S)
CRATE_TYPE = re.compile(r'^\s*crate-type\s*=\s*\[(.*?)\]', re.M | re.S)


def manifests():
    """Every Cargo.toml outside target/ and node_modules, in tree order."""
    for path in sorted(ROOT.rglob('Cargo.toml')):
        parts = path.relative_to(ROOT).parts
        if 'target' in parts or 'node_modules' in parts:
            continue
        yield path


def workspace_root(manifest):
    """The manifest whose [profile.release] governs *manifest*."""
    if re.search(r'^\[workspace\]', manifest.read_text(encoding='utf-8'), re.M):
        return manifest
    for parent in manifest.parents:
        candidate = parent / 'Cargo.toml'
        if candidate == manifest or not candidate.is_file():
            continue
        if re.search(r'^\[workspace\]', candidate.read_text(encoding='utf-8'), re.M):
            return candidate
    return manifest


def produces_binary(manifest):
    """True when crate-type names a shared or static library."""
    match = CRATE_TYPE.search(manifest.read_text(encoding='utf-8'))
    if not match:
        return False
    kinds = {item.strip().strip('"') for item in match.group(1).split(',')}
    return bool(kinds & {'cdylib', 'staticlib', 'dylib'})


def release_profile(manifest):
    """Returns {key: value} for [profile.release], or None when absent."""
    match = BLOCK.search(manifest.read_text(encoding='utf-8'))
    if not match:
        return None
    values = {}
    for line in match.group(1).splitlines():
        line = line.split('#', 1)[0].strip()
        if not line or '=' not in line:
            continue
        key, value = line.split('=', 1)
        values[key.strip()] = value.strip()
    return values


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()

    failures = []
    # Every workspace root, whether or not it produces a binary today: the
    # profile is what makes tomorrow's cdylib small, and a root without one is
    # where the regression comes from.
    roots = sorted({workspace_root(manifest) for manifest in manifests()})
    for root in roots:
        relative = str(root.relative_to(ROOT))
        profile = release_profile(root)
        if profile is None:
            failures.append(
                relative + ': no [profile.release] section. A binary built from '
                'this root ships the default profile (symbol table kept, 16 '
                'codegen units, no cross-crate inlining); measured on the cp39 '
                'extension that is 1,036,760 bytes against 536,448')
            continue
        for key, allowed in REQUIRED.items():
            value = profile.get(key)
            if value is None:
                failures.append(relative + ': [profile.release] has no ' + key)
            elif value not in allowed:
                failures.append(
                    relative + ': [profile.release] ' + key + ' = ' + value
                    + ' is not one of ' + str(sorted(allowed)))

    for manifest in manifests():
        if not produces_binary(manifest):
            continue
        if workspace_root(manifest) not in roots:
            failures.append(
                str(manifest.relative_to(ROOT)) + ': builds a cdylib/staticlib '
                'but its workspace root is not discoverable')

    checked = []
    for artifact, (manifest, base) in ARTIFACTS.items():
        path = ROOT / artifact
        if not path.exists():
            checked.append((artifact, None))
            continue
        size = path.stat().st_size
        checked.append((artifact, size))
        ceiling = math.ceil(base * 1.02 / 1000) * 1000
        if size > ceiling:
            failures.append(
                artifact + ': ' + format(size, ',') + ' bytes exceeds the '
                + format(ceiling, ',') + ' ceiling (baseline '
                + format(base, ',') + ' x 1.02). Either the profile regressed or '
                'the artifact grew on purpose -- re-derive its baseline in the '
                'same change and say why')

    report = {
        'workspace_roots': [str(root.relative_to(ROOT)) for root in roots],
        'artifacts': [{'path': artifact, 'size': size} for artifact, size in checked],
        'failures': len(failures),
    }
    if args.json:
        print(json.dumps(report, indent=1))
    if failures:
        print('binding size audit FAILED:', file=sys.stderr)
        for failure in failures:
            print('  ' + failure, file=sys.stderr)
        return 1
    for artifact, size in checked:
        where = format(size, ',') + ' bytes' if size is not None else 'not built here'
        print('  ' + artifact.ljust(64) + where)
    print('binding size audit passed: ' + str(len(roots)) + ' workspace root(s) '
          'keep a size-oriented release profile and no artifact is over its ceiling')
    return 0


if __name__ == '__main__':
    sys.exit(main())
