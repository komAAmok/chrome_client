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
the previous response taught. The original key used the hostname and path.
As of 2026-12-26 it includes the scheme and effective port as well.
`/api/item?page=1` and `/api/item?page=2` share a hint within one origin,
while `/api/item/1` and `/api/item/2` have separate hints. A path that mixes 10 KB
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

**The whole delta was PR1's former Python header-plan cache, and it needed
repeating header values.** Profiling that build with a per-request nonce calls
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
deltas within one session mean anything. ABI v19 later moved context inference
and generated headers to Core; the Python plan and cache method/body inputs
were removed in the current cleanup.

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

## 10. Shared sync/async request path follow-up, 2026-12-18

A follow-up on the current branch found two small costs in code both drivers
use. `_seed_store_from_jar` now checks the already-seeded slot before acquiring
`_cookie_lock`, while keeping the locked check for concurrent first requests.
`prepare_request` also skips an intermediate empty cookie jar when `cookies=` is
absent or empty, while retaining the empty `PreparedRequest._cookies` view.

At the time, the header cache key stopped including the query string and
fragment. The path, scheme, authority, explicit context, caller header values,
method and body markers were still part of the key for this measurement.

A paired local run using 1,600 distinct-URL requests per cell, in
old/new/new/old order, measured sync concurrency 32 at 1,606 vs 1,655 requests/s
and 1.262 vs 1.226 CPU ms/request. Async concurrency 128 measured 1,620 vs
1,628 requests/s and 1.432 vs 1.403 CPU ms/request. The sync change is about
3% in this run; the async throughput difference is within run variation. A
separate microbenchmark of the already-seeded store check measured 5.36 us per
call before and 0.11–0.30 us after. These are local measurements, not a
cross-platform claim.

Validation on this checkout: the full Python suite passed (900 tests, one
skipped); `audit-python-stubs.py`, `audit-compat-surface.py`,
`audit-session-parity.py`, `audit-frozen-headers.py`,
`audit-layer-ownership.py` and `audit-python-typing.py` passed. The stub audit
continues to report six existing WebSocket docstring warnings and no errors.

## 11. Cached header ownership, 2026-12-19

The header cache still rebuilt the same private block twice on every hit: the
planner allocated `Headers._from_pairs(...)`, then `PreparedRequest.prepare_headers`
replayed every field through `Headers.add`. The replay held the GIL and repeated
the text/lowercase work that the cache had already completed.

Cached and newly planned blocks now carry an internal ownership marker.
`PreparedRequest` takes those blocks directly because they are private to that
request; caller-owned and session-owned `Headers` still follow the copying and
validation path. Header mutation clears the validation marker, so a changed
session header is checked on the next uncached plan.

On this checkout, a 3,000-call `prepare_request` microbenchmark moved from
35.2 us median to 28.4 us median (about 19% lower). The 32-thread loopback
benchmark remains dominated by Chromium scheduling and varies between runs, so
the microbenchmark is the load-bearing measurement for this change. The full
Python suite passed with 899 tests and one skip; the layer ownership, typing,
compatibility, session parity, frozen-header, doctest and diff checks passed.

## 12. Shared hot-path caches, 2026-12-19

The next high-concurrency profile showed four repeated binding-layer costs on
both the sync and async surfaces: constructing the 22-field engine key with a
Python generator, rebuilding the header-order ranking map, asking the Core for
the same header disposition on every request, and rechecking an unchanged
session header block by walking all of its fields.

The transport key now uses one `operator.attrgetter` tuple, the wire-order
ranking is bounded and reused by profile, and canonical `chrome_<major>` names
take a direct normalization path. Header disposition results are cached by
Core scope and lower-case name. `Headers` also carries a mutation version; the
header cache uses `(object identity, version)` for session headers, so a request
only rebuilds when the shared block really changed. A second bounded cache records
only clean header-policy results. Requests containing a removable field still
use the original counting and filtering path.

