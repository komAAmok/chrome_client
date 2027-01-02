# Chrome compatibility boundary

`chrome_client` targets Chromium desktop network behavior, not the complete
Chrome browser process. Chromium `net`, BoringSSL, and QUICHE remain the
owners of HTTP/1.1, HTTP/2, HTTP/3, TLS, certificate validation, redirects,
WebSocket, proxy handling, and connection reuse.

The Core retains the pinned Chromium defaults for Brotli, Zstd, HSTS preload,
DNS caching, connection pools, TLS sessions, Alt-Svc, the Chrome Root Store,
the transport security state, proxy resolution, HTTP authentication, and the
HTTP network session. It supports arbitrary HTTP methods, fixed and chunked
uploads, streamed responses, request cache modes, cancellation, and deadlines.

Each Engine owns an in-memory HTTP cache and CookieStore. These are discarded
when the Engine is released. Requests use Chromium request isolation with the
request origin as the top-frame origin, preserving same-site cookie behavior
without compiling browser frame policy.

The minimal Core deliberately excludes persistent HTTP cache and cookie
databases, Chrome Profile state, Blink resource caching, Fetch/CORS
enforcement, Service Workers, browser UI, PAC, extensions, and renderer
metadata. Compatibility claims therefore apply to the pinned Chromium
network stack, not byte-for-byte equivalence with a complete page load.

Chrome Variations, Mojo, and browser-process state are not part of the Core.
Historical profiles must be backed by source and wire evidence; unsupported
behavior fails closed instead of silently using current Chromium defaults.

## Redirect, cookie, and cache semantics

- Chromium `URLRequest` owns redirect limits, URL validation, method rewriting,
  upload replay and referrer updates. By default, a caller-supplied
  `Authorization` header can follow a redirect across origins. Use
  `Session(strip_authorization=True)` or `AsyncSession(strip_authorization=True)`
  to have Core remove it when the redirect target differs from the original
  origin. See `OnReceivedRedirect` in [request.cc](../core/source/request.cc).
  With `allow_redirects=False`, a direct final response keeps the header fields,
  reason phrase, HTTP version and ECH status supplied by Core.
- `cache_max_bytes` selects `no_store` for subsequent requests when the most
  recent complete, nonempty 2xx body for the final origin and path exceeded
  that threshold. The origin includes the scheme, hostname and effective port.
  Query parameters share one hint. An explicit `cache_mode` wins. A streamed body updates the
  hint at EOF. Early close and read errors leave it unchanged. Use
  `max_response_bytes` to limit the current response.
- Chromium `CookieMonster` owns cookie parsing, selection, storage, and
  attachment. The store is memory-only and does not reproduce Chrome Profile
  persistence or page-frame policy.
- Chromium `HttpCache` owns freshness, validators, `Vary`, authorization,
  redirects, and load flags. The Core always uses an in-memory backend, and the
  disk backends are not linked in at all: `CreateCacheBackendImpl` returns
  `ERR_NOT_IMPLEMENTED` for a disk cache type under `BUILDFLAG(MINICRONET_BUILD)`,
  which lets the linker drop the blockfile and simple backends
  (-1,887,180 bytes across the eight targets). No ABI field selects a cache
  directory, so that path is unreachable.
- The module-level shorthand (`chrome_client.get(...)`, and the same names under
  `chrome_client.requests`) runs its shared session with `cache=False`, because a
  one-shot call is the shape requests offers and requests does not cache. What
  that costs and buys is measured, not assumed: on a 4 KB keep-alive fixture,
  200 requests per cell, disabling the cache saved 0.20 ms per missed response
  and gave up 0.35 ms every time the same URL was fetched again (`0.62 ms` hit
  against `0.97 ms` uncached). A caller that repeats URLs should hold its own
  `Session(cache=True)`, which stays the default for a session built by hand.

## ABI consequences

- ABI v20 accepts only the current complete configuration and callback
  structures; older prefixes are rejected.
- Engine creation freezes profile, User-Agent, cache mode, protocol mode, and
  TLS verification policy.
- `MN_PROTOCOL_NATIVE` preserves Chromium protocol selection. Forced H1/H2/H3
  modes fail closed and never fall back to another version.
- Forcing HTTP/1.1 (`http_version=v1`) changes the ClientHello in exactly two
  ways, both of them what Chrome does, and comparing such a request against an
  **h2** capture will always report those two as differences:

  | 位置 | h2 capture | our `v1` request | 为什么 |
  | --- | --- | --- | --- |
  | ALPN | `h2, http/1.1` | `http/1.1` | the pin forces a single protocol |
  | extension 17613 (ALPS) | present | absent | ALPS is only offered per protocol in `alpn_protos` |

  ALPS is not dropped by choice: `net/socket/ssl_client_socket_impl.cc` walks
  `ssl_config_.alpn_protos` and calls `SSL_add_application_settings` only when the
  same protocol has an `application_settings` entry, and
  `net/http/http_network_session.cc` installs that entry for `kProtoHTTP2` alone.
  With `alpn_protos` reduced to `http/1.1` there is nothing to match, so no ALPS
  extension is emitted. Chrome runs the same code and behaves the same way — the
  reference **h1** capture carries no ALPS extension for any release, while its
  **h2** capture does from 91 onward.

  `trust_anchors` (0xca34) is *not* in this set: it is protocol-independent and
  the reference h1 capture carries it from 152, as does this Core.
  `tools/audit-h1-alps-absence.py` pins all of it down.

