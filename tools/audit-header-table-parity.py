#!/usr/bin/env python3
"""Compares the two per-profile request header blocks for exact equality.

Two generators read different evidence and write two tables:

    profiles/chrome_<major>/h1/captures.json
        -> tools/generate-client-hints.py  -> chrome_client/_python_impl/client_hints.py
    profiles/normalized_profiles.json
        -> tools/generate-profile-table.py -> core/source/minicronet/profile_table_generated.h

The facade injects the block itself (bindings/python/src/lib.rs, the
`inject_client_hints` note), so the Python copy is what reaches the wire while
the Core copy is what the ABI would hand out when that changes. Nothing compared
them: tools/audit-client-hints.py pins the Python table against the captures, and
the Core table is pinned by the profile gates, so one generator dropping a field
and the other not is invisible to both.

The comparison is ordered. Field order is part of the fingerprint, which is why
tools/audit-frozen-headers.py compares order rather than a set.

    python3 tools/audit-header-table-parity.py
    python3 tools/audit-header-table-parity.py --json
"""

import argparse
import ast
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
PYTHON_TABLE = ROOT / 'bindings/python/chrome_client/_python_impl/client_hints.py'
CORE_TABLE = ROOT / 'core/source/minicronet/profile_table_generated.h'

_ESCAPES = {'\\': '\\', '"': '"', "'": "'", 'n': '\n', 't': '\t', 'r': '\r'}


def unescape(literal):
    """Turns a C string literal body into the bytes it denotes."""
    out = []
    index = 0
    while index < len(literal):
        character = literal[index]
        if character != '\\':
            out.append(character)
            index += 1
            continue
        index += 1
        if index >= len(literal):
            raise ValueError('trailing backslash in C string literal')
        out.append(_ESCAPES.get(literal[index], literal[index]))
        index += 1
    return ''.join(out)


def python_table():
    """Returns [(major, [(name, value), ...])] in table order."""
    tree = ast.parse(PYTHON_TABLE.read_text(encoding='utf-8'))
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(getattr(target, 'id', None) == 'CAPTURED_HEADERS'
                   for target in node.targets):
            continue
        entries = ast.literal_eval(node.value)
        return [(int(major), [(str(name), str(value)) for name, value in fields])
                for major, fields in sorted(entries.items())]
    raise SystemExit('client_hints.py: no CAPTURED_HEADERS assignment found')


_SET_BLOCK = re.compile(r'kBrowserHeaderSet_(\d+)\[\] = \{(.*?)\n\};', re.S)
_PAIR = re.compile(r'\{\s*"((?:[^"\\]|\\.)*)"\s*,\s*"((?:[^"\\]|\\.)*)"\s*\}')


def core_table():
    """Returns [(set index, [(name, value), ...])] in file order."""
    text = CORE_TABLE.read_text(encoding='utf-8')
    sets = []
    for match in _SET_BLOCK.finditer(text):
        pairs = [(unescape(name), unescape(value))
                 for name, value in _PAIR.findall(match.group(2))]
        sets.append((int(match.group(1)), pairs))
    if not sets:
        raise SystemExit('profile_table_generated.h: no kBrowserHeaderSet_N found')
    return sets


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()

    python = python_table()
    core = core_table()
    failures = []

    if len(python) != len(core):
        failures.append(
            f'{len(python)} profiles in client_hints.py against {len(core)} header '
            f'sets in profile_table_generated.h: one generator saw a profile the '
            f'other did not')

    for position, ((major, fields), (index, core_fields)) in enumerate(
            zip(python, core)):
        if index != position:
            failures.append(
                f'set numbering: table position {position} holds '
                f'kBrowserHeaderSet_{index}; the two tables are not in the same '
                f'profile order')
        if fields == core_fields:
            continue
        python_names = [name for name, _ in fields]
        core_names = [name for name, _ in core_fields]
        missing = [name for name in python_names if name not in core_names]
        extra = [name for name in core_names if name not in python_names]
        detail = []
        if missing:
            detail.append('only in client_hints.py: ' + ', '.join(missing))
        if extra:
            detail.append('only in profile_table_generated.h: ' + ', '.join(extra))
        if not detail:
            for left, right in zip(fields, core_fields):
                if left != right:
                    detail.append(
                        f'ordered pair {left[0]!r} differs:\n'
                        f'      client_hints.py            {left!r}\n'
                        f'      profile_table_generated.h  {right!r}')
                    break
            else:
                detail.append('same pairs, different length or order')
        failures.append(f'chrome_{major} (set {index}): ' + '; '.join(detail))

    report = {'profiles': len(python), 'sets': len(core),
              'mismatches': len(failures)}
    if args.json:
        print(json.dumps(report, indent=1))
    if failures:
        print('header table parity audit FAILED:', file=sys.stderr)
        for failure in failures:
            print('  ' + failure, file=sys.stderr)
        return 1
    print(f'header table parity audit passed: {len(python)} profiles, '
          f'{len(core)} Core header sets, identical names, values and order')
    return 0


if __name__ == '__main__':
    sys.exit(main())
