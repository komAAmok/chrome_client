#!/usr/bin/env python3
"""Enforces section 1.1: what the Core or Rust can do must not live in a binding.

The architecture diagram is an ownership table, not a suggestion. This gate makes
that table checkable by looking for the two shapes the rule forbids:

  1. A binding re-parsing bytes the Core already parsed. The Core hands out
     `HttpResponseHeaders::raw_headers()` and the facade splits it again, which
     means two implementations of the same grammar.

  2. A binding keeping a spec table (forbidden headers, hop-by-hop fields,
     status mappings) that the Core could enforce once for every language.

It cannot decide "should this move" by reading code, so it does not pretend to:
every violation that is knowingly still in place must be listed in KNOWN with a
reason and a review pointer, exactly as AGENTS section 1.1 requires. A new one
fails, and so does a stale entry that no longer matches anything -- otherwise the
list would silently describe a tree that no longer exists.

A pattern anchored at ``^NAME =`` DECLARES a table, and one file needs at most
one of those. The first version used ``re.search``, which reports one hit
however many times the name is bound, and the key is ``(path, pattern_index)``
-- so a second declaration of the same table in the same file collapsed onto
the first and the gate printed "passed". Declarations are counted now; call-site
patterns are not, because those legitimately repeat.

    python3 tools/audit-layer-ownership.py
    python3 tools/audit-layer-ownership.py --json
"""

import argparse
import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
BINDINGS = ROOT / "bindings"

# Patterns that indicate a binding is doing a layer's job. Each carries the rule
# it violates so the message says why rather than just what.
PATTERNS = (
    (r"def parse_raw_headers\(",
     "re-parses the Core's raw header block in a binding (section 1.1 rule 2)"),
    (r"_negotiated_http_version\(",
     "derives the negotiated protocol in a binding (section 1.1 rule 3)"),
    (r"http_version_from_status_line\(",
     "reads the protocol off the status line (section 1.1 rule 2)"),
    (r"reason_from_status_line\(",
     "re-derives the reason phrase from the status line (section 1.1 rule 2)"),
    (r"^_HOP_BY_HOP_HEADERS\s*=",
     "keeps a hop-by-hop header table in a binding (section 1.1 rule 4)"),
    (r"^_CORE_OWNED_HEADERS\s*=",
     "keeps a Core-owned header table in a binding (section 1.1 rule 4)"),
    (r"^_FORBIDDEN_WS_HEADERS\s*=",
     "keeps a WebSocket handshake header table in a binding (section 1.1 rule 4)"),
    (r"^_STATUS_[A-Z_]*\s*=\s*[{]",
     "keeps a status/reason mapping table in a binding (section 1.1 rule 4)"),
    (r"^_REASON_[A-Z_]*\s*=\s*[{]",
     "keeps a reason-phrase mapping table in a binding (section 1.1 rule 4)"),
    # The five below were in the tree and invisible: the patterns above all
    # require a leading underscore, so a table named REASONS or a pair of
    # profile-range constants read as ordinary code. Every one of them is a
    # language-independent answer (which status has which phrase, which Chrome
    # majors exist, which of them send the priority header, which header block a
    # profile sends), so a Go binding would have to reproduce it -- section 1.1's
    # main test, not its wording.
    (r"^REASONS\s*=\s*[{]",
     "keeps a status/reason mapping table in a binding (section 1.1 rule 4)"),
    (r"^LATEST_CHROME\s*=",
     "restates the Core's newest profile major as a binding constant "
     "(section 1.1 rule 4)"),
    (r"^OLDEST_CHROME\s*=",
     "restates the Core's oldest profile major as a binding constant "
     "(section 1.1 rule 4)"),
    (r"^PRIORITY_HEADER_MIN_CHROME\s*=",
     "restates a per-profile Core table rule as a boundary constant "
     "(section 1.1 rule 4)"),
    (r"^CAPTURED_HEADERS\s*=\s*[{]",
     "keeps a per-profile captured header block in a binding "
     "(section 1.1 rule 4)"),
)