- `MN_PROTOCOL_FORCE_H3` on a profile whose release has no reproducible HTTP/3
  behaviour (`chrome_86`–`chrome_92`: the reference capture set contains zero
  usable H3 samples for those majors) returns `MN_ERROR_PROFILE_UNSUPPORTED` at
  engine creation. Measured before the guard existed: a chrome_86 engine forced
  to H3 sent a QUIC ClientHello and got HTTP 200 back, i.e. it produced a
  fingerprint that release never had. Profile support is therefore two separate
  facts — `activation.h3_disabled` ("this release does not attempt QUIC by
  default", true for 86–122) and `activation.h3_unsupported` ("this release
  cannot do HTTP/3 at all", true for 86–92 only).
- Handles use balanced, thread-safe retain/release ownership. A successful
  start owns one internal reference until its single terminal callback.
- Engine-level cache and TLS settings are immutable; request cache modes only
  affect the individual request.
- Redirect rewriting, cookie handling, cache validation, and upload framing
  remain Chromium responsibilities.

## Python API boundary

The Python facade offers the `requests` and `curl_cffi` shapes over this Core.
Where an option cannot be honoured faithfully it raises `UnsupportedFeature`
rather than being ignored, because silently dropping a fingerprint or transport
setting reports a fidelity this build does not have.

`Session.upkeep()` and `AsyncSession.upkeep()` were removed. Both returned
`0` without touching connections. Delete those calls when migrating;
Chromium manages idle connections automatically.
The module and session wrappers `trace()` and `query()` were also removed.
Use `request("TRACE", url, ...)` or `request("QUERY", url, ...)`; the
methods themselves remain available through `request()`.
`HTTPAdapter` also no longer accepts `pool_connections`, `pool_maxsize`,
`pool_block` or adapter-level `max_retries`: Chromium owns connection pooling,
and request retries use the Session's `retry=` setting. Custom adapter subclasses
can still override the six requests hooks.

### One execution policy, two drivers

`Session` and `AsyncSession` share the private post-lease execution path
(`_RequestExecution`): resolving request-scoped cookies on the selected slot,
rebinding the lease when that resolution picked a replacement Engine,
registering a per-request certificate, constructing the native request, and
assembling the response through `_finalize()`. Retirement of request-scoped
cookies and one-shot Engines is also shared, on success and failure alike.

The drivers stay separate on purpose. `Session` blocks for headers and reads
the body synchronously; `AsyncSession` waits on native wakeups, owns
cancellation through `_AsyncState`, and reads through `_AsyncBodyReader`. A
streamed response transfers the lease (and the async stream permit) to its
reader, which releases it at EOF or close. `max_clients` remains the async
header gate, released when a streamed response's headers arrive; `max_engines`
remains the per-session Engine-cache ceiling. They are not the same limit and
are not interchangeable.

### WebSocket receive and cancellation

The sync timeout applies to each wait. A timed-out socket stays usable.
Async sockets support one pending receive at a time. If cancellation interrupts
a fragmented message, the next receive starts with the original fragments.
Restoring them must fit within both async queue budgets (1,024 events and 4 MiB
by default). Overflow cancels the socket and queues a `WebSocketError`. The
handshake's selected subprotocol is stored separately. If Core rejects a close
request, the live connection can still receive events.

The optional `max_send_queue_bytes` limit covers outgoing payloads waiting for
the network thread as well as those still being written by Chromium. A successful
send queues the message. A successful local close schedules the handshake after
those sends and rejects further messages. Cancellation, failure or peer closure
can interrupt a queued write. See the [Core contract](ABI.md).

### Engine-level settings become an Engine choice

`impersonate`, `proxy`, `verify`, `http_version`, `user_agent`,
`accept_language` and `cache` are frozen at Engine creation, so a per-request
override can select a different Engine. The session keeps a bounded LRU cache
(`max_engines`, default 20). A lease keeps an evicted Engine available to its
in-flight request. Statistics refer to evicted slots weakly. Separate sessions
have separate Engine caches and cookie stores.

### Session cookies and the Core store

Chromium's `CookieMonster` handles cookie selection and attachment for each
Engine. ABI v9 exposed the store through `mn_engine_cookies_get`, `_set`,
`_delete` and `_clear`. The facade exposes a mutable `RequestsCookieJar` as
`session.cookies` and mirrors cookies from the final response and redirect hops.
`response.cookies` is specific to one response. Empty response jars are created
on demand and are never shared between responses.

Within one session, `set`, `set_cookie`, `delete` and `clear` use the same
reentrant lock as response processing and initial store writes. Each edit holds
the lock through its store calls and any rollback. A sequence of separate edits
can still interleave with another thread's edits. `clear_session_cookies()`
removes each cookie marked `discard=True` once and keeps entries explicitly
marked `discard=False` even when they have no expiry.

When a request selects a new Engine, the session seeds its store from the jar.
The slot becomes ready only after the last write completes. This lets concurrent
requests reuse the store without observing a partial initial write. See
`_seed_store_from_jar` and `_absorb_cookies` in
[sessions.py](../bindings/python/chrome_client/_python_impl/sessions.py).

### Cookies: ``cookies=`` is scoped to one request

A plain mapping has no scope of its own, so `cookielib` records an empty domain
and an empty path and the store files the cookie under the request host and `/`.
That made it indistinguishable from a session cookie once the request ended:
measured, `get(url, cookies={"per": "P"})` followed by a plain `get(url)` sent
`Cookie: per=P` again, while requests sends nothing on the second call.

Both entry points now retire those rows after the request returns, including the
error path and both the synchronous and asyncio transfers. Two consequences that
are part of the contract rather than implementation detail:

- **A shadowed cookie is restored, not dropped.** `session.cookies.set("a", "1")`
  plus `get(url, cookies={"a": "2"})` sends `a=2` for that request and `a=1`
  afterwards. Deleting the name outright left the store empty while the jar still
  held the value, which is the jar-versus-store divergence this section exists to
  remove.
- **Every redirect hop carries the value.** Chromium follows the chain inside one
  `URLRequest`, so the retire runs when the whole request is finished, never
  mid-chain.
- **A response can update a session cookie, but cannot add a new scope.** A
  request-scoped request runs on a single-use engine. A `Set-Cookie` for a
  `(domain, path, name)` the session already holds updates/deletes that entry
  (the server has the last word over the restore); a new name or a same-name
  cookie at a new path/domain is kept in `response.cookies` only and rolled back
  from both the session jar and its engine store. Without that split, one
  request-scoped response changed every later request in the session.

`headers={"Cookie": None}` is now refused, like the other Core-owned fields:
`CookieMonster` attaches the header itself and outranks a caller value, so the
removal used to send the stored cookie and raise nothing. `discard_cookies=True`
is the working spelling of "send no cookie this time".

### Cookies: `cookies=` runs on its own engine, and that is not free

A store is not request-scoped. Writing a per-request mapping into the session
store and retiring it afterwards looks like it works in a single thread, and it
is measurably wrong under concurrency: measured with 6 threads x 15 requests,
each carrying `cookies={"k": <its index>}`, **1 of 90 requests went out with
another thread's value**, because both had written `k` into the one store before
either request started. Retiring afterwards cannot repair that -- the collision
happens on the way in.

So a `cookies=` request now runs on a throwaway engine seeded with the session
jar plus the caller's mapping, exactly like `discard_cookies`. Consequences that
are part of the contract:

- **It costs one Engine per such request.** A new Engine is a new
  `URLRequestContext`: no TLS session cache, no socket pool, no HTTP/2 session.
  The same table in the `discard_cookies` section applies.
- **The session store is never written.** 50 session cookies plus one
  per-request cookie costs zero session-store writes, and no cleanup is owed
  afterwards.
- **Every redirect hop still carries the value**, because the whole chain runs
  inside one `URLRequest` on that one engine.

### Cookies: `HttpOnly` is the server's flag, not a placeholder

`create_cookie` used to seed `{"HttpOnly": None}` so that
`has_nonstandard_attr("HttpOnly")` -- which only asks whether the key exists --
answered `True` for **every** cookie `session.cookies.set(...)` produced. Those
were then mirrored into the Core store marked `HttpOnly`.

That is not cosmetic, because Chromium refuses to downgrade: replacing an
`HttpOnly` cookie with a non-`HttpOnly` one is rejected outright. Measured, a
server answering `Set-Cookie: a=NEW` for a name the caller had already set raised
`InvalidURL` out of the store instead of storing the cookie. The placeholder is
gone; a `Set-Cookie: ...; HttpOnly` from the server still lands as
`http_only=True`, which is the direction that matters.

### Cookies: a caller write retires, a server write merges

The jar has two kinds of writer and they must not share one rule.

**Caller writes retire.** ``jar.set(name, value)`` and ``jar.update({...})`` are
assignments: a write of a name that already exists replaces the stored cookie
instead of adding a second one beside it. ``cookielib.CookieJar.set_cookie`` only
overwrites when the ``(domain, path, name)`` triple matches exactly, and upstream
requests inherits that: measured against requests 2.34.2, a jar holding ``a`` for
``.example.com`` plus a caller-written ``a`` for the default empty domain sends
``Cookie: a=server; a=1`` and raises ``CookieConflictError`` on ``jar["a"]``.
Neither the read nor the outgoing header agrees with the write, which for a
setter is the wrong answer.

| write | what it replaces |
| --- | --- |
| ``set("a", "1")`` / ``update({"a": "1"})`` | every entry named ``a``, whatever its domain |
| ``set("a", "1", domain="example.invalid")`` | the entries that domain covers **and** any domain-less ``a`` |

A write scoped to one domain still leaves a *different* domain alone:
``example.invalid`` and ``other.invalid`` keep their own ``a``, and RFC 6265 requires a
request to each to send only its own. A parent scope absorbs a narrower one
(``.example.com`` retires ``sub.example.com``), while the narrow write does not retire
the parent, which still covers hosts the new cookie never claimed.

**Server writes merge.** ``Set-Cookie`` reaches the jar through ``extract_cookies`` ->
``set_cookie``, and it must keep every distinct ``(domain, path, name)`` entry,
because a request to ``/sub/x`` is required to carry both ``a=sub; Path=/sub`` and
``a=root; Path=/``. An earlier revision applied the caller rule here too and collapsed
the two, and because the facade pushes the jar's ``Cookie`` line whenever it
disagrees with the Core, the loss reached the wire: measured, the next
``/sub/x`` request carried ``Cookie: a=root`` and the ``Path=/sub`` cookie was gone
(it is also a regression against v0.2.8, which kept both).

Two entry points, two rules: ``set()`` and ``update()`` call
``_retire_replaced``; a bare ``set_cookie`` inserts, exactly as ``cookielib`` does.
Path identity is the slot: ``/su`` never retires ``/sub``, and ``/`` never retires ``/sub`` either.
An RFC 6265 §5.1.4 path-match answers "would this request carry that cookie",
which is a different question, and using it here made ``set("a", "root", path="/")``
silently delete the cookie at ``/sub``.

The cost of the caller rule is that a domain-less write is a statement about the
name, not about a host, so every host-scoped ``a`` is retired along with it. The
alternative -- leaving them in place -- is what made the write unreadable and sent
the value twice.
### Cookies: a server cookie the store refuses is dropped, not fatal

Chromium rejects a `Set-Cookie` it cannot store — `SameSite=None` without
`Secure` over plain http, a value above 4096 bytes, a value holding a control
character — and drops **that one cookie**. The response is unaffected: it is a
200 with headers and a body.

The facade used to let that refusal escape out of `_absorb_cookies`, so a
complete 200 arrived as `InvalidURL: InvalidArgument` and the caller lost the
response it already held. Measured before the fix: a local server sending
`Set-Cookie: a=1; SameSite=None; Path=/` over http made `get()` raise on every
attempt, with nothing in the jar and nothing to read. Two things made it
visible-wrong rather than merely annoying: the error named the URL, which was
fine, and the cookie never entered the store, so every later request to that
origin failed the same way.

The rule now:

| writer | store refuses | what happens |
| --- | --- | --- |
| server `Set-Cookie` (absorption) | the cookie is dropped from the jar and the store, the response completes | the caller sees a 200 whose jar lacks that cookie |
| caller `jar.set(...)` / `update(...)` | the exception reaches the caller | fail-closed, because a caller assignment is the only way to learn it did not take (AGENTS §8) |

"Absorption" is a thread-local depth, not a session flag: the same sink method
serves both writers, and the distinction has to be "am I inside this response's
`_absorb_cookies`", which never yields to another thread, rather than "is this
session currently absorbing something". The rejected entry is removed with
`cookielib.CookieJar.clear` rather than the jar's own `clear`: the jar's clear
writes the deletion through to a store that never held the row, and it would
resolve its slot from `cookies.default_source` instead of the URL the write used.

### curl_cffi 参数审计：只留下 facade 能实现的两项

curl_cffi 同时模拟 Chrome / Firefox / Safari，它的 `extra_fp` 有 15 个字段，`Session`/`AsyncSession`
也还有十来个只有 libcurl 才有意义的关键字。本项目只做 Chrome，协议栈就是 Chromium 本身，
所以这些旋钮在这里没有对应物：要么 Chrome 自己就这么做，要么值由 `impersonate=` 选定的 profile
逐版本冻结。

**它们已被删除，不是被拒绝**（0.3.0）：传一个已删除的关键字得到 `TypeError`，`extra_fp` 里已删除的
字段得到 `AttributeError`，手写 mapping 里的未知键得到 `UnsupportedFeature` 并点名。
`tools/audit-compat-surface.py` 把这条表面钉住——新增关键字必须带判决，已删除的关键字重新出现就红。

留下的两项都是 facade 自己实现的：

| 参数 | 依据 |
| --- | --- |
| `extra_fp.header_order` | facade 按给定顺序发头，不碰 TLS/HTTP2 指纹（基线见 `audit-frozen-headers.py`）。 |
| `extra_fp.form_boundary` | multipart 的 boundary 在 Python 侧生成。 |

被删掉的 13 个字段与判定理由见下节附录——判定没变，只是不再有「接受后拒绝」这条路。

`accept_encoding=` 则是实测出来的死参数：六次探针（默认、`identity`、`gzip`、`br`、以及两种
`headers={"Accept-Encoding": ...}` 写法）到线全部是 profile 值 `gzip, deflate, br, zstd`。
Chromium 在 `HttpRequestHeaders` 里自己决定这个字段，调用方的值进不了线上，所以关键字已删除；
要让它整条消失用 `header_policy="drop"`，要改值则没有可行的写法——这一点与 §8 的五字段分档一致：
那五个字段的值由 Chromium 决定，`drop` 只是把字段去掉。
multipart 同理：`files=` 与 curl_cffi 的 `multipart=`/`CurlMime` 对同一组 part 产出逐字节相同的
body（实测：`(None, data)` 对应无文件名字段、3 元组对应 content-type、4 元组对应 per-part
headers），两者只差 part 顺序。`multipart=` 与 `CurlMime` 已删除，渲染器留作私有的
`_MultipartBody`。


#### 附录：被删掉的 13 个 `extra_fp` 字段与它们的判定

判定没有变，只是不再有「接受后拒绝」这条路。判定分两类：**在 Chrome 里没有这个机制**、
**值由 profile 逐版本冻结**。

| 字段 | 判定 | 依据 |
| --- | --- | --- |
| `tls_delegated_credential` | 无此机制 | Delegated Credentials 是 Firefox/Safari 的机制，Chrome 不发 |
| `http3_sig_hash_algs` | 无此机制 | H3 与 TLS 层共用同一份 signature_algorithms，没有独立的 H3 集合 |
| `http3_tls_extension_order` | 无此机制 | 扩展顺序由 profile 策略决定，不存在按 H3 单独设置 |
| `tls_record_size_limit` | 无此机制 | Chrome 不发 record_size_limit 扩展 |
| `split_cookies` | 无此机制 | curl 的 cookie 引擎概念；语义归 Chromium 的 CookieStore |
| `http2_no_priority` | 无此机制 | 72 个版本一律发 HEADERS priority `(256,0,exclusive)`；「none」不是 Chrome 的状态 |
| `http2_stream_weight` | profile 冻结 | 全部 72 个版本恒为 256，属 HEADERS 帧 |
| `http2_stream_exclusive` | profile 冻结 | 全部 72 个版本恒为 1，属 HEADERS 帧 |
| `tls_grease` | profile 冻结 | BoringSSL 每连接从 CSPRNG 抽新值 |
| `tls_permute_extensions` | profile 冻结 | Chrome 每连接重排扩展块 |
| `tls_min_version` | profile 冻结 | profile 的 `tls_version_min`（86..97 为 0x0301，98 起 0x0303） |
| `tls_cert_compression` | profile 冻结 | `compress_certificate` 所有版本都是 `[brotli]` |
| `tls_signature_algorithms` | profile 冻结 | profile 的 signature_algorithms span，逐版本审计过 |

这份表由 `tools/audit-extra-fp.py` 的历史注释与 `docs/NEXT_STEPS.md` 的 ABI 15 记录共同
支撑过；现在它只是文档，代码里不再有可以传入这些字段的入口。
### Fingerprints are a profile choice, not a set of knobs

The pinned profile owns the TLS ClientHello, ALPN, HTTP/2 SETTINGS and the
priority signalling that goes with them, HTTP/3 transport parameters, and the
default header set with its order. That priority signalling has two halves,
and which one a profile gets is a measured version boundary: chrome_86-123
send the HEADERS dependency/weight fields and no RFC 9218 header, chrome_124
and later additionally send a `priority` request header. Neither half is a
knob -- `priority=` selects the request priority that feeds both, exactly as
it does in Chromium.
`ja3=`, `akamai=`, `perk=` and the TLS/HTTP2 fields of `extra_fp` do not exist any
more (a `TypeError` if you pass one). `extra_fp.header_order` and
`extra_fp.form_boundary` remain, because the facade implements both itself.

`utils.default_headers()` returns an empty mapping: `requests` seeds
`User-Agent`, `Accept`, `Accept-Encoding` and `Connection` unconditionally, and a
constant set here would overwrite or duplicate what the profile emits -- an
injected `Accept: */*` is visible to a fingerprinter.

What the facade does add is **profile data, not a constant**: when
`impersonate=` names a pinned major -- or is omitted, which selects the newest
one (`chrome_158` today) -- `browser_headers.browser_headers()` supplies
the exact ordered header list that release's own build sent, taken from
`profiles/chrome_<major>/h1/captures.json`, and
`BaseSession._browser_headers` merges it *under* the caller's headers.  All 74
pinned profiles reproduce their capture byte for byte, order included.

Three limits on that:

* **The platform is a second axis, and Windows is the default.** The captures are
  from a Windows desktop, so a caller that names no `platform` gets that identity:
  the UA group is `Windows NT 10.0; Win64; x64` and `sec-ch-ua-platform` is
  `"Windows"` on every host.  `platform="linux"` overlays the same release's
  headful Linux capture instead: UA group `X11; Linux x86_64`, two-brand
  `sec-ch-ua` (no `Google Chrome`), `Accept-Language: en-US,en;q=0.9`, and
  `chrome_106` drops `SETTINGS_ENABLE_PUSH` (Windows sends it, Linux does not,
  107+ sends it on both).  `platform="auto"` follows the host the Core was built
  for.  A `"Windows"` hint beside an `X11; Linux` User-Agent is a louder
  contradiction than a missing hint, which is why the two never mix inside one
  identity.
* **`Sec-Fetch-*` describe a top-level navigation**, which is what every capture
  is and what `session.get(url)` does.  A subresource fetch passes its own two or
  three fields; the rest of the set stays.
* **`impersonate=""` and `default_headers=False` inject nothing.** A session
  that explicitly asked for no profile must not start looking like Chrome.
  Omitting `impersonate` is *not* that request: it selects the newest pinned
  major, because the Core's `chromium_current` still sends the UA of whatever
  revision the binary was built from (Chrome/156.0.0.0) with a
  four-field block -- an identity older than every capture in this tree.
  A caller-supplied `user_agent=` also keeps the implicit profile out, because
  the Core rejects a UA whose version differs from a pinned profile's
  (`ProfileConflict`); pass `impersonate="chrome_<major>"` yourself only with a
  UA that carries that major.

These headers travel as extra headers, not through Chromium's URLLoader factory,
so Chromium's own `Sec-Fetch` policy and client-hint negotiation (the `Accept-CH`
response header) do not apply to them: a server that only wants hints after
`Accept-CH` still receives them.  Moving the injection into the Core is the
ABI v9 item in `docs/NEXT_STEPS.md`.

