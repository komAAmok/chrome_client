# minicronet

Safe Rust layer for Core handles, immutable Engine configuration, callbacks,
streams, cancellation, timeout mapping, and error conversion. TLS, HTTP,
QUIC, WebSocket, and proxy behavior remain in `libminicronet`.

`Engine::request` creates a Core-owned request. `Request::start` returns a
standard `Future`; once headers arrive, `Response::body` implements the
lightweight `futures_core::Stream` trait and also exposes `blocking_next`.
`Request::cancel`, `upload_write`, and `follow_redirect` map directly to the
ABI operations.

For a borrowed fixed upload, leave `config.upload` at `Upload::None` and call
`engine.request_with_body(config, bytes)`. Core copies the slice at creation,
so the request can outlive the source. Empty slices count as fixed uploads.

`Engine::cookies` returns owned values. Clones of the same Engine serialize
access to its native cookie view until the copy is complete. If the store grows
between the count and read calls, Rust resizes the buffer and repeats the read.

`Engine::websocket` follows the same ownership rule. `WebSocket::start`
returns `WebSocketEvents`, whose events are copied from Core callbacks. No
Rust callback may unwind into C; terminal native callbacks release the shared
callback state exactly once. If a nonterminal event hook unwinds, the stream
reports `Error::CallbackPanic` after the already queued events. Rust removes the
failing hook and cancels the underlying socket.

`WebSocketEvents::blocking_next_timeout` waits for one event. A timeout returns
`Err(Error::Timeout)` and leaves the socket open. A zero duration checks for a
queued event immediately. `Ok(None)` means the terminal queue has drained.

The only external Rust dependency is `futures-core`, used solely for the
standard `Stream` trait. It provides no executor or protocol implementation;
an application may use any executor or poll the streams itself.
