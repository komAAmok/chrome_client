#!/usr/bin/env python3
"""Audit family capture evidence and generated data, independently of Chrome gates."""
import argparse
import json
import sys
from family_profiles import CAPTURES, HEADER, generate, load_cells, require


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=__import__('pathlib').Path, default=CAPTURES)
    parser.add_argument('--header', type=__import__('pathlib').Path, default=HEADER)
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--captures-only', action='store_true')
    args = parser.parse_args()
    try:
        cells = load_cells(args.root)
        if not args.captures_only:
            require(args.header.read_text() == generate(cells), 'family generated header is stale')
        result = {'status': 'pass', 'cells': cells, 'scope': 'capture-derived; no official-source or real-browser L3 claim'}
        print(json.dumps(result, indent=2) if args.json else 'family profiles passed: %d cells, %d connections' % (len(cells), len(cells) * 18))
        return 0
    except (OSError, ValueError, KeyError, TypeError, StopIteration) as error:
        print(json.dumps({'status': 'fail', 'error': str(error)}) if args.json else 'family profiles FAILED: ' + str(error), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