### Options that fail closed

| Option | Why |
| --- | --- |
| `ja3`, `akamai`, `perk`, TLS/HTTP2 `extra_fp` fields | The profile owns the fingerprint |
| `cert` (client certificates) | **ABI v9 支持**：`mn_engine_set_client_certificate` / `mn_engine_clear_client_certificate`。带口令的私钥仍拒绝 |
| `interface` | 仍无 ABI 字段，继续抛 `UnsupportedFeature` |
| `doh_url` | **ABI v9 支持**：`doh_template` + `dns_secure_mode`（模板非空而模式为 0 会被拒绝） |
| `curl_options` | No libcurl handle exists |
| `max_recv_speed` | Chromium owns transfer pacing |
| `referer=` or a `Referer` header | Routed to `URLRequest::SetReferrer`, so it is sent like a real Chrome's |
| `impersonate` outside `chrome_86`–`chrome_158`, or a non-Chromium family | The Core registers Chromium desktop profiles only |

### Headers: hop-by-hop fields are refused outright

RFC 9110 §7.6.1 names the hop-by-hop fields, and none of them can be honoured
through extra headers: Chromium owns connection lifetime, and
`SetExtraRequestHeaders` never reaches the connection pool.

| field | what happens if accepted |
| --- | --- |
| `Connection` | measured: `: close` was sent but three requests still shared one socket |
| `Proxy-Connection` / `Keep-Alive` / `TE` / `Trailer` / `Upgrade` | nothing, for the same reason |

On HTTP/2 and HTTP/3 the situation is worse than "no effect":
`net/spdy/spdy_http_utils.cc:214-221` skips `connection`,
`proxy-connection` and `transfer-encoding` when building the header block, and
RFC 9113 §8.2.2 / RFC 9114 §4.2 forbid all of them. So accepting a value would
make the behaviour depend on the negotiated protocol -- silently.

All six are removed by the default policy, and refused with `UnsupportedFeature`
when a session asks for `header_policy="strict"` -- whether set or removed, and on
**every** entry point. That last clause is not decoration: the guard originally sat
on `request()` alone, and two ordinary spellings of the same request went straight
past it -- a session-level `session.headers["Connection"] = "close"`, and a
`PreparedRequest` built by hand and handed to `send()`. Measured before the fix, all
five fields reached the wire on HTTP/1.1 down both paths, which is the same
degradation this section refuses, only spelled differently. The check now runs
inside both `send()` implementations, which is where `request()`,
`prepare_request()` + `send()`, and `AsyncSession` converge.
`transfer-encoding` is **not** settable any more (ABI 16 header table): Chromium writes it
itself for a chunked upload, and a caller value on a fixed body produced the pair
`Content-Length: 3` + `Transfer-Encoding: chunked` -- the request-smuggling shape
RFC 9112 section 6.1 tells recipients to reject, which no Chrome release can emit.
`content-length` stays settable under `reject`: it is framing the Core recomputes from
the body, so a disagreeing value is corrected rather than refused. Both are removed
under `drop`.

