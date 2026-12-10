#!/usr/bin/env python3
"""Gate a new Chrome profile on three independent levels of evidence.

Adding a profile is a claim that this build reproduces what that Chrome release
put on the wire. Three things can go wrong, and each needs its own check because
the others cannot see it:

  LEVEL 1  SOURCE       the behaviour must exist in that release's own source.
                        A table derived from a neighbouring release can look
                        right and still describe code that release never had.
                        Resolved from chromium.googlesource.com at that major's
                        own tag, plus the BoringSSL and QUICHE revisions the
                        release's DEPS names. No Chromium checkout required.

  LEVEL 2  WIRE         the captured ClientHello / HTTP/2 / HTTP/3 handshakes
                        must align byte-for-byte on the fields a fingerprinter
                        reads, across six independent connections, and the
                        stochastic fields must differ on every connection.
                        Without this a profile is a guess with a version string.

  LEVEL 3  BINARY       the built artifact must reproduce those captures when
                        it actually connects. A source audit and a capture set
                        can both be right while the build is stale, miscompiled,
                        or serving a different table.

A profile that passes level 2 but not level 3 is a profile nobody has run.
A profile that passes level 3 but not level 1 was fitted to one capture.

    tools/audit-profile-addition.py --profile chrome_158
    tools/audit-profile-addition.py --profile chrome_158 --levels 2,3
    tools/audit-profile-addition.py --profile chrome_158 --levels 1 --json

Level 3 needs a working network path to the fingerprint endpoints and a built
Core; the other two do not. --levels exists so CI can run the parts that are
deterministic, and a developer can run the whole chain before claiming a profile
is supported.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import profile_captures as pc

ROOT = pathlib.Path(__file__).resolve().parents[1]

CHROMIUM = "https://chromium.googlesource.com/chromium/src"
BORINGSSL = "https://boring ssl.googlesource.com/boringssl".replace(" ", "")
QUICHE = "https://quiche.googlesource.com/quiche"

# The source surface a profile's behaviour actually comes from. Level 1 requires
# every one of these to exist at the release's own tag and to contain the signal
# the profile claims; a missing file is a hard failure, not a skip, because
# "this release has no such code" and "the fetch failed" must not look alike.
REQUIRED_SOURCES = {
    "alpn": ("chromium", "net/http/http_network_session.cc"),
    "features": ("chromium", "net/base/features.cc"),
    "http2": ("chromium", "net/spdy/spdy_session.cc"),
    "http3": ("chromium", "net/quic/quic_chromium_client_session.cc"),
    "tls": ("chromium", "net/socket/ssl_client_socket_impl.cc"),
    "websocket": ("chromium", "net/websockets/websocket_basic_handshake_stream.cc"),
    "boringssl_extensions": ("boringssl", "ssl/extensions.cc"),
    "boringssl_handshake_client": ("boringssl", "ssl/handshake_client.cc"),
    "quiche_h3": ("quiche", "quiche/quic/core/quic_config.cc"),
}

# Older releases put the same code somewhere else. This table has exactly one
# definition -- the collector's -- because two copies drifted apart before:
# this gate resolved chrome_157 to ssl/t1_lib.cc (the pre-93 path) while the
# collector resolved it correctly, so one tool certified what the other could
# not find. Importing it means a fix lands in both.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from importlib import import_module as _import_module
_collector = _import_module('collect-profile-evidence')
PATH_ERAS = _collector.PATH_ERAS
REQUIRED_SOURCES = {name: _collector.FILES[name][0:2]
                    for name in REQUIRED_SOURCES}

MIN_CONNECTIONS = 6

# The capture file name and the protocol pin are not the same thing.
#
# The h2 reference is a NATIVE capture: its ClientHello offers ALPN
# [h2, http/1.1], so the pin that reproduces it is native, not ForceH2.
# Forcing h2 narrows ALPN to [h2] and moves the padding total as well.
# h1 and h3 ARE forced captures. Same mapping as
# tools/align-live-fingerprint.py.
PROBE_PROTOCOL = {"h2": "native", "h1": "h1", "h3": "h3"}

# Each protocol was captured against its own endpoint.
DEFAULT_URL = {
    "h2": "https://tls.peet.ws/api/all",
    "h1": "https://tls.peet.ws/api/all",
    "h3": "https://quic.tools.scrapfly.io/api/fp/quic",
}

# 119..123 pad the ClientHello conditionally; see level_wire().
CONDITIONAL_PADDING_ERA = range(119, 124)


def resolve_path(major, name):
    """The upstream path this release actually has for `name`.

    PATH_ERAS is ordered oldest first, so the newest era at or below this
    major must win -- iterating forwards returns the OLDEST match, which sent
    chrome_157 to ssl/t1_lib.cc (the pre-93 path) and made a correct release
    look like it was missing the code. Iterating in reverse fixes it, and the
    same bug was in tools/collect-profile-evidence.py.
    """
    path = REQUIRED_SOURCES[name][1]
    for first, mapping in reversed(PATH_ERAS):
        if major >= first and name in mapping:
            return mapping[name]
    return path


def fetch(base, ref, path, retries=3):
    """One file from googlesource. Returns bytes, or None when it 404s."""
    url = f"{base}/+/{ref}/{path}?format=TEXT"
    last = None
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(url, timeout=45) as response:
                import base64
                return base64.b64decode(response.read())
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            last = error
            if error.code < 500 and error.code != 429:
                break
        except Exception as error:  # network flake; retry
            last = error
        if attempt < retries:
            time.sleep(min(2 ** attempt, 8))
    raise SystemExit(f"cannot fetch {url} after {retries} attempts: {last}")


def get_text(url, retries=5):
    """Read a googlesource text endpoint, retrying transient upstream errors.

    list_tags() used to be a bare urlopen: a single 503 from googlesource made
    the whole tag gate red even though the source was unchanged.  Retry 5xx and
    429 with backoff, and fail loudly if the endpoint stays unavailable.
    """
    last = None
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                return response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as error:
            last = error
            if error.code < 500 and error.code != 429:
                break
        except Exception as error:  # network flake; retry
            last = error
        if attempt < retries:
            time.sleep(min(2 ** attempt, 16))
    raise SystemExit(f"cannot fetch {url} after {retries} attempts: {last}")


def list_tags(major):
    """Every refs/tags/<major>.* on chromium/src, newest first by version tuple."""
    url = f"{CHROMIUM}/+refs/tags/?format=TEXT"
    text = get_text(url)
    pattern = re.compile(r"^[0-9a-f]{40}\s+refs/tags/(%d\.\d+\.\d+\.\d+)$" % major,
                         re.MULTILINE)
    tags = pattern.findall(text)
    if not tags:
        return []
    def version(tag):
        return tuple(int(part) for part in tag.split("."))
    return sorted(tags, key=version, reverse=True)


def deps_revision(tag, kind):
    """The BoringSSL / QUICHE revision a release's own DEPS file names."""
    raw = fetch(CHROMIUM, f"refs/tags/{tag}", "DEPS")
    if raw is None:
        raise SystemExit(f"{tag}: DEPS is missing")
    text = raw.decode("utf-8", "replace")
    if kind == "boringssl":
        match = re.search(r"'boringssl_revision':\s*'([0-9a-f]{40})'", text)
        if not match:
            match = re.search(r"boringssl.*?([0-9a-f]{40})", text, re.DOTALL)
    else:
        match = re.search(r"'quiche_revision':\s*'([0-9a-f]{40})'", text)
        if not match:
            match = re.search(r"quiche.*?([0-9a-f]{40})", text, re.DOTALL)
    if not match:
        raise SystemExit(f"{tag}: DEPS names no {kind} revision")
    return match.group(1)


