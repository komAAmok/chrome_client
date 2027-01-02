# chrome_client

[![PyPI version](https://img.shields.io/pypi/v/chrome-client)](https://pypi.org/project/chrome-client/)
[![Python versions](https://img.shields.io/badge/python-3.6%20%7C%203.7%20%7C%203.8%20%7C%203.9%20%7C%203.10%20%7C%203.11%20%7C%203.12%20%7C%203.13%20%7C%203.14%20%7C%203.15-blue)](https://pypi.org/project/chrome-client/)
[![License: MIT](https://img.shields.io/pypi/l/chrome-client)](https://pypi.org/project/chrome-client/)

**An HTTP/HTTPS/WebSocket client built by compiling Chromium's network stack into a library.** Chrome profiles use network behavior emitted by the Chromium Core; Edge 95–104 and 114–159, Brave 97–159, and Opera 76–142 Windows are also available through capture-derived profiles. Family support is limited to registered platform cells. It does not borrow same-major Chrome data or claim validation against a real browser binary.

- **Chrome 86–159, Edge 95–104 and 114–159, Brave 97–159 and Opera 76–142 (Windows)**: `impersonate="chrome_155"` selects the matching Chrome profile; `impersonate="edge_159"`, `impersonate="brave_159"`, and `impersonate="opera_142"` select their own capture-derived profiles.
- **Two APIs, one engine**: the `requests` shape (`Session`/`Response`/the exception hierarchy) plus the `curl_cffi` shape (`impersonate`/`http_version`/`AsyncSession`/WebSocket).
- **Sync and asyncio are both first-class**: blocking calls release the GIL and drop straight into a thread pool; the asyncio path allocates no request thread pool.
- **Failures are visible**: an option Chromium cannot honour raises `UnsupportedFeature` or `TypeError` instead of degrading silently.

```python
from chrome_client import Session

with Session(impersonate="chrome_155") as session:
    response = session.get("https://example.com")
    print(response.status_code, response.http_version, response.text[:80])
```

```bash
python -m pip install chrome-client
```

## Platforms

The repository has Core builds for nine targets. Each wheel bundles the Core library for its target. The current ABI is v20.

The table lists wheel builds configured in GitHub Actions. Linux x86_64 also runs an installation and request test for the modern wheel. See [platform checks](https://github.com/komAAmok/chrome_client/blob/main/docs/PLATFORM_SUPPORT.md) for the other targets.

| OS | Core target | Modern wheel | Legacy wheel | Notes |
| --- | --- | --- | --- | --- |
| Linux | x86 (`i686`), x86_64, ARM64 | cp39-abi3 | cp36-abi3 | glibc |
| Linux | ARMv7 (hard-float, NEON) | cp39-abi3 | — | Static checks only |
| Windows | x86, x86_64, ARM64 | cp39-abi3 | cp36-abi3 | No official Python 3.6–3.8 interpreter for ARM64 |
| macOS | x86_64, ARM64 | cp39-abi3 | cp36-abi3 | macOS 13 or later |

Python 3.9–3.15 prefers the modern wheel. Python 3.6–3.8 requires the legacy wheel.

## Features

| Capability | Usage |
| --- | --- |
| HTTP/1.1, HTTP/2, HTTP/3/QUIC | negotiated by Chromium; force one with `http_version="v1"/"v2"/"v3"` |
| HTTPS/TLS, certificate checks | `verify=False` to skip, `verify="/path/ca.pem"` for a private CA |
| mTLS client certificates | `cert=("c.pem", "k.pem")` or one combined PEM; presented only when the server asks |
| Browser profiles | Chrome `chrome_86`–`chrome_159`; Edge `edge_95`–`edge_104` and `edge_114`–`edge_159`, Brave `brave_97`–`brave_159`, Opera `opera_76`–`opera_142` (Windows, capture-derived) |
| Platform identity | `platform="windows"/"linux"`: Windows by default; `platform="linux"` uses that release's Linux capture identity (UA group, `sec-ch-ua`, `Accept-Language`, `SETTINGS_ENABLE_PUSH`) |
| Session and cookies | `session.cookies` is a `RequestsCookieJar`; reads and writes both take effect |
| Proxies | `proxies`, per-call `proxy`, `proxy_chain`, `trust_env`/`NO_PROXY` |
| Host mapping and DNS | `host_mapping`, `dns_nameservers`, `doh_template` + `dns_secure_mode` |
| Redirects | `history`, `allow_redirects=False`; the hop limit is Chromium's own 20 |
| Streaming responses | `stream=True`, `iter_content`, `iter_lines`, `aiter_content`, `raw` |
| Uploads | `data=<file object>` streams chunked, `files=` sends multipart |
| asyncio | `AsyncSession`; `asyncio.gather` concurrency out of the box |
| WebSocket / WSS | sync `WebSocket` and async `AsyncWebSocket`, method names follow curl_cffi |
| ECH | `Response.ech_status` reports `success`/`rejected`/`not_attempted` |
| Type hints | `py.typed` plus complete `.pyi` stubs; every parameter completes in the IDE |
| Error mapping | Chromium net errors become specific exception types with readable names |

## Quick start

### requests style

```python
import chrome_client as requests

response = requests.get(
    "https://example.com/",
    params={"page": 1},
    headers={"Accept": "text/html"},
    impersonate="chrome_155",
    timeout=15,
)
response.raise_for_status()
print(response.status_code, response.reason, response.text[:80])
```

`Session` has the `requests.Session` shape: `headers`, `params`, `cookies`, `proxies`,
`auth`, `hooks`, `stream`, `verify`, `trust_env`, `adapters`, `mount()`,
`prepare_request()`, `send()`, `resolve_redirects()`, `close()` and the context manager
all work.

### curl_cffi style

```python
from chrome_client import Session, AsyncSession

with Session(impersonate="chrome152", http_version="v2") as session:
    session.get("https://example.com")
```

`Client` is an alias of `Session` and `AsyncClient` of `AsyncSession`; `http_version`
accepts `"v1"`/`"v2"`/`"v3"` and leaves negotiation to Chromium when omitted. `retry=`/
`RetryStrategy`, `raise_for_status=True`, `base_url`, `default_encoding` and
`content_callback` are all available.

## API guide

### Sessions, cookies and connection reuse

```python
with Session() as session:
    session.headers.update({"Accept": "application/json"})
    session.get("https://example.com/login")      # the server sends Set-Cookie
    print(session.cookies.get_dict())

    session.cookies.set("consent", "1", domain="example.com", path="/")
    session.cookies.update({"a": "1"})
    del session.cookies["consent"]                     # writes through to the Core cookie store

    session.get("https://example.com/private")
```

Concurrent edits to a shared session's cookie jar are serialized through the write to
Chromium's store. `clear_session_cookies()` removes cookies marked `discard=True` and
keeps those marked `discard=False`, even when they have no expiry date.

A nonempty per-request `cookies={...}` mapping uses a single-use Engine so that two
concurrent requests can override the same name independently. `discard_cookies=True`
also uses a separate Engine with an empty store and leaves the session jar untouched.
Both paths start with fresh connection pools, TLS sessions and HTTP caches.

```python
with Session(impersonate="chrome_151") as session:
    session.get(url)
    print(session.stats)
    # {'live': 1, 'hits': 0, 'builds': 1, 'evictions': 0, 'deferred': 0,
    #  'inflight': 0, 'max_engines': 20}
    print(session.binding("https://example.com"))
    # SessionBinding(accept_language='zh-CN,zh;q=0.9', impersonate='chrome_151')
    # only non-default fields are shown, so accept_language may differ or be absent
```

The session caches Engines by transport settings such as profile, proxy and TLS
verification policy. `binding(url)` shows the settings for a URL. In `stats`, `builds`
counts newly built Engines and `hits` counts cache hits. Reusing an Engine gives
Chromium access to its connection pool. It may still open a new connection.

### Proxies

```python
session.proxies.update({"https": "http://user:pass@127.0.0.1:8080"})
session.get("https://example.com")                          # through the proxy
session.proxies.clear()
session.get("https://example.com")                          # direct
session.get("https://example.com", proxy="socks5://127.0.0.1:1080")   # one-call override
```

`proxies` is matched in the order `scheme://host` → `scheme` → `all://host` → `all`,
an explicit `proxy=` wins, and `NO_PROXY`/`HTTP_PROXY`/`HTTPS_PROXY` apply when
`trust_env=True` (the default). Supported: `http://`, `https://`, `socks4://`,
`socks5://`, `socks5h://`, `quic://` and Chromium's native rule syntax
(`http=h:p`, `http=h:p;https=h:p`, comma-separated fallback lists, `direct://`).
`proxy_chain="socks5://a:1080,http://b:8080"` lists alternative single-hop proxies.
The Core has no multi-hop support. With `trust_env=True`, a session snapshots the
proxy environment on first use. Create a new session to pick up environment changes.

A proxy is an Engine-level setting: changing it switches Engine. A session keeps up to 20
Engines by default (`max_engines=20`), covering the measured 20-endpoint rotating pool.
For larger pools, set it to at least the pool size to avoid rebuilding contexts and
connections for endpoints outside the cache. The cache grows only as configurations are used;
each Engine has its own Chromium cache, so a higher limit increases possible memory use.

### Fingerprints: impersonate and platform

```python
Session(impersonate="chrome_155")     # or the curl_cffi spelling "chrome155"
Session(impersonate="")               # no profile, bare transport
Session()                             # the newest profile this build has (chrome_159 today)
Session(impersonate="chrome_155", platform="linux")   # the same release's headful Linux capture identity
Session(impersonate="chrome_155", platform="auto")    # follow the host (the old default)
Session(impersonate="edge_159")            # Edge 159 Windows capture-derived cell
Session(impersonate="brave_159")           # Brave, numbered by captured Chromium major
Session(impersonate="opera_142")           # Opera, numbered by product major
```

`impersonate` must name an exact major: a bare `chrome`/`chromium` would resolve to
"the last profile this build happens to include", so adding a profile would change the
caller's fingerprint with nobody asking, and it raises `ImpersonateError`. Out-of-range
releases and unregistered targets (Safari, Firefox) raise too.
`available_profiles()` lists 74 Chrome ids, 56 Edge ids, 63 Brave ids, and 67 Opera ids. Edge 105–113 remain evidence-only: every H1/H2 capture repeats cipher ID 4866, which the Core cannot reproduce. Those cells have `runtime_supported=false`, and Engine creation is rejected for every protocol. Runnable Edge profiles cover 95–104 and 114–159.

Forced HTTP/3 is available for Chrome 93–159 and for these Windows profiles — Edge 100–104 and 114–159, Brave 97–159, and Opera 86–135. Edge 95–99 supports H1/H2 only because the Core cannot send the historical QUIC `user_agent` parameter.

Brave ids use Chromium majors; product versions are recorded separately.
`brave_121` uses the complete H3 observations from the supplemental capture.

The default identity is Windows. `platform="auto"` follows the host. Edge, Brave and
Opera have Windows captures only, so selecting Linux or macOS for them fails.

For Chrome, `platform="linux"` selects the release's headful Linux capture, with UA
group `X11; Linux x86_64`, two-brand `sec-ch-ua` and `Accept-Language: en-US,en;q=0.9`.
For `chrome_106`, Windows sends `SETTINGS_ENABLE_PUSH` and Linux omits it. From 107
both send it. `platform="macos"` changes the UA group and `sec-ch-ua-platform` only.
There are no Chrome macOS captures.

For HTTP/2, named profiles default to navigation stream weight 256 even when the
capture has no `Priority` request header. Bare transport (`impersonate=""`) defaults
to weight 147. An explicit `priority="low"` overrides the stream weight to 183.

The TLS ClientHello, ALPN, HTTP/2 settings and priorities, HTTP/3 transport parameters
and default request headers all come from the chosen profile — which is why `ja3=`/
`akamai=`/`perk=` do not exist: accepting a JA3 string while still sending Chromium's
ClientHello would be a false claim of fidelity. `extra_fp` keeps only `header_order`
and `form_boundary`.

### Request headers

The profile supplies the default navigation headers in capture order. Some Brave
profiles vary the `Accept-Language` weight by site. `impersonate=""` disables profile
header injection.

```python
session.get(url, headers={"X-Trace": "1"})            # add or override
session.get(url, headers={"Sec-Fetch-Dest": "image"}) # change one injected field
session.get(url, headers={"Sec-Fetch-User": None})    # remove one injected field

Session(impersonate="chrome_155", default_headers=False)   # the whole injection is a session switch
```

Hop-by-hop headers that cannot reach Chromium's connection layer (`Connection`,
`Keep-Alive`, `TE`, `Trailer`, `Upgrade`, `Proxy-Connection`, `Transfer-Encoding`)
are dropped by default and counted by name in `session.dropped_headers`
(`{'connection': 1}`). To make them raise instead, change the policy — `header_policy`
is a **session** option, not a per-call one:

```python
import chrome_client

Session(header_policy="strict")                    # raises UnsupportedFeature on those fields
chrome_client.set_default_header_policy("strict")  # or change the process default
```

The process-wide environment variable `CHROME_CLIENT_HEADER_POLICY=strict` works too. The
`Response` and the request object still show what the caller passed.

### Redirects, exceptions and the response object

```python
response = session.get("https://example.com/r")
print(response.url, response.history, response.redirect_count)

response = session.get("https://example.com/r", allow_redirects=False)
print(response.status_code, response.headers["Location"], response.next.url)
```

The hop ceiling belongs to Chromium -- 20 hops inside one
`URLRequest` -- and that number is `chrome_client.sessions.CHROMIUM_MAX_REDIRECTS`;
`max_redirects=` is not a parameter, so ask for a single hop with
`allow_redirects=False`.
If the server returns a final response directly, disabling redirects still preserves
Core's header fields, reason phrase, HTTP version and ECH status.

The exception hierarchy matches `requests.exceptions` (`RequestException` inherits
`IOError`) and adds curl_cffi's leaf types. Chromium net errors become specific types
with readable names:

```python
try:
    session.get("https://expired.example.com")
except chrome_client.CertificateVerifyError as error:
    print(error)          # ERR_CERT_DATE_INVALID (net error -201)
except chrome_client.Timeout:
    ...
except chrome_client.ConnectionError:
    ...
```

Certificate failures are split by check: expired `ERR_CERT_DATE_INVALID`, hostname
mismatch `ERR_CERT_COMMON_NAME_INVALID`, untrusted CA `ERR_CERT_AUTHORITY_INVALID`, all
as `CertificateVerifyError`.

`Response` exposes `status_code`, `reason`, `headers`, `cookies`, `history`,
`elapsed`, `request`, `url`, `encoding`, `apparent_encoding`, `text`, `content`,
`json()`, `raw`, `links`, `is_redirect`, `is_permanent_redirect`, `next`, `ok`,
`raise_for_status()`, `iter_content()`, `iter_lines()`, `close()`, plus curl_cffi's
`http_version`, `charset`, `redirect_count`, `redirect_url` and `ech_status`.

### Streaming, uploads and cancellation

```python
with session.stream("GET", "https://example.com/large") as response:
    for chunk in response.iter_content(64 * 1024):
        ...

response = session.get(url, stream=True, max_response_bytes=16 * 1024 * 1024)
try:
    for line in response.iter_lines():
        ...
finally:
    response.close()            # cancels the native request if the body is unfinished

with open("big.bin", "rb") as handle:
    session.post(url, data=handle)          # a file object or iterator uploads chunked
```

`cache_max_bytes` remembers the last complete, nonempty 2xx body size for the
final URL's scheme, hostname, effective port and path. Query variations share a
hint. A streamed response updates the hint only at EOF.
Closing early or encountering a read error keeps the previous hint. If the size
exceeds the threshold, later matching requests default to `cache_mode="no_store"`.
An explicit `cache_mode` wins. Use `max_response_bytes` to bound the current body.

Exceeding `max_response_bytes` cancels the request and raises `ResponseTooLarge`.
`close()` / `await aclose()` cancels the underlying request and drops the connection;
a stream that is dropped without closing cancels too and raises `ResourceWarning`
pointing at the drop site.

`files=` is the only multipart spelling and sends `Content-Length`:

```python
session.post(url,
             data={"title": "hello"},
             files={"photo": ("p.jpg", open("/tmp/p.jpg", "rb"), "image/jpeg"),
                    "note": (None, b"plain field")})   # (None, data) is a plain field with no filename
```

For constant-memory uploads of large files use `data=<file object>`, which sends
`Transfer-Encoding: chunked`.

### Concurrency

A synchronous `Session` is safe to share across threads; every blocking call releases
the GIL:

```python
from concurrent.futures import ThreadPoolExecutor

with Session() as session, ThreadPoolExecutor(max_workers=32) as pool:
    codes = list(pool.map(lambda url: session.get(url).status_code, urls))
```

The asyncio path allocates no thread pool: Core callbacks wake the event loop directly
and events are taken in batches:

```python
import asyncio
from chrome_client import AsyncSession

async def main():
    async with AsyncSession(impersonate="chrome_155", max_clients=64) as session:
        responses = await asyncio.gather(*[session.get(u) for u in urls])
        async with session.stream("GET", big_url) as response:
            async for chunk in response.aiter_content(65536):
                ...

asyncio.run(main())
```

`max_clients` caps how many requests are admitted at once (`stream=True` covers the
headers only); `max_active_streams=N` gives the body phase its own budget. Use
`spawn`/`forkserver` for process pools: once an Engine exists the process is
multi-threaded and `fork()` can deadlock before the child runs any Python.

Chromium allows six HTTP/1.1 connections per host group by default, which is browser
semantics rather than a binding limit: use HTTP/2 or HTTP/3 endpoints when you need more
concurrency to a single host.

For several independent Engines, set the process-wide `MINICRONET_CORE_SHARDS=2` before
creating the first Engine (range 1–16, default 1). Core starts that many Chromium IO
runners and assigns each Engine to one in round-robin order. This spreads scheduling
work across Engines; one Engine stays on one runner, and the setting does not remove
Chromium's connection-pool limits. `max_sockets_per_group` is separate, and raising it
does not guarantee higher throughput.

### WebSocket / WSS

```python
from chrome_client import WebSocket

with WebSocket(url="wss://echo.example.com", impersonate="chrome_155") as socket:
    socket.send_str("ping")
    print(socket.recv_str())

socket = WebSocket()
try:
    socket.connect("wss://echo.example.com")
    print(socket.recv_str(timeout=10))     # a timeout raises WebSocketTimeout, the socket stays usable
finally:
    socket.close()
```

```python
from chrome_client import AsyncSession, AsyncWebSocket

async def main():
    async with AsyncSession() as session:
        async with session.websocket("wss://echo.example.com") as socket:
            await socket.send_json({"op": "ping"})
            print(await socket.recv_json())

        socket = await session.websocket("wss://echo.example.com")
        await socket.close()

        socket = await AsyncWebSocket.connect("wss://echo.example.com")
        await socket.close()
```

Both sides provide `send`/`send_str`/`send_bytes`/`send_json`/`ping`,
`recv`/`recv_str`/`recv_bytes`/`recv_json`/`recv_fragment`, `close` and
`terminate`; the sync side also has
`run_forever(on_message=..., on_error=..., on_open=..., on_close=...)`. The constructor
and `connect()`/`await` wait for Core to confirm the handshake. The handshake timeout
covers the whole wait, including any early frames. `recv()` joins a
fragmented message (RFC 6455 5.4) into one message; `recv_fragment()` returns one frame
at a time.

Sync `recv(timeout=...)` applies the timeout to each wait. The bundled extensions
release the GIL while waiting and need no extra Python reader thread per socket.
You can resume receiving after a timeout. Keep a single active receiver per async
socket. Use `asyncio.wait_for(socket.recv(), timeout)` to bound the entire async
receive. A sync timeout or async cancellation mid-message preserves the original
fragments for the next receive. If restoring them exceeds an async queue limit,
the socket is cancelled and the next receive reports `WebSocketError`.

The connector returned by `AsyncSession.websocket(...)` binds to the event loop of its first `await`; concurrent awaits in that loop share the handshake. Awaiting the same connector from another loop raises an error. When sharing an `AsyncSession` across loops, create a separate connector with `session.websocket(...)` in each loop. Connected async sockets are not handed across loops.

- **Metadata**: `close_code`, `close_reason`, `subprotocol`; a peer close makes
  `recv()` raise `WebSocketClosed`, which also carries `.code`/`.reason`.
- **Send queue.** `max_send_queue_bytes` counts both pending sends and payloads
  submitted to Chromium until it reports the queue drained. The default is unlimited.
  A send that exceeds the budget raises `WebSocketBackpressure` and leaves the socket
  open. Retry after the queue drains if the payload fits the limit. Cancellation,
  failure or closure releases outstanding reservations and ends further sends.
- **Closing-handshake deadline**: `close_timeout=...` is how long `close()` waits for
  the peer's close frame; the default is Chromium's own 60 s.
- **Receive-queue bounds** (async): `max_queue_events` and `max_queue_bytes`, set on
  `AsyncSession.websocket(...)` or `AsyncWebSocket.connect(...)`. Defaults are 1,024
  events and 4 MiB. The negotiated subprotocol consumes neither budget. Exceeding
  either bound closes the socket with an error.
- **The handshake User-Agent cannot be passed per call**: the Core rejects
  `User-Agent`, `Host`, `Origin`, `Connection`, `Upgrade` and `Sec-WebSocket-*` as
  extra headers (`UnsupportedFeature`). Change the UA with `Session(user_agent=...)` or
  a different profile.
- **`Origin` defaults to the URL's own**: `ws://host:port` becomes
  `http://host:port`; pass `origin=` for anything else.

`max_send_queue_bytes` and `close_timeout` are accepted by `Session.websocket(...)`,
`WebSocket(url=...)`/`connect(...)`, `AsyncSession.websocket(...)` and
`AsyncWebSocket.connect(...)`. Cookies matching the URL are attached to the handshake.

### Type hints

The package ships `py.typed` and complete stubs, so no separate stub package is
needed: `impersonate` and `http_version` use `Literal` for every accepted value, and
request options are named parameters rather than `**kwargs`, so a wrong option name or
release is flagged in the editor.

```python
with Session(impersonate="chrome_155") as session:
    session.get(url, timeout=15)
```

## Compatibility boundary

Change `from curl_cffi import requests` to `from chrome_client import requests` (or
`import chrome_client as requests`) and most code needs nothing else. The differences
are deliberate:

- **Unsupported options raise rather than degrade silently.** `ja3=`/`akamai=`/`perk=`,
  the TLS fields of `extra_fp`, `interface=`, `curl_options=`, `max_recv_speed=`,
  `thread=`, `debug=`, `quote=`, `max_redirects=`, `dns_over_tls=`, `dns_padding=`,
  `referer=`, `multipart=` and `accept_encoding=` are gone: passing one is a
  `TypeError`. Use `headers={"Referer": ...}` for the referrer and
  `doh_template` + `dns_secure_mode=2` for encrypted resolution.
- **`timeout=(connect, read)` with two different values** raises
  `UnsupportedFeature` (the Core carries one deadline); an agreeing pair works.
- **Core-owned headers cannot be removed** (`User-Agent`, `Accept-Encoding` and
  friends) — that raises `UnsupportedFeature`. Overriding them still works.
- **`session.headers` starts empty**; the default block comes from the profile, not
  from requests' preset set.
- **Module-level `chrome_client.get(...)` shares one process-wide `Session`**, and with
  it the connection pool and cookies; build a `Session` explicitly when you need
  isolation.
- **`Response.raw`** is a file object overriding `read`/`stream`/`close`, not an
  urllib3 `HTTPResponse`; `Response.ok` uses requests semantics
  (`status_code < 400`).
- `upkeep()` did not touch connections and has been removed. Chromium manages
  idle connections. Replace `trace()` and `query()` with
  `request("TRACE", url, ...)` or `request("QUERY", url, ...)`.
- `HTTPAdapter()` accepts no urllib3 pool or retry settings; Chromium owns the
  connection pool. Set the Session's `max_engines` option to bound resources.
  `HTTPDigestAuth` needs an explicit `parse_challenge()`/`handle_401()` drive.
- **The `platform` default changed (behaviour change)**: omitting `platform` used to
  follow the host and now pins the Windows identity; `platform="linux"` used to swap
  only the UA group and `sec-ch-ua-platform` (a mixed identity) and now sends the
  release's exact Linux capture identity. Pass `platform="auto"` explicitly for the
  old host-following behaviour.

## Documentation

- [Chinese README](https://github.com/komAAmok/chrome_client/blob/main/README.md)
- [Compatibility boundary](https://github.com/komAAmok/chrome_client/blob/main/docs/COMPATIBILITY_BOUNDARY.md)
- [Synchronous concurrency](https://github.com/komAAmok/chrome_client/blob/main/docs/SYNC_CONCURRENCY.md)
- [Async concurrency](https://github.com/komAAmok/chrome_client/blob/main/docs/ASYNC_CONCURRENCY.md)
- [Concurrency measurements and reproduction](https://github.com/komAAmok/chrome_client/blob/main/docs/PERF_TEST_AND_LEAK.md)
- [Building](https://github.com/komAAmok/chrome_client/blob/main/docs/BUILD.md)
- [Type hints](https://github.com/komAAmok/chrome_client/blob/main/docs/PYTHON_TYPING.md)
- [Third-party notices](https://github.com/komAAmok/chrome_client/blob/main/THIRD_PARTY_NOTICES.md)

### Chromium-based browser families

The Windows Edge 95–159 evidence set contains 65 cells, each with six H1, six H2, and six H3 captures. The independent capture-only gate preserves the evidence; Core decides runtime admission separately. Every H1/H2 capture for Edge 105–113 repeats cipher ID 4866, while Core deduplicates it, so those nine evidence-only cells reject Engine creation for every protocol. Runnable Windows profiles are `edge_95`–`edge_104` and `edge_114`–`edge_159`: 56 profiles. Core rejects Linux/macOS when the cell has no captures and never falls back to Chrome or another platform. Edge profiles are capture-derived and do not claim official source, official binaries, or a real Edge-to-Core L3 comparison. Unobserved fields are left unclaimed.

Brave Windows uses the same independent track for `brave_97`–`brave_159`, including the six supplemental H3 records for 121: 63 cells and 1,134 observations. Linux/macOS
Brave cells are absent and rejected. The varying `Accept-Language` weights have a
[historical source basis](https://github.com/komAAmok/chrome_client/blob/main/docs/BRAVE_ACCEPT_LANGUAGE.md): six suffixes for 102 and
five q values for the observed variation in 106–159. Core derives a stable value
from a random Engine seed and the request URL's eTLD+1. Repeated requests to the
same host use a bounded memo without per-request hashing, randomness or new locks.
Explicit language headers can override it; removing Accept-Language remains explicitly rejected by the ABI contract. This defines the target-site
scope of the captured navigation context; it does not claim browser subresource
top-frame semantics, Shields settings, site exceptions, original PRNG state, or
a real Brave-to-Core L3 comparison.

Opera Windows `opera_76`–`opera_142` is registered by the same capture-only gate: 67 cells and 1,206 observations. Opera ids use the product major and captured `OPR/` token; that number need not match the `Chrome/` Chromium major in the user agent. H3 captures for `opera_76`–`opera_85` include a historical QUIC `user_agent` parameter the Core cannot express, and H3 for 136–142 does not expose the trust-anchor payload, so forcing H3 for those profiles fails closed. H3 is available for `opera_86`–`opera_135`. Majors 42–75 have no H3 samples and are not registered. Only Windows cells have evidence; Linux/macOS requests are rejected. This is a capture-derived claim, not an official-source or real Opera-to-Core L3 comparison.
