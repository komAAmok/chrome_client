#!/usr/bin/env python3
"""Turn the headful Linux reference captures into the platform identity table.

The runtime models a platform as a second axis over the 74 release profiles, not
as 74 more profiles: TLS, HTTP/2 framing and HTTP/3 are the same release data on
both platforms, and only six values differ.  Four of them are header text
(User-Agent group and version, ``sec-ch-ua``, ``sec-ch-ua-platform``,
``Accept-Language``), one is the H2 ``SETTINGS_ENABLE_PUSH`` bit at chrome_106,
and the platform hint follows the requested platform.

This tool is the single place those values enter the repository, so the C++ and
Python tables are both generated from one file instead of being written twice.
It refuses data that cannot be a genuine headful Linux capture: a headless run
sends ``HeadlessChrome/``, drops every client hint before 90 and drops
``Accept-Language`` entirely, and a table built from it would publish a
fingerprint no Linux browser ever had.

Usage::

    tools/import-linux-platform-identity.py --dry-run
    tools/import-linux-platform-identity.py
"""

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CAPTURES = ROOT.parent / "MoreProfiles" / "profiles" / "linux"
OUTPUT_DIR = ROOT / "profiles" / "linux"

FIRST_MAJOR = 86
LAST_MAJOR = 159

# The User-Agent shape the captures must have. The group is asserted rather than
# read: the table stores one fixed group, so a capture whose group differs would
# mean the recorder ran on another machine (or the architecture changed), and
# silently storing the new value would move the identity without a review. The
# product is not a field for the same reason -- VERSION_RE only matches a
# ``Chrome/<version>`` tail, so a ``Chromium/`` or ``HeadlessChrome/`` capture
# cannot reach the table at all.
EXPECTED_GROUP = "X11; Linux x86_64"

VERSION_RE = re.compile(r"Chrome/(\d+\.\d+\.\d+\.\d+)")
GROUP_RE = re.compile(r"Mozilla/5\.0 \(([^)]*)\)")
BRAND_RE = re.compile(r'"([^"]*)"\s*;\s*v=')

# Header counts per captured era: 86-89 has no client hints at all, 90-92 adds
# ``sec-ch-ua`` and ``sec-ch-ua-mobile``, 93 adds ``sec-ch-ua-platform``.
EXPECTED_HEADER_COUNT = ((86, 89, 11), (90, 92, 13), (93, 159, 14))


def fail(message):
    raise SystemExit("import-linux-platform-identity: %s" % (message,))


def header_map(raw_headers):
    """Splits ``["Name: value", ...]`` into a lower-cased name -> value dict."""
    pairs = {}
    for line in raw_headers:
        name, sep, value = line.partition(":")
        if not sep:
            fail("capture header without a colon: %r" % (line,))
        pairs[name.strip().lower()] = value.strip()
    return pairs


def sample_data(entry, protocol):
    """Returns the six ``data`` objects of one protocol, or fails."""
    samples = entry.get("samples") or []
    status = entry.get("status") or {}
    if status.get("collected") != 6:
        fail("%s at %s collected %r of 6 samples" %
             (protocol, entry.get("major"), status.get("collected")))
    datas = [sample["data"] for sample in samples
             if isinstance(sample, dict) and isinstance(sample.get("data"), dict)]
    if len(datas) != 6:
        fail("%s at %s has %d usable samples, need 6" %
             (protocol, entry.get("major"), len(datas)))
    return datas, status


def one_value(values, what, major):
    """Asserts every sample agrees, and returns the single value."""
    distinct = sorted(set(values), key=lambda item: (item is None, str(item)))
    if len(distinct) != 1:
        fail("%s differs across the six samples at chrome_%s: %r" %
             (what, major, distinct))
    return distinct[0]


def expect_header_count(major):
    for first, last, count in EXPECTED_HEADER_COUNT:
        if first <= major <= last:
            return count
    fail("chrome_%s is outside the captured range" % (major,))