The header cache now stores normalized internal snapshots and clones the list and
joined-value containers directly, avoiding another lowercase and duplicate-join
pass on each hit. This keeps the ownership marker and public mutation semantics
from section 11.

On this checkout, `tools/prof-attr.py pyhot --concurrency 32 --requests 600
--shape small-1k` moved from 112.0 to 131.4 requests/s in the paired runs after
these changes; the final repeat after the cache-identity guard measured 129.6
requests/s. The local three-way loopback benchmark at 32 in flight measured
1,349 requests/s sync (three-run median, spread 1.17) and 1,520 requests/s async
(spread 1.05); a separate 64-in-flight run measured 1,322 sync and 1,457 async.
The harness prints pending fixture-task warnings while it tears down its server;
the request cells themselves completed successfully.

Validation on this checkout: 900 Python tests passed with one skip; layer
ownership, typing, compatibility-surface, session-parity, frozen-header and
diff checks passed.

## 13. Concurrent cache misses and URL preparation, 2026-12-19

The cache tables for wire-header rankings, Core header dispositions and clean
header-policy results are process-wide. Their hit path remains lock-free, while
misses now take a short mutation lock and recheck before eviction. This prevents
two concurrent misses from iterating and mutating the same bounded dictionary at
once; the lock is not held during the native disposition call or header sorting.

The header planner also now normalizes the request URL once, including merged
query parameters, stores that result on the in-flight `PreparedRequest`, and
reuses it for header planning and final preparation. Bytes URLs continue through
`build_url` and invalid `None`/integer values still raise `MissingSchema`; they no
longer fail inside the optional cache key with `TypeError` or `AttributeError`.

New regression coverage stresses 2,048 concurrent cache misses, checks all three
global bounds, and exercises bytes plus invalid URL inputs. The full Python suite
passed with 902 tests and one skip. The targeted performance suite passed 40
tests; layer ownership, Python typing, stub, compatibility-surface and session
parity audits passed. The frozen-header audit requires the Core library path and
was rerun separately with that environment.

## 14. Wire header and proxy selection hot paths, 2026-12-19

The next profile showed that `PreparedRequest.wire_headers()` still called
`lower()` for every emitted field even though `Headers._list` already stores the
normalized lookup key. It now sorts the internal entries by that key and rebuilds
only the public `(name, value)` pairs; duplicate names and the stable tail order
remain unchanged. A 24-field microbenchmark moved from 54.4 ms to 35.4 ms for
20,000 calls (35% lower).

The environment proxy path also parsed the normalized URL a second time after
`resolve_proxies()` had applied `NO_PROXY`. Environment results now select the
requested scheme (including `all` and the existing `ws`/`wss` mapping) directly,
and the common empty session proxy mapping is reused instead of copied per
request. The direct proxy selection microbenchmark moved from 231 ms to 17 ms
for 100,000 calls; the empty mapping allocation microbenchmark was cut from
25.5 ms to 11.6 ms for 500,000 calls.

Validation for this round: 903 Python tests passed with one skip; proxy
resolution, duplicate-header ordering, and concurrent-cache targeted tests
passed. Layer ownership, typing, stub, compatibility-surface, session-parity,
frozen-header and doctest audits passed. The profiled end-to-end run stayed near
129 requests/s, so the measurements above are local hot-path results and do not
establish an end-to-end throughput increase.

## 15. Header cache key construction, 2026-12-19

The header cache key already removed query strings so equivalent endpoint requests
share one plan, but the hot path still built two temporary split results and
evaluated a fallback `id()` expression for session header identity on every call.
It now uses `partition()` for the query/fragment trim and reads the `Headers`
version and cache token directly after the existing type guard.

A one-million-iteration string microbenchmark moved the URL trim from 108.8 ms
to 82.2 ms (24% lower). In the profiled 240-request run,
`_header_cache_key()` self time moved from 17 ms to 14 ms; the end-to-end run
measured 131.7 requests/s, which remains subject to fixture and profiler noise.

