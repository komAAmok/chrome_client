#!/usr/bin/env python3
"""Turn raw wire captures into the validation report a profile needs.

A profile may only be activated when `wire_verified` holds, which means more
than "one handshake looked right". The gate has two halves:

  stable    values that must be byte-identical on every connection: the
            de-GREASEd cipher/group/signature lists, the extension set and the
            HTTP/2 settings fingerprint.
  stochastic values that must differ on every connection: client random,
            session id, extension order, GREASE values, key share and ECH
            payloads. A fixed value here would mean a seeded RNG, which the
            project forbids outright.

Input is a file of concatenated JSON objects as returned by tls.peet.ws
(`/api/all`), one per connection. The chrome_99--151 captures under `new/` use
the browserleaks schema instead and were verified by the original pipeline; this
tool deliberately accepts only one schema rather than guessing between them.

    tools/verify-wire-capture.py --profile chrome_152 \
        --captures profiles/chrome-152/captures.json \
        --out profiles/chrome-152/validation.json
"""

import argparse
import hashlib
import json
import re
import sys

GREASE_VALUES = {0x0A0A, 0x1A1A, 0x2A2A, 0x3A3A, 0x4A4A, 0x5A5A, 0x6A6A, 0x7A7A,
                 0x8A8A, 0x9A9A, 0xAAAA, 0xBABA, 0xCACA, 0xDADA, 0xEAEA, 0xFAFA}

# Connections that resume a session carry pre_shared_key; the first one cannot.
# It is therefore expected to vary and is excluded from the stable extension set.
RESUMPTION_EXTENSIONS = {41}

MIN_CONNECTIONS = 3


def read_records(path):
    """Reads concatenated JSON objects, which is how the endpoint is usually saved."""
    raw = open(path, encoding="utf-8").read()
    decoder = json.JSONDecoder()
    records, index = [], 0
    while index < len(raw):
        while index < len(raw) and raw[index] in " \t\r\n":
            index += 1
        if index >= len(raw):
            break
        record, index = decoder.raw_decode(raw, index)
        records.append(record)
    return records


def is_grease(value):
    text = str(value)
    if "GREASE" in text:
        return True
    match = re.fullmatch(r"0x([0-9a-fA-F]{1,4})", text)
    return bool(match) and int(match.group(1), 16) in GREASE_VALUES


def extension_id(name):
    """Extension id from a display name like 'key_share (51)' or 'Unknown extension 51764'."""
    match = re.search(r"\((?:0x)?([0-9a-fA-F]+)\)\s*$", name)
    if match:
        token = match.group(1)
        return int(token, 16) if re.search(r"[a-fA-F]", token) else int(token)
    match = re.search(r"(\d+)\s*$", name)
    return int(match.group(1)) if match else None


def degrease(values):
    return [v for v in values if not is_grease(v)]


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True).encode()).hexdigest()


def extension(record, wanted):
    for item in record["tls"]["extensions"]:
        if extension_id(item["name"]) == wanted:
            return item
    return {}


def ech_payload(record):
    """The ECH GREASE extension payload, in either shape the endpoint reports.

    The capture endpoint has returned extension 65037 two ways: as the raw
    payload hex in a ``data`` field (every set imported up to chrome_158), and
    — from the 159-era endpoint — as the *parsed* handshake fields
    (``type``/``kdf``/``aead``/``config_id``/``enc``/``payload_length``) with no
    ``data`` at all.

    Reading only ``data`` made the second shape None on every connection, and
    the stochastic check then reported "ech_digest: 1 distinct" — failing a
    valid capture set as if its RNG were seeded, and blaming the wire for a
    reader that did not know the format. Measured on the chrome_159 set: six
    connections whose ``enc`` values are all different (17db…, d8f6…, ff31…,
    89d5…, ef55…, d11f…) were reported as one.

    A third shape is a hard error rather than a silent None, because "the
    extension is absent" and "this reader does not understand it" must not
    look alike.
    """
    item = extension(record, 65037)
    if not item:
        return None
    raw = item.get("data")
    if raw:
        return raw
    if all(key in item for key in ("config_id", "enc", "payload_length")):
        # Canonical re-encoding of the parsed form. Only two properties are
        # compared downstream -- present/absent, and whether six connections
        # differ -- so the fields that make a GREASE payload unique are enough.
        return "|".join(str(item.get(key)) for key in
                        ("config_id", "enc", "payload_length"))
    raise SystemExit(
        "tls extension 65037 is present but carries neither a data payload "
        "nor the parsed fields (config_id/enc/payload_length): cannot tell "
        "whether the six connections agree. Teach describe() this endpoint's "
        "shape instead of reading it as absent. Keys: " + str(sorted(item)))


