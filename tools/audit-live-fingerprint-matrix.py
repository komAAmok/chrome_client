#!/usr/bin/env python3
"""Live fingerprint matrix for chrome_86 .. chrome_156.

The per-profile alignment tool answers one question at a time.  This one runs
the whole range and keeps three outcomes apart:

  PASS       every comparable fingerprint field matched a captured reference.
  PARTIAL    the client side matched, but the endpoint no longer exposes the
             field the old capture recorded (for example a newer HTTP/3 frame
             set changes h3_hash).
  BLOCKED    this host could not make a valid observation: a TCP TLS gateway
             intercepted the connection, or the endpoint stopped negotiating
             the protocol the reference was captured with.
  FAIL       a stable client field differs from the reference.
  UNSUPPORTED  an evidenced unsupported protocol was correctly refused;
               no fingerprint was observed.

A BLOCKED or PARTIAL result is not a pass.  It is also not a fingerprint
mismatch, and conflating the two is how an endpoint change becomes a false bug
report.

Typical use in a cloud runner:

    cargo build --release -p minicronet --example fingerprint_probe
    python3 tools/audit-live-fingerprint-matrix.py \
        --from-major 86 --to-major 156 --protocols h2,h3 \
        --repeat 1 --delay 0.5 --retry 3 --out fingerprint-matrix.json

The h2 reference was captured from a browser free to negotiate.  A server that
no longer agrees to h2 makes the h2 settings unobservable; this tool reports
that as BLOCKED instead of comparing the fallback HTTP/1.1 ClientHello with an
h2 capture.  h3 is independent of that TCP path.
"""

from __future__ import annotations

import argparse
import copy
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import profile_captures as pc  # noqa: E402

PROBE = ROOT / "target/release/examples/fingerprint_probe"
CORE_DIR = ROOT / "core/binaries/linux-x86_64"
DEFAULT_URL = {
    "h1": "https://tls.peet.ws/api/all",
    "h2": "https://tls.peet.ws/api/all",
    "h3": "https://quic.tools.scrapfly.io/api/fp/quic",
}
PROBE_PROTOCOL = {"h1": "h1", "h2": "native", "h3": "h3"}

# The reference captures are Windows.  The same release also ships a Linux
# build, whose only wire difference is HTTP/2 SETTINGS_ENABLE_PUSH: Linux omits
# it through 106 and sends it from 107.  profiles/linux/identity.json records
# that boundary as the fact source; never hard-code a major here.
ACTIVE_PLATFORM = "windows"
_MISSING = object()


def linux_identity(major):
    path = ROOT / "profiles/linux/identity.json"
    if not path.is_file():
        return None
    data = json.loads(path.read_text())
    for row in data.get("profiles", []):
        if int(row.get("major", -1)) == int(major):
            return row
    return None


def adapt_reference_for_platform(major, protocol, reference):
    """Return a reference shaped for ACTIVE_PLATFORM.

    Windows is the stored reference and passes through unchanged.  On Linux the
    SETTINGS_ENABLE_PUSH line is removed at releases whose identity row says the
    Linux build does not send it.  A missing or disagreeing identity row is left
    alone so the live probe is compared against the real capture, not a guess.
    """
    if ACTIVE_PLATFORM != "linux" or protocol != "h2":
        return reference
    row = linux_identity(major)
    if row is None or row.get("linux_send_http2_enable_push_setting") is not False:
        return reference
    adapted = []
    for record in reference:
        clone = copy.deepcopy(record)
        for frame in (clone.get("http2") or {}).get("sent_frames") or []:
            if frame.get("frame_type") == "SETTINGS" and isinstance(frame.get("settings"), list):
                frame["settings"] = [line for line in frame["settings"]
                                     if "ENABLE_PUSH" not in str(line)]
        adapted.append(clone)
    return adapted

# GREASE is per-connection by design.  The stable comparison removes it; the
# stochastic check (not this matrix) is the place that asserts it was present.
# Supported groups are integers, so a hex-only test misses 19018/47802/... and
# makes every capture look self-inconsistent.
GREASE_VALUES = {0x0A0A + 0x1010 * index for index in range(16)}
GREASE_HEX = {f"{value:04x}" for value in GREASE_VALUES}


def is_grease(value) -> bool:
    if isinstance(value, int) and not isinstance(value, bool):
        return value in GREASE_VALUES
    text = str(value)
    if "GREASE" in text.upper():
        return True
    if text.isdigit():
        return int(text) in GREASE_VALUES
    lowered = text.lower()
    if lowered.startswith("0x"):
        return lowered[2:].zfill(4) in GREASE_HEX
    return False