#### The default policy: the six hop-by-hop fields, removed and counted

Old scraping code carries `Connection: keep-alive` in a dict copied from devtools,
and asking every caller to edit it before the first request is a migration cost,
not a correctness requirement -- the field cannot be honoured either way. So the
default policy (`header_policy="compat"`) removes the six names that cannot be
written at all and records them in `session.dropped_headers`:

```python
session = Session()                      # header_policy defaults to "compat"
session.get(url, headers={"Connection": "keep-alive", "Cookie": "a=1"})
session.dropped_headers          # {'connection': 1}   <- Cookie still ships
```

Everything else keeps the behaviour it had before this default existed: `Cookie`,
`Host`, `Content-Length`, `Transfer-Encoding` and `Accept-Encoding` are still sent,
and Chromium still decides what reaches the wire. Removing *those* is a different
promise -- the profile's captured values win -- so it is a separate policy, `drop`,
described below.

The counter is the point: a removal that leaves no trace is the "asked and heard
nothing" shape this section refuses, so the session reports what it discarded and a
caller can assert it is empty in a test. `header_policy="strict"` restores the
exception for a caller that would rather fail than send a request whose field
disappeared; `CHROME_CLIENT_HEADER_POLICY=strict` does the same for a whole process.

All three values are accepted by the module-level shorthand too --
`chrome_client.requests.post(url, header_policy="strict", ...)` -- and each builds a
private session for that call, so one call can ask for the exception in a process
that defaults to removing. That was not true of 0.2.18: the option was absent from
the shorthand's constructor-only list, so the advice in the refusal message raised
TypeError on the module-level API.

The default itself can be moved, once, without touching any call:
`chrome_client.set_default_header_policy("strict")` or
`CHROME_CLIENT_HEADER_POLICY=strict` in the environment. An explicit `header_policy=`
on a session still wins over it, so one process can mix them. A value that is none of
the three raises `ValueError` at the first session, so a typo cannot silently pick
one.

#### `header_policy="drop"`: also the fields Chromium overwrites

That policy removes five names beyond the six hop-by-hop fields, all for the same
reason -- Chromium cannot honour them either, and the profile's own value is what a
fingerprint client wants on the wire:
| field | why dropping it changes nothing |
| --- | --- |
| `Host` | overwritten by `SetHeader(kHost, ...)`, `net/http/http_network_transaction.cc:1451` |
| `Cookie` | attached by CookieMonster, which outranks a caller value |
| `Content-Length`, `Transfer-Encoding` | body framing the Core computes from the body; a disagreeing value is the request-smuggling shape |
| `Accept-Encoding` | would replace the profile's captured value in place, making the fingerprint depend on what the script passed |

`Accept-Language` is **not** dropped: Chromium's `SetHeaderIfMissing` keeps a
caller value (`net/url_request/url_request_http_job.cc:750-758`), so dropping it
would discard something that works. It is still replaced by the profile's
captured value when a profile is in play, and by `accept_language=` when the
session sets one -- otherwise the caller's value reaches the wire.

The default remains `"strict"`: a drop is only acceptable when the caller asked
for it.

### Body framing: the body decides, and the caller cannot disagree silently

Three rules, all measured with a raw socket against a local listener rather than
inferred from the code:

| request | wire | who wrote it |
| --- | --- | --- |
| `POST data=b"abc"`, no caller headers | `Content-Length: 3` | Chromium, from the body |
| `POST data=b"abc"` + caller `Content-Length: 999` | `Content-Length: 3` | the caller value is overwritten with the real length |
| `POST data=b"abc"` + caller `Transfer-Encoding: chunked` | `Content-Length: 3` | the caller field is dropped and counted in `dropped_headers` |
| `data=iter([...])` (streamed) | `Transfer-Encoding: chunked` | Chromium, from the chunked upload stream |
| `data=iter([...])` + caller `Content-Length: 999` | `Transfer-Encoding: chunked` | the caller field is dropped and counted in `dropped_headers` |
| `GET` + caller `Content-Length: 999` | no framing field at all | the caller field is dropped and counted |
| `POST` with no body | `Content-Length: 0` | the facade, matching `requests` |

The GET row is the one that used to be wrong: nothing recomputed a length for a
request with no body, so `Content-Length: 999` reached the wire and a strict server
waited for bytes that never came. The bytes-body row used to be wrong the other way:
the caller `Transfer-Encoding` was passed through next to the computed length, a pair
no browser emits.

`header_policy="strict"` refuses those stale fields instead of dropping them, so the
choice is visible either way (section 8). This is a deliberate reversal of the earlier
decision to mirror `requests` here: matching `requests` byte for byte is not worth
shipping a framing pair that RFC 9112 section 6.1 says must be rejected and that no
Chrome release can produce.

What the project does guarantee is narrower and testable: **a body the facade
frames itself is sent correctly.** The streaming path below emits one framing
field and a chunk-encoded body, and that is pinned by a test rather than by this
paragraph.

A **streamed** body (an iterator or file object) takes the same rule:
`prepare_content_length` drops `Content-Length` and leaves the framing field out of
the request block entirely, because Chromium writes `Transfer-Encoding: chunked`
from the chunked upload stream itself (measured: a chunked upload with no
`Transfer-Encoding` in the block still reaches the wire with it). A caller who
spelled `chunked` agrees with what ships and nothing is counted; any other value
is dropped and counted.

```
POST iterator (with or without a caller TE)   Transfer-Encoding: chunked
                                             ...chunked body...
```

Setting either field to `None` is still refused, because the binding cannot delete a header the
Core attaches. Which names those are is no longer a Python list: the
facade asks `mn_header_disposition` (ABI v15) and the Core answers from the table
`mn_request_create` itself enforces.
the binding cannot delete a header the Core attaches.

### Multipart: a file part carries the type the caller chose, never a guess

`files={"f": ("a.html", b"<script>...")}` used to reach the wire with
`Content-Type: text/html` on the part, because the facade called
`mimetypes.guess_type()` on the filename. `requests` -- and curl_cffi, which this
module is compatible with -- never invents a part type: a 2-tuple renders as a
bare `Content-Disposition`, and only a caller who passes one explicitly gets a
`Content-Type` line.

The guess was not cosmetic. Measured against a server that reports what it
receives:

| `files=` entry | before | `requests` |
| --- | --- | --- |
| `("a.txt", b"xy")` | part `text/plain` | no part type |
| `("a.html", b"<script>x</script>")` | part **`text/html`** | no part type |
| `("a.bin", b"xy")` | part `application/octet-stream` | no part type |

An upload endpoint that stores the part type and serves it back on retrieval
therefore started serving caller-supplied HTML as HTML. The second invented claim
was `application/octet-stream` for every unrecognised suffix, which is equally a
statement the caller never made.

RFC 7578 §4.4 makes the per-part type optional, so omitting it is the
interoperable choice as well as the compatible one. `("a.txt", b"xy",
"image/png")` still sends `Content-Type: image/png`, and `CurlMime.addpart`
keeps deriving a type from `filename` / `local_path` because that is its
documented job rather than a guess about the caller's intent.

### Headers: what a caller can add, override and remove

A caller may add any header, and may override any header the Core itself would
send. A caller may **not** remove one the Core owns: ``SetExtraRequestHeaders``
only adds, so there is no ABI call that deletes ``User-Agent``, ``Accept-Encoding``
``Accept-Language``, ``Host``, ``Connection`` or the body-framing headers.

An earlier revision accepted ``headers={"User-Agent": None}`` and sent the profile UA
anyway, with no error. Measured, both of these left the original value on the
wire:

```
headers={"User-Agent": None}       -> User-Agent: Mozilla/5.0 (X11; Linux x86_64) ...
headers={"Accept-Encoding": None}  -> Accept-Encoding: gzip, deflate, br, zstd
```

That is the degradation this project refuses elsewhere, so the removal now
raises ``UnsupportedFeature`` naming every offending header. Everything else keeps
requests semantics: removing a caller-owned header still removes it, and
overriding a Core-owned one still overrides it (``headers={"User-Agent": "mine/1.0"}``
reaches the wire as ``mine/1.0``).

### Timeouts: one deadline, and a pair that cannot be split

ABI v8 carries a single deadline per request, and Chromium owns both the
connect and the read side of it. A ``timeout=(connect, read)`` pair therefore has no
faithful representation.

An earlier revision took ``max(connect, read)``, which silently deleted the only thing
the pair is for. Measured against a server that accepts and never answers:

| call | requests waits | this build used to wait |
| --- | --- | --- |
| ``timeout=(0.2, 10)`` | 0.2s (``ConnectTimeout``) | 10.0s (``Timeout``) |
| ``timeout=(10, 0.2)`` | 0.2s (``ReadTimeout``) | 10.0s (``Timeout``) |

A pair with two *different* values now raises ``UnsupportedFeature``; a pair whose
halves agree is one deadline by definition and is accepted. Silently honouring
the larger half is the degradation this project refuses elsewhere
(``max_redirects``, ``extra_fp``).

### Certificate errors

A rejected certificate reports which check failed: `ERR_CERT_DATE_INVALID`
(-201) for expiry, `ERR_CERT_COMMON_NAME_INVALID` (-200) for a name mismatch,
`ERR_CERT_AUTHORITY_INVALID` (-202) for an untrusted issuer. All raise
`CertificateVerifyError`.