The no-order header path was measured separately and deliberately remains on
`Headers.multi_items()`, because rebuilding that list in Python was 20% slower
for bare requests.

Current behavior: the facade caches the header merge before body preparation.
The key has no URL, method, or body fields. `PreparedRequest` handles body
headers, and Core uses the final URL and method for request context and Origin.

## 16. Preordered profile header emission, 2026-12-19

The default profile path used to merge the capture block with caller headers,
then sort the entire result again in `PreparedRequest.wire_headers()`. That
repair was unnecessary for the normal case and made a caller override move to
the end temporarily before being sorted back into its profile slot.

The merge now applies Chromium's `SetHeader` semantics directly: an existing
profile field is replaced in place, a new caller field is appended in caller
order, and deleted names suppress the captured default. The resulting pair list
is marked preordered and goes straight to the Core. The explicit
`extra_fp.header_order` compatibility override keeps the ranking path.

On this checkout, 20,000 repeated `wire_headers()` calls over the same 16-field
block took 9.68 ms at the median on the preordered path versus 31.23 ms with the
old ranking path, a 69% local reduction for that binding-layer operation. The
full Python suite passed 904 tests with one skip.

## 17. Request preparation and certificate fast paths, 2026-12-20

The shared `_prepare_call` prefix now extracts the complete `locals()` snapshot
with one C-level `itemgetter` call and reuses those values for body conflict
checks, option assembly, and the per-call profile marker. A partial mapping
still falls back to the old `None` defaults for compatibility tests. The normal
sync and async signatures remain the same. In the 600-request `pyhot` sample,
aggregate `dict.get` calls fell from 37,803 to 21,003 and `_prepare_call` left
the top self-time rows; this is a
binding-prefix measurement and is not an end-to-end throughput claim.

The request execution path also avoids URL parsing when the session has no
client certificate configured, which is the default. When a certificate is
configured, the host and port are parsed once and the per-host lookup reuses
that result instead of calling the URL helper a second time. A ten-request
instrumented run went from two client-side URL split calls per request to one
(the remaining call is `build_url`).

A bodyless GET or HEAD with no caller framing headers now exits the framing
helper immediately. Requests carrying a body or an explicit framing field keep
the existing removal, strict-policy, and `Content-Length: 0` behavior.

Validation on this checkout: 907 Python tests passed; layer ownership, Python
typing, compatibility-surface, session-parity, and Python stub audits passed.
The async initial `sleep(0)` experiment was removed after paired three-run
benchmarks showed no stable throughput gain, so the common request path pays no
new scheduler operation.

## 18. Internal handoff, policy proof and adapter lookup, 2026-12-20

The normal `request() -> send()` path now carries a one-shot marker on the
prepared request. `send()` consumes it instead of copying the options mapping and
resolving the same session defaults a second time. A direct
`send(PreparedRequest)` still takes the compatibility path and fills defaults.

Header policy results now carry a clean proof on the private `Headers` snapshot.
Cache hits restore that proof, while every header mutation clears it, so the
common `compat` request does not rescan the full field block for Core
dispositions. Empty request and session parameter mappings also return directly
from `merge_setting` without creating temporary key/value lists.

Adapter selection keeps the longest-prefix order and lower-cased prefixes once
per `mount()`. `get_adapter()` now performs the cached prefix walk; direct public
dictionary additions or removals rebuild the order before matching. A local
one-million-call microbenchmark moved adapter lookup from 0.612 us to 0.544 us
per call (11% lower).

The 32-concurrent loopback profile remains dominated by the fixture socket,
Chromium transfer and asyncio wakeups. Runs on this checkout varied from 133 to
154 requests/s, so no end-to-end throughput increase is claimed from these
binding changes. The useful signal is the removed per-request Python work: the
async 600-request profile stayed around 373k calls, with header-policy scanning
absent from the hot rows.

Validation for this round: adapter compatibility tests, proxy and hot-path
targeted tests, Python compilation and `git diff --check` passed.

