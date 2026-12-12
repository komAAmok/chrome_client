# Binding-layer performance pass: progress and evidence

This records the binding-layer work that followed
`docs/NEXT_STEPS.md` and `chrome_client-optimization-plan.md` (the plan itself
lives outside the repository, in the working notes).

Nothing here had been through CI when this was written. Pushing the branches
triggers `Rust structure CI` on each of them, which is the first real gate.
Every row marked *estimated* is an
extrapolation from a measured component; every row marked *unverified* is a
change nobody has compiled or executed yet. Read the status column before
quoting any number.

## 1. Baseline

Loopback fixture, 4 KB body, keep-alive, one request at a time, 2 vCPU Linux
VM, CPython 3.12.11. Cross-session drift on that machine is about ±15%, so the
ranges below are wider than the run-to-run spread.

| library | p50 | mean |
| --- | --- | --- |
| chrome_client | 1.125 ms | 1.163–1.182 ms |
| cycronet | 0.515 ms | 0.522 ms |

At 32 in flight / 1200 requests the same pair is 3491 req/s against 6364
req/s; at 4 in flight / 200 requests, 2.794 ms against 2.039 ms per request.

## 2. Where the time goes

Measured with `tools/`-style fixtures against the native `PyEngine` directly,
so the facade is not in the picture:

| path | ms |
| --- | --- |
| connection refused (start only) | 0.285 |
| cache hit, 4 KB | 0.377 |
| network, default cache mode | 0.783 / 0.846 |
| network, `no_store` | 0.658 / 0.674 |
| network, bypass | 0.896 |

Per-stage inside one sync request: `create` 0.013, `start_stream` 0.555–0.562,
`read_body` 0.242–0.260.

Cache cost scales with body size, measured as default minus `no_store`:

| body | default | `no_store` | delta |
| --- | --- | --- | --- |
| 0 B | 0.676 | 0.556 | 0.12 |
| 4 KB | 0.840 | 0.662 | 0.18 |
| 64 KB | 1.090 | 0.867 | 0.22 |
| 128 KB | 1.345 | 0.809 | 0.54 |
| 256 KB | 2.147 | 1.014 | 1.13 |

The repository's own instrumentation (`docs/NEXT_STEPS.md:1517`) puts
`prepare_request` at 199 µs: netrc path resolution 18.8, `PreparedRequest.prepare`
30, `_browser_headers` 22.6, header merging and cookies about 60, the rest
about 68. `_engine_config` is 43.6 µs.

## 3. Two attributions that were wrong

Both are worth keeping, because both produced plan numbers that had to be
revised.

**The facade-strip deltas double-count.** Turning `trust_env` off saves
0.112 ms and turning `impersonate` off saves another 0.133 ms, but neither is a
clean measurement of the code it appears to disable: the second one also
changes which engine slot and which connection the request uses.

**`_browser_headers` is 22.6 µs, not 133 µs.** The header cache (PR1) was
budgeted at −0.08 to −0.10 ms on the strength of the `impersonate` delta. The
repository's own line-level measurement says the whole function costs 22.6 µs,
so the cache can save about 18 µs at best, and the binding layer's floor is
1.06–1.10 ms rather than 0.96–1.02.

## 4. Branches

All five are stacked in this order; each one applies on top of the previous.
They are on `origin` as `perf/*` (pushed 2026-12-10); none has been reviewed.

| branch | commit | files | what | expected effect | status |
| --- | --- | --- | --- | --- | --- |
| `perf/pr1-hot-path` | 35d1467 | utils, sessions, structures | cache the proxy map behind an 8-variable stamp; cache `_browser_headers` on caller values + origin + session headers + order; `Headers._from_pairs` skips `_text`/`lower` | −18 µs (header cache) plus ~12 µs (proxy map) | *unverified*: never imported or tested |
| `perf/pr2-start-and-read` | e26b491 | lib.rs, sessions | `start_and_read`: start, wait and drain the body inside one `py.detach` | 4 boundaries to 3, worth tens of µs | *unverified*: Rust not compiled |
| `perf/pr3-netrc-parse-cache` | a2c2c46 | utils | reuse the parsed `.netrc` while `(path, mtime_ns, size)` is unchanged | ~18 µs off `prepare_request` | *unverified*: never executed |
| `perf/pr4-cache-ceiling` | b390d4f | sessions | `cache_max_bytes`: remember per-endpoint body size and ask for `no_store` above a ceiling | 4 KB unchanged; 128 KB 1.35 to ~0.81, 256 KB 2.15 to ~1.01 | *unverified*: never executed |
| `perf/ab-bench-gate` | 60ef377 | compare-bench.py, workflow | build base and head on one runner, run A-B-A-B, fail a chrome_client cell that loses 5% or more in both rounds | none; it makes the rest decidable | *unverified*: workflow never dispatched |

The A/B gate is based on `main`, not on the perf chain, so it can land first.

## 5. Semantic costs taken on purpose

**PR3.** A rewrite that keeps the same size and forces the mtime back is not
detected. So is a rewrite inside the same second on filesystems with
one-second mtime granularity. Both are written into the code comment; the
alternative is parsing the file on every request, which is what PR3 removes.

**PR4.** The first request to an endpoint still pays for the cache; the
decision is made before the response exists, so it can only be made from what
the previous response taught. The key is `(host, path)` with the query folded,
so `/api/item/1` and `/api/item/2` are one endpoint. A path that mixes 10 KB
and 300 KB responses will flip-flop; the remedy is an explicit
`cache_mode="no_store"` at the call site.

## 6. Not done

