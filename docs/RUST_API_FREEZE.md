# Rust API freeze

## Version and crates

- The workspace release number lives only in the root `Cargo.toml`
  (`workspace.package.version`) and is propagated by cargo/maturin; this
  document deliberately does not restate it. Crate and Python versions have
  been the same number since 0.2.2 (the earlier four-component 0.2.1.1 mapping
  no longer exists).
- The native boundary consumed by `minicronet-sys` is ABI v20.
- No compatibility aliases or deprecated entry points are provided.

`minicronet-sys` contains only the ABI constants, opaque handles, C enums,
`#[repr(C)]` structures, callback types, and the 36 exported C functions. It
contains no networking implementation or async runtime.

`minicronet` owns `Engine`, `Request`, response streams, WebSocket streams,
callbacks, cancellation, timeout mapping, and error conversion. No Rust type
implements TLS, HTTP, QUIC, WebSocket, proxy, cookie, cache, or certificate
behavior.

## Frozen rules

- Engine configuration is copied at construction and cannot be changed.
- Request and WebSocket creation copies borrowed strings, headers, and payload
  metadata before returning.
- `Request::start` and `WebSocket::start` are one-shot operations.
- Core owns timeout, cancellation, redirects, protocol selection, TLS,
  proxies, and cache behavior.
- Request completion has one terminal result; WebSocket completion has exactly
  one `Closed` or `Failure` event.
- Dropping Engine does not cancel active Core operations. Dropping an active
  request or WebSocket releases only the caller handle; Core retains the
  operation until its terminal callback.
- Callback buffers are copied before entering Rust-owned state by default.
  `RequestConfig::take_body_buffers` may instead retain a Core-owned body buffer
  below the backpressure ceiling; its drop returns it through the ABI.
- Callback panics are caught and never unwind through C.
- `Send`/`Sync` are implemented only for handles whose ABI contract is
  thread-safe; mutable callback state is protected by synchronization.

## Cookie snapshots

`Engine::cookies` returns owned cookies. Clones of one Engine share a lock
from the count query through copying the strings from the Core's reusable
view. Responses can still change the store between calls. If the buffer is
too small, Rust retries with the larger count reported by Core. Other errors
propagate to the caller. A subsequent read cannot invalidate an earlier result.

## Fixed uploads and timed WebSocket reads

`Engine::request_with_body(config, bytes)` borrows a byte slice until request
creation returns. Core copies the payload during that call. Even an empty slice
selects a fixed upload. Leave `config.upload` at `Upload::None` to avoid
`Error::InvalidArgument`. Use `Engine::request` for an owned or chunked upload.

`WebSocketEvents::blocking_next_timeout(duration)` delivers queued events first,
even with `Duration::ZERO`. With an empty queue it returns `Err(Error::Timeout)`
when the wait expires on a live socket and `Ok(None)` once the terminal queue
has drained. A timeout leaves the socket usable. Blocking reads, `try_next` and
`Stream` polling all release the queued byte count when they take an event.

If a Rust event hook panics while handling `Open`, `Message` or `Closing` on
a live stream, Rust removes the failed hook and cancels the Core socket.
The consumer receives the queued events followed by a single `Failure` with
`Error::CallbackPanic`. The Core's terminal callback releases its reference
without adding a second terminal event. The [loopback tests](../crates/minicronet/tests/websocket_hook_panic.rs)
check both the stream and the peer's disconnect after an open or message hook panics.

## Body consumption

`ResponseStream::try_next`, `blocking_next` and its `Stream` implementation
return Rust-owned `Vec<u8>` chunks. Conversion of a retained Core buffer happens
after releasing the queue mutex. `blocking_read_to_end` reuses the first chunk's
allocation and appends subsequent chunks; it returns an error instead of a
partial body if the stream fails.

`ResponseStream::try_next_with` lets a binding convert a ready chunk directly
from its backing bytes, without first allocating an intermediate Rust vector.
The converter runs outside the queue mutex, and the view cannot outlive that
call. A retained Core buffer is returned after conversion, including on unwind.
This removes an intermediate copy for the Python async take-buffer path; Python
`bytes` creation and multi-chunk concatenation still copy.

## Deliberate exclusions

The workspace does not add Tokio, async-std, another executor, a Rust network
stack, ABI compatibility layers for older versions, or direct protocol logic.
Language bindings must call this safe Rust surface rather than the Core
directly.

The freeze gate requires formatting, workspace tests, C/C++ ABI smoke tests,
HTTP and WebSocket smoke tests, the minimal-Core audit, and the release symbol
audit. Cross-platform compilation remains a separate release-matrix task.