def degrease(values):
    if values is _MISSING:
        return _MISSING
    if values is None:
        return None
    if isinstance(values, str):
        return None if is_grease(values) else values
    return [value for value in values if not is_grease(value)]


def value_id(value):
    """Normalise an extension value to its numeric id when it carries one.

    Captures spell the same group as ``X25519 (29)`` or ``X25519MLKEM768
    (4588)``; live responses use the same spelling but a newer endpoint may
    rename an unknown extension.  The wire id is the stable identity.
    """
    if isinstance(value, dict):
        return value.get("id") if value.get("id") is not None else value.get("name")
    if isinstance(value, int):
        return value
    text = str(value)
    match = re.search(r"\((?:0x)?([0-9a-fA-F]+)\)\s*$", text)
    if match:
        token = match.group(1)
        return int(token, 16) if re.search(r"[a-fA-F]", token) else int(token)
    return text


def extension_values(record, wanted_id: int):
    item = pc.extension(record, wanted_id)
    if item is None:
        return _MISSING
    for key in ("supported_groups", "signature_algorithms", "protocols",
                "versions", "data"):
        if key in item and item[key] is not None:
            value = item[key]
            if isinstance(value, dict):
                nested = ("protocol_name_list", "versions", "supported_groups",
                          "signature_algorithms")
                value = next((value[name] for name in nested if name in value),
                             _MISSING)
                if value is _MISSING:
                    continue
            return list(value or [])
    return _MISSING


def extension_ids(record):
    extensions = (record.get("tls") or {}).get("extensions", _MISSING)
    if extensions is _MISSING or extensions is None:
        return _MISSING
    result = []
    for item in extensions:
        name = item.get("name", "")
        if is_grease(name):
            continue
        identifier = pc.extension_id(name)
        if identifier is not None:
            result.append(identifier)
    return sorted(result)


def tls_view(record):
    tls = record.get("tls") or {}
    ciphers = tls.get("ciphers")
    if ciphers is None:
        suites = tls.get("cipher_suites", _MISSING)
        ciphers = ([item.get("name") for item in suites]
                   if suites is not _MISSING and suites is not None else _MISSING)
    groups = extension_values(record, 10)
    signatures = extension_values(record, 13)
    protocols = extension_values(record, 16)
    version_extension = pc.extension(record, 43)
    versions = (version_extension.get("versions", _MISSING)
                if version_extension is not None else _MISSING)
    extensions = tls.get("extensions", _MISSING)
    padding = pc.padding_length(record) if extensions is not _MISSING and extensions is not None else _MISSING
    return {
        "ciphers": degrease(ciphers),
        "extension_ids": extension_ids(record),
        "supported_versions": (_MISSING if versions is _MISSING or versions is None
                               else degrease(versions)),
        "supported_groups": (_MISSING if groups is _MISSING else
                             degrease([value_id(v) for v in groups])),
        "signature_algorithms": (_MISSING if signatures is _MISSING else
                                 degrease([value_id(v) for v in signatures])),
        "alpn": (_MISSING if protocols is _MISSING else
                 sorted(str(v) for v in protocols)),
        "padding_data_length": padding,
    }


def http2_settings(record):
    for frame in (record.get("http2") or {}).get("sent_frames") or []:
        if frame.get("frame_type") == "SETTINGS":
            settings = frame.get("settings", _MISSING)
            return _MISSING if settings is None else settings
    return _MISSING


def h3_settings(record):
    """The first HTTP/3 SETTINGS frame, with GREASE entries removed.

    Multiple SETTINGS frames are not expected.  Reading the first one keeps the
    comparison on the client's advertised settings even when the endpoint adds
    later control-stream frames to its report.
    """
    for frame in record.get("http3") or []:
        if str(frame.get("name", "")).upper() != "SETTINGS":
            continue
        kept = []
        settings = frame.get("settings", _MISSING)
        if settings is _MISSING or settings is None:
            return _MISSING
        for setting in settings:
            name = str(setting.get("name") or "")
            if "GREASE" in name.upper() or is_grease(name):
                continue
            if is_grease(setting.get("id")):
                continue
            kept.append([setting.get("id"), setting.get("value")])
        return kept
    return _MISSING


def h3_text_prefix(record):
    text = record.get("h3_text")
    return text.split("|", 1)[0] if isinstance(text, str) else _MISSING


def h3_frame_names(record):
    frames = record.get("http3", _MISSING)
    if frames is _MISSING or frames is None:
        return _MISSING
    return [str(frame.get("name", "")) for frame in frames]