## 19. Optional Core shards and 64/128 socket A/B, 2026-12-20

The Core runtime now accepts the process setting `MINICRONET_CORE_SHARDS`. The
default is `1`, and values outside `1..16` fall back to `1`. Runtime startup
creates that many Chromium IO threads. Each Engine is assigned to one runner in
round-robin order and keeps using that runner for context setup, requests,
cookies, cancellation and teardown. The ABI and Python constructor surface do
not change; this is an opt-in Core scheduling control.

`tools/bench-core-baseline.py` now exposes `--core-shards`,
`--max-sockets-per-group` and `--engines`. The latter creates multiple Engine
instances so the shard setting is exercised by independent Core sequences. The
benchmark records all three settings in its JSON output.

The local loopback A/B used 512 distinct-URL requests, sync concurrency 64,
async concurrency 128, four Engines and two runs per cell. Median throughput
was:

| Core shards | socket cap | sync req/s | async req/s |
| ---: | ---: | ---: | ---: |
| 1 | 64 | 1,230 | 1,103 |
| 1 | 128 | 1,243 | 1,089 |
| 2 | 64 | 1,875 | 1,816 |
| 2 | 128 | 1,914 | 1,714 |
| 4 | 64 | 2,265 | 1,858 |
| 4 | 128 | 2,374 | 2,036 |

In this fixture, the scheduling bottleneck is pronounced when several Engines
are active. Each cell has only two runs, so these measurements are directional
and should be repeated on the target workload before treating the size of the
gain as stable. The 64/128 cap difference is workload dependent and smaller
than the shard effect here; `128` is not a universal win. One Linux process
with four Engines and `MINICRONET_CORE_SHARDS=4` was also inspected with
`ps -T` and showed `MiniCronetNet`, `MiniCronetNet-1`, `MiniCronetNet-2` and
`MiniCronetNet-3`.

All nine Core targets were rebuilt from the synchronized source tree and
installed with ABI v19 manifests.

## 20. Coalescing repeated tokens before the Python poll, 2026-12-20

The engine batch already reduced network-thread-to-loop submissions. A fresh
five-run loopback check exposed another cost at the Rust/Python bridge: the
same request could be included in successive Core batches before its first
loop callback reached poll_events(). Each copy called the same Python notify
and made another native poll even though the request's single-flight flag was
already available.

Each BatchRegistry entry now shares the request's existing
notify_scheduled flag. The first token schedules that request's notify;
later tokens leave it to the same pending poll. poll_events() already clears
the flag before draining, so a Core event that arrives during or after the
drain can schedule the next poll. Failed loop submissions clear the claimed
flags so requests can retry. The legacy Python 3.6 bridge remains on its direct
per-request path. No ABI or Core source changed.

The warmed loopback workload used 512 unique 1 KiB responses at concurrency
128, one Engine and five runs per arm. All 1,536 response/body/terminal events
were still observed. With the existing batch enabled, median poll_events()
calls fell from 904 to 689 per run (24% fewer), and median
call_soon_threadsafe calls fell from 234 to 195 (17% fewer). Throughput was
1,395 versus 1,418 requests/s; the run ranges overlapped, so this is not a
stable end-to-end throughput claim.

An additional 256-request probe held the event loop for 50 ms after submission
to expose tokens arriving before the consumer could poll. Across five runs,
median poll calls fell from 607 to 470 and median thread-safe submissions from
120 to 84. Throughput moved from 1,332 to 1,358 requests/s, again within local
run variability. The evidence supports lower bridge work under callback
bursts, while the 512-request check does not establish a throughput gain.

## 21. Body buffer handoff, 2026-12-21

Synchronous full-body reads previously started with an empty Vec and copied
every chunk into it, then PyO3 copied the completed vector into Python bytes.
ResponseStream::blocking_read_to_end now adopts the first chunk's allocation
and appends later chunks. Rust unit tests pin pointer and capacity identity for
a single chunk and cover chunk order and terminal errors; the Python regression
also checks a zero-byte response.