def level_source(major, profile):
    """LEVEL 1: the behaviour exists in this release's own source."""
    failures = []
    facts = {}

    tags = list_tags(major)
    if not tags:
        return {"status": "FAIL", "failures": [f"no refs/tags/{major}.* upstream"],
                "facts": facts}
    latest = tags[0]
    recorded = profile.get("chromium_tag")
    facts["latest_tag"] = latest
    facts["recorded_tag"] = recorded
    if recorded != latest:
        # Not a failure by itself: pinning an older patch release is legitimate.
        # It is a fact the caller has to accept knowingly, so it is reported.
        facts["recorded_tag_is_latest"] = False
        facts["newer_tags_exist"] = tags[:5]
    else:
        facts["recorded_tag_is_latest"] = True

    ref = f"refs/tags/{recorded}"
    boringssl_rev = deps_revision(recorded, "boringssl")
    quiche_rev = deps_revision(recorded, "quiche")
    facts["boringssl_revision_from_deps"] = boringssl_rev
    facts["quiche_revision_from_deps"] = quiche_rev
    if profile.get("boringssl_revision") not in (None, boringssl_rev):
        failures.append(
            f"profile records boringssl_revision "
            f"{profile.get('boringssl_revision')} but {recorded}'s DEPS names "
            f"{boringssl_rev}")
    if profile.get("quiche_revision") not in (None, quiche_rev):
        failures.append(
            f"profile records quiche_revision {profile.get('quiche_revision')} "
            f"but {recorded}'s DEPS names {quiche_rev}")

    recorded_files = (profile.get("evidence") or {}).get("source_files") or {}
    facts["sources"] = {}
    for name in REQUIRED_SOURCES:
        repository, _ = REQUIRED_SOURCES[name]
        path = resolve_path(major, name)
        if repository == "chromium":
            base, target_ref = CHROMIUM, ref
        elif repository == "boringssl":
            base, target_ref = BORINGSSL, boringssl_rev
        else:
            base, target_ref = QUICHE, quiche_rev

        raw = fetch(base, target_ref, path)
        if raw is None:
            failures.append(
                f"{name}: {path} does not exist at {repository} "
                f"{target_ref[:12]}; this release's source does not have the "
                f"code the profile claims")
            continue
        digest = hashlib.sha256(raw).hexdigest()
        recorded_entry = recorded_files.get(name) or {}
        recorded_digest = recorded_entry.get("sha256")
        facts["sources"][name] = {
            "repository": repository,
            "path": path,
            "bytes": len(raw),
            "sha256": digest,
            "recorded_sha256": recorded_digest,
        }
        if recorded_digest is None:
            failures.append(
                f"{name}: profile records no sha256 for this source, so the "
                f"claim cannot be tied to a specific upstream tree")
        elif recorded_digest != digest:
            failures.append(
                f"{name}: {path} is {digest[:16]} upstream but the profile "
                f"records {recorded_digest[:16]}")

    return {
        "status": "PASS" if not failures else "FAIL",
        "failures": failures,
        "facts": facts,
    }


