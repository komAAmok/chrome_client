# Concurrency on CPython 3.10: `chrome_client` against `cycronet`

Run [48489754223](https://github.com/komAAmok/chrome_client/actions/runs/48489754223),
`Concurrency benchmark (CPython 3.10)`, Python 3.10.22 on `ubuntu-latest`
(26.04). Every cell ran in its own process, against a loopback HTTP/1.1 fixture
that also ran in its own process.

`chrome_client` is this project, built from source against the committed
Linux x86_64 Core. `cycronet` is 157.0.2 from PyPI
(`cycronet-157.0.2-cp38-abi3-manylinux_2_24_x86_64.whl`), the Cronet-Cloak
binding that advertises "authentic Chrome TLS/HTTP2 fingerprints with async
support". Both wrap Chromium's network stack, so this compares the two Python
surfaces, not two TLS implementations.

## What is on the clock

A 4 KB body, `Connection: keep-alive`, no DNS, no TLS, no wide area. The fixture
answers `http.client` at **8.5k-9.6k rps** (calibration row in every table below);
anything under that is the binding, not the server.

Latency columns are the time inside the call, measured from just before
`get()` to just after the response body arrives. Wait time in a thread-pool
queue or on the async semaphore is **not** included: the intent is to compare
per-request cost, not admission policy.

## 32 in flight, 600 requests

| library | mode | ok | rps | p50 (ms) | p95 (ms) | p99 (ms) |
| --- | --- | --- | --- | --- | --- | --- |
| fixture | http.client | 600 | 8534.3 | 1.47 | 5.17 | 7.62 |
| chrome_client | sync | 600 | 3491.5 | 2.74 | 9.16 | 42.02 |
| chrome_client | async | 600 | 4208.3 | 4.34 | 7.54 | 8.67 |
| cycronet | sync | 600 | 6328.6 | 4.67 | 5.98 | 7.97 |
| cycronet | async | 600 | 6364.7 | 4.72 | 6.26 | 9.34 |

## 128 in flight, 1200 requests

| library | mode | ok | rps | p50 (ms) | p95 (ms) | p99 (ms) |
| --- | --- | --- | --- | --- | --- | --- |
| fixture | http.client | 1200 | 8785.5 | 2.06 | 7.50 | 11.95 |
| chrome_client | sync | 1200 | 3571.4 | 3.41 | 10.18 | 15.10 |
| chrome_client | async | 1200 | 3297.9 | 26.48 | 38.93 | 42.19 |
| cycronet | sync | 1200 | 5322.9 | 22.36 | 23.63 | 23.93 |
| cycronet | async | 1200 | 5304.3 | 22.63 | 24.98 | 30.99 |

## Scaling sweep, 800 requests per point

| in flight | cc sync | cc async | cycronet sync | cycronet async |
| --- | --- | --- | --- | --- |
| 1 | 2412 | 2161 | 5545 | 3911 |
| 8 | 3698 | 4099 | 7205 | 6775 |
| 32 | 3626 | 3685 | 7050 | 6686 |
| 64 | 3614 | 3386 | 6501 | 5994 |
| 128 | 3522 | 3698 | 5725 | 5532 |

Single-call cost, read off the `1` row: `chrome_client` 0.38 ms sync and 0.42 ms
async per request, `cycronet` 0.16 ms and 0.24 ms.

## Findings

**`cycronet` is 1.5-1.9x the throughput of `chrome_client` at the same in-flight
count.** 6329 against 3492 at 32, 5323 against 3571 at 128, 7205 against 3698 at
the 8-wide peak. Both numbers sit below the fixture's 8.5k-9.6k ceiling, so this
is the binding and not the harness -- for `chrome_client` by a factor of 2.4,
for `cycronet` by 1.3.

**Both saturate early.** `chrome_client` gains nothing past 8 in flight (3698 at
8, 3522 at 128); `cycronet` peaks at 8-32 and loses ~20% by 128. That is the
shape of a GIL-releasing native call plus a Python-side request object: threads
beyond the point where the native side keeps up only add contention.

**`chrome_client`'s async path is the better of its two.** 4208 against 3492 at
32 in flight, and 4099 against 3698 at 8. `AsyncSession` has no worker thread and
wakes the loop directly, so it avoids the thread hand-off that the sync path pays
per request. At 128 in flight the async path drops to 3298 while sync holds 3571,
which is the point where 128 pending coroutines cost more than 128 parked threads.

**`cycronet`'s sync and async paths are the same speed.** 6329/6365 at 32,
5323/5304 at 128. Its async surface is not buying throughput over its sync one;
below 32 in flight the sync one is clearly cheaper per call (0.16 ms against
0.24 ms).

**Cross-run numbers are not comparable.** Earlier runs on other runners in this
same workflow measured `chrome_client` at 1.7-1.8k and `cycronet` at 3.1-4.1k
where this one measured 3.5k and 6.3k. A GitHub runner is a different VM per run;
only cells inside one run share a machine. Within one machine the spread is 3-9%
(five accidental repeats of the same configuration in run 48488033160).

## Four things the harness had to fix before any of this meant anything

1. **The first fixture was the bottleneck.** `BaseHTTPRequestHandler` writes the
   status line, each header and the body separately; on loopback that lands on
   delayed ACK and costs ~210 ms per response. The first run reported an
   identical 147 rps for all four libraries -- the fixture's number, four times.
   One `sendall` per response dropped a loopback round trip to 0.10 ms.
2. **The fixture shared the client's GIL.** With the server in the client
   process, no library could exceed ~3.4k rps, which is where `cycronet` was
   sitting. The server now runs as its own process, and as four forked workers
   behind one `SO_REUSEPORT` listener when the platform can fork.
3. **`cycronet` plus `chrome_client` in one interpreter kills the process.** The
   first TLS connection died at `crypto/nss_util.cc:146 FATAL`, `nss_error=-8023`,
   because both bundles carry Chromium's NSS state. Every cell now runs in its own
   process. This is a real constraint for any host that wants both libraries
   loaded at once.
4. **A public h2 endpoint measured the endpoint.** Against `tls.peet.ws` at 24 in
   flight, `chrome_client` saw a 5.3 s median and `cycronet` got
   `ERR_HTTP2_SERVER_REFUSED_STREAM` on 105 of 120 requests: the server throttles
   a runner opening that many h2 streams. The remote profile stays behind
   `--remote-url` for manual runs against a cooperative host and is out of the
   default workflow.

## Reproducing

`workflow_dispatch` on `Concurrency benchmark (CPython 3.10)`, or locally on
Linux with the extension importable:

```
python tools/bench-concurrency.py --requests 600 --concurrency 32 --skip-remote \
    --json-out bench-32.json --markdown-out bench-32.md
python tools/bench-concurrency.py --requests 800 --sweep 1,8,32,64,128 \
    --json-out bench-sweep.json --markdown-out bench-sweep.md
```

## What this does not measure

TLS handshakes, HTTP/2 multiplexing, redirects, streaming bodies and proxy
paths. It measures the cost of moving a small response through each binding's
sync and async surface, which is what a caller loops over. The fingerprint
layers of both libraries are identical in kind -- Chromium's -- and are not
exercised by a plaintext loopback fixture.
