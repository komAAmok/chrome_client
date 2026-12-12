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
    1  a chrome_client cell regressed, or the candidate produced no
       measurement for a cell the baseline did measure
    2  no verdict is possible: different machines, different measurement
       profiles, no common cells, a baseline-side failure, or a non-candidate
       cell missing from the head

A "regression" is one of:
    * rps falls by more than --threshold percent
    * p50_ms rises by more than --threshold percent
    * the candidate has no row for a chrome_client cell the baseline measured
      (a scenario that failed, timed out or vanished is not a pass)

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
    """Loads one payload and returns ``(payload, {key: row}, {key: error})``.

    A row carrying ``"error"`` has no numbers, so it cannot be compared.  It is
    kept in the error map instead of being dropped: dropping it made a cell the
    candidate failed disappear from the intersection, and the gate then passed
    on whatever cells were left.  That is the failure this tool exists to catch,
    so an error is data about the run, not a row to discard.
    """
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
    rows = payload.get("rows") if isinstance(payload, dict) else payload
    cells = {}
    errors = {}
    for row in rows or ():
        key = tuple(row.get(field) for field in KEY)
        if "error" in row:
            errors[key] = str(row["error"])
            continue
        cells[key] = row
    return payload, cells, errors


def machine_of(payload):
    """Returns the payload's machine label, or ``None``.

    A bare list of rows is a payload the loader accepts, so ``.get`` on it
    raised AttributeError where the contract promises exit 2.
    """
    if isinstance(payload, dict):
        return payload.get("machine")
    return None


def machine_arch(label):
    """Returns the architecture part of a machine label, or ``None``.

    Payloads written before the host name was added carry the bare
    architecture (``x86_64``); newer ones carry ``node/arch``.  The bare form
    can only be checked for architecture, so it still compares -- otherwise
    every payload produced before the fix would be refused.
    """
    if not label:
        return None
    return label.rsplit("/", 1)[-1]


def same_machine(left, right):
    """Returns whether two machine labels may describe the same machine."""
    if left is None or right is None:
        return False
    if left == right:
        return True
    # A bare-arch label names no host, so all it can prove is the arch.  Two
    # labels that both name a host must match exactly.
    named = "/" in left and "/" in right
    return not named and machine_arch(left) == machine_arch(right)


def percent(head, base):
    """Returns the relative change from *base* to *head*, or ``None``.

    ``None`` means not measurable.  A missing metric used to be read as 0.0,
    which turned an absent p50 into a -100% "improvement" and an absent rps
    into a -100% "regression".
    """
    if head is None or base is None or not base:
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

    base_payload, base_cells, base_errors = load(args.base)
    head_payload, head_cells, head_errors = load(args.head)

    machine = (machine_of(base_payload), machine_of(head_payload))
    if not same_machine(machine[0], machine[1]):
        # No label on both sides is not evidence of the same machine; it is
        # the absence of evidence, and this tool exists to refuse that.
        print("cannot compare: machine label %r vs %r" % machine,
              file=sys.stderr)
        return 2

    common = sorted(set(base_cells) & set(head_cells),
                    key=lambda key: (str(key[1]), str(key[2]), key[3] or 0,
                                     str(key[0])))
    if not common:
        print("cannot compare: no cell appears in both payloads", file=sys.stderr)
        return 2

    # Throughput at 400 requests is not throughput at 4000: warmup shares
    # differ, the fixture's queue differs.  Two payloads measured with
    # different parameters are not an A/B.  A payload that does not say which
    # profile it used (older tool) is compared as before.
    base_profile = base_payload.get("profile")
    head_profile = head_payload.get("profile")
    if (base_profile is not None and head_profile is not None
            and base_profile != head_profile):
        print("cannot compare: profile %r vs %r" % (base_profile, head_profile),
              file=sys.stderr)
        return 2

    # A cell the baseline measured and the candidate did not is not "absent
    # from both payloads": the candidate failed, timed out, or stopped emitting
    # that scenario.  That is a regression -- the change made a measurement
    # disappear -- and the gate has to say so instead of comparing the rest and
    # passing.  A baseline-side failure is the other case: there is no verdict
    # to give, and calling it a pass would be a lie.
    missing_head = []
    broken_elsewhere = []
    for key in sorted(set(base_cells) | set(base_errors),
                      key=lambda key: (str(key[1]), str(key[2]), key[3] or 0,
                                       str(key[0]))):
        if key in base_errors:
            broken_elsewhere.append((key, "baseline: " + base_errors[key]))
            continue
        if key in head_cells:
            continue
        reason = head_errors.get(key, "missing from the candidate payload")
        if key[0] == "chrome_client":
            missing_head.append((key, reason))
        else:
            broken_elsewhere.append((key, reason))
    for key in sorted(set(head_errors) - set(base_cells) - set(base_errors),
                      key=lambda key: (str(key[1]), str(key[2]), key[3] or 0,
                                       str(key[0]))):
        # A head cell that failed where the baseline never ran one says nothing
        # about speed, and it is not a clean "missing measurement" either.
        broken_elsewhere.append((key, head_errors[key]))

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
                field: percent(head_row.get(field), base_row.get(field))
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
    if missing_head:
        lines.append("")
        lines.append("**no measurement from the candidate:**")
        for key, reason in missing_head:
            lines.append("- %s %s/%s conc=%s: %s" % (
                key[0], key[1], key[2], key[3], reason))
    if broken_elsewhere:
        lines.append("")
        lines.append("**could not be compared (no verdict on the candidate):**")
        for key, reason in broken_elsewhere:
            lines.append("- %s %s/%s conc=%s: %s" % (
                key[0], key[1], key[2], key[3], reason))

    markdown = "\n".join(lines) + "\n"
    print(markdown)
    if args.markdown_out:
        with open(args.markdown_out, "w", encoding="utf-8") as handle:
            handle.write(markdown)
    verdict = 0
    if regressions or missing_head:
        verdict = 1
    elif broken_elsewhere:
        verdict = 2
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as handle:
            json.dump({"threshold": args.threshold, "rows": rows,
                       "regressions": [
                           {"cell": list(key), "metric": metric, "delta": delta}
                           for key, metric, delta in regressions],
                       "missing_from_head": [
                           {"cell": list(key), "reason": reason}
                           for key, reason in missing_head],
                       "uncomparable": [
                           {"cell": list(key), "reason": reason}
                           for key, reason in broken_elsewhere]},
                      handle, indent=2, sort_keys=True)
    return verdict


if __name__ == "__main__":
    sys.exit(main())