This needs a Core override. Chromium hands the real code to
`URLRequest::Delegate::OnSSLCertificateError` and relies on the delegate to end
the request; the base implementation calls `URLRequest::Cancel()`, which is
`DoCancel(ERR_ABORTED, SSLInfo())` and discards both the code and the SSLInfo.
The Core therefore overrides the method and calls
`CancelWithSSLError(net_error, ssl_info)`, the same call
`services/network/url_loader.cc` makes when it decides not to proceed. Core
builds without that override report every certificate failure as `ERR_ABORTED`
(-3), indistinguishable from a caller cancellation.

There is no per-request bypass: the Core never offers to proceed despite a
certificate error, so `fatal` (an HSTS or policy pin) has nothing to gate.
Relaxing verification is an Engine-level decision taken before the request
starts -- `verify=False` (an always-OK verifier plus
`ignore_certificate_errors`, which bypasses the delegate entirely) or
`verify="/path/ca.pem"` (an additional trust anchor).

### Proxies

Precedence, highest first: the per-call `proxy=`, the per-call `proxies=`, the
session's `proxy=`, the session's `proxies`, then the environment
(`HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`, minus `NO_PROXY`) when `trust_env` is on.

**Chromium implicitly bypasses localhost and link-local addresses for every proxy
configuration.** This is upstream Chrome behaviour, not a binding choice:
`net/proxy_resolution/proxy_host_matching_rules.cc` unconditionally appends
`SubtractImplicitBypassesRule`, so a request to `127.0.0.1`, `::1` or a `.local`
name goes **direct** even when a proxy is configured, and nothing is logged. ABI v8
exposes only `proxy_rules` and has no `bypass_rules` field, so the `<‑loopback>`
escape hatch cannot be passed through either. To force loopback traffic through a
proxy you currently need a non-loopback alias for the target (a hosts entry, or the
`all://`/scheme mapping plus a name that resolves off-host); adding a bypass field
is tracked in `NEXT_STEPS.md`.

Proxy failures report the Chromium error name, because the code alone does not say
what to fix. The names are checked against `net_error_list.h` by
`tools/audit-net-error-names.py`; the ones that matter here are
`ERR_TUNNEL_CONNECTION_FAILED` (-111, the proxy refused or could not reach the
origin), `ERR_PROXY_CONNECTION_FAILED` (-130, the proxy itself is unreachable),
`ERR_PROXY_AUTH_UNSUPPORTED` (-115) and `ERR_PROXY_AUTH_REQUESTED` (-127) for a
proxy demanding credentials, `ERR_NO_SUPPORTED_PROXIES` (-336), and
`ERR_MANDATORY_PROXY_CONFIGURATION_FAILED` (-131).

**-111 does not mean the proxy is broken.** Chromium turns *any* CONNECT response that is not 200 or 407 into `ERR_TUNNEL_CONNECTION_FAILED` (`http_proxy_client_socket.cc`, `DoProcessResponseCode`: the default branch is deliberate, so a proxy cannot impersonate the origin by returning 403/404/501 bodies). A proxy answering 403, 404, 429, 500, 502, 503 or 504 to CONNECT all surface as -111, so the code alone cannot distinguish "proxy is down" from "proxy refuses this destination" or "proxy is rate limiting". Check the proxy logs, not this error name.

**Every redirect mode reports the same error name.** The manual-redirect path (`allow_redirects=False`, which `Session.head` also uses) reads its result from `ResponseFuture`, and it used to unwrap `RequestError` down to its `.error` category -- so a failed tunnel arrived as the single word `Proxy` while the follow-redirect path named `ERR_TUNNEL_CONNECTION_FAILED (net error -111)`. The numeric code lives only in the `net_error` field (`crates/minicronet/src/request.rs`), and it is now carried through every path: sync, async, streaming, WebSocket, and the `chrome_client.requests` shim, which re-exports the same classes and therefore has no separate route.

**Rejected proxy credentials do not surface as the 407 the proxy sent.** Chromium
re-tries an auth challenge inside the same `URLRequest` and gives up after
`kMaxRestarts` (32), so a proxy that keeps answering 407 fails the request with
`ERR_TOO_MANY_RETRIES` (-375). The 407 body is drained as part of that retry
loop, which is why a rejected request reports a proxy error rather than a
response the caller can inspect.

`NO_PROXY` is applied by the facade *and* Chromium applies its own rules; the facade
decides which Engine (and therefore which proxy) to use, so a `NO_PROXY` match makes
it select a direct Engine rather than relying on Chromium to bypass.

### Proxy rule formats

**Chromium's own rule syntax is passed through untouched.** `ProxyRules::ParseFromString` (`net/proxy_resolution/proxy_config.cc`) already understands
three forms, and the facade used to rewrite all of them into a single
`scheme://host` URI -- which broke a configuration the Core parses correctly:

| Native form | Meaning | Previously |
| --- | --- | --- |
| `http=h:p` | one proxy for HTTP only | mangled into `http://http=h:p` |
| `http=h:p;https=h:p` | a different proxy per destination scheme | mangled |
| `http://a:p,http://b:p` | fallback list, tried in order | rejected |
| `direct://` | no proxy | rejected as an unknown scheme |

Those are validated (rule keys, `direct://` placement, embedded credentials) and
returned byte-identical. Everything outside them is the **extension layer**,
which only exists because Chromium rejects the input outright:

| Caller spelling | Handling | Why |
| --- | --- | --- |
| `http://`, `https://`, `socks://`, `socks4://`, `socks5://` | used as written | native `GetSchemeFromUriScheme` set |
| `socks5h://` | rewritten to `socks5://` | same behaviour under a name Chromium lacks |
| `socks4a://` | `UnsupportedFeature` | asks for remote resolution the Core cannot do |
| `quic://` | used as given | this project turns `ENABLE_QUIC_PROXY_SUPPORT` on, reported as `MN_CAPABILITY_QUIC_PROXY` |

### `.netrc`: a missing file is remembered for one second

`trust_env=True` asks `get_netrc_auth` on every `prepare_request`, and the common
answer is "there is no `.netrc`" -- which used to cost two `ENOENT` stats per
request. On an ordinary filesystem that is ~10 us; on a mount where one stat
costs 1.58 ms it was 3.09 ms per call (report item R4), so the miss is cached
for `_NETRC_MISS_RECHECK_SECONDS` (1 s).

What that changes for a caller, in full:

| Situation | Behaviour |
| --- | --- |
| `.netrc` absent, then created while the process runs | picked up within 1 s; requests picks it up on the next request |
| `.netrc` present | stat'ed and re-parsed on every request; edits and deletion take effect immediately |
| `NETRC` / `HOME` changes | cache key changes, next lookup re-checks |
| `raise_errors=True` with no file | still returns `None`, no error |

The one-second window is the entire deviation. It exists only for creation,
never for revocation: a credential that disappears is never used again after the
request that deleted it.

## Where each default request header comes from, in Chromium's own source

The facade injects a captured header set (`bindings/python/.../browser_headers.py`),
and the order it injects them in is not a design choice: every field is produced by
a named place in Chromium, and those places run in a fixed order. This section
records the chain so a future reader can check it instead of trusting it.

### The block is built in four layers, in this order

| # | Where | Adds | Source |
| --- | --- | --- | --- |
| 1 | `HttpNetworkTransaction::BuildRequestHeaders` | `Host`, `Connection` | `net/http/http_network_transaction.cc:1451-1459` |
| 2 | same function, still before the merge | `Content-Length` / `Transfer-Encoding` | `net/http/http_network_transaction.cc:1462-1479` |
| 3 | same function, gated on `LOAD_BYPASS_CACHE` / `LOAD_VALIDATE_CACHE` | `Pragma`, `Cache-Control` | `net/http/http_network_transaction.cc:1482-1487` |
| 4 | `request_headers_.MergeFrom(request_->extra_headers)` | everything else | `net/http/http_network_transaction.cc:1497` |

Everything the callback client supplies -- the captured browser set and the
caller's own headers alike -- arrives through layer 4, because
`core/source/request.cc` calls `SetExtraRequestHeaders`. That is why `Pragma` and
`Cache-Control` belong *before* the captured block rather than after it: layers 1-3
run first, and `MergeFrom` appends.

### `extra_headers` itself is filled in a fixed order

`URLRequestHttpJob::MaybeStartTransactionInternal` (`net/url_request/url_request_http_job.cc:466-493`):

```
466  RemoveHeader(Referer)                       // plugins must not see it
479  SetHeader(Referer, ...)                     // only if the referrer is valid
483  SetHeaderIfMissing(User-Agent, ...)
488  AddExtraHeaders()                           // Accept-Encoding, then Accept-Language
490  AddCookieHeaderAndStart() / StartTransaction()
```

`AddExtraHeaders` (`:743-760`) uses `SetAcceptEncodingIfMissing` then
`SetHeaderIfMissing(Accept-Language)`. Both are append-only, which is why
`Accept-Encoding` and `Accept-Language` are the last two fields in every capture.

### Client hints are a different layer, and they appear at a different version

`sec-ch-ua*` is **not** written by `//net`. It is written by
`//content/browser/client_hints/client_hints.cc`, which the network service is not
linked against. The counts therefore change with the browser release, not with the
network stack:

| Version | `sec-ch-ua` | `sec-ch-ua-mobile` | `sec-ch-ua-platform` | Headers in capture |
| --- | --- | --- | --- | --- |
| 86-89 | absent | absent | absent | 9 |
| 90-92 | present | present | absent | 11 |
| 93-158 | present | present | present | 12 |

Each row has a source fact behind it, checked against the release's own tag:

- **86-89 has no client hints at all**: `content/browser/client_hints/client_hints.cc`
  does not exist at `89.0.4389.128` (HTTP 404 from googlesource).
