# chrome_client

[![PyPI 版本](https://img.shields.io/pypi/v/chrome-client)](https://pypi.org/project/chrome-client/)
[![Python 版本](https://img.shields.io/badge/python-3.6%20%7C%203.7%20%7C%203.8%20%7C%203.9%20%7C%203.10%20%7C%203.11%20%7C%203.12%20%7C%203.13%20%7C%203.14%20%7C%203.15-blue)](https://pypi.org/project/chrome-client/)
[![许可证：MIT](https://img.shields.io/pypi/l/chrome-client)](https://pypi.org/project/chrome-client/)

**把 Chromium 网络栈直接编译成库的 HTTP/HTTPS/WebSocket 客户端。** Chrome profile 使用由 Chromium Core 发出的网络行为；另支持 Edge 95–104、114–159，Brave 97–159 和 Opera 76–142 的 Windows capture-derived profile。家族支持范围按已登记的平台单元限定，不借用同版本 Chrome 数据，也不把抓包派生结果说成真实浏览器二进制验证。

- **Chrome 86–159，Edge 95–104、114–159，Brave 97–159、Opera 76–142（Windows）**：`impersonate="chrome_155"` 使用对应 Chrome profile；`impersonate="edge_159"`、`impersonate="brave_159"`、`impersonate="opera_142"` 使用各自的 capture-derived profile。
- **两套 API、同一个引擎**：`requests` 风格的 `Session`/`Response`/异常层次，加 `curl_cffi` 风格的 `impersonate`/`http_version`/`AsyncSession`/WebSocket。
- **同步与 asyncio 都是一等公民**：同步调用释放 GIL 可直接进线程池；asyncio 路径不建请求线程池。
- **失败可见**：无法用 Chromium 忠实实现的选项抛 `UnsupportedFeature` 或 `TypeError`，不静默降级。

```python
from chrome_client import Session

with Session(impersonate="chrome_155") as session:
    response = session.get("https://example.com")
    print(response.status_code, response.http_version, response.text[:80])
```

```bash
python -m pip install chrome-client
```

## 平台

仓库提供九个目标的 Core 产物，ABI 当前 v20。每个 wheel 随附对应目标的 Core 库。

下表列出 GitHub Actions 的 wheel 构建配置。Linux x86_64 会额外安装并运行现代 wheel。其余目标的检查范围见[平台验证记录](https://github.com/komAAmok/chrome_client/blob/main/docs/PLATFORM_SUPPORT.md)。

| 操作系统 | Core 目标 | 现代 wheel | 兼容 wheel | 备注 |
| --- | --- | --- | --- | --- |
| Linux | x86 (`i686`)、x86_64、ARM64 | cp39-abi3 | cp36-abi3 | glibc |
| Linux | ARMv7（hard-float, NEON） | cp39-abi3 | — | 仅静态验证 |
| Windows | x86、x86_64、ARM64 | cp39-abi3 | cp36-abi3 | ARM64 没有官方 Python 3.6–3.8 解释器 |
| macOS | x86_64、ARM64 | cp39-abi3 | cp36-abi3 | macOS 13 及以上 |

Python 3.9–3.15 优先选用现代 wheel，3.6–3.8 需要兼容 wheel。

## 功能总览

| 能力 | 用法 |
| --- | --- |
| HTTP/1.1、HTTP/2、HTTP/3/QUIC | 默认由 Chromium 协商；`http_version="v1"/"v2"/"v3"` 强制 |
| HTTPS/TLS、证书校验 | `verify=False` 跳过，`verify="/path/ca.pem"` 指定 CA |
| mTLS 客户端证书 | `cert=("c.pem", "k.pem")` 或单个合并 PEM；只在服务端要求时出示 |
| 浏览器 profile | Chrome `chrome_86`–`chrome_159`；Edge `edge_95`–`edge_104`、`edge_114`–`edge_159`，Brave `brave_97`–`brave_159`、Opera `opera_76`–`opera_142`（Windows capture-derived） |
| 平台身份 | `platform="windows"/"linux"`：默认 Windows；`platform="linux"` 用该版本 Linux 抓包身份（UA 组、`sec-ch-ua`、`Accept-Language`、`SETTINGS_ENABLE_PUSH`） |
| 会话与 Cookie | `session.cookies` 是 `RequestsCookieJar`，读写都生效 |
| 代理 | `proxies`、单次 `proxy`、`proxy_chain`、`trust_env`/`NO_PROXY` |
| 域名映射与 DNS | `host_mapping`、`dns_nameservers`、`doh_template` + `dns_secure_mode` |
| 重定向 | `history`、`allow_redirects=False`；跳数上限固定为 Chromium 的 20 |
| 流式响应 | `stream=True`、`iter_content`、`iter_lines`、`aiter_content`、`raw` |
| 上传 | `data=<文件对象>` 分块上传，`files=` 走 multipart |
| asyncio | `AsyncSession`，`asyncio.gather` 直接并发 |
| WebSocket / WSS | 同步 `WebSocket` 与异步 `AsyncWebSocket`，方法名对齐 curl_cffi |
| ECH | `Response.ech_status` 报告 `success`/`rejected`/`not_attempted` |
| 类型提示 | 包内带 `py.typed` 与完整 `.pyi`，IDE 补全每个参数 |
| 错误映射 | Chromium net error → 具体异常类型与可读名字 |

## 快速开始

### requests 风格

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

`Session` 与 `requests.Session` 同形：`headers`、`params`、`cookies`、`proxies`、
`auth`、`hooks`、`stream`、`verify`、`trust_env`、`adapters`、`mount()`、
`prepare_request()`、`send()`、`resolve_redirects()`、`close()` 和上下文管理器都可用。

### curl_cffi 风格

```python
from chrome_client import Session, AsyncSession

with Session(impersonate="chrome152", http_version="v2") as session:
    session.get("https://example.com")
```

`Client` 是 `Session` 的别名，`AsyncClient` 是 `AsyncSession` 的别名；`http_version`
支持 `"v1"`/`"v2"`/`"v3"`，不传则交给 Chromium 协商。`retry=`/`RetryStrategy`、
`raise_for_status=True`、`base_url`、`default_encoding`、`content_callback` 都在。

## API 指南

### 会话、Cookie 与连接复用

```python
with Session() as session:
    session.headers.update({"Accept": "application/json"})
    session.get("https://example.com/login")      # 服务端 Set-Cookie
    print(session.cookies.get_dict())

    session.cookies.set("consent", "1", domain="example.com", path="/")
    session.cookies.update({"a": "1"})
    del session.cookies["consent"]                     # 改动会写回 Core 的 cookie store

    session.get("https://example.com/private")
```

多线程修改同一个会话的 Cookie 时，每次修改都会持锁到写回 Chromium 存储完成。
`clear_session_cookies()` 按 `discard=True` 标记清理会话 Cookie。显式设置
`discard=False` 的 Cookie 即使没有过期时间也会保留。

单次请求传入非空的 `cookies={...}` 时，使用一次性 Engine，并发请求可以分别覆盖同名值。
`discard_cookies=True` 也使用独立 Engine，从空存储开始，不改会话的 Cookie。
这两种请求都无法复用会话已有的连接池、TLS 会话和 HTTP 缓存。

```python
with Session(impersonate="chrome_151") as session:
    session.get(url)
    print(session.stats)
    # {'live': 1, 'hits': 0, 'builds': 1, 'evictions': 0, 'deferred': 0,
    #  'inflight': 0, 'max_engines': 20}
    print(session.binding("https://example.com"))
    # SessionBinding(accept_language='zh-CN,zh;q=0.9', impersonate='chrome_151')
    # 只列出非默认字段，所以在别的机器上 accept_language 可能是别的值或不存在
```

会话按 profile、代理、TLS 校验策略等配置缓存 Engine。`binding(url)` 显示访问该 URL 时
使用的配置。`stats` 里的 `builds` 统计新建的 Engine，`hits` 统计 Engine 缓存命中次数。
命中时 Chromium 可复用已有连接池，仍可能新建连接。

### 代理

```python
session.proxies.update({"https": "http://user:pass@127.0.0.1:8080"})
session.get("https://example.com")                          # 走代理
session.proxies.clear()
session.get("https://example.com")                          # 直连
session.get("https://example.com", proxy="socks5://127.0.0.1:1080")   # 单次覆盖
```

`proxies` 按 `scheme://host` → `scheme` → `all://host` → `all` 顺序匹配，显式
`proxy=` 优先；`NO_PROXY`/`HTTP_PROXY`/`HTTPS_PROXY` 在 `trust_env=True`（默认）时生效。
支持 `http://`、`https://`、`socks4://`、`socks5://`、`socks5h://`、`quic://` 与
Chromium 原生规则语法（`http=h:p`、`http=h:p;https=h:p`、逗号分隔的回退列表、
`direct://`）。`proxy_chain="socks5://a:1080,http://b:8080"` 按顺序列出单跳备选代理。
Core 不支持多跳串联。`trust_env=True` 时，会话首次读取代理环境变量后会缓存快照。
修改环境变量后需新建会话才能使用新配置。

代理是 Engine 级设置：换代理会换一个 Engine。会话默认最多保留 20 个 Engine
（`max_engines=20`），覆盖已测量的 20 节点轮换池；更大的池仍应把它设到不小于池大小，
否则超出缓存的节点会反复重建上下文和连接。缓存按实际用到的配置增长；每个 Engine
都有独立的 Chromium 缓存，调高上限也会提高可用内存容量。

### 指纹：impersonate 与 platform

```python
Session(impersonate="chrome_155")     # 或 curl_cffi 的 "chrome155"
Session(impersonate="")               # 不要 profile，裸传输
Session()                             # 本构建支持的最新 profile（当前 chrome_159）
Session(impersonate="chrome_155", platform="linux")   # 同一版本的 Linux 有头抓包身份
Session(impersonate="chrome_155", platform="auto")    # 跟随宿主（旧默认行为）
Session(impersonate="edge_159")            # Edge 159 Windows capture-derived cell
Session(impersonate="brave_159")           # Brave，按抓包的 Chromium major 编号
Session(impersonate="opera_142")           # Opera 142 Windows capture-derived cell
```

`impersonate` 必须写明确的大版本：裸的 `chrome`/`chromium` 会解析到"本构建最后
收录的 profile"，一旦新增 profile 调用方的指纹就会在无人要求的情况下改变，因此抛
`ImpersonateError`。范围外的版本、以及 Safari/Firefox 等未登记目标同样
抛错。`available_profiles()` 返回 74 个 Chrome id、56 个 Edge id、63 个 Brave id 和 67 个 Opera id。Edge 105–113 仅保留采集证据：每条 H1/H2 抓包都重复列出 cipher ID 4866，Core 无法原样发送，因此 `runtime_supported=false`，所有协议的 Engine 创建均拒绝；可运行范围为 Edge 95–104、114–159。

强制 HTTP/3 时，Chrome 可选 93–159，Windows 身份下 Edge 可选 100–104、114–159，Brave 可选 97–159，Opera 可选 86–135。Edge 95–99 需要 Core 尚未实现的历史 QUIC `user_agent` 参数，只能使用 H1/H2。

Brave 按 Chromium major 编号，产品版本单独记录；`brave_121` 使用补充文件中的完整 H3 观测。
Opera id 按 Opera 产品大版本编号，并对应 UA 中的 `OPR/` token；它与 UA 里的 `Chrome/` Chromium major 不必相同。

默认身份为 Windows。`platform="auto"` 跟随宿主。Edge、Brave 和 Opera 只有 Windows
抓包，选择 Linux 或 macOS 身份会报错。

Chrome 的 `platform="linux"` 使用该版本有头 Linux 抓包的身份，包括 UA 组
`X11; Linux x86_64`、两品牌 `sec-ch-ua` 和 `Accept-Language: en-US,en;q=0.9`。
`chrome_106` 的 Windows 身份发送 `SETTINGS_ENABLE_PUSH`，Linux 身份省略，107 起
两者都发送。`platform="macos"` 只改变 UA 组与 `sec-ch-ua-platform`，尚无 Chrome macOS 抓包。

HTTP/2 下，命名 profile 默认使用导航请求的流权重 256，即使该版本抓包里没有
`Priority` 请求头。裸传输（`impersonate=""`）的默认权重为 147。显式传入
`priority="low"` 会将流权重改为 183。

TLS ClientHello、ALPN、HTTP/2 设置与优先级、HTTP/3 传输参数、默认请求头全部来自所选
profile——这也是 `ja3=`/`akamai=`/`perk=` 不存在的原因：接受一个 JA3 字符串却仍发
Chromium 的 ClientHello，等于谎报保真度。`extra_fp` 只保留 `header_order` 与
`form_boundary`。

### 请求头

导航请求的默认头和排列顺序来自所选 profile 的抓包。部分 Brave 版本的 `Accept-Language`
权重随站点变化。`impersonate=""` 关闭 profile 请求头注入。

```python
session.get(url, headers={"X-Trace": "1"})            # 追加/覆盖
session.get(url, headers={"Sec-Fetch-Dest": "image"}) # 改单个注入字段
session.get(url, headers={"Sec-Fetch-User": None})    # 删掉单个注入字段

Session(impersonate="chrome_155", default_headers=False)   # 整个注入是会话级开关
```

无法写进 Chromium 连接层的 hop-by-hop 头（`Connection`、`Keep-Alive`、`TE`、
`Trailer`、`Upgrade`、`Proxy-Connection`、`Transfer-Encoding`）默认被移除，并按名字
计入 `session.dropped_headers`（`{'connection': 1}`）。要求它们直接报错就换策略——
`header_policy` 是**会话级**的，不是按次参数：

```python
import chrome_client

Session(header_policy="strict")                    # 设这几个字段时抛 UnsupportedFeature
chrome_client.set_default_header_policy("strict")  # 或改进程默认
```

也可以用进程级环境变量 `CHROME_CLIENT_HEADER_POLICY=strict`。`Response` 与请求对象上
仍能看到调用方传了什么。

### 重定向、异常与响应

```python
response = session.get("https://example.com/r")
print(response.url, response.history, response.redirect_count)

response = session.get("https://example.com/r", allow_redirects=False)
print(response.status_code, response.headers["Location"], response.next.url)
```

跳数上限由 Chromium 决定（一个 `URLRequest` 内 20 跳），这个数在
`chrome_client.sessions.CHROMIUM_MAX_REDIRECTS`；`max_redirects=` 不是参数，要单跳就用
`allow_redirects=False`。
遇到普通最终响应时，关闭自动跳转仍保留 Core 返回的响应头字段、原因短语、HTTP 版本和 ECH 状态。

异常层次与 `requests.exceptions` 一致（`RequestException` 继承 `IOError`），并补上
curl_cffi 的叶子类型。Chromium 的 net error 映射成具体类型和可读名字：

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

证书失败按检查项区分：过期 `ERR_CERT_DATE_INVALID`、主机名不匹配
`ERR_CERT_COMMON_NAME_INVALID`、CA 不受信 `ERR_CERT_AUTHORITY_INVALID`，类型都是
`CertificateVerifyError`。

`Response` 提供 `status_code`、`reason`、`headers`、`cookies`、`history`、
`elapsed`、`request`、`url`、`encoding`、`apparent_encoding`、`text`、`content`、
`json()`、`raw`、`links`、`is_redirect`、`is_permanent_redirect`、`next`、`ok`、
`raise_for_status()`、`iter_content()`、`iter_lines()`、`close()`，以及 curl_cffi 的
`http_version`、`charset`、`redirect_count`、`redirect_url`、`ech_status`。

### 流式响应、上传与取消

```python
with session.stream("GET", "https://example.com/large") as response:
    for chunk in response.iter_content(64 * 1024):
        ...

response = session.get(url, stream=True, max_response_bytes=16 * 1024 * 1024)
try:
    for line in response.iter_lines():
        ...
finally:
    response.close()            # 未读完时取消 native 请求

with open("big.bin", "rb") as handle:
    session.post(url, data=handle)          # 文件对象或迭代器走分块上传
```

`max_response_bytes` 超限取消请求并抛 `ResponseTooLarge`。`close()` /
`await aclose()` 会取消底层请求并立刻断开连接；被丢弃（未 close）的流同样取消，
并抛 `ResourceWarning` 指向丢弃点。

`cache_max_bytes` 按最终 URL 的协议、主机名、有效端口和路径记录最近一次完整、非空的
2xx 响应体大小。只改变查询参数会复用记录，切换协议或端口会分开记录。
流式请求读到 EOF 才更新记录，提前关闭或读取失败会保留原记录。超过阈值后，后续匹配请求
默认使用 `cache_mode="no_store"`。显式指定的 `cache_mode` 优先。要限制本次响应大小，
请用 `max_response_bytes`。

`files=` 是 multipart 的唯一写法，body 走 `Content-Length`：

```python
session.post(url,
             data={"title": "hello"},
             files={"photo": ("p.jpg", open("/tmp/p.jpg", "rb"), "image/jpeg"),
                    "note": (None, b"plain field")})   # (None, data) 是不带文件名的普通字段
```

需要恒定内存上传大文件时用 `data=<文件对象>`（走 `Transfer-Encoding: chunked`）。

### 并发

同步 `Session` 可直接跨线程共享，所有阻塞调用都释放 GIL：

```python
from concurrent.futures import ThreadPoolExecutor

with Session() as session, ThreadPoolExecutor(max_workers=32) as pool:
    codes = list(pool.map(lambda url: session.get(url).status_code, urls))
```

asyncio 路径不创建线程池，Core 回调直接唤醒事件循环并批量取事件：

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

`max_clients` 限制同时被准入的请求数（`stream=True` 时只覆盖到响应头）；
`max_active_streams=N` 给 body 阶段单独预算。进程池请用 `spawn`/`forkserver`：
Engine 存在后进程已是多线程，`fork()` 可能在子进程执行任何 Python 代码前死锁。

Chromium 对同一 host 默认最多 6 条 HTTP/1.1 连接，这是浏览器语义的一部分：需要更高
单 host 并发时用 HTTP/2 或 HTTP/3 端点。

需要多个独立 Engine 并行时，可在创建首个 Engine 前设置进程级
`MINICRONET_CORE_SHARDS=2`（范围 1–16，默认 1）。Core 会启动对应数量的 Chromium IO
runner，并把每个 Engine 轮询绑定到一个 runner。它用于分散多个 Engine 的调度竞争；单个
Engine 仍固定在一个 runner 上，这个选项也不会取消 Chromium 的连接池上限。
`max_sockets_per_group` 是独立设置，调高它不保证吞吐一定提高。

### WebSocket / WSS

```python
from chrome_client import WebSocket

with WebSocket(url="wss://echo.example.com", impersonate="chrome_155") as socket:
    socket.send_str("ping")
    print(socket.recv_str())

socket = WebSocket()
try:
    socket.connect("wss://echo.example.com")
    print(socket.recv_str(timeout=10))     # 超时抛 WebSocketTimeout，连接仍可用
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

同步与异步都提供 `send`/`send_str`/`send_bytes`/`send_json`/`ping`、
`recv`/`recv_str`/`recv_bytes`/`recv_json`/`recv_fragment`、`close`、`terminate`；
同步侧还有 `run_forever(on_message=..., on_error=..., on_open=..., on_close=...)`。
构造或 `connect()`/`await` 等到 Core 报告握手成功才返回。握手阶段的 `timeout`
限制整段等待，提前到达的数据帧不会重置计时。`recv()` 把分帧消息（RFC 6455 5.4）
拼成一条完整消息，`recv_fragment()` 逐帧返回。

同步 `recv(timeout=...)` 的超时按每次等待计算。随包原生扩展在等待时释放 GIL，
无需为每条连接增加 Python 读取线程。超时后可继续接收。异步连接同一时刻只允许一个
接收任务，可用 `asyncio.wait_for(socket.recv(), timeout)` 限制整次接收时间。
同步超时或异步取消发生在消息中途时，下次接收会从已读的首个分片继续。若恢复分片使
异步队列超限，连接会取消，后续接收报告 `WebSocketError`。

`AsyncSession.websocket(...)` 返回的连接发起对象绑定首次 `await` 所在的事件循环；同一循环中的并发等待复用这次握手。后续从另一循环等待同一个对象会明确抛错。跨循环共享 `AsyncSession` 时，每个循环应分别调用 `session.websocket(...)` 创建自己的连接发起对象，已连接的异步 socket 也不跨循环交接。

- **元数据**：`close_code`、`close_reason`、`subprotocol`；被对端关闭时 `recv()`
  抛 `WebSocketClosed`，异常上也带 `.code`/`.reason`。
- **发送队列上限** `max_send_queue_bytes` 同时计入等待发送的字节和已交给 Chromium
  但尚未收到排空通知的字节，默认不限。超额时 `send()` 抛 `WebSocketBackpressure`，
  连接保持打开。单条消息在限额内时可等队列排空后重试。取消、失败或关闭后，Core 释放
  剩余配额，连接不再接受发送。
- **关闭握手期限**：`close_timeout=...` 是 `close()` 后等待对端 close 帧的秒数，
  默认用 Chromium 自己的 60 s。
- **接收队列上限**（异步）：`max_queue_events`、`max_queue_bytes`，在
  `AsyncSession.websocket(...)`、`AsyncWebSocket.connect(...)` 上设。默认 1,024 个事件、
  4 MiB 数据。握手的子协议不占用这两个额度，超限时以错误关闭。
- **握手的 UA 不能按次传**：Core 拒绝把 `User-Agent`、`Host`、`Origin`、
  `Connection`、`Upgrade`、`Sec-WebSocket-*` 作为额外头（抛 `UnsupportedFeature`）；
  要改 UA 用 `Session(user_agent=...)` 或换 profile。
- **`Origin` 默认取自 URL**：`ws://host:port` → `http://host:port`，需要别的值就显式传。

`max_send_queue_bytes` 与 `close_timeout` 在 `Session.websocket(...)`、
`WebSocket(url=...)`/`connect(...)`、`AsyncSession.websocket(...)`、
`AsyncWebSocket.connect(...)` 上都能传。Cookie 按 URL 匹配后附加到握手上。

### 类型提示

包里带 `py.typed` 与完整存根，不需要额外的 stub 包：`impersonate` 与
`http_version` 用 `Literal` 列出全部可选值，请求方法的选项都是具名参数而不是藏在
`**kwargs` 里，写错选项名或版本在编辑器里就会被标出。

```python
with Session(impersonate="chrome_155") as session:
    session.get(url, timeout=15)
```

## 兼容边界

`from curl_cffi import requests` 改成 `from chrome_client import requests`（或
`import chrome_client as requests`），多数代码不需要其他改动。以下是有意为之的差异：

- **不支持的选项抛错，不静默降级。** `ja3=`/`akamai=`/`perk=`、`extra_fp` 的
  TLS 字段、`interface=`、`curl_options=`、`max_recv_speed=`、`thread=`、`debug=`、
  `quote=`、`max_redirects=`、`dns_over_tls=`、`dns_padding=`、`referer=`、
  `multipart=`、`accept_encoding=` 都已删除，传了就是 `TypeError`。
  `referer` 改用 `headers={"Referer": ...}`；加密解析用 `doh_template` +
  `dns_secure_mode=2`。
- **`timeout=(connect, read)` 两值不同**抛 `UnsupportedFeature`（Core 只有一个期限）；
  两值相同可用。
- **Core 自有的头不能被删除**（`User-Agent`、`Accept-Encoding` 等），会抛
  `UnsupportedFeature`；覆盖仍然可以。
- **`session.headers` 默认为空**，默认头来自 profile 而不是 requests 的预置集合。
- **模块级 `chrome_client.get(...)` 共用一个进程内 `Session`**，因此共享连接池与
  cookie；需要隔离就显式建 `Session`。
- **`Response.raw`** 是覆盖 `read`/`stream`/`close` 的文件对象，不是 urllib3
  `HTTPResponse`；`Response.ok` 用 requests 语义（`status_code < 400`）。
- `upkeep()` 原先不操作连接，现已移除；Chromium 会管理空闲连接。
  `trace()` 和 `query()` 改用 `request("TRACE", url, ...)` 或
  `request("QUERY", url, ...)`。
- `HTTPAdapter()` 不接受 urllib3 的连接池或重试参数；连接池由 Chromium 管理，
  需要限制资源时设置 Session 的 `max_engines`。`HTTPDigestAuth` 需显式驱动。
- **`platform` 默认值变了（行为变化）**：不传 `platform` 过去跟随宿主，现在固定
  Windows 身份；`platform="linux"` 过去只换 UA 组与 `sec-ch-ua-platform` 的混合体，
  现在是该版本 Linux 抓包的 exact 身份。需要旧行为请显式写 `platform="auto"`。

## 文档

- [English README](https://github.com/komAAmok/chrome_client/blob/main/README.en.md)
- [兼容边界](https://github.com/komAAmok/chrome_client/blob/main/docs/COMPATIBILITY_BOUNDARY.md)
- [同步并发](https://github.com/komAAmok/chrome_client/blob/main/docs/SYNC_CONCURRENCY.md)
- [异步并发](https://github.com/komAAmok/chrome_client/blob/main/docs/ASYNC_CONCURRENCY.md)
- [并发实测与复现方法](https://github.com/komAAmok/chrome_client/blob/main/docs/PERF_TEST_AND_LEAK.md)
- [构建说明](https://github.com/komAAmok/chrome_client/blob/main/docs/BUILD.md)
- [类型提示说明](https://github.com/komAAmok/chrome_client/blob/main/docs/PYTHON_TYPING.md)
- [第三方许可](https://github.com/komAAmok/chrome_client/blob/main/THIRD_PARTY_NOTICES.md)

### Chromium 系浏览器

Edge 95–159 的 Windows 采集证据包含 65 个单元，每版 H1/H2/H3 各六条抓包；独立 capture-only gate 保留这些输入，运行准入另由 Core 判断。Edge 105–113 的 H1/H2 样本均重复列出 cipher ID 4866，Core 会去重，无法忠实复现，因此九个单元仅保留证据、所有协议的 Engine 创建均拒绝。可运行范围为 `edge_95`–`edge_104`、`edge_114`–`edge_159`，共 56 个 Windows profile。Linux/macOS 没有对应抓包时由 Core 拒绝，不回退到 Chrome 或另一平台。Edge profile 是 capture-derived，不代表官方源码、官方二进制或真实 Edge 向 Core 的 L3 对照；未观察到的字段不会被补造。

Brave Windows 的 `brave_97`–`brave_159` 使用同一独立轨道，121 使用补充采集的六条 H3，
共 63 个单元、1,134 条观测。Linux/macOS Brave 尚无单元，选择时拒绝。
`Accept-Language` 的权重变化有 [历史源码依据](https://github.com/komAAmok/chrome_client/blob/main/docs/BRAVE_ACCEPT_LANGUAGE.md)：102 使用六种后缀，
观测到变化的 106–159 使用五档 q 值。Core 使用随机 Engine 种子与目标 URL 的 eTLD+1 派生稳定值；
相同目标主机命中一个有界 memo，无每请求哈希、随机数或新锁。显式语言头可覆盖该值；删除 Accept-Language 仍按 ABI 契约明确抛错。
这只定义抓包导航场景的目标站点作用域，不宣称复现浏览器子资源的顶层站点、Shields 设置、
站点例外或原始 PRNG 状态，也没有新增真实 Brave 到 Core 的 L3 对照。

Opera Windows 的 `opera_76`–`opera_142` 由同一 capture-only gate 登记，共 67 个单元、1,206 条观测。H1/H2 使用捕获的 trust-anchor ID 集合；Opera 136–142 的 H3 抓包没有暴露该 payload，因此这些版本的 H3 选择会 fail-closed。`opera_76`–`opera_85` 的 H3 还包含 Core 尚不能表达的历史 QUIC `user_agent` 参数；H3 可用范围为 `opera_86`–`opera_135`。Opera 42–75 没有 H3 样本，未登记。只有 Windows 单元有证据，Linux/macOS 选择时拒绝。以上仅声明 capture-derived 行为，不声明官方源码或真实 Opera 到 Core 的 L3 对照。