def describe(record):
    tls = record["tls"]
    ids = [extension_id(e["name"]) for e in tls["extensions"]]
    return {
        "extension_ids": ids,
        "extension_set": sorted(i for i in ids
                                if i is not None and i not in GREASE_VALUES),
        "grease_values": [i for i in ids if i in GREASE_VALUES],
        "ciphers": degrease(tls["ciphers"]),
        "groups": degrease(extension(record, 10).get("supported_groups", [])),
        "signature_algorithms": degrease(
            extension(record, 13).get("signature_algorithms", [])),
        "client_random": tls.get("client_random"),
        "session_id": tls.get("session_id"),
        "key_share_digest": digest(extension(record, 51).get("shared_keys")),
        # None, not a digest of None: "this release does not send the
        # extension" and "this release sent a fixed payload" must not hash to
        # the same value, or a release without ECH looks seeded.
        "ech_digest": (digest(ech_payload(record))
                       if extension(record, 65037) else None),
        "trust_anchors_payload": extension(record, 51764).get("data"),
        "http2_fingerprint": record.get("http2", {}).get("akamai_fingerprint"),
        "user_agent": record.get("user_agent"),
        "source_port": record.get("tcpip", {}).get("tcp_syn", {}).get("src_port"),
    }


# First release whose ClientHello carries ECH GREASE. Mirrors ech_enabled in
# core/source/minicronet/profile_table_generated.h, which is false for every
# profile before it; tools/audit-padding-rule.py and the alignment evidence
# assert the wire side of the same boundary.
ECH_FIRST_MAJOR = 119


def profile_major(profile_id):
    """The Chromium major a chrome_<major> id names, or -1 if it does not."""
    _, _, suffix = profile_id.partition('_')
    return int(suffix) if suffix.isdigit() else -1


STABLE_FIELDS = ["ciphers", "groups", "signature_algorithms",
                 "http2_fingerprint", "trust_anchors_payload", "user_agent"]
# ech_digest is deliberately absent from this list: ECH GREASE only rides the
# wire from the release that first sent it, and treating "this release has no
# ECH extension" as "this release seeded its ECH payload" made every profile
# before that release unwireable. It is checked only when the extension is
# actually present, below.
STOCHASTIC_FIELDS = ["client_random", "session_id", "extension_ids",
                     "grease_values", "key_share_digest"]