def decode_trust_anchors(payload_hex):
    """The IDs inside a trust_anchors (0xca34) extension payload.

    The wire form is a u16 total length followed by one-byte-length-prefixed
    IDs. The profile table stores the INNER sequence only, because that is what
    SSL_set1_requested_trust_anchors receives -- so a comparison has to decode
    the wire form rather than compare bytes.
    """
    if not payload_hex:
        return []
    raw = bytes.fromhex(payload_hex)
    if len(raw) < 2:
        return []
    total = int.from_bytes(raw[0:2], 'big')
    body = raw[2:2 + total] if total <= len(raw) - 2 else raw[2:]
    ids, index = [], 0
    while index < len(body):
        length = body[index]
        if length == 0 or index + 1 + length > len(body):
            break
        ids.append(body[index + 1:index + 1 + length].hex())
        index += 1 + length
    return ids


def _varint_bytes(text):
    """The bytes a dotted component names, base-128 big-endian varint.

    The newer capture endpoint reports a trust anchor id as an OID-like dotted
    string ("44947.2.1") instead of raw bytes. Each component is a base-128
    varint: 44947 -> 82 df 13, so the example is 82df130201, the same five-byte
    id the older endpoint put in the payload.
    """
    out = bytearray()
    for part in text.split("."):
        value = int(part)
        groups = [value & 0x7F]
        value >>= 7
        while value:
            groups.append(value & 0x7F)
            value >>= 7
        groups.reverse()
        for index, group in enumerate(groups):
            out.append(group | (0x80 if index < len(groups) - 1 else 0))
    return bytes(out)


def wire_trust_anchor_ids(extension):
    """The trust_anchors ids a capture reports, in either reported shape.

    The endpoint used to hand out the extension payload as hex: a u16 total
    length followed by one-byte-length-prefixed ids. Newer captures report the
    same thing parsed, as dotted base-128 varints, with no "data" key at all
    (chrome_159: 28 ids that way in all six h2 records). Reading only "data"
    made those captures look like zero anchors and failed the set comparison
    against the table -- the reader not knowing a shape, reported as a capture
    defect. A third shape is a hard error rather than an empty set.
    """
    payload = extension.get("data")
    if payload:
        return [identifier.hex() if isinstance(identifier, bytes) else identifier
                for identifier in decode_trust_anchors(payload)]
    dotted = extension.get("trust_anchors")
    if dotted:
        return [_varint_bytes(item).hex() for item in dotted]
    raise SystemExit(
        "trust_anchors (51764) is present but carries neither a data payload "
        "nor the parsed list; teach wire_trust_anchor_ids this shape instead of "
        "reading it as absent. Keys: " + str(sorted(extension)))