The async event path had a second avoidable copy when
take_body_buffers=True: BodyChunk::Taken was copied into a Vec, then the
binding copied it again into Python bytes. try_next_with now converts the
borrowed view directly into Python bytes after releasing the body-queue mutex.
The borrow ends before the Core buffer is released, including when conversion
unwinds. The normal owned-buffer path keeps the same runtime conversion.

The cp36 next_body() path returned Vec<u8>, which PyO3 0.15 exposed as
list[int]; the shared facade repaired that into bytes while paying one Python
list slot per body byte. It now creates bytes at the extension boundary.
audit-python36-artifact.py checks that native return type directly; running the
check against the saved old extension failed with the expected list-versus-bytes
message.

tools/bench-body-handoff.py uses a separate-process loopback fixture, distinct
URLs and exact body checks. Five-run 2 MiB response medians at concurrency 8
measured the legacy sync streaming path at 117.1 MiB/s before and 161.6 MiB/s
after, with client CPU falling from 32.65 to 17.61 ms/request. This comparison
includes the removed per-byte Python list conversion. In a unified five-run
comparison, modern small-response medians were 1,503 / 1,463 sync req/s and
1,572 / 1,579 async req/s. For 2 MiB bodies, sync complete-read medians were
167.2 / 165.5 MiB/s, async complete-read 170.4 / 166.1 MiB/s, async
take-buffer 145.1 / 147.3 MiB/s, sync stream 165.5 / 165.4 MiB/s, and async
take-buffer stream 149.7 / 146.6 MiB/s. Paired run ranges overlap for these
modern cases, so no general modern throughput increase is claimed. The measured
gains are one fewer full-body copy for sync reads, one fewer intermediate copy
for async taken buffers, and removal of legacy per-byte list construction.

Validation: Rust unit suite, four body-buffer regression tests, modern and cp36
release builds, and the deliberate old-cp36 artifact failure check passed.

## 22. Async response completion locks, 2026-12-22

Each completed async response previously locked response_future once to call
try_take() and a second time to remove the completed future. The response
already carries negotiated HTTP version and ECH status, but the facade then
made two separate native getter calls. Completion now checks and removes the
future under one lock. It stores the two small metadata values in a OnceLock,
so the facade fetches them through one method without adding fields to the
six-element event tuple or calling the two ABI getters. The same change is in
the modern and cp36 extensions; the ABI is unchanged. The synchronous
manual-redirect waiter had the same two-lock completion pattern, and now also
checks and removes its completed future under one lock in both extensions. That
synchronous path was not included in the loopback A/B.

The separate-process loopback A/B used distinct URLs and exact response checks.
Each outer run contained three or five inner samples. The first three-sample
series had median-of-outer medians of 1,452 -> 1,529 req/s for 512 1-KiB
responses at concurrency 64 (+5.3%), and 79.3 -> 81.2 req/s for 64 2-MiB
responses at concurrency 8 (+2.4%). An independent five-sample series measured
1,531 -> 1,546 req/s (+1.0%) and 78.95 -> 76.20 req/s (-3.5%), respectively.
The outer ranges overlap in both cells, and CPU/request moved in opposite
directions in the second series. These runs do not establish a stable
end-to-end throughput gain; the supported result is the structural reduction
from two future-lock acquisitions to one and from two ABI metadata getters to
zero. Raw samples and both series are in
docs/perf/async-response-hotpath-20261222.json.

An async cProfile run over 512 distinct 1-KiB URLs at concurrency 64 counted
513 urlsplit calls and 513 prepare_request calls including the warm-up request.
The current request path therefore has one URL split per request; the profile
did not reveal a duplicate parse that can be removed safely. Its wall times are
instrumented and are not used as throughput evidence.

