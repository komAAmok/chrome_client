#!/usr/bin/env python3
"""Compares two ``bench-concurrency.py`` payloads, cell by cell.

Why this exists: every performance claim in this project is a delta between
two builds on the same machine, and a delta read off two separate CI runs is
noise -- the runner changes, the neighbour changes, the clock changes.  This
tool takes two payloads produced on one runner, in one job, and reports the
per-cell difference plus a pass/fail gate.

Usage:
    python tools/compare-bench.py --base base.json --head head.json \
        --markdown-out ab.md --json-out ab.json

Exit status:
    0  no chrome_client cell regressed beyond the threshold
    1  at least one chrome_client cell regressed
    2  the inputs cannot be compared (different machines, no common cells)

A "regression" is one of:
    * rps falls by more than --threshold percent
    * p50_ms rises by more than --threshold percent

The gate only looks at ``chrome_client`` rows.  A competitor's row moving is
reported, never gated: this job exists to judge this project's change.
"""

from __future__ import annotations

import argparse
import json
import sys

#: Fields that identify one cell.  A row is compared only with the row that
#: shares all of them.
KEY = ("library", "scenario", "mode", "concurrency")

#: (field, better direction, label).  ``direction`` is +1 when larger is
#: better and -1 when smaller is better.
METRICS = (
    ("rps", 1, "req/s"),
    ("p50_ms", -1, "p50"),
    ("p95_ms", -1, "p95"),
    ("p99_ms", -1, "p99"),
)


def load(path):
    """Loads one payload and returns ``(payload, {key: row})``."""
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
    rows = payload.get("rows") if isinstance(payload, dict) else payload
    cells = {}
    for row in rows or ():
        if "error" in row:
            continue
        cells[tuple(row.get(field) for field in KEY)] = row
    return payload, cells


def percent(head, base):
    """Returns the relative change from *base* to *head*, or ``None``."""
    if not base:
        return None
    return (head - base) * 100.0 / base


def describe(delta, direction, threshold):
    """Returns a short verdict for one metric's delta."""
    if delta is None:
        return "n/a"
    if direction > 0:
        if delta <= -threshold:
            return "**-%.1f%%**" % abs(delta)
        return "%+.1f%%" % delta
    if delta >= threshold:
        return "**+%.1f%%**" % delta
    return "%+.1f%%" % delta


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", required=True, help="payload of the baseline build")
    parser.add_argument("--head", required=True, help="payload of the candidate build")
    parser.add_argument("--threshold", type=float, default=5.0,
                        help="percent beyond which a chrome_client cell regresses")
    parser.add_argument("--label-base", default="base")
    parser.add_argument("--label-head", default="head")
    parser.add_argument("--markdown-out", default=None)
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args(argv)

    base_payload, base_cells = load(args.base)
    head_payload, head_cells = load(args.head)

    machine = (base_payload.get("machine"), head_payload.get("machine"))
    if machine[0] != machine[1]:
        print("cannot compare: %s vs %s machines" % machine, file=sys.stderr)
        return 2

    common = sorted(set(base_cells) & set(head_cells),
                    key=lambda key: (str(key[1]), str(key[2]), key[3] or 0,
                                     str(key[0])))
    if not common:
        print("cannot compare: no cell appears in both payloads", file=sys.stderr)
        return 2

    rows = []
    regressions = []
    for key in common:
        base_row, head_row = base_cells[key], head_cells[key]
        row = {
            "library": key[0], "scenario": key[1], "mode": key[2],
            "concurrency": key[3],
            "base": {field: base_row.get(field) for field, _d, _l in METRICS},
            "head": {field: head_row.get(field) for field, _d, _l in METRICS},
            "delta_percent": {
                field: percent(head_row.get(field) or 0.0,
                               base_row.get(field) or 0.0)
                for field, _d, _l in METRICS
            },
        }
        rows.append(row)
        if key[0] != "chrome_client":
            continue
        rps_delta = row["delta_percent"]["rps"]
        p50_delta = row["delta_percent"]["p50_ms"]
        if rps_delta is not None and rps_delta <= -args.threshold:
            regressions.append((key, "req/s", rps_delta))
        if p50_delta is not None and p50_delta >= args.threshold:
            regressions.append((key, "p50", p50_delta))

    lines = []
    lines.append("### %s vs %s（threshold %.1f%%）" % (
        args.label_head, args.label_base, args.threshold))
    lines.append("")
    lines.append("| library | scenario | mode | conc | req/s | p50 | p95 | p99 |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for row in rows:
        cells = []
        for field, direction, _label in METRICS:
            delta = row["delta_percent"][field]
            base_value = row["base"][field]
            head_value = row["head"][field]
            if delta is None or base_value is None or head_value is None:
                cells.append("n/a")
                continue
            cells.append("%.2f→%.2f (%s)" % (
                float(base_value), float(head_value),
                describe(delta, direction, args.threshold)))
        lines.append("| %s | %s | %s | %s | %s |" % (
            row["library"], row["scenario"], row["mode"],
            row["concurrency"], " | ".join(cells)))
    lines.append("")

    if regressions:
        lines.append("**regressions beyond %.1f%%:**" % args.threshold)
        for key, metric, delta in regressions:
            lines.append("- %s %s/%s conc=%s: %s %+.1f%%" % (
                key[0], key[1], key[2], key[3], metric, delta))
    else:
        lines.append("no chrome_client cell regressed beyond %.1f%%." % args.threshold)

    markdown = "\n".join(lines) + "\n"
    print(markdown)
    if args.markdown_out:
        with open(args.markdown_out, "w", encoding="utf-8") as handle:
            handle.write(markdown)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as handle:
            json.dump({"threshold": args.threshold, "rows": rows,
                       "regressions": [
                           {"cell": list(key), "metric": metric, "delta": delta}
                           for key, metric, delta in regressions]},
                      handle, indent=2, sort_keys=True)
    return 1 if regressions else 0


if __name__ == "__main__":
    sys.exit(main())