def table_trust_anchors(entry):
    """The IDs the profile table stores for this release, in stored order."""
    encoded = (entry.get("tls") or {}).get("trust_anchor_ids_encoded")
    if not encoded:
        return []
    raw = bytes.fromhex(encoded)
    ids, index = [], 0
    while index < len(raw):
        length = raw[index]
        if length == 0 or index + 1 + length > len(raw):
            break
        ids.append(raw[index + 1:index + 1 + length].hex())
        index += 1 + length
    return ids


def level_wire(major, entry=None):
    """LEVEL 2: six captured connections per protocol, aligned and stochastic."""
    failures = []
    facts = {}

    for protocol in ("h1", "h2", "h3"):
        records = pc.load_protocol(major, protocol)
        if records is None:
            unsupported = pc.profile_dir(major) / protocol / "unsupported.json"
            if unsupported.is_file():
                document = json.loads(unsupported.read_text(encoding="utf-8"))
                facts[protocol] = {
                    "captures": 0,
                    "status": "UNSUPPORTED_BY_DESIGN",
                    "reason": document.get("reason"),
                }
                continue
            failures.append(
                f"{protocol}: no captures and no unsupported.json; a missing "
                f"capture is not evidence of anything")
            continue

        if len(records) != MIN_CONNECTIONS:
            failures.append(
                f"{protocol}: {len(records)} connections, {MIN_CONNECTIONS} "
                f"required")
            continue

        # This file must be THIS release's data. A capture set that belongs to a
        # different major still has six connections and still has stable fields,
        # so nothing above would notice -- but every downstream comparison would
        # be against the wrong reference.
        for index, record in enumerate(records, 1):
            version = pc.user_agent_chrome_version(record)
            if version is None:
                failures.append(
                    f"{protocol} connection {index}: no Chrome/<version> token in "
                    f"the user agent, so the capture cannot be tied to a release")
                continue
            found = int(version.split('.')[0])
            if found != major:
                failures.append(
                    f"{protocol} connection {index}: this capture is from Chrome "
                    f"{found} ({version}) but it is filed under chrome_{major}; the "
                    f"file does not belong to this release")
                break

        # Stable fields must agree across all six; stochastic must not.
        stable = {}
        for record in records:
            for name, value in _stable_view(record, protocol).items():
                stable.setdefault(name, set()).add(json.dumps(value, sort_keys=True))
        unstable = [name for name, values in stable.items() if len(values) != 1]
        # One exception, and it is a known mechanism rather than tolerance:
        # 119..123 pad conditionally. The padding extension is present only when
        # the per-connection ECH GREASE payload leaves the ClientHello inside
        # the 256..511 window, so the extension SET genuinely differs between
        # connections of the same release. Both forms are legitimate; a third
        # form is not, and is caught below by comparing against what the
        # captures themselves contain.
        if major in CONDITIONAL_PADDING_ERA and protocol in ('h1', 'h2'):
            if unstable == ['extensions'] and len(stable['extensions']) == 2:
                unstable = []
        if unstable:
            failures.append(
                f"{protocol}: stable fields disagree across the six connections: "
                f"{sorted(unstable)}")

        stochastic = {}
        for record in records:
            for name, value in _stochastic_view(record, protocol).items():
                stochastic.setdefault(name, set()).add(json.dumps(value, sort_keys=True))
        # "Stochastic" does not mean "all six distinct" for every field.
        #   client_random / session_id / dcid / scid  are 128+ bit draws: six
        #     distinct values are the only non-seeded outcome, and a repeat is a
        #     real red flag.
        #   grease_values  has a 16-value domain, so six draws WILL repeat by the
        #     pigeonhole principle. Demanding distinctness there reported correct
        #     captures as seeded. The property worth asserting is that the field
        #     is not constant -- a fixed GREASE would be the seeded case.
        UNIQUE_REQUIRED = {"client_random", "session_id",
                           "destination_connection_id", "source_connection_id"}
        # What this protocol could report at all, so "unavailable" names only
        # fields this endpoint was ever asked for. h1/h2 have no QUIC connection
        # ids and h3 has no TLS session id.
        EXPECTED = {
            "h3": {"client_random", "destination_connection_id",
                   "source_connection_id"},
            "h1": {"client_random", "session_id"},
            "h2": {"client_random", "session_id"},
        }[protocol]
        fixed = []
        for name, values in stochastic.items():
            if name in UNIQUE_REQUIRED:
                if len(values) < len(records):
                    fixed.append(name)
            elif len(values) < 2:
                fixed.append(name + " (constant)")
        # A field the endpoint stopped reporting must not be silently dropped
        # from the evidence, and dropping them all must not pass: the
        # distinctness of these fields is what distinguishes a live client from
        # a seeded one, so at least two of them have to be present.
        present = [name for name in UNIQUE_REQUIRED
                   if name in stochastic and name in EXPECTED]
        unavailable = sorted(EXPECTED - set(present))
        if len(present) < 2:
            failures.append(
                f"{protocol}: {len(present)} of the fields whose distinctness "
                f"proves a live RNG are present in this capture ({present}); "
                f"the set cannot tell a seeded client from an endpoint that "
                f"stopped reporting them")
        if fixed:
            failures.append(
                f"{protocol}: stochastic fields do not vary as they must, which "
                f"means a seeded RNG: {sorted(fixed)}")

        # trust_anchors (0xca34) is profile data: the ID SET must match what the
        # captures advertise, exactly. chrome_152 shipped 28 IDs while real
        # Chrome 152 sends 32, because the original capture machine's root store
        # had been altered by a PKI metadata component and the subset was frozen
        # as if it were the release's behaviour. A count comparison would have
        # caught it; a set comparison also catches a swap that keeps the count.
        if entry is not None:
            wire_sets = []
            for record in records:
                extension = pc.extension(record, 51764)
                if extension is None:
                    wire_sets.append(None)
                else:
                    wire_sets.append(
                        frozenset(wire_trust_anchor_ids(extension)))
            present = [s for s in wire_sets if s is not None]
            table_ids = frozenset(table_trust_anchors(entry))
            if present:
                if len(set(present)) != 1:
                    failures.append(
                        f"{protocol}: trust_anchors differs across the six "
                        f"connections ({[len(s) for s in present]} IDs); the set is "
                        f"profile data and must be identical")
                else:
                    wire_ids = present[0]
                    if len(present) != len(records):
                        failures.append(
                            f"{protocol}: trust_anchors is present on only "
                            f"{len(present)}/{len(records)} connections")
                    if table_ids != wire_ids:
                        failures.append(
                            f"{protocol}: the table stores {len(table_ids)} "
                            f"trust_anchor IDs but the captures advertise "
                            f"{len(wire_ids)}; missing from table: "
                            f"{sorted(wire_ids - table_ids)}, extra in table: "
                            f"{sorted(table_ids - wire_ids)}")
                    facts.setdefault("trust_anchors", {})[protocol] = {
                        "wire_ids": len(wire_ids),
                        "table_ids": len(table_ids),
                        "match": table_ids == wire_ids,
                    }
            elif table_ids:
                # h3 captures record extension names and ids only, with no
                # payload, so the ID set cannot be checked there. That is a
                # limit of the h3 capture, not a pass: the assertion runs on
                # h1/h2, which do carry the payload, and this is recorded as
                # unchecked rather than silently counted as agreement.
                if protocol == 'h3':
                    facts.setdefault('trust_anchors', {})[protocol] = {
                        'wire_ids': None,
                        'table_ids': len(table_ids),
                        'match': None,
                        'note': 'h3 captures carry no extension payload',
                    }
                else:
                    failures.append(
                        f"{protocol}: the table stores {len(table_ids)} trust_anchor "
                        f"IDs but no capture advertises the extension at all")

        facts[protocol] = {
            "captures": len(records),
            "stochastic_unavailable": unavailable,
            "status": "CAPTURED",
            "stable_fields": sorted(stable),
            "stochastic_fields": sorted(stochastic),
        }

    return {
        "status": "PASS" if not failures else "FAIL",
        "failures": failures,
        "facts": facts,
    }


