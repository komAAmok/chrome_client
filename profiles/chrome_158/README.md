# chrome_158

Reference captures for Chromium 158.0.8127.37. Six independent
connections per protocol, captured against tls.peet.ws /api/all (h1, h2)
and quic.tools.scrapfly.io/api/fp/quic (h3).

## Layout

| Path | Contents |
| --- | --- |
| `meta.json` | version, capture target and completeness per protocol |
| `h2/captures.json` | six h2 records, concatenated JSON objects |
| `h2/samples.json` | the same six samples with their `checks` metadata |
| `h1/captures.json`, `h1/samples.json` | the same, forced HTTP/1.1 |
| `h3/captures.json`, `h3/samples.json` | the same, forced HTTP/3 |

`captures.json` holds the endpoint's own response objects, unmodified.
`samples.json` adds what the response does not carry: ja3/ja4/peetprint
hashes, the session id, the client random and the header count, per
connection.

## Protocol status

| Protocol | Connections | Status |
| --- | --- | --- |
| h2 | 6 | complete |
| h1 | 6 | complete |
| h3 | 6 | complete |

## Reproduce the wire gate

```sh
tools/verify-wire-capture.py --profile chrome_158 \
  --captures profiles/chrome_158/h2/captures.json \
  --out profiles/chrome_158/h2/validation.json
```

## Provenance

Imported from the reference capture set by
`tools/import-reference-captures.py`. The set is not part of this
repository: it is what a real Chrome build produced on the machine that
ran the capture, and `meta.json` records the executable path and target
each entry was collected against.

The source-evidence ledger records Chromium tag `158.0.8127.99`. On
2026-12-22, `tools/audit-profile-addition.py --profile chrome_158 --levels 1`
resolved `158.0.8127.138` as the latest tag and found all nine audited source
files plus the BoringSSL and QUICHE revisions identical to the recorded ledger.
The `.99` ledger is retained because this check found no audited source change
to record; `.99` is not claimed to be the latest tag.

The complete three-level report from
`tools/audit-profile-addition.py --levels 1,2,3 --profile chrome_158 --json` is saved
as `audit-20261222.json`. Source and wire checks passed, with six live connections
in the binary check.