def verify(profile_id, records):
    views = [describe(r) for r in records]
    report = {
        "profile_id": profile_id,
        "connections": len(views),
        "independent_source_ports": len({v["source_port"] for v in views}),
    }

    stable, mismatches = {}, {}
    for field in STABLE_FIELDS:
        values = {json.dumps(v[field], sort_keys=True) for v in views}
        stable[field] = len(values) == 1
        if len(values) != 1:
            mismatches[field] = sorted(values)

    # The extension set may differ by exactly the resumption extensions, because
    # only the first connection of a run has no ticket to offer.
    sets = [frozenset(v["extension_set"]) for v in views]
    base = min(sets, key=len)
    extra = {i for s in sets for i in (s - base)}
    stable["extension_set"] = extra <= RESUMPTION_EXTENSIONS
    if not stable["extension_set"]:
        mismatches["extension_set"] = sorted(extra - RESUMPTION_EXTENSIONS)

    unique = {f: len({json.dumps(v[f], sort_keys=True) for v in views})
              for f in STOCHASTIC_FIELDS}

    report["stable_expectations"] = {
        "cipher_suites": views[0]["ciphers"],
        "supported_groups": views[0]["groups"],
        "signature_algorithms": views[0]["signature_algorithms"],
        "extension_set": sorted(base),
        "resumption_extensions_observed": sorted(extra),
        "http2_fingerprint": views[0]["http2_fingerprint"],
        "trust_anchors_payload_bytes":
            len(views[0]["trust_anchors_payload"] or "") // 2,
    }
    report["matches"] = stable
    report["mismatches"] = mismatches
    # ECH randomness is only a claim this gate can make for releases that
    # actually emit the extension. When they do, the payload must vary like any
    # other stochastic field; when they do not, the check is not applicable.
    #
    # "Not applicable" is only honest for a release that never sent ECH. The
    # first release that does is fixed in the profile table (ech_enabled is
    # false for every profile before chrome_119 and true from chrome_119), so a
    # later profile that stops emitting the extension is a failure, not an
    # absence: making the check conditional on presence alone would let a
    # regression hide as "not applicable" and still report wire_verified.
    ech_present_count = sum(1 for view in views if view["ech_digest"] is not None)
    ech_present = ech_present_count > 0
    expected_ech = profile_major(profile_id) >= ECH_FIRST_MAJOR
    if expected_ech and not ech_present:
        mismatches["ech_present"] = {
            "expected": f"extension 0xfe0d on every connection from chrome_{ECH_FIRST_MAJOR}",
            "actual": "absent on all connections",
        }
    elif ech_present:
        ech_unique = len({view["ech_digest"] for view in views})
        unique["ech_digest"] = ech_unique
        if ech_unique < len(views):
            mismatches["ech_digest"] = {
                "expected": f"{len(views)} distinct payloads across connections",
                "actual": f"{ech_unique} distinct",
            }
    report["stochastic"] = {
        "unique_counts": unique,
        "minimum_required": MIN_CONNECTIONS,
        "fixed_seed_allowed": False,
        "ech_extension_present": ech_present,
        "multi_connection_randomness_verified":
            all(count >= MIN_CONNECTIONS for count in unique.values()),
        "grease_present": all(v["grease_values"] for v in views),
    }
    # mismatches is part of this condition, not just a report field: the ECH
    # boundary lands there without going through `stable`, so leaving it out
    # would let a profile that lost its ECH extension keep wire_verified True.
    report["wire_verified"] = bool(
        len(views) >= MIN_CONNECTIONS
        and report["independent_source_ports"] == len(views)
        and all(stable.values())
        and not mismatches
        and report["stochastic"]["multi_connection_randomness_verified"]
        and report["stochastic"]["grease_present"])
    return report


REQUIRED_TLS_FIELDS = ("client_random", "session_id", "ciphers", "extensions")


def check_schema(records, path):
    """Rejects a capture in a different schema instead of reporting empty values."""
    for index, record in enumerate(records, 1):
        tls = record.get("tls")
        if not isinstance(tls, dict):
            raise SystemExit(f"{path}: record {index} has no tls object")
        missing = [f for f in REQUIRED_TLS_FIELDS if f not in tls]
        if missing:
            raise SystemExit(
                f"{path}: record {index} is missing tls.{', tls.'.join(missing)}; "
                "this tool expects the tls.peet.ws /api/all schema")
        if "akamai_fingerprint" not in record.get("http2", {}):
            raise SystemExit(
                f"{path}: record {index} has no http2.akamai_fingerprint; "
                "this tool expects the tls.peet.ws /api/all schema")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--captures", required=True)
    parser.add_argument("--out")
    args = parser.parse_args()

    records = read_records(args.captures)
    if not records:
        raise SystemExit(f"{args.captures}: no capture records")
    check_schema(records, args.captures)
    report = verify(args.profile, records)

    print(f"{report['profile_id']}: {report['connections']} connections, "
          f"{report['independent_source_ports']} distinct source ports")
    for field, ok in report["matches"].items():
        print(f"  stable     {field:24} {'ok' if ok else 'MISMATCH'}")
    for field, count in report["stochastic"]["unique_counts"].items():
        ok = count >= MIN_CONNECTIONS
        print(f"  stochastic {field:24} {count} unique "
              f"{'ok' if ok else f'NEED >= {MIN_CONNECTIONS}'}")
    print(f"  wire_verified: {report['wire_verified']}")

    text = json.dumps(report, indent=2, sort_keys=True)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text + "\n")
        print(f"wrote {args.out}")
    return 0 if report["wire_verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