def build_row(major, h1_entry, h2_entry, h3_entry):
    h1_datas, _ = sample_data(h1_entry, "h1")
    h2_datas, _ = sample_data(h2_entry, "h2")

    # HTTP/3 is a capability, not an identity value: 86-92 fail QUIC at the
    # transport layer on both platforms, so their entry has six failed samples
    # and collected == 0. That is evidence of "not supported" and is recorded as
    # such; the runtime field it backs is the existing h3_supported, not a new
    # one. A release at or above 93 that fails here is a capture fault.
    h3_status = h3_entry.get("status") or {}
    h3_supported = bool(h3_status.get("complete"))
    if h3_supported:
        sample_data(h3_entry, "h3")
    elif h3_status.get("collected") not in (0, None):
        fail("chrome_%s HTTP/3 is incomplete but collected %r samples" %
             (major, h3_status.get("collected")))

    versions = []
    groups = []
    header_counts = []
    sec_ch_ua = []
    platforms = []
    languages = []
    for data in h1_datas:
        user_agent = data.get("user_agent") or ""
        if "HeadlessChrome" in user_agent:
            fail("chrome_%s carries HeadlessChrome/, which is a headless capture "
                 "and cannot describe a desktop Linux browser" % (major,))
        found = VERSION_RE.search(user_agent)
        if not found:
            fail("chrome_%s User-Agent has no Chrome/<version>: %r" %
                 (major, user_agent))
        group = GROUP_RE.search(user_agent)
        if not group:
            fail("chrome_%s User-Agent has no parenthesised group: %r" %
                 (major, user_agent))
        versions.append(found.group(1))
        groups.append(group.group(1))
        headers = header_map(data["http1"]["headers"])
        header_counts.append(len(headers))
        sec_ch_ua.append(headers.get("sec-ch-ua"))
        platforms.append(headers.get("sec-ch-ua-platform"))
        languages.append(headers.get("accept-language"))

    version = one_value(versions, "User-Agent version", major)
    group = one_value(groups, "User-Agent group", major)
    count = one_value(header_counts, "header count", major)
    ua_ch = one_value(sec_ch_ua, "sec-ch-ua", major)
    platform_hint = one_value(platforms, "sec-ch-ua-platform", major)
    language = one_value(languages, "Accept-Language", major)

    if group != EXPECTED_GROUP:
        fail("chrome_%s User-Agent group is %r, expected %r; the table stores one "
             "fixed group, so a different capture needs its own platform" %
             (major, group, EXPECTED_GROUP))
    if not version.startswith("%d." % (major,)):
        fail("chrome_%s User-Agent version is %r, which names another major" %
             (major, version))
    expected_count = expect_header_count(major)
    if count != expected_count:
        fail("chrome_%s sends %d headers, expected %d" %
             (major, count, expected_count))
    # The platform hint arrives with the third client hint at 93; 90-92 send
    # ``sec-ch-ua`` and ``sec-ch-ua-mobile`` but not this one, and 86-89 send no
    # hints at all.
    if major >= 93:
        if platform_hint != '"Linux"':
            fail("chrome_%s sec-ch-ua-platform is %r, expected %r" %
                 (major, platform_hint, '"Linux"'))
    elif platform_hint is not None:
        fail("chrome_%s sends sec-ch-ua-platform before 93: %r" %
             (major, platform_hint))
    if not language:
        fail("chrome_%s has no Accept-Language; a headless capture does not send "
             "it, and a desktop browser always does" % (major,))
    if major < 90:
        if ua_ch is not None:
            fail("chrome_%s sends sec-ch-ua (%r), but the capture era before 90 "
                 "has no client hints" % (major, ua_ch))
    else:
        if ua_ch is None:
            fail("chrome_%s has no sec-ch-ua, but every release from 90 sends it" %
                 (major,))
        brands = BRAND_RE.findall(ua_ch)
        if len(brands) != 2:
            fail("chrome_%s sec-ch-ua has %d brands, expected the two-brand "
                 "Chromium identity: %r" % (major, len(brands), ua_ch))

    # H2: ENABLE_PUSH is the one framing bit that differs between the platforms.
    # It is a setting of the connection, so it must be read per sample and can
    # never be repaired by a header substitution.
    push_values = []
    for data in h2_datas:
        settings = []
        for frame in data["http2"]["sent_frames"]:
            if frame.get("frame_type") == "SETTINGS":
                settings.extend(frame.get("settings") or ())
        push_values.append(any("ENABLE_PUSH" in item for item in settings))
    push = one_value(push_values, "SETTINGS_ENABLE_PUSH", major)

    h3_supported = bool(h3_status.get("complete"))
    if not h3_supported and major >= 93:
        fail("chrome_%s has no complete HTTP/3 capture, but releases from 93 "
             "support it; refusing to record a regression" % (major,))

    return {
        "major": major,
        "user_agent_group": group,
        "user_agent_product": "Chrome",
        "user_agent_version": version,
        "sec_ch_ua": ua_ch,
        "sec_ch_ua_platform": platform_hint,
        "accept_language": language,
        "linux_send_http2_enable_push_setting": push,
        "header_count": count,
        "h3_supported": h3_supported,
        "chrome_version": h1_entry.get("version"),
    }


