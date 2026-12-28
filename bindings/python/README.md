# Python binding

This package is imported as `chrome_client`; `chrome_client._python_impl` is a
private compatibility implementation and is not a public API. The package is a thin
PyO3 adapter over the safe `minicronet` crate. It must
not implement TLS, HTTP, QUIC, WebSocket, or proxy behavior.

The public facade is `chrome_client.Client`/`Session` and
`chrome_client.AsyncClient`/`AsyncSession`, with requests-shaped `get`, `post`,
`json`, `timeout`, `verify`, `proxy`, `proxies`, and `impersonate` parameters.
`proxies` accepts a Requests-style mapping such as
`{"http": "http://...", "https": "http://..."}`. Async
requests are driven by Core callbacks and `asyncio`'s
`loop.call_soon_threadsafe`; no request thread pool is used. Network callback
threads only copy native events and schedule the loop, so user Python code is
never run while holding the callback thread.

The Rust request queue pauses delivery at a 1 MiB watermark. An in-flight
chunk can cross that threshold. Use `max_response_bytes` for a body limit and
`max_active_streams` to bound concurrent async streams beyond the header phase.
`cache_max_bytes` records a streamed size only after successful completion.

Both Python extensions lend immutable `bytes` to Rust during upload and binary
WebSocket send calls. Core copies data it needs after return. For a timed sync
receive, the binding releases the GIL while Rust waits for one event. Async
sockets use one pending receiver. A timeout or cancelled receive preserves
partial fragments within the receive queue limits. Close streams and sockets
explicitly or use their context managers.

Cookie edits hold the jar's reentrant lock through each write to the Core store.
Response processing and initial store seeding use the same lock.
`clear_session_cookies()` removes each cookie marked `discard` once. Per-request
cookie overrides and `discard_cookies=True` use single-use Engines.

In both native extensions, `PyEngine.request()` creates a request. For synchronous
requests, `start_and_read()` returns the headers and complete body, while
`start_stream()` returns the headers and leaves the body for `next_body()`.
Both release the GIL while waiting. The Rust build selects a Core library from
`MINICRONET_CORE_DIR` or the repository directory for the target architecture.

The modern native extension is built
with PyO3 0.30.1 (`abi3-py39`) and therefore supports Python 3.9–3.15. 3.9 is
not a packaging preference: it is the floor pyo3 0.30.1 declares
(`MINIMUM_SUPPORTED_VERSION`), and the oldest `abi3` feature that release
offers, so the wheel it produces is `cp39-abi3` and pip refuses it on 3.7/3.8.
Python 3.6–3.8 is served by the separate `bindings/python36` extension (PyO3
0.15.1, `abi3-py36`, `cp36-abi3`); this binary does not silently claim them.

```python
import chrome_client

response = chrome_client.get("https://example.com")

async def fetch():
    async with chrome_client.AsyncClient(impersonate="chrome120") as client:
        return await client.get("https://example.com")
```