- **90-92 sends UA and mobile but not platform**:
  `third_party/blink/common/client_hints/client_hints.cc` at `90.0.4430.212` returns
  true only for `kUA` and `kUAMobile`:
  ```c
  bool IsClientHintSentByDefault(WebClientHintsType type) {
    return (type == kUA || type == kUAMobile);
  }
  ```
- **93+ adds platform**: the same function at `93.0.4577.82` gains a case:
  ```c
  case WebClientHintsType::kUAPlatform:
    return base::FeatureList::IsEnabled(features::kUACHPlatformEnabledByDefault);
  ```
  and the local 156 checkout still has `case kUAPlatform: return true;`
  (`third_party/blink/common/client_hints/client_hints.cc:23-33`), so the boundary
  stays open for every later profile this repository carries.

`sec-ch-ua` and `sec-ch-ua-mobile` are emitted because `ShouldAddClientHint`
(`content/browser/client_hints/client_hints.cc:434-439`) short-circuits on
`IsClientHintSentByDefault`, and the hints are added in the enum order declared at
`services/network/public/cpp/client_hints.cc:46-50` (UA, arch, platform, model,
mobile, ...) -- not in the order they appear on the wire, since the writer loops its
own list.

### `Sec-Fetch-*` and `Upgrade-Insecure-Requests`

- `Sec-Fetch-Site`, `-Mode`, `-User`, `-Dest` come from
  `services/network/sec_header_helpers.cc:295-300`, called in exactly that order.
  Each is `SetExtraRequestHeaderByName`, i.e. into `extra_headers` -- layer 4.
- `Upgrade-Insecure-Requests` is added by
  `content/browser/renderer_host/navigation_request.cc:416`, also into
  `extra_headers` via `SetHeaderIfMissing`.

Both are navigation-scoped: a subresource fetch gets `Sec-Fetch-Dest: empty`, no
`Sec-Fetch-User`, and `Sec-Fetch-Site` describing the initiator relation. The
captured set describes a top-level navigation because that is what a capture is,
which is why a caller overriding `Sec-Fetch-*` for a subresource request keeps the
other ten fields.

### What this means for the facade

`browser_headers.full_header_order()` places the seeded `Pragma`/`Cache-Control`
slots first and then the captured fields, in the capture's own order. That
reproduces layers 1-4 for a request that has no body and no credentials, which is
the only case the ABI can construct today: `Content-Length` and `Transfer-Encoding`
are body framing the caller does not name, and `Cookie` is added by
`CookieMonster` (`AddCookieHeaderAndStart`) rather than by the header block.

---
### `quic://` proxies: what was verified, and what was not

`quic://host:port` reaches Chromium as `ProxyServer::SCHEME_QUIC`. Three gates had
to be opened, all of them compile-time:

| Site | Upstream value | This project |
| --- | --- | --- |
| `net/features.gni:74` `enable_quic_proxy_support` | `is_debug` | `true` in every `tools/build-core-*.sh` |
| `net/features.gni:69` `enable_bracketed_proxy_uris` | `is_debug` | `true`, because `ProxyRules::ParseFromString` CHECKs the pair (`proxy_config.cc:105-110`) |
| `net/proxy_resolution/proxy_config.cc:110` `CHECK(!is_quic_allowed)` | rejects `is_quic_allowed=true` | unreachable, the flag is on |

The transport was already there and already compiled: `quic/quic_proxy_client_socket.cc`,
`quic/quic_proxy_datagram_client_socket.cc` and `quic/quic_session_pool_proxy_job.cc`
are unconditional sources of `//net`, and `obj/net/net/quic_session_pool_proxy_job.o`
carries 201 symbols in the build this repository ships.

**Level 1, parsing.** `normalize_proxy_url("quic://127.0.0.1:443")` returns
`("quic://127.0.0.1:443", None, None)`; `QUIC://` upper case and a trailing `/`
normalise the same way; `ftp://` and `gopher://` are still `InvalidProxyURL`.
`proxy=` and `proxy_chain=` now agree: both reach the reworked parser in
`core/source/minicronet.cc`, which previously left `proxy=` on the default
`ParseFromString(rules)` and produced `ERR_NO_SUPPORTED_PROXIES`.

**Level 2, handshake capture.** With a UDP socket bound on `127.0.0.1:44330` and
`Session(proxy="quic://127.0.0.1:44330")`, six datagrams arrive at that port:

```
len=1350 first_byte=0xc6 version=00000001 dcil=8 scil=0
len=1350 first_byte=0xcb version=00000001 ...
... (6 total)
```

Every one has the long-header bit (`0x80`) set and QUIC version 1; none contains
`b"example.com"`, because an Initial packet carries an encrypted ClientHello.
That is the observable difference between "a QUIC proxy connection was attempted"
and "the proxy scheme was rejected": the former sends bytes to the proxy port, the
latter fails before any I/O with `ERR_NO_SUPPORTED_PROXIES`, which is what the
pre-change artifacts do and what `mn_engine_capabilities` now reports in advance.

**Not verified.** No QUIC proxy server was available on this host, so the tunnel
itself (CONNECT over QUIC, a proxied response body) is unproven. Recorded as T-8 in
`docs/TBD_VERIFICATION.md` rather than claimed here.
| `host:port` (no scheme) | `http://host:port` | Chromium defaults a bare rule to HTTP |
| trailing `/`, `/path`, `#fragment`, newline, spaces | dropped | a rule is host:port only |
| `host:` (colon, empty port) | `InvalidProxyURL` | Chromium rejects it too |
| `host:0` | kept as port 0 | `ParsePort("0")` is a real port, not the default |
| trailing text after the authority | `InvalidProxyURL` | not part of a rule |
| two schemes (`http://socks5://h:p`) | `InvalidProxyURL` | a pool prefixed twice |
| unknown scheme, `?query`, port out of range, no host | `InvalidProxyURL` | unparseable |
| empty / whitespace only | no proxy, as in requests | requests semantics |

Rule keys accepted by the native form are `http`, `https`, `ftp` and `socks`
(`MapUrlSchemeToProxyListNoFallback` plus the special `socks` fallback key).
A `socks=` entry means SOCKS4 by default -- that is Chromium's reading, kept
as-is; write `socks=socks5://h:p` for SOCKS5.

`socks5h` is a spelling, not a mode: Chromium's SOCKS5 client always sends the
hostname to the proxy and lets it resolve, so plain `socks5://` already routes
DNS through the proxy. `socks4a` is the opposite case -- Chromium's SOCKS4
client resolves locally (`socks_client_socket.cc`, `DoResolveHost`) and ABI v8
exposes no remote-resolve option -- so the spelling raises rather than silently
sending the caller's DNS out through this machine. SOCKS4a is therefore **not
supported**; use `socks5://` when the proxy must resolve names.
**SOCKS5 username/password authentication is not supported.** Chromium's
`socks5_client_socket.cc` offers only the `0x00` ("no authentication") method,
so `proxy_auth` and userinfo have no effect on a SOCKS proxy; a proxy that
offers only `0x02` fails the handshake with `ERR_SOCKS_CONNECTION_FAILED` (-120).
Credential-bearing proxying requires an HTTP or HTTPS proxy.

**`proxy_auth` is scoped to the session's own proxy.** An Engine -- and
therefore a proxy -- is chosen per request, while `proxy_auth` is session state.
Attaching it unconditionally sent the session's username and password to
whatever endpoint a rotating pool selected for one call, so the credentials now
apply only when the request uses the proxy the session itself configured --
named either by `proxy=` or by the matching entry of `proxies`. A per-request
`proxy=` / `proxies=` is what the *call* uses, not what the session configured,
so it is not an owner of the credentials and receives none of them. A session
that configures neither has nothing to scope against, and the per-request
proxy is then the only candidate. Credentials written into the proxy URL
always win over `proxy_auth`.

**TLS 0-RTT is off over TCP and on over QUIC.** These are two different
switches, and only the first one is closed here:

- TCP: `engine.cc` sets `enable_tls13_early_data = false`, matching the
  upstream default at the pinned revision, so no early data is sent on a
  resumed TLS connection.
- QUIC: `disable_tls_zero_rtt` keeps its default `false`
  (`net/quic/quic_context.h`), and the QUICHE flag behind it
  (`quic_disable_client_tls_zero_rtt`) also defaults to `false`, so a QUIC
  connection to a previously visited origin can send 0-RTT early data.

RFC 9001 recommends restricting 0-RTT to safe methods because early data can
be replayed, and nothing in `net/` gates it by HTTP method: searching for a
method check around early data finds none. The exposure is therefore the same
one Chrome has, which is why it is left alone -- turning 0-RTT off would make
the QUIC handshake differ from the browser the profile claims to be. A caller
who cannot accept replay risk on a non-idempotent request should pin
`http_version="v2"` (or `"v1"`) so the request cannot reach QUIC at all.

**One Engine per distinct proxy.** The proxy is an Engine-level setting
(`engine.py`, `EngineConfig`), and an Engine is a whole Chromium
`URLRequestContext` with its own threads, socket pools, DNS cache and TLS session
cache. A session keeps `max_engines` of them (default 20) and evicts the
least-recently-used one, so a proxy pool larger than `max_engines` rebuilds a
context and opens a fresh TCP connection on **every** request instead of reusing
one. Measured on a 20-endpoint pool over 200 requests:

| `max_engines` | Chromium contexts built | proxy TCP connections | TIME_WAIT left behind |
| --- | --- | --- | --- |
| 8 (default) | 200 | 200 | +180 |
| 20 | 20 | 20 | +20 |

