# PyPI latest packages comparison (Python 3.12)

Run date: 2026-12-17. Interpreter: Python 3.12.3. Host reported by the benchmark: sj/x86_64, Linux 7.0.0-38-generic, glibc 2.39.

Installed into a fresh virtual environment with python -m pip install -U chrome-client cycronet. The resolver installed chrome-client==0.2.24 and cycronet==157.0.2; both packages imported successfully.

## Loopback HTTP/1.1 observation

The existing tools/bench-concurrency.py serves a 4 KiB response over loopback with keep-alive. Each measured cell sends 1,200 requests in its own process. The sweep ran at concurrency 1, 8, 32, 64, and 128. A second run repeated concurrency 32. All measured loopback cells completed 1,200/1,200 requests with zero errors.

| In-flight | chrome-client sync | cycronet sync | chrome-client async | cycronet async |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 550 | 1,122 | 485 | 814 |
| 8 | 1,026 | 1,857 | 1,045 | 1,475 |
| 32, run 1 | 569 | 1,894 | 555 | 1,904 |
| 32, repeat | 494 | 1,900 | 517 | 1,944 |
| 64 | 396 | 1,864 | 365 | 1,895 |
| 128 | 210 | 1,661 | 228 | 1,687 |

Values are requests per second. These are observed outputs from this workload, not a controlled comparison of each library’s concurrency capacity. The harness sends every loopback request to the same /ok URL and varies only the X-Nonce header (tools/bench-concurrency.py:310-327). chrome-client creates Session() with HTTP cache enabled by default (sessions.py:2847-2856); the cycronet adapter does not set or report an equivalent cache policy. The repository records that Chromium may serialize concurrent requests sharing a cache key and uses distinct query URLs in tools/load-matrix.py by default (tools/load-matrix.py:58-69; docs/LESSONS.md §19). This cache-key and configuration mismatch can affect the results, so the observed gap must not be attributed to a binding or architecture advantage. A fair comparison needs distinct URLs per request and explicit, matched cache behavior where both APIs allow it. The run also does not establish protocol fingerprint equivalence or remote HTTPS throughput.

## Public HTTPS endpoint attempt

The harness target was https://tls.peet.ws/api/all. At concurrency 24 with 120 requests per cell, chrome-client had 28/120 sync and 27/120 async successes; cycronet had 14/120 sync and 12/120 async successes. Sample errors were ERR_CONNECTION_RESET for chrome-client and ERR_HTTP2_SERVER_REFUSED_STREAM for cycronet.

At concurrency 2 with 20 requests per cell, chrome-client had 14/20 successes in both modes; cycronet had 8/20 sync and 7/20 async successes. Because the endpoint failed many requests and had multi-second latency, these runs are not a reliable performance comparison and should not be used to rank remote throughput.

## Raw evidence

- pypi-compare-py312-20261217-local-sweep.json — concurrency sweep
- pypi-compare-py312-20261217-full.json — repeat at concurrency 32 and public HTTPS attempt at concurrency 24
- pypi-compare-py312-20261217-remote-low.json — public HTTPS retry at concurrency 2

The wheel versions are those selected by pip’s -U resolver during this run. Re-run the install command to resolve versions available on a later date.