def stable_json(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True)


def field_check(name, reference, actual, getter, allowed=None):
    expected_samples = [getter(record) for record in reference]
    actual_samples = [getter(record) for record in actual]
    return field_check_values(name, expected_samples, actual_samples,
                              allowed=allowed)


def field_check_values(name, expected_samples, actual_samples, allowed=None):
    expected_values = {stable_json(value) for value in expected_samples
                       if value is not _MISSING}
    actual_values = {stable_json(value) for value in actual_samples
                     if value is not _MISSING}

    def uncomparable(detail):
        return {
            "field": name, "status": "UNCOMPARABLE",
            "expected": [json.loads(value) for value in sorted(expected_values)],
            "actual": [json.loads(value) for value in sorted(actual_values)],
            "detail": detail,
        }

    if not expected_samples or any(value is _MISSING for value in expected_samples):
        return uncomparable("required reference samples or field are missing")
    if not actual_values:
        return uncomparable("no observation of this field")
    incomplete = any(value is _MISSING for value in actual_samples)
    if allowed is not None:
        # A known conditional field: every actual value must be one of the
        # values the reference era permits.  This is a narrowed exception, not
        # a general "anything in the reference passes" rule.
        outside = actual_values - allowed
        if any(value is _MISSING for value in expected_samples):
            return uncomparable("conditional reference field was not observable")
        if not outside and incomplete:
            return uncomparable("some observations omit this field")
        return {
            "field": name,
            "status": "PASS" if not outside else "FAIL",
            "expected": [json.loads(value) for value in sorted(allowed)],
            "actual": [json.loads(value) for value in sorted(actual_values)],
            "detail": "conditional padding era: the extension and its length "
                      "move together with the ECH GREASE payload",
        }
    if len(expected_values) != 1:
        return {
            "field": name,
            "status": "REFERENCE_UNSTABLE",
            "expected": sorted(expected_values),
            "actual": sorted(actual_values),
            "detail": "the captured reference disagrees with itself",
        }
    expected = next(iter(expected_values))
    if actual_values == {expected}:
        if incomplete:
            return uncomparable("some observations omit this field")
        return {
            "field": name,
            "status": "PASS",
            "expected": json.loads(expected),
            "actual": [json.loads(value) for value in sorted(actual_values)],
        }
    return {
        "field": name,
        "status": "FAIL",
        "expected": json.loads(expected),
        "actual": [json.loads(value) for value in sorted(actual_values)],
        "detail": "stable field differs from the captured reference",
    }


# Chrome 119..123 pads conditionally: the padding extension appears only when
# the per-connection ECH GREASE payload leaves the ClientHello inside the
# 256..511 byte window.  The existing align-live-fingerprint tool documents the
# same rule; without it, a reference that contains both variants looks
# self-inconsistent and every comparison in that era is a false FAIL.
CONDITIONAL_PADDING_ERA = range(119, 124)
CONDITIONAL_PADDING_WIDTH = {"h1": 52, "h2": 28}


def conditional_padding_allowed(major, protocol, field, reference):
    if protocol not in CONDITIONAL_PADDING_WIDTH:
        return None
    if major not in CONDITIONAL_PADDING_ERA:
        return None
    if field == "padding_data_length":
        return {stable_json(None), stable_json(CONDITIONAL_PADDING_WIDTH[protocol])}
    if field == "extension_ids":
        allowed = set()
        for record in reference:
            ids = tls_view(record)["extension_ids"]
            if ids is _MISSING:
                return None
            allowed.add(stable_json(ids))
            # The padding extension is id 21.  Some releases' captures contain
            # only the non-padded variant (122/123 h2), yet a live connection
            # can still land in the window and include it.  The rule is the
            # era, not the subset that happened to be captured.
            without = [identifier for identifier in ids if identifier != 21]
            with_padding = sorted(set(ids) | {21})
            allowed.add(stable_json(without))
            allowed.add(stable_json(with_padding))
        return allowed
    return None


TLS_FIELDS = (
    ("ciphers", lambda record: tls_view(record)["ciphers"]),
    ("extension_ids", lambda record: tls_view(record)["extension_ids"]),
    ("supported_versions", lambda record: tls_view(record)["supported_versions"]),
    ("supported_groups", lambda record: tls_view(record)["supported_groups"]),
    ("signature_algorithms",
     lambda record: tls_view(record)["signature_algorithms"]),
    ("alpn", lambda record: tls_view(record)["alpn"]),
    ("padding_data_length",
     lambda record: tls_view(record)["padding_data_length"]),
)