# GREASE entries are per-connection by design: Chrome draws a fresh value for
# each connection and the point of GREASE is that nothing may depend on which.
# Comparing raw lists therefore reports a correct capture as unstable -- and it
# did, for ciphers, supported_versions and the extension list on every release.
# Stable comparison strips them; the presence of GREASE is asserted separately
# in the stochastic view, where it belongs.
GREASE_HEX = {format(v, 'x') for v in range(0x0A0A, 0xFAFA + 1, 0x1010)}


def is_grease(value):
    text = str(value)
    if 'GREASE' in text.upper():
        return True
    return text.startswith('0x') and text[2:].lower() in GREASE_HEX


def degrease(values):
    if values is None:
        return None
    if isinstance(values, str):
        return values if not is_grease(values) else None
    return [v for v in values if not is_grease(v)]


def h3_settings(record):
    """The H3 SETTINGS frame with GREASE entries removed.

    Chrome sends one GREASE setting with a per-connection id AND value, so the
    raw settings list differs on every connection. What is stable -- and what a
    fingerprinter reads -- is the real settings, in order. h3_text already
    renders that as "id:value;...;GREASE", and this is the structured form of
    the same fact, kept so a change in one is caught even if the other is
    regenerated wrongly.
    """
    for frame in record.get("http3") or []:
        if frame.get("name") != "SETTINGS":
            continue
        kept = []
        for setting in frame.get("settings") or []:
            name = str(setting.get("name") or "")
            if "GREASE" in name.upper() or is_grease(name):
                continue
            if is_grease(setting.get("id")):
                continue
            kept.append([setting.get("id"), setting.get("value")])
        return kept
    return None