# Every violation still in the tree. Each entry is (file, pattern index, reason).
# The reason must name what the Core cannot do yet and where to re-check it;
# "not migrated yet" is not a reason, it is the absence of one.
KNOWN = {
    ("bindings/python/chrome_client/_python_impl/models.pyi", 0): (
        "the stub declares the same helper the implementation still needs;",
        "both go when the response carries a structured header list."),
    ("bindings/python/chrome_client/_python_impl/models.pyi", 2): (
        "the stub declares the status-line fallback used on redirect hops."),
    ("bindings/python/chrome_client/_python_impl/models.pyi", 3): (
        "the stub declares the reason-phrase fallback; see the .py entry."),
    ("bindings/python/chrome_client/_python_impl/sessions.py", 1): (
        "the call site of the fallback described in models.py above: it passes",
        "the Core value when there is one, and _negotiated_http_version only",
        "for a hop the Core never saw."),
    ("bindings/python/chrome_client/_python_impl/sessions.py", 3): (
        "the call site that fills Response.reason; same ABI gap as models.py."),    ("bindings/python/chrome_client/_python_impl/models.py", 0): (
        "the response callback now carries mn_header_t fields, so this is only",
        "reached for a redirect hop: on_redirect still receives the raw block",
        "and nothing else. Re-check when mn_request_redirect_fn gains the field",
        "array (core/abi/minicronet.h, mn_request_redirect_fn)."),
    ("bindings/python/chrome_client/_python_impl/models.py", 1): (
        "kept only for the redirect hops and cache hits where no Core response",
        "exists to ask; the value itself now comes from",
        "mn_request_negotiated_protocol (sessions.py _finalize)."),
    ("bindings/python/chrome_client/_python_impl/models.py", 2): (
        "same fallback as above: only used when the Core answers UNKNOWN."),
    ("bindings/python/chrome_client/_python_impl/models.py", 3): (
        "on_response now passes the reason phrase, so this is only used for a",
        "redirect hop, which has the raw block but no parsed reason."),
    ("bindings/python/chrome_client/_python_impl/status_codes.py", 9): (
        "the response path takes mn_request_response_fn's reason_phrase; this",
        "table only answers for a redirect hop, and mn_request_redirect_fn",
        "carries no reason. Re-check that signature in",
        "core/abi/minicronet.h when the hop gets one."),
    ("bindings/python/chrome_client/_python_impl/impersonate.py", 10): (
        "the ABI cannot be asked which profile majors the Core knows:",
        "kLastProfileMajor lives in core/source/minicronet.cc and the accepted",
        "range is in profile_table_generated.h. Re-check when an ABI getter for",
        "the profile range exists; until then this constant can drift above it"),
    ("bindings/python/chrome_client/_python_impl/impersonate.py", 11): (
        "same gap from the other end: OLDEST_CHROME is the first generated",
        "profile major and has no query surface."),
    ("bindings/python/chrome_client/_python_impl/impersonate.py", 12): (
        "send_priority_header is a per-profile boolean in",
        "core/source/minicronet/profile_table_generated.h with no getter; this",
        "constant restates where the boundary is. Re-check that table when an",
        "ABI query for it exists."),
    ("bindings/python/chrome_client/_python_impl/client_hints.py", 13): (
        "the Core's own copy is kBrowserHeaderSet_0..72 in",
        "profile_table_generated.h, but no ABI hands it out and the facade",
        "injects the block itself (bindings/python/src/lib.rs, the",
        "inject_client_hints note). Re-check that note; while both copies",
        "exist, tools/audit-header-table-parity.py keeps them equal."),
}


def sources():
    """Yields (relative path, text) for every binding source file."""
    suffixes = {".py", ".pyi", ".go", ".ts", ".js", ".rs"}
    for path in sorted(BINDINGS.rglob("*")):
        if not path.is_file() or path.suffix not in suffixes:
            continue
        if "target" in path.parts or "node_modules" in path.parts:
            continue
        # A test is allowed to name a rule it is checking; the rule under audit is
        # the shipped binding, not its assertions.
        if path.name.startswith("test_") or "tests" in path.parts:
            continue
        try:
            yield str(path.relative_to(ROOT)), path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    found = {}
    duplicates = []
    for relative, text in sources():
        for index, (pattern, why) in enumerate(PATTERNS):
            hits = len(re.findall(pattern, text, re.MULTILINE))
            if not hits:
                continue
            found[(relative, index)] = why
            # A pattern anchored at ``^NAME =`` declares a table, and one file
            # needs exactly one. re.search reported a single hit however many
            # times the name was bound, and the key is (path, pattern_index),
            # so a second definition in the same file was invisible: measured
            # with two ``^_CORE_OWNED_HEADERS =`` blocks in one module, the
            # gate printed "passed". The call-site patterns are excluded --
            # those legitimately appear many times in one file.
            if pattern.startswith("^") and hits > 1:
                duplicates.append((relative, index, hits))

    failures = []
    for key, why in sorted(found.items()):
        if key not in KNOWN:
            failures.append(
                f"{key[0]}: {why}\n"
                "    not in KNOWN: either move it into the Core, or record here "
                "what the Core cannot do yet and where to re-check (AGENTS 1.1)")
    stale = [key for key in KNOWN if key not in found]
    for key in sorted(stale):
        failures.append(
            f"{key[0]}: KNOWN entry for pattern {key[1]} matches nothing now; "
            "the migration happened or the pattern rotted -- delete the entry")

    for relative, index, count in duplicates:
        failures.append(
            "%s: pattern %d declares its table %d times; one is the reviewed "

            "        site, the rest are unreviewed" % (relative, index, count))

    report = {"violations": len(found), "known": len(KNOWN), "stale": len(stale),
              "duplicate_definitions": len(duplicates)}
    if args.json:
        print(json.dumps(report, indent=1))
    if failures:
        print("layer ownership audit FAILED:", file=sys.stderr)
        for failure in failures:
            print("  " + failure, file=sys.stderr)
        return 1

    print(f"layer ownership audit passed: {len(found)} layer-crossing sites, all "
          f"recorded in KNOWN with the Core gap that blocks each one")
    return 0


if __name__ == "__main__":
    sys.exit(main())