H2_FIELDS = TLS_FIELDS + (
    ("http2_settings", http2_settings),
)

# These captures use a different TLS schema from the TCP collector. Only
# the cipher list is read from that projection; empty TCP projections do not
# attest the other QUIC TLS fields.
H3_FIELDS = (TLS_FIELDS[0],
    ("ja4", lambda record: record.get("ja4") if record.get("ja4") is not None else _MISSING),
    ("quic_version", lambda record: ((record.get("quic") or {}).get("version")
                                     if (record.get("quic") or {}).get("version") is not None
                                     else _MISSING)),
    ("transport_parameters",
     lambda record: ((record.get("quic") or {}).get("transport_parameters")
                     if (record.get("quic") or {}).get("transport_parameters") is not None
                     else _MISSING)),
    ("h3_settings", h3_settings),
    ("h3_text_prefix", h3_text_prefix),
)


def classify_checks(checks):
    statuses = {check["status"] for check in checks}
    if not statuses:
        return "BLOCKED"
    if "FAIL" in statuses or "REFERENCE_UNSTABLE" in statuses:
        return "FAIL"
    if "BLOCKED" in statuses or "UNCOMPARABLE" in statuses:
        return "PARTIAL"
    return "PASS"


def check_sample_count(checks, records, repeat):
    if len(records) < repeat:
        checks.append({
            "field": "sample_count", "status": "UNCOMPARABLE",
            "expected": repeat, "actual": len(records),
            "detail": "fewer comparable connections than requested",
        })


def probe_env():
    env = dict(os.environ)
    env["LD_LIBRARY_PATH"] = str(CORE_DIR) + (
        ":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")
    # Always pass the platform explicitly. Leaving it unset makes the Core
    # resolve Auto to the host platform, so a Linux runner probing "windows"
    # would silently send a Linux identity against a Windows reference.
    env["MINICRONET_PLATFORM"] = ACTIVE_PLATFORM
    return env


def parse_probe_output(completed):
    text = (completed.stdout or "") + "\n" + (completed.stderr or "")
    start = text.find("{")
    if start < 0:
        return None, text.strip()[:400]
    try:
        return json.loads(text[start:]), None
    except json.JSONDecodeError as error:
        return None, f"probe JSON decode failed: {error}: {text[start:start + 200]}"