def _extension_ids(record):
    """Sorted non-GREASE extension ids from a capture record.

    The display name is the endpoint's spelling and changes between capture
    epochs: extension 51764 is "Unknown extension 51764" in the 158 set and
    "trust_anchors (51764)" in the 159 one. Comparing names reported a
    difference where the wire had none, which is why level 3 failed on 158 as
    well. The id is what the ClientHello actually carries.
    """
    ids = []
    for extension in (record.get("tls") or {}).get("extensions") or []:
        name = extension.get("name")
        if is_grease(name):
            continue
        identifier = pc.extension_id(name or "")
        if identifier is not None:
            ids.append(identifier)
    return sorted(ids)


def _stable_view(record, protocol):
    if protocol == "h3":
        tls = record.get("tls") or {}
        quic = record.get("quic") or {}
        return {
            "ciphers": tls.get("cipher_suites"),
            "extensions": _extension_ids(record),
            "selected_version": tls.get("selected_version"),
            "quic_version": quic.get("version"),
            "transport_parameters": quic.get("transport_parameters"),
            "h3_text": record.get("h3_text"),
            # ja4 and h3_hash are the published fingerprint digests; both are
            # stable across the six reference connections and differ between
            # releases (93/120/157 have three distinct ja4 values), so they are
            # fingerprint data rather than incidental.
            "ja4": record.get("ja4"),
            "h3_hash": record.get("h3_hash"),
            # H3 SETTINGS without the GREASE entry.
            "h3_settings": h3_settings(record),
        }
    tls = record.get("tls") or {}
    return {
        "ciphers": degrease(tls.get("ciphers")),
        "extensions": _extension_ids(record),
        "supported_versions": degrease(pc.supported_versions(record)),
        "http2_settings": _http2_settings(record),
        "user_agent_version": pc.user_agent_chrome_version(record),
    }


def _stochastic_view(record, protocol):
    if protocol == "h3":
        tls = record.get("tls") or {}
        quic = record.get("quic") or {}
        view = {
            "client_random": tls.get("random"),
            "destination_connection_id": quic.get("dcid"),
        }
        # The capture endpoint stopped reporting the connection ids the same
        # way: chrome_158's six h3 records carry quic.scid and quic.scid_length,
        # the 159-era endpoint carries only dcid/dcid_length (measured: the
        # string "scid" appears 12 times in profiles/chrome_158/h3/captures.json
        # and zero times in the 159 set). Reading the missing key as None made
        # every such capture look like a seeded RNG -- "source_connection_id
        # (constant)" -- which is an accusation about the wire for a field the
        # report never contained. It is asserted only when the record has it;
        # level_wire names it under stochastic_unavailable so the lost coverage
        # is visible rather than silent.
        if "scid" in quic:
            view["source_connection_id"] = quic.get("scid")
        return view
    tls = record.get("tls") or {}
    return {
        "client_random": tls.get("client_random"),
        "session_id": tls.get("session_id"),
        # GREASE values themselves are the stochastic part: BoringSSL draws a
        # fresh one per connection. The ORDER of the real extensions is not
        # stochastic before 152 -- it only appeared to be, because the GREASE
        # entries at the head of the list carried different ids on each
        # connection. Asserting order here reported nine correct releases as
        # having a seeded RNG. Extension order is asserted as a stable property
        # instead, where it belongs for the releases that do permute it.
        "grease_values": [e.get("name") for e in (tls.get("extensions") or [])
                          if is_grease(e.get("name"))],
    }


def _http2_settings(record):
    for frame in (record.get("http2") or {}).get("sent_frames") or []:
        if frame.get("frame_type") == "SETTINGS":
            return frame.get("settings")
    return None


