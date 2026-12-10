# Chrome 157–159 live fingerprint check

Follow-up to the Chrome 86–156 matrix. Same runner, same two endpoints, same
comparator.

## Runs

- Single connection per protocol:
  https://github.com/komAAmok/chrome_client/actions/runs/48473147380
- H3 four-connection repeat:
  https://github.com/komAAmok/chrome_client/actions/runs/48473344909
- Commit: `4b3d8e3` (code unchanged from the successful 86–156 run)
- TLS peer issuer: `C=US, O=Let's Encrypt, CN=YR2` (no interception)

## Result

| Protocol | PASS | PARTIAL | BLOCKED | FAIL |
|---|---:|---:|---:|---:|
| H1 (forced) | 3 | 0 | 0 | 0 |
| H2 (native) | 3 | 0 | 0 | 0 |
| H3 (forced) | 0 | 3 | 0 | 0 |

No client fingerprint failure. H1 and H2 match the captures for all three
versions. H3 matches every client field, but the endpoint's rendered frame set
and therefore `h3_hash` are not comparable.

## H3 details

All three profiles:

- JA4: `q13d0312h3_55b375c5d22e_178839b6cec1`
- client SETTINGS prefix:
  `1:65536;6:262144;7:100;51:1;GREASE`
- ciphers, extension ids, supported versions/groups, signature algorithms,
  ALPN, padding length, QUIC version and transport parameters: PASS

Frame sets across four connections:

| Version | Frames observed |
|---|---|
| 157 | `SETTINGS + GREASE` and `SETTINGS + GREASE + PRIORITY_UPDATE` |
| 158 | `SETTINGS + GREASE + PRIORITY_UPDATE` |
| 159 | `SETTINGS + GREASE` and `SETTINGS + GREASE + PRIORITY_UPDATE` |

`chrome_159`'s capture contains `SETTINGS + GREASE + PRIORITY_UPDATE`; the
single-connection run saw only `SETTINGS + GREASE`. The four-connection repeat
saw both sets for 157 and 159, so this is the same endpoint-level frame report
variation seen in 86–156, not a missing Core frame.

The only uncomparable fields are `http3_frames` and `h3_hash`. The client
SETTINGS (GREASE removed), `h3_text_prefix`, JA4 and all TLS/QUIC fields pass.
