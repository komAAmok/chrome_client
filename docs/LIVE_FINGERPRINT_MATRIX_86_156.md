# Chrome 86–156 live fingerprint matrix

Live check of every shipped profile in the requested range against both public
fingerprint endpoints. This report is about the client fingerprint the Core
actually sends; it is not a claim that the endpoint's rendered digest is
unchanged.

## Run

- Runner: GitHub Actions `ubuntu-latest`, direct egress
- TLS peer issuer: `C=US, O=Let's Encrypt, CN=YR2` (no TLS interception)
- Commit: `f38d8d9`
- Workflow: `.github/workflows/live-fingerprint-matrix.yml`
- Run: https://github.com/komAAmok/chrome_client/actions/runs/48471446762
- Range: Chrome 86–156, 71 profiles
- Protocols: `h1,h2,h3`, one connection per profile and protocol
- Endpoints:
  - `https://tls.peet.ws/api/all`
  - `https://quic.tools.scrapfly.io/api/fp/quic`

Command:

```bash
python3 tools/audit-live-fingerprint-matrix.py \
  --from-major 86 --to-major 156 \
  --protocols h1,h2,h3 \
  --repeat 1 --delay 0.5 --retry 3 --jobs 1 \
  --out live-fingerprint-matrix.json
```

## Result

| Protocol | PASS | PARTIAL | BLOCKED | FAIL |
|---|---:|---:|---:|---:|
| H1 (forced) | 71 | 0 | 0 | 0 |
| H2 (native) | 71 | 0 | 0 | 0 |
| H3 (forced) | 7 | 64 | 0 | 0 |

Overall: **7 PASS, 64 PARTIAL, 0 BLOCKED, 0 FAIL**.

These are the historical verdicts from the run above. The current checker
reports an evidenced refusal as `UNSUPPORTED`, and a missing required field or
incomplete set of observations cannot count as a pass. In particular, the
historical TCP-shaped TLS projection did not verify the QUIC TLS extension
IDs, groups, versions, signature algorithms, ALPN or padding listed below.

`PARTIAL` is not a pass. In this run it means the client-side fields matched,
but the endpoint's new HTTP/3 frame set makes the old full `h3_text`/`h3_hash`
digest impossible to compare byte for byte. No stable client field failed.

## H1 and H2

All 71 profiles matched their captured references on:

- cipher suites
- extension ids
- supported versions
- supported groups (after removing per-connection GREASE)
- signature algorithms
- ALPN
- padding length
- H2 SETTINGS (H2 only)

The checker distinguishes an absent required field from a present empty value:
missing SETTINGS is UNCOMPARABLE, while an observed empty SETTINGS list is a
real mismatch. The optional --jobs setting can overlap independent profile
probes (bounded to 1–8, default 1); use it only for an endpoint known to tolerate
concurrent requests. Cross-version QUIC bursts have triggered
ERR_QUIC_PROTOCOL_ERROR (-356) in past full-range runs, so the workflow remains
serial by default.

H2 negotiated successfully from the GitHub runner and produced the expected
SETTINGS. The earlier Volcengine cloud-host run could not be used for H1/H2:
its peer issuer was `CN = alb-outbound-gateway CA`, so TCP TLS was terminated
by the outbound gateway and the observed ClientHello was not the Core's.

Two comparator gaps surfaced and were fixed during the run:

1. Numeric GREASE values in `supported_groups` (for example `19018`, `47802`)
   were not removed. They made every reference look self-inconsistent.
2. Chrome 119–123 pads conditionally: the padding extension appears only when
   the ECH GREASE payload leaves the ClientHello in the 256..511 byte window.
   The reference can contain both variants, or only the non-padded variant
   (`chrome_122`/`chrome_123` h2). The matrix now allows the extension to be
   present or absent and the length to be `52`/absent for H1 and `28`/absent
   for H2, using the same era rule as `tools/align-live-fingerprint.py`.

Earlier matrix runs failed on these comparator gaps, not on a client
fingerprint: the first run showed `REFERENCE_UNSTABLE` on supported groups, and
a later run showed `chrome_122`/`chrome_123` H2 adding the conditional padding
extension. The report above is the run after both fixes.

## H3

### 86–92

Seven profiles, seven `PASS`: forcing H3 returns `MN_ERROR_PROFILE_UNSUPPORTED`.
That is the required contract; these releases have no H3 capture and the Core
must not send a QUIC ClientHello.

### 93–156

64 profiles, 64 `PARTIAL`. Every client field passed:

- ciphers, extension ids, supported versions, supported groups, signature
  algorithms, ALPN, padding length
- JA4
- QUIC version
- transport parameters
- client H3 SETTINGS (GREASE removed)
- `h3_text_prefix`

JA4 groups observed:

| Versions | Count | JA4 |
|---|---:|---|
| 93–118 | 26 | `q13d0310h3_55b375c5d22e_cd85d2d88918` |
| 119–134 | 16 | `q13d0311h3_55b375c5d22e_5a1f323ef56d` |
| 135–151 | 17 | `q13d0311h3_55b375c5d22e_653d80c3fe9d` |
| 152–156 | 5 | `q13d0312h3_55b375c5d22e_178839b6cec1` |

The only uncomparable fields are `http3_frames` and `h3_hash`:

- The old captures contain one frame: `SETTINGS`.
- The live endpoint's report is not stable across connections: 56 runs had
  `SETTINGS` + `GREASE` + `PRIORITY_UPDATE`, 7 had `SETTINGS` + `GREASE`, and
  one (`chrome_118`) had only `SETTINGS`.
- The same JA4/version group produced more than one frame set, and a
  four-connection repeat of `chrome_99`, `chrome_116` and `chrome_120` produced
  both the shorter and longer sets. The extra frames therefore belong to the
  endpoint's connection-level report, not to a changed client fingerprint.
- `h3_text` consequently gains extra `|` segments when those frames appear,
  and `h3_hash` changes. Even the one `SETTINGS`-only connection had a
  different `h3_hash`, because the per-connection GREASE setting value is part
  of `h3_text`. The client SETTINGS (GREASE removed), `h3_text_prefix` and all
  TLS/QUIC fields still match, which is what the matrix checks separately.

## Artifacts

The run uploaded `live-fingerprint-matrix.json` as the
`live-fingerprint-matrix` artifact. It contains per-profile, per-protocol
checks and the exact expected/actual values.