def level_binary(major, profile, protocol, delay=0.0, retry=0):
    """LEVEL 3: the built artifact reproduces the captures when it connects."""
    import subprocess
    import os
    import time

    failures = []
    facts = {}

    probe = ROOT / "target/release/examples/fingerprint_probe"
    if not probe.is_file():
        return {
            "status": "FAIL",
            "failures": [
                f"{probe} is missing; build it with cargo build --release "
                f"-p minicronet --example fingerprint_probe"],
            "facts": facts,
        }

    library = ROOT / "core/binaries/linux-x86_64"
    profile_id = f"chrome_{major}"
    reference = pc.load_protocol(major, protocol)
    if reference is None:
        # No captures for this release and protocol. That is only acceptable if
        # the Core refuses the combination -- a release whose HTTP/3 behaviour
        # cannot be reproduced must fail closed rather than send a QUIC
        # ClientHello it never sent. Reporting "no captures" here would make a
        # deliberate contract look like missing evidence, and would pass just as
        # happily for a release that wrongly accepts the pin.
        unsupported = pc.profile_dir(major) / protocol / "unsupported.json"
        if not unsupported.is_file():
            return {
                "status": "FAIL",
                "failures": [f"{protocol}: no captures and no unsupported.json; "
                             f"a missing capture is not evidence of anything"],
                "facts": facts,
            }
        recorded = json.loads(unsupported.read_text(encoding="utf-8"))
        facts["unsupported_reason"] = recorded.get("reason")
        env = dict(os.environ)
        env["LD_LIBRARY_PATH"] = str(library)
        env["MINICRONET_PROTOCOL"] = PROBE_PROTOCOL[protocol]
        completed = subprocess.run(
            [str(probe), profile_id, DEFAULT_URL[protocol]],
            capture_output=True, text=True, env=env, timeout=120)
        text = (completed.stderr or "") + (completed.stdout or "")
        if completed.returncode != 0 and "ProfileUnsupported" in text:
            facts["engine_refusal"] = "MN_ERROR_PROFILE_UNSUPPORTED"
            return {"status": "PASS", "failures": [], "facts": facts}
        return {
            "status": "FAIL",
            "failures": [
                f"{protocol}: no captures (unsupported.json records "
                f"{recorded.get('reason')!r}) but the Core did NOT refuse this "
                f"profile: exit {completed.returncode}. A release that cannot do "
                f"this protocol must fail closed, not send a ClientHello it never "
                f"sent."],
            "facts": facts,
        }

    env = dict(os.environ)
    env["LD_LIBRARY_PATH"] = str(library)
    env["MINICRONET_PROTOCOL"] = {"h2": "native", "h1": "h1", "h3": "h3"}[protocol]
    # DEFAULT_URL is the single definition; a second copy here meant the module
    # constant could be changed without affecting the probe, which is how a test
    # that pointed h3 at an unresolvable host still reported PASS.
    url = DEFAULT_URL[protocol]

    live = []
    connection_errors = []
    for index in range(1, MIN_CONNECTIONS + 1):
        if index > 1 and delay:
            time.sleep(delay)
        attempt = 0
        while True:
            attempt += 1
            completed = subprocess.run([str(probe), profile_id, url],
                                       capture_output=True, text=True, env=env,
                                       timeout=120)
            if completed.returncode == 0:
                break
            detail = (completed.stderr or completed.stdout).strip()
            # -356 is ERR_QUIC_PROTOCOL_ERROR: the endpoint refused the QUIC
            # handshake. Under a full sweep that is rate limiting, not a
            # fingerprint difference, and retrying with a delay is the right
            # response. Any other exit code is not retried.
            if retry and "-356" in detail and attempt <= retry:
                time.sleep(delay or 5)
                continue
            connection_errors.append(
                f"connection {index} failed (exit {completed.returncode}): "
                f"{detail[:200]}")
            break
        if completed.returncode != 0:
            break
        body = completed.stdout
        start = body.find("{")
        live.append(json.loads(body[start:]))
    facts["live_connections"] = len(live)
    if connection_errors:
        # Kept separate from field mismatches: a run that could not connect six
        # times has proved nothing about the fingerprint, and reporting it in the
        # same list as "this field differs" made a rate-limited sweep look like a
        # build defect.
        facts["connection_errors"] = connection_errors
        failures.extend(f"{protocol}: {error}" for error in connection_errors)
        facts["verdict_kind"] = "COULD_NOT_CONNECT"
        return {"status": "FAIL", "failures": failures, "facts": facts}

    if len(live) == MIN_CONNECTIONS:
        expected = _stable_view(reference[0], protocol)
        for index, record in enumerate(live, 1):
            actual = _stable_view(record, protocol)
            for name, value in expected.items():
                if json.dumps(actual.get(name), sort_keys=True) != json.dumps(value, sort_keys=True):
                    failures.append(
                        f"{protocol} connection {index}: {name} is "
                        f"{json.dumps(actual.get(name))[:120]} but the captures "
                        f"say {json.dumps(value)[:120]}")

    return {
        "status": "PASS" if not failures else "FAIL",
        "failures": failures,
        "facts": facts,
    }