Set `max_engines` to at least the pool size. The connection-per-request pattern
is what turns a pool into `ERR_PROXY_CONNECTION_FAILED` (-130) after a while:
each abandoned connection leaves a `TIME_WAIT` entry, and once the ephemeral
port range is consumed a `connect()` to the proxy cannot get a source port.

**`discard_cookies=True` costs one connection per request.** That option has to
reach a cookie store with nothing in it, so the facade builds a throwaway Engine
for the call and drops it afterwards (`sessions.py`, `_throwaway_slot`).
(Before ABI v9 this was the workaround for having no way to clear a store; the
`mn_engine_cookies_clear` call exists now, but per-request isolation still needs
a store no other request shares -- see the concurrency measurement below.)
A new Engine is a new
`URLRequestContext`: no TLS session cache, no socket pool, no HTTP/2 session.
Measured over 20 requests to one origin:

| call shape | TCP connections |
| --- | --- |
| plain `get()` | 1 |
| `discard_cookies=True` on every request | 20 |

Editing the session cookie jar between requests does **not** have this cost. It
rebuilds the Engine once, on the first request whose jar disagrees with what the
Core store holds; afterwards the replacement Engine mirror is empty, so the
facade takes the "the Core has nothing to override" path and reuses it. Measured:
20 requests with a jar edit before each one used 2 connections, not 20.
Resource exhaustion of any kind surfaces as -130 on the proxy path -- a process
that has run out of file descriptors reports `ERR_PROXY_CONNECTION_FAILED` for
proxied requests while direct requests report a different code.

A failed attempt to reach the proxy (-130) or to open a tunnel through it (-111)
is retried **once** when the caller configured no retry policy, because the
origin never saw the request. The retry is skipped when the request cannot be
replayed (any non-idempotent method, and any streamed body, whose iterator is
already consumed), and for `ERR_TOO_MANY_RETRIES` (-375), which means the proxy
rejected the credentials. A configured policy replaces the default rather than
stacking on it: `retry=2` means three attempts however the request failed.
### `discard_cookies=True`: what it covers, and the one hop it does not

The option means "neither send nor record a cookie" for the request. Both halves
hold for every hop the caller starts and for the session afterwards, with one
documented exception that belongs to Chromium rather than to this facade.

**A redirect hop still carries the cookie an earlier hop set.** Measured on a
302 chain: the first hop answers `Set-Cookie: hop=SENT`, and the second hop then
goes out with `Cookie: hop=SENT`. The session jar is empty afterwards, so
"record" holds; "send" holds only for the first hop.

The cause is in the Core, not in the facade: one `URLRequest` follows its whole
redirect chain on one `URLRequestContext`, so `CookieMonster` has already
accepted the hop's `Set-Cookie` by the time
`URLRequestHttpJob::AddCookieHeaderAndStart` attaches the header for the next
hop (`net/url_request/url_request_http_job.cc:761`). A per-engine store isolates
requests from each other, not one request from its own later hops.

Suppressing that would need a per-hop cookie switch, and this Chromium build has
none: `LOAD_DO_NOT_SEND_COOKIES` was removed in M87 and
`set_disallow_credentials` also changes private-network behaviour and client
certificates (`docs/TBD_VERIFICATION.md` T-1 records the tag-by-tag check). Until
a Core option exists, `allow_redirects=False` is the workaround that keeps the
promise -- it returns the 3xx and never sends the second hop.

A `cookies=...` mapping is refused instead. It says "carry this on this
request", which contradicts the option, and the value used to be dropped without
a word: measured, `get(url, cookies={"d": "4"}, discard_cookies=True)` reached
the origin with no `Cookie` header and raised nothing, so the caller got a
request it had not described. Two neighbouring cases are deliberately left
alone, because each is already pinned by a test:

- A **session** cookie stays silently suppressed -- that is what the option is
  for, so `Session(cookies={...}).get(url, discard_cookies=True)` keeps
  working.
- A literal `Cookie` **header** also loses to the option, and
  `_discard_config` drops the field from a *copy* so the caller's own
  `PreparedRequest` keeps it and can be sent again
  (`test_session_defects.DiscardDoesNotRewriteTheCallersRequest`).

### Redirects

`allow_redirects=True` lets Chromium follow inside one `URLRequest`, which
preserves the original request's site-for-cookies and is the higher-fidelity
path; the facade reconstructs `Response.history` and the post-redirect URL from
the per-hop redirect events the Core reports. `allow_redirects=False` uses
manual redirect mode: the Core defers the hop and the facade returns the 3xx.

Chromium owns the hop ceiling: **20 hops** (`net::URLRequest::kMaxRedirects`,
installed as the request redirect limit in `url_request.cc`), published as
`chrome_client.CHROMIUM_MAX_REDIRECTS`. `max_redirects` is **not a parameter** (0.3.0): the only value it could take was `None`, which means "adopt Chromium's 20" --
**not** requests' 30. `requests.models.DEFAULT_REDIRECT_LIMIT` is
still 30 and still importable, but adopting it as this session's default would promise
30 hops from a build that stops at 20, and the lie would surface as an unexplained
`TooManyRedirects` at hop 21.

The facade used to re-issue each hop from Python to make a tighter cap true, which put
redirect semantics in the binding layer where they drifted from Chromium's four
measurable ways: a `Referrer-Policy` on the 302 was not applied to the next hop,
the previous hop's `Set-Cookie` was not sent, `Response.redirect_count` came back
0, and a 302 turned a `PUT` into a `GET` although `net/url_request/redirect_info.cc`
only rewrites `POST`. ABI v8 cannot lower the limit either, so the keyword was removed
rather than accepted and refused: asking for a single hop is `allow_redirects=False`,
and the ceiling is **20 hops** everywhere else. `allow_redirects` defaults to the
session setting.

### Response fields the ABI cannot provide

- `reason` is read from the status line the Core returns, so a non-standard
  phrase survives: a server answering `200 Totally Custom` is reported verbatim.
  The standard table is the fallback for a status line that carries no phrase at
  all. (An earlier revision of this document claimed the opposite -- that the
  phrase was not visible -- which the measurement above contradicts.)
- `http_version` 现在是真值，不再靠状态行推断。ABI v9 的
  `mn_request_negotiated_protocol` 读 `HttpResponseInfo::connection_info`
  （`net/http/http_response_info.h:161`），经 `HttpConnectionInfoToCoarse`
  （`net/http/http_connection_info.cc:127`）归类，所以 h2 与 h3 各自可辨。
  0.9/1.0/1.1 三个值读原始枚举，因为粗化会把它们并成一个。

  仍然返回 `None` 的情形只有一种：`connection_info` 是 `kUNKNOWN`，那是 Chromium
  自己不知道（命中 HTTP 缓存时如此）。把它报成 `HTTP/1.1` 才是这条边界要消除的谎报，
  所以 `MN_HTTP_VERSION_UNKNOWN` 被单独定义并原样透出。

- `ech_status` 的 `FAILED` 不可达：`net/ssl/ssl_info.h` 只记录一个
  `encrypted_client_hello` 布尔值，「尝试后被拒」与「没尝试」都是 false。
  `not_attempted` 的含义是「本次没有 ECHConfigList」，不是「平台关闭了 ECH」。

  引擎默认会自己去查 ECHConfigList：`core/source/engine.cc` 无条件建内置解析器，
  `insecure_dns_mode = kEnabledBuiltIn` 与
  `additional_types_via_insecure_dns_enabled = true` 让 DNS HTTPS 记录（type 65）
  随 A/AAAA 一起被查询；拿到的 `ech=` 参数变成 `ech_status=success`，
  服务端看到 `sni=encrypted`。域名没有该记录时仍是 GREASE。矩阵见 `docs/ABI.md` 末节。
- `Response.raw` is a small file-like view over the Core body stream, not a
  urllib3 `HTTPResponse`.

- **Truncated compressed bodies are not an error.** A `Content-Encoding: gzip` body
  that ends early yields `200` with whatever decompressed, matching requests byte for
  byte: 20 bytes of a 70-byte gzip stream give an empty body, 40 give 12 bytes,
  60 give 6726. Chromium's `GzipSourceStream` treats end-of-input in
  `STATE_GZIP_FOOTER` as success and requests behaves the same way, so this is the
  faithful answer rather than a defect to be "fixed" into an exception.
- **A body that is not its declared encoding raises `ContentDecodingError`.**
  Chromium reports `ERR_CONTENT_DECODING_FAILED` (-330); the table used to carry only
  -371 (decoder *creation* failure), so every real decoding error surfaced as
  `ConnectionError` and `except ContentDecodingError` never matched.
- `cache_mode="only_if_cached"` raises `CacheMiss` when the entry is absent,
  which is `ERR_CACHE_MISS` (-400). It used to map to no class, so the miss arrived as a
  bare `RequestException` and could not be caught specifically.

### User-Agent platform token

The pinned profile owns the Chrome **version** in the User-Agent, and since the
platform axis it also owns the **platform** token once `platform` is named:

* omitted (default `"windows"`) — the token `Windows NT 10.0; Win64; x64` and hint
  `"Windows"`, the identity every committed capture was taken with;
* `platform="linux"` — the Linux identity from `profiles/linux/identity.json` for
  that release: `X11; Linux x86_64` for every profile (including ARM builds), the
  Linux User-Agent version (86–104 keep the full `N.0.P.0` patch, 105+ `N.0.0.0`),
  the two-brand `sec-ch-ua`, `Accept-Language: en-US,en;q=0.9`, and at
  `chrome_106` no `SETTINGS_ENABLE_PUSH`;