def sha256_of(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load(path, label):
    if not path.is_file():
        fail("%s capture not found at %s" % (label, path))
    return json.loads(path.read_text(encoding="utf-8"))


def build(captures):
    paths = {
        "h1": captures / "tls-results-h1.json",
        "h2": captures / "tls-results.json",
        "h3": captures / "tls-results-h3.json",
    }
    sources = {label: load(path, label) for label, path in paths.items()}

    rows = []
    for major in range(FIRST_MAJOR, LAST_MAJOR + 1):
        key = str(major)
        entries = {}
        for label, table in sources.items():
            if key not in table:
                fail("chrome_%s has no %s capture" % (major, label))
            entries[label] = table[key]
        rows.append(build_row(major, entries["h1"], entries["h2"], entries["h3"]))

    pushes = [row["major"] for row in rows
              if row["linux_send_http2_enable_push_setting"]]
    if pushes != list(range(107, LAST_MAJOR + 1)):
        fail("SETTINGS_ENABLE_PUSH is not the 107+ line the H2 captures show: %r" %
             (pushes,))

    return rows, paths, sources


def render_identity(rows, paths):
    return {
        "generated_by": "tools/import-linux-platform-identity.py",
        "source": {
            "captures": str(paths["h1"].parent),
            "h1_sha256": sha256_of(paths["h1"]),
            "h2_sha256": sha256_of(paths["h2"]),
            "h3_sha256": sha256_of(paths["h3"]),
        },
        "profiles": rows,
    }


def render_manifest(rows, sources):
    versions = []
    for row in rows:
        major = row["major"]
        versions.append({
            "major": major,
            "profile_id": "chrome_%d" % (major,),
            # The binary that produced the capture and the string it sends are
            # two different facts: the executable reports 159.0.8154.59 while
            # the User-Agent is reduced to 159.0.0.0. Only the second one is
            # identity; the first is provenance.
            "binary_version": row["chrome_version"],
            "user_agent_version": row["user_agent_version"],
            "header_count": row["header_count"],
            "sec_ch_ua_brands": 0 if row["sec_ch_ua"] is None else 2,
            "h3_supported": row["h3_supported"],
        })
    totals = {
        "versions": len(rows),
        "h1_samples": sum(sources["h1"][str(row["major"])]["status"]["collected"]
                          for row in rows),
        "h2_samples": sum(sources["h2"][str(row["major"])]["status"]["collected"]
                          for row in rows),
        "h3_samples": sum(sources["h3"][str(row["major"])]["status"]["collected"]
                          for row in rows),
        "h3_unsupported": sum(1 for row in rows if not row["h3_supported"]),
        "sec_ch_ua_rows": sum(1 for row in rows if row["sec_ch_ua"] is not None),
        "linux_enable_push_rows": sum(
            1 for row in rows if row["linux_send_http2_enable_push_setting"]),
    }
    return {
        "generated_by": "tools/import-linux-platform-identity.py",
        "mode": "headful",
        "note": "Linux identity only. TLS/HTTP2/HTTP3 release data stays in "
                "profiles/chrome_<major>; nothing here is a profile.",
        "totals": totals,
        "versions": versions,
    }


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--captures", type=Path, default=DEFAULT_CAPTURES,
                        help="directory holding tls-results*.json (default: %(default)s)")
    parser.add_argument("--out", type=Path, default=OUTPUT_DIR,
                        help="directory to write identity.json (default: %(default)s)")
    parser.add_argument("--dry-run", action="store_true",
                        help="validate and report, write nothing")
    args = parser.parse_args(argv)

    rows, paths, sources = build(args.captures)
    identity = render_identity(rows, paths)
    manifest = render_manifest(rows, sources)

    identity_path = args.out / "identity.json"
    manifest_path = args.out / "manifest.json"
    if args.dry_run:
        print("validated %d versions from %s" % (len(rows), args.captures))
        print("would write %s" % (identity_path,))
        print("would write %s" % (manifest_path,))
        return 0

    args.out.mkdir(parents=True, exist_ok=True)
    identity_path.write_text(json.dumps(identity, indent=2) + "\n",
                             encoding="utf-8")
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n",
                             encoding="utf-8")
    print("wrote %s (%d versions)" % (identity_path, len(rows)))
    print("wrote %s" % (manifest_path,))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))