- Update 2026-12-10: `Rust structure CI` passed on the whole chain (PR4 at
  309adf4, 7m36s: `check` 1m04s, `python-regression` 4m22s). That covers the
  compile and the Python regression suite, closed and async; it says nothing
  about speed, and no benchmark has run.
- The first CI run failed on `audit-python-stubs.py`: PR4 added a constructor
  keyword and did not add it to `sessions.pyi`, and `api.pyi`'s
  `session()`/`async_session()` needed the same keyword. Fixed in the same
  commit with `tools/expand-verb-signatures.py`. Every other branch in the
  chain inherits the fix because they are stacked.
- The A/B gate has never been dispatched, so the 5% threshold is a guess.
- `PySession.fetch`, `fetch_many`, and folding the async completion events
  from three to one are described in the plan and not implemented.
- The remaining 0.28 ms of Chromium transaction setup and 0.12–0.19 ms of
  cache transaction have no open work item.

## 7. How to decide whether to go further

Dispatch `Concurrency benchmark` with `base_ref=main` and the branch set to
`perf/pr4-cache-ceiling`:

| measured delta on p50 | reading |
| --- | --- |
| 3% or better | the binding layer is done; stop, and accept the remaining gap |
| 3% to 8% | split the chain (`base_ref=perf/pr1-hot-path`, then each step) before adding more |
| 8% or better | the Core experiment (`direct_only`, PostTask counts) is worth writing, instrumentation first |

The rule exists because the alternative is what already happened once: a
Core-side change was written, measured at 9%, and reverted whole
(`docs/NEXT_STEPS.md`, proposal 1).

## 8. Measured, 2026-12-10: the chain on a 2 vCPU VM

The GitHub-hosted A/B could not resolve this (see below), so both sides were
built from source on the 2 vCPU VM that produced the original numbers, and
measured against the same loopback fixture (4 KB, keep-alive, one request in
flight, 1000 requests per run, six paired rounds A-B).

| build | p50, headers repeat | p50, header value unique per request |
| --- | --- | --- |
| base `066f469` | 0.657 ms (sd 0.023) | 0.649 ms (sd 0.024) |
| head `779f9e1` | **0.588 ms** (sd 0.023) | 0.657 ms (sd 0.025) |
| per-round delta | median **-11.1%** (six of six negative) | median **+1.6%** (sign flips) |

Reference points on the same machine and fixture: `cycronet` 0.529 / 0.540 /
0.526 ms p50, and the released 0.2.24 wheel 0.680 / 0.670 / 0.620 ms -- the
base build reproduces the release, so the comparison is between the change and
what people actually run.

**The whole delta is PR1's header-plan cache, and it needs repeating header
values.** Profiling the head build with a per-request nonce calls
`_browser_headers_uncached` 300 times out of 300: every request misses,
because the key has to carry caller values (`build_plan` copies them into the
plan). With a constant header the same function disappears from the profile
after the first request. On the miss path the key construction also offsets
what the proxy-map cache saves, which is why the "unique" column is a wash
rather than a small win.

So: the chain buys about 70 us per request (11%) for callers whose headers
repeat, and nothing measurable for callers that put a nonce, idempotency key
or signature in every request. Both are common.

Absolute numbers here are not comparable with the 1.18 ms in section 1: that
run and this one are different sessions on the same VM, and only paired
deltas within one session mean anything.

### What the hosted A/B did and did not settle

`Concurrency benchmark` with `base_ref=<sha>`, `head_ref=perf/pr4-cache-ceiling`
builds both refs on one runner and alternates A-B-A-B. Its first version ran
600 requests at 32 in flight and was unusable: the same binary moved from
2.39 ms to 5.06 ms p50 between two rounds while the `http.client` control cell
moved 0-7%. It now runs 4000 requests at concurrency 1. Even then the candidate
and the control disagreed round to round, because that runner's single-flight
p50 is 0.56 ms -- 11% of which is the size of the expected win, inside its own
noise. The gate is worth keeping for gross regressions; it is not a instrument
for 50 us.

## 9. The gate could not fail, 2026-12-12

A measuring stick that reports "pass" when it did not measure is worse than no
gate. `tools/compare-bench.py` had four ways to do that:

* a row with `"error"` was skipped (`continue`), so a cell the candidate failed
  or timed out on simply left the intersection, and the gate judged the cells
  that remained
* a missing metric was read as `0.0`, printing an absent p50 as a -100%
  improvement and an absent rps as a -100% regression
* a bare list payload reached `payload.get("machine")` and raised
  AttributeError where the docstring promises exit 2
* `"machine"` was `platform.machine()` -- the CPU architecture, identical on
  every runner of that arch, so two different boxes compared as one

And `concurrency-benchmark.yml` collapsed exit 2 (cannot compare) into exit 1:
`r1=2, r2=0` only warned and passed, `r1=2, r2=2` printed "regressed in both
rounds".

Now: an errored or absent `chrome_client` cell on the candidate side is a
regression (exit 1, with the row's own reason); a baseline-side failure, a
missing control cell, a differing `profile` (`--requests`/`--concurrency`), or
a head-only error is exit 2; the payload's machine label carries the node name
so "same machine" can be checked. `bench-concurrency.py` no longer loses the
whole table when the calibration cell hangs, and its payload says which host
produced it.

Evidence: `bindings/python/tests/test_compare_bench.py` (12 cases, one per way
the old code passed or crashed), 838 tests green on the 2 vCPU VM (215.7 s),
`Rust structure CI` green on `743db6b`. The hosted A/B itself was not rerun:
it is `workflow_dispatch` and the change is in the verdict layer, not in what
gets measured.