* `platform="auto"` — the old host-following behaviour: the Core derives the token
  from `BUILDFLAG(IS_WIN/IS_MAC)` and `ARCH_CPU_*`, so `HistoricalUserAgent()`
  emits `X11; Linux x86_64` on Linux, `Windows NT 10.0; Win64; x64` on Windows and
  `Macintosh; Intel Mac OS X 10_15_7` on macOS (with `X11; Linux i686` /
  `X11; Linux aarch64` for the other Linux architectures).

`platform="macos"` has no capture: it only rewrites the UA group and
`sec-ch-ua-platform`, leaving the rest of the Windows block in place. A caller
that needs a different token still passes `user_agent=` explicitly, which
overrides the derived value.

### Concurrency

Blocking calls release the GIL, so a synchronous `Session` can be shared across
threads. The asyncio path creates no threads: the Core wakes the running loop and
each wakeup drains a batch of events.

`fork()` is unsafe once an Engine exists, because the process is multi-threaded
with Chromium threads holding locks, so process pools must use `spawn` or
`forkserver`. An engine cache that does cross a fork rebuilds itself, but that
only helps a child which reaches Python at all.

Chromium allows at most 6 concurrent HTTP/1.1 connections per host group. That
bounds per-host throughput regardless of how many requests are outstanding, and
it is browser semantics rather than a binding limit.

`max_clients` gates **request admission**, not sockets. The gate is acquired when
a request is admitted and released when the facade stops waiting on that request,
which is not the same instant in the two modes:

`max_clients` and `max_active_streams` are construction-time settings. They are
read-only for the Session lifetime because changing the displayed value after a
gate is created cannot safely resize permits already held or queued across event
loops. `max_clients=None` and `max_clients=0` both mean unbounded; otherwise it
must be a positive integer. `max_active_streams`, when set, must be a positive
integer. Booleans are rejected even though Python treats them as integers.

- a buffered call (`stream=False`) is released after the **whole response** has
  arrived, so it is bounded end to end;
- a `stream=True` call is released **right after the headers**, so only its
  header phase is bounded and its body is read outside the gate.

Measured with `max_clients=1` against a server that sends headers immediately and
then trickles the body: two concurrent streaming requests were both open on the
server at once (peak 2) and the pair finished in the time of one, while the same
pair without `stream=True` never exceeded 1 and took twice as long. Locked by
`bindings/python/tests/test_max_clients_gate.py`, which counts concurrent requests
on the server for the whole response -- a gauge that only counts the pre-header
phase reports 1 in every mode and would prove nothing.

The six-connection ceiling above is what actually limits per-host concurrency;
`max_clients` is backpressure for the far end, not a connection count.

`AsyncSession(max_active_streams=N)` is the opt-in body-lifetime budget. Unlike
`max_clients`, its permit is held from admission through EOF, `aclose()` or
cancellation, so the server sees at most N streaming bodies at once even when the
response heads have already arrived. It does not change `max_clients`; the
existing header-only behavior and its test remain valid. The body budget is per
session, not process-wide: sessions that share an engine pool need a shared
limiter if the cap must be global. The regression gate is
`bindings/python/tests/test_stream_active_budget.py`; the measured 128-request
slow-consumer case peaks at 16 bodies with `max_active_streams=16` versus 128
bodies with only `max_clients=32`. On one multiplexed HTTP/2 TLS connection the
same 128 requests peak at 98-101 bodies with no body budget (Chromium's
per-connection concurrent-stream limit), and at 16 or 32 with
`max_active_streams=16` or `32`; `max_clients` still only covers the header
phase in both protocols.

An engine is torn down with its `Session`: `close()` is the intended path and
`__del__` is only a safety net. A session that is never closed leaves one
Chromium `URLRequestContext` resident -- measured, thirty unclosed sessions hold
about 6 MiB and six descriptors against a flat baseline for closed ones -- so
use `with Session(...)` or call `close()`.

### `header_policy="profile"`: the profile's own block, and nothing else

The three policies above decide what to do with a field Chromium cannot honour.
This one answers a different question -- *does this request look like Chrome of
version N* -- so it is built on the profile's capture instead of on a rule table:

```python
session = Session(impersonate="chrome_86", header_policy="profile")
session.get(url, headers={"sec-ch-ua": "leak", "User-Agent": "mine"})
session.dropped_headers      # {'sec-ch-ua': 1}
```

Two conditions decide survival, both from the evidence rather than from taste:

| condition | source |
| --- | --- |
| the name is in that profile's capture | `profiles/chrome_<major>/h1/captures.json`, six connections per release, identical order in all six |
| the Core can write it | `mn_header_disposition` `MN_HEADER_FLAG_SETTABLE` |

One documented exception: `Content-Type` and `Content-Encoding` describe the
**body**, and every capture is a bodyless GET, so the evidence cannot say
whether a release sent them. They survive the filter whenever the caller (or
the form/JSON/multipart encoder) supplies one. Measured before this exception:
a POST under this policy went out with `Content-Length` and no `Content-Type`,
so the origin had a body it could not decode, and `files=` lost the multipart
boundary along with the type.

Measured against the captures, the resulting block is the capture **exactly** --
same names, same order, nothing added (a GET carries no body descriptor, so the
exception does not apply to these rows):

| profile | captured fields | wire fields | extra |
| --- | --- | --- | --- |
| `chrome_86` | 11 | 11 | 0 |
| `chrome_90` | 13 | 13 | 0 |
| `chrome_99` .. `chrome_158` | 14 | 14 | 0 |

`chrome_86` has no `sec-ch-ua` at all, and no `sec-ch-ua-platform`; `chrome_90` has
the first two hints but not the third. A session pinned to those releases under
this policy therefore cannot leak a modern hint, which is the case the policy was
added for. A name the capture *does* carry keeps the caller's value, so
`headers={"User-Agent": ...}` still works and the rest of the block stays.

Ordering needs no work here: `PreparedRequest.wire_headers` sorts by the capture
order, and Chromium inserts `Host` / `Connection` / `Content-Length` before
merging the extra headers, which is the order the capture itself shows.

A session with no profile (`impersonate=""`) has no capture, so this policy
raises `UnsupportedFeature` rather than inventing a set. A per-call
`impersonate=""` is the same explicit claim, not an omitted option: it also
raises under this policy instead of letting the session's profile supply the
set the caller opted out of.

### 签名头（`X-Signature` 一类）：`header_allow` 是唯一的放行方式

签名接口要求每请求带 `X-Signature` / `X-Timestamp`，而抓包是一次普通导航——六条抓包里
没有任何一条带过这些字段。`header_policy="profile"` 会按抓包把它们移除，服务端于是返回
「缺签名」。实测：

```
profile 策略 + X-Signature/X-Timestamp   -> 线上 14 个字段，两者都被移除，dropped 计数为 1
compat 策略                              -> 线上 16 个字段，两者照常发出
```

放行方式是构造参数 `header_allow`，它只影响 `profile` 策略：

```python
session = Session(impersonate="chrome_155",
                  header_policy="profile",
                  header_allow=["X-Signature", "X-Timestamp"])
session.get(url, headers={"X-Signature": "deadbeef", "X-Timestamp": "1700000000",
                          "X-Other": "x"})
session.dropped_headers      # {'x-other': 1}
```

实测行为：

| 传入 | 线上 | dropped |
| --- | --- | --- |
| `header_allow=["X-Signature","X-Timestamp"]` | 16 个字段（抓包 14 + 这 2 个），值原样 | `{'x-other': 1}` |
| `header_allow=["x-signature"]`（大小写无关） | 15 个字段 | 其余照常移除 |
| `header_allow=["Connection"]` | 构造期 `ValueError` | —（Chromium 永远不写该字段，放行等于承诺一个会被 Core 移除的头） |
| `header_policy="compat"` + `header_allow=[...]` | 与不传一致：compat 本来就不移除 | `{}` |

放行名单每个名字都是相对抓包「多出来的一个字段」，所以它是显式 opt-in、按会话固定、并在
`header_allow` 属性上可读。它不能放宽 `compat` 之外任何策略的移除规则，也不影响顺序——顺序
仍由抓包决定，放行的字段落在抓包字段之后，因为 Chromium 的 `MergeFrom(extra_headers)` 就是
在那里追加的。

### 无名 cookie：`Set-Cookie: JSESSIONID` 是 (name="", value="JSESSIONID")

这一行不是「名字为 JSESSIONID、值为空」。Chromium 的解析器在第一个 pair 没有 `=` 时，把整段
当作**值**、把名字留空（`net/cookies/parsed_cookie.cc:600-607`，注释写明 *treat single
values as a value with an empty name*），序列化时无名 cookie 不带前导 `=`
（`net/cookies/canonical_cookie.cc:133-135`）。所以真实 Chrome 存的是
`("", "JSESSIONID")`，发出去是 `Cookie: JSESSIONID`。

Python 标准库的做法不同：`http.cookiejar` 存成 `name="JSESSIONID", value=None`。这是**另一个
cookie**，于是它和 Core 里那条并存，线上出现过两次：

```
修复前   Cookie: JSESSIONID; sid=abc; JSESSIONID=
修复后   Cookie: JSESSIONID; sid=abc
```

修复落在 jar 的写入点（`RequestsCookieJar.set_cookie`）：`value is None` 时把它改写成
`name="", value=<token>`。这样 jar 与 Core store 描述同一个 cookie，重复不再可能出现。
实测（裸 socket 抓字节）：

| 服务端 | jar | 线上 |
| --- | --- | --- |
| `Set-Cookie: JSESSIONID` | `('', 'JSESSIONID')` | `Cookie: JSESSIONID; sid=abc` |
| `Set-Cookie: JSESSIONID=` | `('JSESSIONID', '')` | `Cookie: JSESSIONID=; sid=abc` |

两种拼写在 Chromium 里本就是两个不同的 cookie，这里如实保留了这个区别，没有合并。