Validation: modern and cp36 release builds and clippy, Rust workspace tests,
the full 913-test Python suite (one skipped) after both async and synchronous
waiter changes, cp36 artifact audit, binding-surface audit, format check and
git diff --check passed. Test fixtures also close their HTTP server sockets
after shutdown; the second full run exited without leaked-fixture socket warnings.

## 23. Repeated Core shard check, 2026-12-22

The 2026-12-20 shard result used two runs per setting. A repeat used three
independent benchmark processes per setting, four Engine instances, 2,048
distinct 1-KiB loopback responses, sync concurrency 64, async concurrency 128,
and the default socket cap. With one Core shard, median throughput was 1,261.9
sync and 1,208.5 async requests/s. With four shards, it was 1,867.5 sync and
2,207.1 async requests/s (+48.0% and +82.6% in this fixture). The six raw
samples are recorded in docs/perf/core-shards-20261222.json.

The sync p99 median moved from 62.19 ms to 70.22 ms, with overlapping run
ranges; async p99 moved from 126.61 ms to 94.63 ms. This supports an opt-in
throughput setting for workloads that use several independent Engines. It does
not show a gain for a single Engine, because each Engine stays on one assigned
runner, and it does not establish a general latency improvement. Keep the
default at one shard; test `MINICRONET_CORE_SHARDS=4` against the deployment's
Engine count and workload before adopting it.

## 24. Session-scoped proxy environment snapshot, 2026-12-24

With `trust_env=True`, the request hot path previously reached the proxy
environment resolver for every request. That resolver reads the eight supported
spellings (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY` and their lower
case forms) before deciding whether to parse and match `NO_PROXY`. The session
now captures the proxy map and `NO_PROXY` value lazily on the first proxy
resolution and reuses the immutable pair for the rest of its lifetime. The
steady-state path is a sentinel check, tuple read and the existing one
`NO_PROXY` match; it performs no environment lookups. `trust_env=False` still
skips the path entirely, and the public `resolve_proxies()` helper keeps its
dynamic lookup semantics for direct callers.

The first-use snapshot is intentional: callers that change process proxy
variables should create a new Session before sending through the new routing.
Concurrent first requests are serialized by a one-time initialization lock;
subsequent requests do not acquire it. The regression test patches both module
references and verifies sequential and concurrent requests cause one
environment scan.

The same request path no longer builds an empty proxy dict and then calls
`setdefault` just to recover one environment proxy string. It selects the
scheme (including the existing `ws`/`wss` fallbacks) directly and runs the
`NO_PROXY` match once. A 100,000-call local microbenchmark for the old merged
mapping path versus direct selection measured 2.474 us and 1.404 us per call
(43% lower); proxy-selection equivalence is asserted by the routing tests. This
is a local hot-path result, not an end-to-end throughput claim.

## 25. Concurrent HTTP and WebSocket I/O, 2026-12-25

Against `4afbcf9`, both PyO3 extensions now borrow immutable upload and binary
send buffers during native calls. Core still copies the bytes it owns. Timed
synchronous receives wait on the Rust queue with the GIL released. The async
path installs one waiter only when the socket needs an event. Empty cookie
jars are created on demand, and evicted Engine statistics use weak references.

Six alternating loopback pairs on Linux x86_64 with CPython 3.12.3 and the
modern release extension measured 3.8% more sync and 5.1% more async 256 KiB
POSTs per second at 64 workers. For 64 timed sync WS connections the number
of extra Python readers fell from 64 to zero, and CPU per echo fell 29.3%.
Async WS CPU per echo rose 0.5%. GET and WS throughput changes ranged from
+0.1% to +1.1%, with overlapping sample ranges. The comparison covers the
combined changes and cannot isolate individual contributions.

Across three additional pairs, keeping 512 completed 1 KiB responses alive
reduced median traced Python allocations by 14.9% sync and 14.7% async.
Native memory and process RSS require separate measurements. See the
[raw samples](perf/concurrent-io-20261225.json) and [commands, workload sizes
and limits](PERF_TEST_AND_LEAK.md).
