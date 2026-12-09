#!/usr/bin/env python3
"""Pins the ABI version the two READMEs state to the header.

The version gate that already existed scanned the README for the *release*
version and docs/PROJECT_STATUS.md for nothing, so PROJECT_STATUS drifted two
releases. The ABI version had the same hole in the other direction: it is
asserted between the header, core/abi/ABI_VERSION, the FFI crate and the three
export lists by tools/audit-abi.sh, and the README was never part of that set.
Measured at ABI 18: README.md and README.en.md still said v16, two versions
behind, while every gate was green.

Only the phrasings that claim *the current ABI* are checked. Historical
mentions ("ABI v11 carries one deadline", "ABI v16 batch wakeups") are facts
about when a feature arrived and must not follow the number, so a rule of "every
ABI vN must equal the header" would be false by construction.

Each marker must also be found at least once per file: a reworded sentence would
otherwise stop matching and the check would pass by seeing nothing.
"""

from __future__ import annotations

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
HEADER = ROOT / "core" / "abi" / "minicronet.h"
READMES = ("README.md", "README.en.md")

# (pattern, what it claims) -- every group(1) is an ABI number.
MARKERS = (
    (re.compile(r"ABI 当前为? v(\d+)"), "ABI 当前 v<N>"),
    (re.compile(r"稳定 C ABI v(\d+)"), "稳定 C ABI v<N>"),
    (re.compile(r"\bABI is v(\d+)"), "ABI is v<N>"),
    (re.compile(r"current ABI is\s+v(\d+)"), "the current ABI is v<N>"),
    (re.compile(r"Stable C ABI v(\d+)"), "Stable C ABI v<N>"),
)


def header_abi() -> int:
    text = HEADER.read_text(encoding="utf-8")
    match = re.search(r"^#define MN_ABI_VERSION (\d+)u$", text, re.M)
    if not match:
        raise SystemExit(
            "audit-readme-abi-version: no '#define MN_ABI_VERSION <n>u' in %s"
            % HEADER
        )
    return int(match.group(1))


def main() -> int:
    expected = header_abi()
    failed = False
    for name in READMES:
        path = ROOT / name
        if not path.is_file():
            print("audit-readme-abi-version: missing %s" % name, file=sys.stderr)
            failed = True
            continue
        text = path.read_text(encoding="utf-8")
        seen = 0
        for pattern, claim in MARKERS:
            for match in pattern.finditer(text):
                seen += 1
                line = text.count("\n", 0, match.start()) + 1
                stated = int(match.group(1))
                if stated != expected:
                    failed = True
                    print(
                        "audit-readme-abi-version: %s:%d states %r as v%d; "
                        "core/abi/minicronet.h declares v%d"
                        % (name, line, claim, stated, expected),
                        file=sys.stderr,
                    )
        if not seen:
            failed = True
            print(
                "audit-readme-abi-version: %s matched none of the %d current-ABI "
                "markers, so this check ran on nothing (markers: %s)"
                % (name, len(MARKERS), ", ".join(claim for _p, claim in MARKERS)),
                file=sys.stderr,
            )
    if failed:
        return 1
    print("audit-readme-abi-version: both READMEs state the header's ABI v%d" % expected)
    return 0


if __name__ == "__main__":
    sys.exit(main())
