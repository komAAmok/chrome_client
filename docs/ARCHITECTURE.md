# Architecture

```text
Python (PyO3) ─┐
Rust ──────────┼─> minicronet ─> minicronet-sys ─> libminicronet
Go (cgo) ──────┤
Node (N-API) ───┘
```

`libminicronet` is the only protocol implementation. `minicronet-sys` is a
mechanical declaration of the stable C ABI. `minicronet` owns handles,
configuration freezing, callbacks, cancellation, timeout mapping, and safe
Rust lifetimes. Language bindings only translate their host-language types.

## Concurrent I/O

Each Engine stays on one Chromium IO runner. The process starts one runner by
default. `MINICRONET_CORE_SHARDS` selects 1–16 runners before Engine creation,
with round-robin assignment across Engines. It leaves per-host limits intact.

Bindings can lend immutable upload bytes to Rust for the duration of a Core
call. The Core still takes its own copy. Rust owns the event queues and timed
waits. Both Python extensions release the GIL for blocking I/O. Async consumers
use the caller's asyncio loop, with a single pending receive per WebSocket.
The Python facade accounts for queued fragments and stream lifetime separately
from the Rust queues.

See the [ABI](ABI.md), [Rust contracts](RUST_API_FREEZE.md),
[synchronous](SYNC_CONCURRENCY.md) and [async](ASYNC_CONCURRENCY.md) guides,
and [measurements](PERF_TEST_AND_LEAK.md).