def check_one(entry, levels, args):
    """Run the requested levels for one profile and return its report."""
    profile_id = entry["profile_id"]
    major = int(profile_id.split("_", 1)[1])
    report = {"profile": profile_id, "major": major, "levels": {}}
    failed = False
    if "1" in levels:
        result = level_source(major, entry)
        report["levels"]["1_source"] = result
        failed = failed or result["status"] != "PASS"
    if "2" in levels:
        result = level_wire(major, entry)
        report["levels"]["2_wire"] = result
        failed = failed or result["status"] != "PASS"
    if "3" in levels:
        result = level_binary(major, entry, args.protocol,
                              args.delay, args.retry)
        report["levels"]["3_binary"] = result
        failed = failed or result["status"] != "PASS"
    report["result"] = "FAIL" if failed else "PASS"
    return report


def run_all(profiles, levels, args):
    """Check every profile in the table; report the ones that fail.

    A table entry that fails any level is a profile that was added without the
    evidence AGENTS.md section 9 requires. It is reported, not skipped: the
    whole point of the rule is that such an entry should not exist.
    """
    reports = []
    failed = []
    for entry in profiles:
        report = check_one(entry, levels, args)
        reports.append(report)
        if report["result"] != "PASS":
            failed.append(report)

    if args.json:
        print(json.dumps({"profiles": reports,
                          "result": "FAIL" if failed else "PASS"},
                         ensure_ascii=True, indent=2))
        return 1 if failed else 0

    print(f"checked {len(reports)} profiles at levels {','.join(levels)}")
    print(f"passed {len(reports) - len(failed)}, failed {len(failed)}")
    for report in failed:
        print()
        print(f"{report['profile']}  ({report['result']})")
        for name, result in report["levels"].items():
            if result["status"] == "PASS":
                continue
            print(f"  {name}: {result['status']}")
            for failure in result["failures"][:3]:
                print(f"    - {failure}")
    return 1 if failed else 0


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", help="e.g. chrome_157; omit with --all")
    parser.add_argument("--all", action="store_true",
                        help="check every profile in the table")
    parser.add_argument("--levels", default="1,2,3",
                        help="comma separated subset of 1,2,3")
    parser.add_argument("--protocol", default="h2", choices=("h1", "h2", "h3"),
                        help="which protocol level 3 drives")
    parser.add_argument("--delay", type=float, default=0.0,
                        help="seconds between level-3 connections; a full h3 "
                             "sweep gets rate limited without it")
    parser.add_argument("--retry", type=int, default=0,
                        help="retries for a connection that fails with "
                             "ERR_QUIC_PROTOCOL_ERROR (-356), which under a "
                             "sweep is rate limiting rather than a mismatch")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if not args.all and not args.profile:
        raise SystemExit("--profile is required unless --all is given")
    levels = [level.strip() for level in args.levels.split(",") if level.strip()]

    normalized = ROOT / "profiles/normalized_profiles.json"
    profiles = json.loads(normalized.read_text())["profiles"]

    if args.all:
        return run_all(profiles, levels, args)

    entry = next((p for p in profiles if p["profile_id"] == args.profile), None)
    if entry is None:
        raise SystemExit(
            f"{args.profile} is not in profiles/normalized_profiles.json; add "
            f"the entry before gating it")
    report = check_one(entry, levels, args)
    failed = report["result"] != "PASS"

    if args.json:
        print(json.dumps(report, ensure_ascii=True, indent=2))
        return 1 if failed else 0

    print(f"{args.profile}  ({report['result']})")
    for name, result in report["levels"].items():
        kind = (result.get("facts") or {}).get("verdict_kind")
        suffix = f" [{kind}]" if kind else ""
        print(f"  {name}: {result['status']}{suffix}")
        for failure in result["failures"]:
            print(f"    - {failure}")
        for key, value in (result.get("facts") or {}).items():
            if isinstance(value, dict):
                print(f"    {key}: {json.dumps(value)[:160]}")
            else:
                print(f"    {key}: {value}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