def run_probe(profile, protocol, url, timeout=120):
    if not PROBE.is_file():
        raise SystemExit(
            f"{PROBE} is missing; build it with cargo build --release "
            "-p minicronet --example fingerprint_probe")
    env = probe_env()
    env["MINICRONET_PROTOCOL"] = PROBE_PROTOCOL[protocol]
    try:
        completed = subprocess.run(
            [str(PROBE), profile, url],
            capture_output=True, text=True, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, {
            "exit": None,
            "error": f"probe timed out after {timeout} seconds",
            "timeout": True,
            "profile_unsupported": False,
            "quic_protocol_error": False,
            "alpn_error": False,
        }
    if completed.returncode != 0:
        text = ((completed.stderr or "") + "\n" + (completed.stdout or "")).strip()
        return None, {
            "exit": completed.returncode,
            "error": text[-600:],
            "profile_unsupported": "ProfileUnsupported" in text,
            "quic_protocol_error": "-356" in text,
            "alpn_error": "-122" in text,
        }
    record, error = parse_probe_output(completed)
    if error:
        return None, {"exit": 0, "error": error}
    return record, None


def run_repeated(profile, protocol, url, repeat, delay, retry):
    records = []
    errors = []
    for index in range(1, repeat + 1):
        if index > 1 and delay:
            time.sleep(delay)
        for attempt in range(1, retry + 2):
            record, error = run_probe(profile, protocol, url)
            if record is not None:
                records.append(record)
                break
            errors.append({"connection": index, "attempt": attempt,
                           "error": error})
            if error and error.get("quic_protocol_error") and attempt <= retry:
                time.sleep(delay or 2)
                continue
            break
    return records, errors


def tcp_issuer(host):
    """Return the peer issuer for host:443, without validating it.

    A cloud outbound gateway that terminates TLS re-signs the leaf.  Its issuer
    is the only reliable signal available before the fingerprint itself starts
    looking wrong, and naming that cause is the difference between a blocked
    observation and a false client defect.

    `ssl.getpeercert()` returns an empty dict when verification is disabled, so
    read the PEM issuer with the openssl CLI instead of guessing from the
    handshake alone.
    """
    try:
        completed = subprocess.run(
            ["openssl", "s_client", "-connect", f"{host}:443",
             "-servername", host],
            input="", capture_output=True, text=True, timeout=15)
        text = (completed.stdout or "") + "\n" + (completed.stderr or "")
        for line in text.splitlines():
            if line.strip().startswith("issuer="):
                return line.strip()[len("issuer="):].strip()
        return "unavailable: no issuer line in openssl output"
    except Exception as error:  # noqa: BLE001 - diagnostic only
        return f"unavailable: {error}"


def tcp_is_intercepted(issuer):
    text = (issuer or "").lower()
    return any(marker in text for marker in
               ("outbound-gateway", "volcengine", "alb-outbound"))


def blocked_network(protocol, issuer):
    return {
        "protocol": protocol,
        "status": "BLOCKED",
        "checks": [{
            "field": "network_tls",
            "status": "BLOCKED",
            "expected": "a direct TLS connection to the reference endpoint",
            "actual": issuer,
            "detail": "the peer certificate is issued by a TLS interception "
                      "gateway; TCP TLS fingerprint comparisons are not valid "
                      "on this host",
        }],
        "facts": {"network_tls_issuer": issuer,
                  "network_tls_intercepted": True},
    }


def compare_h2(major, reference, records):
    """Stable-field checks for records that actually negotiated HTTP/2."""
    if not reference or not records:
        return [field_check(name, reference, records, getter,
                            conditional_padding_allowed(major, "h2", name, reference))
                for name, getter in H2_FIELDS]
    expected_tls = [tls_view(record) for record in reference]
    actual_tls = [tls_view(record) for record in records]
    checks = []
    for name, getter in H2_FIELDS:
        if expected_tls and name in expected_tls[0]:
            expected_values = [view[name] for view in expected_tls]
            actual_values = [view[name] for view in actual_tls]
        else:
            expected_values = [getter(record) for record in reference]
            actual_values = [getter(record) for record in records]
        checks.append(field_check_values(
            name, expected_values, actual_values,
            conditional_padding_allowed(major, "h2", name, reference)))
    return checks


def compare_h1(major, reference, records):
    """Stable-field checks for a forced HTTP/1.1 ClientHello."""
    if not reference or not records:
        return [field_check(name, reference, records, getter,
                            conditional_padding_allowed(major, "h1", name, reference))
                for name, getter in TLS_FIELDS]
    expected_tls = [tls_view(record) for record in reference]
    actual_tls = [tls_view(record) for record in records]
    checks = []
    for name, _ in TLS_FIELDS:
        checks.append(field_check_values(
            name, [view[name] for view in expected_tls],
            [view[name] for view in actual_tls],
            conditional_padding_allowed(major, "h1", name, reference)))
    return checks


def check_h2(major, profile, issuer, repeat, delay, retry):
    if tcp_is_intercepted(issuer):
        # Still make one request so the report records what the host observed.
        record, error = run_probe(profile, "h2", DEFAULT_URL["h2"])
        result = blocked_network("h2", issuer)
        if record:
            result["facts"]["http_version"] = record.get("http_version")
            result["facts"]["http2_present"] = record.get("http2") is not None
        elif error:
            result["facts"]["probe_error"] = error
        return result

    reference = pc.load_protocol(major, "h2")
    if reference is None:
        return {
            "protocol": "h2",
            "status": "FAIL",
            "checks": [{
                "field": "reference",
                "status": "FAIL",
                "expected": "profiles/chrome_%d/h2/captures.json" % major,
                "actual": None,
                "detail": "no h2 reference and no unsupported.json",
            }],
            "facts": {},
        }

    records, errors = run_repeated(profile, "h2", DEFAULT_URL["h2"],
                                   repeat, delay, retry)
    if not records:
        return {
            "protocol": "h2",
            "status": "BLOCKED",
            "checks": [{
                "field": "connection",
                "status": "BLOCKED",
                "expected": "HTTP/2 response",
                "actual": errors,
                "detail": "no usable probe response; no fingerprint claim",
            }],
            "facts": {"errors": errors},
        }

    http2_records = [record for record in records
                     if record.get("http2") is not None]
    if not http2_records:
        return {
            "protocol": "h2",
            "status": "BLOCKED",
            "checks": [{
                "field": "http2_negotiation",
                "status": "BLOCKED",
                "expected": "server agrees to h2",
                "actual": sorted({record.get("http_version") for record in records}),
                "detail": "the endpoint did not negotiate h2; the fallback "
                          "HTTP/1.1 ClientHello is not the h2 reference",
            }],
            "facts": {
                "http_versions": sorted({record.get("http_version")
                                         for record in records}),
                "http2_present": False,
                "errors": errors,
            },
        }

    reference = adapt_reference_for_platform(major, "h2", reference)
    checks = compare_h2(major, reference, http2_records)
    check_sample_count(checks, http2_records, repeat)
    return {
        "protocol": "h2",
        "status": classify_checks(checks),
        "checks": checks,
        "facts": {"connections": len(http2_records), "errors": errors},
    }


def check_h1(major, profile, issuer, repeat, delay, retry):
    if tcp_is_intercepted(issuer):
        record, error = run_probe(profile, "h1", DEFAULT_URL["h1"])
        result = blocked_network("h1", issuer)
        if record:
            result["facts"]["http_version"] = record.get("http_version")
        elif error:
            result["facts"]["probe_error"] = error
        return result

    reference = pc.load_protocol(major, "h1")
    if reference is None:
        return {
            "protocol": "h1",
            "status": "FAIL",
            "checks": [{
                "field": "reference",
                "status": "FAIL",
                "expected": "profiles/chrome_%d/h1/captures.json" % major,
                "actual": None,
                "detail": "no h1 reference",
            }],
            "facts": {},
        }
    records, errors = run_repeated(profile, "h1", DEFAULT_URL["h1"],
                                   repeat, delay, retry)
    if not records:
        return {
            "protocol": "h1",
            "status": "BLOCKED",
            "checks": [{
                "field": "connection",
                "status": "BLOCKED",
                "expected": "HTTP/1.1 response",
                "actual": errors,
                "detail": "no usable probe response",
            }],
            "facts": {"errors": errors},
        }
    checks = compare_h1(major, reference, records)
    check_sample_count(checks, records, repeat)
    return {
        "protocol": "h1",
        "status": classify_checks(checks),
        "checks": checks,
        "facts": {"connections": len(records), "errors": errors},
    }


def compare_h3(reference, records):
    """Stable TLS/QUIC/HTTP3 checks, with the endpoint's frame set separated.

    h3_hash hashes the endpoint's whole rendered frame list.  When a newer
    endpoint adds control-stream frames to that list, the old h3_hash cannot
    match even though the client SETTINGS did not change.  Keeping the frame
    set and the hash as UNCOMPARABLE is deliberately not a PASS: the report
    says exactly which published digest could not be checked.
    """
    checks = [field_check(name, reference, records, getter)
              for name, getter in H3_FIELDS]
    checks.append({
        "field": "quic_tls_details", "status": "UNCOMPARABLE",
        "detail": "this comparator does not read QUIC TLS extension IDs, "
                  "groups, versions, signature algorithms or ALPN",
    })

    reference_frame_samples = [h3_frame_names(record) for record in reference]
    actual_frame_samples = [h3_frame_names(record) for record in records]
    reference_frames = {tuple(value) for value in reference_frame_samples
                        if value is not _MISSING}
    actual_frames = {tuple(value) for value in actual_frame_samples
                     if value is not _MISSING}
    if (not reference_frames or not actual_frames
            or any(value is _MISSING for value in reference_frame_samples + actual_frame_samples)):
        checks.append({
            "field": "http3_frames", "status": "UNCOMPARABLE",
            "expected": sorted(reference_frames), "actual": sorted(actual_frames),
            "detail": "control-frame observations are missing",
        })
    elif len(reference_frames) != 1:
        checks.append({
            "field": "http3_frames",
            "status": "REFERENCE_UNSTABLE",
            "expected": sorted(reference_frames),
            "actual": sorted(actual_frames),
            "detail": "the captured h3 references disagree on their frame set",
        })
    elif len(reference_frames) == 1 and actual_frames == reference_frames:
        checks.append({
            "field": "http3_frames",
            "status": "PASS",
            "expected": list(next(iter(reference_frames))),
            "actual": [list(frame) for frame in sorted(actual_frames)],
        })
    else:
        # The endpoint now reports control-stream frames the old capture did
        # not include.  The client SETTINGS and TLS/QUIC fields above are still
        # comparable; h3_hash is not, because it hashes the expanded frame set.
        checks.append({
            "field": "http3_frames",
            "status": "UNCOMPARABLE",
            "expected": list(next(iter(reference_frames))),
            "actual": [list(frame) for frame in sorted(actual_frames)],
            "detail": "the endpoint returned a different control-frame set; "
                      "the client SETTINGS are still checked separately",
        })

    reference_text = {stable_json(record.get("h3_text")) for record in reference
                      if record.get("h3_text") not in (None, "")}
    actual_text = {stable_json(record.get("h3_text")) for record in records
                   if record.get("h3_text") not in (None, "")}
    if reference_text and reference_text == actual_text and not (
            {stable_json(None), stable_json("")} & reference_text):
        checks.append(field_check("h3_hash", reference, records,
                                  lambda record: record.get("h3_hash", _MISSING)))
    else:
        checks.append({
            "field": "h3_hash",
            "status": "UNCOMPARABLE",
            "expected": sorted(reference_text),
            "actual": sorted(actual_text),
            "detail": "h3_text is missing or differs; the full hash is not comparable",
        })
    return checks


def check_h3(major, profile, issuer, repeat, delay, retry):
    reference = pc.load_protocol(major, "h3")
    if reference is None:
        reason = pc.unsupported_reason(major, "h3")
        if not reason:
            return {
                "protocol": "h3", "status": "FAIL",
                "checks": [{
                    "field": "reference", "status": "FAIL",
                    "expected": "H3 captures or a matching unsupported.json",
                    "actual": None, "detail": "no usable H3 reference evidence",
                }],
                "facts": {},
            }
        _, error = run_probe(profile, "h3", DEFAULT_URL["h3"])
        if error and error.get("profile_unsupported"):
            return {
                "protocol": "h3",
                "status": "UNSUPPORTED",
                "checks": [{
                    "field": "engine_refusal",
                    "status": "PASS",
                    "expected": "MN_ERROR_PROFILE_UNSUPPORTED",
                    "actual": "MN_ERROR_PROFILE_UNSUPPORTED",
                    "detail": "no h3 capture; the Core must refuse this profile",
                }],
                "facts": {"unsupported_reason": reason},
            }
        return {
            "protocol": "h3",
            "status": "FAIL",
            "checks": [{
                "field": "engine_refusal",
                "status": "FAIL",
                "expected": "MN_ERROR_PROFILE_UNSUPPORTED",
                "actual": error or "request succeeded",
                "detail": "no h3 capture but the engine did not fail closed",
            }],
            "facts": {},
        }

    records, errors = run_repeated(profile, "h3", DEFAULT_URL["h3"],
                                   repeat, delay, retry)
    if not records:
        return {
            "protocol": "h3",
            "status": "BLOCKED",
            "checks": [{
                "field": "connection",
                "status": "BLOCKED",
                "expected": "HTTP/3 response",
                "actual": errors,
                "detail": "no usable QUIC response; this is not a fingerprint "
                          "mismatch",
            }],
            "facts": {"errors": errors, "connections": 0},
        }

    checks = compare_h3(reference, records)
    check_sample_count(checks, records, repeat)
    return {
        "protocol": "h3",
        "status": classify_checks(checks),
        "checks": checks,
        "facts": {"connections": len(records), "errors": errors},
    }


def select_majors(from_major, to_major, profiles):
    if from_major > to_major:
        raise SystemExit("--from-major must be less than or equal to --to-major")
    by_id = {entry["profile_id"]: entry for entry in profiles}
    majors = []
    for major in range(from_major, to_major + 1):
        profile_id = f"chrome_{major}"
        if profile_id not in by_id:
            raise SystemExit(f"{profile_id} is not in normalized_profiles.json")
        majors.append(major)
    return majors


def summarize(results):
    counts = {"PASS": 0, "PARTIAL": 0, "BLOCKED": 0, "FAIL": 0, "UNSUPPORTED": 0}
    for result in results:
        counts[result["status"]] = counts.get(result["status"], 0) + 1
    if counts["FAIL"]:
        status = "FAIL"
    elif counts["BLOCKED"] or not results:
        status = "BLOCKED"
    elif counts["PARTIAL"] or (counts["PASS"] and counts["UNSUPPORTED"]):
        status = "PARTIAL"
    elif counts["UNSUPPORTED"]:
        status = "UNSUPPORTED"
    else:
        status = "PASS"
    return {
        "profiles": len(results),
        **counts,
        "result": status,
    }


def main(argv):
    global ACTIVE_PLATFORM
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", choices=("windows", "linux", "macos", "auto"),
                        default="windows",
                        help="which platform build to probe; references are adjusted for linux")
    parser.add_argument("--from-major", type=int, default=86)
    parser.add_argument("--to-major", type=int, default=156)
    parser.add_argument("--protocols", default="h2,h3",
                        help="comma separated subset of h1,h2,h3")
    parser.add_argument("--repeat", type=int, default=1,
                        help="connections per profile and protocol")
    parser.add_argument("--delay", type=float, default=0.0,
                        help="seconds between connections and retries")
    parser.add_argument("--retry", type=int, default=0,
                        help="retries for ERR_QUIC_PROTOCOL_ERROR (-356)")
    parser.add_argument("--jobs", type=int, default=1,
                        help="profiles to probe concurrently (1-8; default 1; higher values may trigger endpoint rate limits)")
    parser.add_argument("--out", type=pathlib.Path)
    parser.add_argument("--summary-only", action="store_true")
    parser.add_argument("--fail-fast", action="store_true")
    args = parser.parse_args(argv)
    ACTIVE_PLATFORM = args.platform

    protocols = [p.strip() for p in args.protocols.split(",") if p.strip()]
    if not protocols:
        raise SystemExit("--protocols must select at least one protocol")
    unknown = [p for p in protocols if p not in DEFAULT_URL]
    if unknown:
        raise SystemExit(f"unknown protocol(s): {', '.join(unknown)}")
    if args.repeat < 1:
        raise SystemExit("--repeat must be at least 1")
    if args.delay < 0:
        raise SystemExit("--delay must be non-negative")
    if args.retry < 0:
        raise SystemExit("--retry must be non-negative")
    if not 1 <= args.jobs <= 8:
        raise SystemExit("--jobs must be between 1 and 8")
    if args.fail_fast and args.jobs != 1:
        raise SystemExit("--fail-fast requires --jobs 1")

    profiles = json.loads(
        (ROOT / "profiles/normalized_profiles.json").read_text())["profiles"]
    majors = select_majors(args.from_major, args.to_major, profiles)

    issuer = tcp_issuer("tls.peet.ws")
    intercepted = tcp_is_intercepted(issuer)
    def run_major(major):
        profile = f"chrome_{major}"
        checks = {}
        for protocol in protocols:
            if protocol == "h2":
                checks[protocol] = check_h2(
                    major, profile, issuer, args.repeat, args.delay, args.retry)
            elif protocol == "h1":
                checks[protocol] = check_h1(
                    major, profile, issuer, args.repeat, args.delay, args.retry)
            else:
                checks[protocol] = check_h3(
                    major, profile, issuer, args.repeat, args.delay, args.retry)
        statuses = [check["status"] for check in checks.values()]
        if "FAIL" in statuses:
            status = "FAIL"
        elif "PARTIAL" in statuses:
            # One protocol produced a valid partial observation; do not hide
            # that behind a BLOCKED on the other protocol.
            status = "PARTIAL"
        elif "BLOCKED" in statuses:
            status = "BLOCKED"
        elif "UNSUPPORTED" in statuses:
            status = "PARTIAL" if "PASS" in statuses else "UNSUPPORTED"
        else:
            status = "PASS"
        result = {"profile": profile, "major": major,
                  "status": status, "protocols": checks}
        return result

    if args.jobs == 1:
        results = []
        for major in majors:
            result = run_major(major)
            results.append(result)
            if not args.summary_only:
                detail = ", ".join(f"{name}={check['status']}"
                                   for name, check in result["protocols"].items())
                print(f"{result['profile']} {result['status']} ({detail})")
            if args.fail_fast and result["status"] == "FAIL":
                break
    else:
        # Keep protocols serial per profile but overlap independent profiles.
        # Jobs are opt-in because cross-version QUIC bursts can trigger endpoint
        # rate limits (-356), while result order remains the requested major order.
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            results = list(pool.map(run_major, majors))
        if not args.summary_only:
            for result in results:
                detail = ", ".join(f"{name}={check['status']}"
                                   for name, check in result["protocols"].items())
                print(f"{result['profile']} {result['status']} ({detail})")

    summary = summarize(results)
    document = {
        "schema": "chrome_client.live_fingerprint_matrix.v1",
        "generated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "range": [args.from_major, args.to_major],
        "protocols": protocols,
        "platform": ACTIVE_PLATFORM,
        "repeat": args.repeat,
        "tcp_tls": {
            "issuer": issuer,
            "intercepted": intercepted,
            "valid_for_fingerprint": not intercepted,
        },
        "results": results,
        "summary": summary,
    }

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(document, ensure_ascii=True, indent=2) + "\n")
        print(f"wrote {args.out}")

    print("summary:", json.dumps(summary, ensure_ascii=True))
    if summary["result"] == "FAIL":
        return 1
    if summary["result"] in ("BLOCKED", "PARTIAL", "UNSUPPORTED"):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
