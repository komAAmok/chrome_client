# Chromium 158 请求头排序源码分析与改造方案

分析对象：

- Chromium 抓包：Chrome `158.0.8127.37`（`header_evidence` 与 `profiles/chrome_158` 的源数据）。
- Chromium 源码：tag `158.0.8127.108`（commit `5ff9b21`），云端稀疏检出在 `/home/user/chromium-158`；源码 tag 比抓包 patch 新，不能把两者混写成同一个版本。
- 该文档的源码行号按上述 `.108` 检出核对；`profiles/chrome_158/source-evidence.json` 自己记录的 profile 源码基准是 `.99`（commit `a67074ee`），两者不是同一个 tag。
- 当前项目：`chrome_client_profiles`，基线提交 `fcb06f1`（2026-12-03）。

## 一、结论

当前项目的问题不是“排序表少了几项”，而是**排序层建错了**。

项目现在假设：Chrome 的请求头是一个固定顺序的列表，调用方新增的头只能追加在列表尾部。真实 Chrome 不是这样：

1. Blink 先把请求头放进 `HTTPHeaderMap`，它底层是 `WTF::HashMap`，迭代顺序由哈希表桶位决定，不是插入顺序。
2. 这张表被逐项写进 `net::HttpRequestHeaders`，后者才是有序 vector；写进去的顺序就是表迭代顺序。
3. `URLRequestHttpJob` 再移出/重加 `Referer`、补 `User-Agent`、`Accept-Encoding`、`Accept-Language` 和 `Cookie`。
4. `HttpNetworkTransaction::BuildRequestHeaders` 最后在最前面补 `Host`、`Connection`、`Content-Length`、缓存头和认证头，再 `MergeFrom(extra_headers)`。

所以真实线序是：

```text
Host / Connection / (Content-Length) / (Pragma/Cache-Control) / (Authorization)
+ HTTPHeaderMap 的迭代顺序（浏览器默认头和调用方头在同一个表里）
+ URLRequestHttpJob 后置补入的 Referer / Accept-Encoding / Accept-Language / Cookie
```

调用方新增的签名头不是“追加”，而是插入这张哈希表，可能出现在任何内建头之间。只改 `header_order`、只改 `_reorder_wire_prefix`、只换一份更长的固定排序表，都无法复现。

## 二、源码证据链

### 1. Blink 侧：`HTTPHeaderMap` 是哈希表

`third_party/blink/renderer/platform/network/http_header_map.h:59-68`：

```cpp
typedef HashMap<AtomicString,
                AtomicString,
                DeprecatedCaseFoldingHashTraits<AtomicString>>
    MapType;

const_iterator begin() const { return headers_.begin(); }
const_iterator end() const { return headers_.end(); }
```

`HTTPHeaderMap` 的 `begin()` 直接返回 `HashMap` 的迭代器。`HashMap` 底层是 `HashTable`：

- `third_party/blink/renderer/platform/wtf/hash_table.h:670-675`：`begin()` 从 `table_` 开始，`++` 递增，跳过空桶。
- 同文件 `947-952`：容量按 `CalculateCapacity()` 计算，是 2 的幂。
- 同文件 `1218-1258`：插入用开放寻址和二次探测（`i = (i + probe_count) & size_mask`），不是链表。
- 哈希函数是 `HashString24` + `rapidhash`，键名做 Unicode case folding：`third_party/blink/renderer/platform/wtf/text/case_folding_hash.h`、`string_hasher.h`。

因此：**头名的集合一变，桶位和迭代顺序就可能整体变化**。这解释了此前实测中：

- `{a,b,c}` 实际发成 `b,c,a`；
- 两种相反的 JS 设置顺序，线序相同；
- 只增加一个 `x-custom`，`User-Agent`、`Accept` 等内建头的位置会移动。

### 2. Blink → network：按表迭代顺序写入 vector

`third_party/blink/renderer/platform/loader/fetch/url_loader/request_conversion.cc:308-312`：

```cpp
for (const auto& item : src.HttpHeaderFields()) {
  const std::string name = item.key.Latin1();
  const std::string value = TrimLWSAndCRLF(item.value.Latin1());
  dest->headers.SetHeader(name, value);
}
```

`src.HttpHeaderFields()` 就是上面的 `HTTPHeaderMap`。这里逐项 `SetHeader`，把哈希表顺序复制进 `net::HttpRequestHeaders`。

### 3. net 侧：`HttpRequestHeaders` 是有序 vector

`net/http/http_request_headers.cc:303-310`：

```cpp
void HttpRequestHeaders::SetHeaderInternal(std::string_view key,
                                           std::string&& value) {
  auto it = FindHeader(key);
  if (it != headers_.end())
    it->value = std::move(value);
  else
    headers_.emplace_back(key, std::move(value));
}
```

同名替换保持原位置，新名字追加。`MergeFrom()` 也只是逐项 `SetHeader`（`191-195`）。所以 vector 的顺序就是最终线序的基础。

### 4. `URLRequestHttpJob` 的后置修改

`net/url_request/url_request_http_job.cc:466-494`：

```cpp
request_info_.extra_headers.RemoveHeader(HttpRequestHeaders::kReferer);
...
request_info_.extra_headers.SetHeader(HttpRequestHeaders::kReferer, referer_value);
...
request_info_.extra_headers.SetHeaderIfMissing(
    HttpRequestHeaders::kUserAgent, ...);
AddExtraHeaders();
if (ShouldAddCookieHeader())
  AddCookieHeaderAndStart();
```

这解释了为什么 `Referer` 不在 Blink 表的原位置，而 `Accept-Encoding`、`Accept-Language`、`Cookie` 通常在尾部：它们是在表顺序之后被补入的。

### 5. `HttpNetworkTransaction` 的前缀

`net/http/http_network_transaction.cc:1449-1497`：

```cpp
request_headers_.SetHeader(kHost, ...);
request_headers_.SetHeader(kConnection, "keep-alive");
// Content-Length / Transfer-Encoding
// Pragma / Cache-Control
// Authorization
request_headers_.MergeFrom(request_->extra_headers);
```

所以 `Host`、`Connection`、`Content-Length` 永远在最前；`extra_headers` 内部的顺序原样保留。

### 6. HTTP/2 是另一条路径

H2 不走 `HttpStreamParser` 的文本行写出，而是 `SpdySession::CreateHeaders` 把 `quiche::HttpHeaderBlock` 交给 HPACK。抓包应看 `HTTP2_SESSION_SEND_HEADERS`，不是 H1 的原始行；伪头、全小写和末尾 `priority` 必须单独验证。block 内部字段顺序与 H1 共用同一份 `HttpRequestHeaders`，`CreateHeaders` 本身不重排。

## 三、当前项目实现与源码的偏差

| 层 | 当前实现 | 源码事实 | 结果 |
|---|---|---|---|
| Profile 数据 | 每个版本只有一份导航 capture，12 个浏览器头 | 表内容随 `Sec-Fetch-Dest` / mode / 请求上下文变化 | 图片、JSON、媒体仍发导航头 |
| Python 合并 | `_browser_headers()` 先放 capture，再 `Headers.update(caller)` | 浏览器头和调用方头应进入同一张 `HTTPHeaderMap` | 自定义头被放到尾部 |
| Python 排序 | `PreparedRequest.wire_headers()` 按 `header_order` 排名，未知名字 fallback 到尾部 | 真实顺序不是 rank 表，未知名字也可能插到中间 | `X-Id-Group` 等全部落到 `Accept-Language` 后 |
| Python 前缀 | `_reorder_wire_prefix()` 只提前 Host/Connection/Content-Length 等 | 前缀确实由 net 层先写，但 `extra_headers` 内部仍需 map 顺序 | 只能修前缀，不能修中段 |
| Core 注入 | `request.cc:288-317` 先塞 profile capture，再 `SetHeader` 调用方头 | `SetHeader` 对未知名字追加 | 即使 Python 排好，Core 仍按“capture 在前、调用方在后”重建 |
| 请求上下文 | 没有 `Sec-Fetch-Dest`、mode、navigation/fetch 类型模型 | 不同资源类型的表内容不同 | 无法自动选择正确字段和值 |
| 平台 | `platform="auto"` 可能把 Windows capture 和 Linux UA 混用 | 平台决定 UA、`sec-ch-ua-platform` | 组合不对应任何真实 Chrome |
| H2 | profile 只有 h1 capture | H2 有伪头、全小写、`priority` | H2 线序未覆盖 |

关键点在 `core/source/request.cc:288-317`：

```cpp
net::HttpRequestHeaders block;
// 先按 BrowserHeaderSet 写入 profile capture
for (const BrowserHeader &entry : set.headers) {
  block.SetHeader(entry.name, entry.value);
}
// 再写调用方头；未知名字只能 append
for (const auto &[name, value] : headers_) {
  block.SetHeader(name, value);
}
request_->SetExtraRequestHeaders(block);
```

这段代码把“capture 顺序”和“调用方顺序”硬编码成两个阶段。真实 Chrome 没有这两个阶段，只有一张 `HTTPHeaderMap` 和一次 vector 化。

## 四、目标架构

把请求头处理拆成四层，顺序不能颠倒：

### 第 1 层：请求上下文

新增 `HeaderContext`，至少覆盖：

```text
navigation_document       地址栏 / 顶层 HTML
navigation_download       PDF / XLSX / DOCX 等顶层导航
navigation_click          同源点击导航（带 Referer，带 Sec-Fetch-User）
navigation_script         JS location.href（同源，通常不带 Sec-Fetch-User）
image                     图片（普通 / 防盗链）
fetch_cors                JSON GET / XHR
fetch_cors_post           JSON POST
form_navigation           表单 POST
media_video               视频（Range / 206）
media_audio               音频
signed_fetch              带签名头的 fetch
```

默认由调用入口决定：

- `Session.get()`：`navigation_document`
- `Session.request("GET", ...)`：`fetch_cors`
- `Session.post(..., json=...)`：`fetch_cors_post`
- `Session.get(..., stream=True)` 且响应/请求为媒体：`media_*`
- 调用方可用 `request_context=` 显式覆盖。

`Accept` 只作为辅助推断，不作为唯一依据；否则一个 API 客户端设置 `Accept: image/*` 就会被误判成图片子资源。

### 第 2 层：`HeaderPlan`

每个 `(chrome_major, platform, http_version, context)` 一份 plan，数据来自真实 Chrome 抓包，不写死在 Python 代码里：

```json
{
  "context": "image",
  "platform": "windows",
  "http_version": "h1",
  "map_seed": ["sec-ch-ua-platform", "User-Agent", "Accept", "..."],
  "map_headers": [
    {"name": "sec-ch-ua-platform", "value": "$platform"},
    {"name": "User-Agent", "value": "$ua"},
    {"name": "Accept", "value": "image/jxl,..."}
  ],
  "post_map": ["Referer", "Accept-Encoding", "Accept-Language"],
  "prefix": ["Host", "Connection", "Content-Length"]
}
```

`map_seed` 不是最终线序，而是**按 Blink 代码实际插入 `HTTPHeaderMap` 的顺序**。最终线序由哈希表算出来。`post_map` 是 `URLRequestHttpJob` 在后面补的字段。

### 第 3 层：`BlinkHeaderMap` 排序器

实现一个与 Chromium 同语义的 `BlinkHeaderMap`：

1. 键名做 Unicode case folding；ASCII 头名走快速路径。
2. `HashString24` / `rapidhash`，24 位掩码。
3. 初始容量 8；装载因子 1/2 时扩容；容量为 2 的幂。
4. 开放寻址 + 二次探测：
   ```text
   i = hash & mask
   probe = 0
   while occupied:
       probe += 1
       i = (i + probe) & mask
   ```
5. 迭代从 bucket 0 到 capacity-1，跳过空桶。
6. 同名 `Set` 替换值不改变位置；`Add` 的重复名按 Chromium 的规则合并。

排序器的输入是 `map_seed` + 调用方头，输出是 `net::HttpRequestHeaders` 的顺序。缓存键只需要 `(context, frozenset(lower_names))`：值不影响顺序，名字集合才影响。

### 第 4 层：Core 按给定顺序写出

新增 ABI 能力，不要让 Core 再按“profile 先、调用方后”重建：

- `mn_request_config_t` 追加 `header_input` 枚举或 flag：
  - `MN_HEADER_INPUT_PROFILE_MERGE`：旧行为，兼容。
  - `MN_HEADER_INPUT_PREORDERED`：`headers` 已经是最终 `extra_headers` 顺序，Core 不再注入 profile capture。
- 或者新增 `mn_request_set_ordered_headers()`，在 `mn_request_start` 前传入有序 pair 列表。
- `Referer` 仍然走 `request_->SetReferrer()`，不要放进 block；`URLRequestHttpJob` 会把它放到后置位置。
- `Host`、`Connection`、`Content-Length`、`Transfer-Encoding`、`Pragma/Cache-Control`、`Authorization` 仍由 net 层前缀逻辑负责，Python 不生成。
- `Accept-Encoding`、`Accept-Language` 作为 `post_map` 字段放在 block 末尾；`Cookie` 由 Core 追加，不放进 block。
- `header_policy` 只做过滤，不参与排序；过滤后必须重新跑 map 排序，因为删掉一个名字会改变桶位。

## 五、分阶段实施

### P0：建立源码与抓包基线

1. 固定 Chromium tag `158.0.8127.108`，在云端保留稀疏检出；不要用浮动 `main`。
2. 扩展 `header-probe`，按 `HeaderContext` 生成抓包矩阵：
   - H1 / H2
   - Windows Chrome 158 / Linux Chromium 146
   - 200 / 206 / 403 防盗链
   - 普通请求 / 带 14 个 OKLink 签名头 / `{a,b,c}` / 单头增删
3. 每个 capture 保存 request line + 原始 header 行，不经过任何库重排；记录 SHA-256。

### P1：数据模型与 ABI

1. 当时新增、现在已删除的 Python 原型 `bindings/python/chrome_client/_python_impl/header_plan.py`：
   - `HeaderContext`
   - `HeaderPlan`
   - `build_semantic_pairs()`
2. 新增 `header_order.py` 或 Core 内的 `BlinkHeaderMap`。
3. ABI 追加 `MN_HEADER_INPUT_PREORDERED`（或等价接口），保留旧路径。
4. `PreparedRequest.wire_headers()` 不再用 rank 表；改为调用 plan + order engine。
5. `_browser_headers()` 只负责构造语义集合，不再决定顺序。

### P2：替换 Core 注入（ABI v19 后完成，旧方案已被 Core 代码取代）

1. `core/source/request.cc` 支持 preordered 输入：
   - 跳过 `BrowserHeaderSet` 的循环；
   - 按传入顺序构造 `block`；
   - `Referer` 仍转 `SetReferrer`。
2. 删除 `_reorder_wire_prefix()` 的默认路径；前缀由 net 层真实产生。
3. `header_policy` 过滤在 Python 语义集合阶段完成，过滤后重新排序。

### P3：逐类型值与自动上下文（当前由 Core 推断与生成）

1. 为每个 context 实现值规则：
   - `navigation_document`：`Accept: text/html,...`，`Sec-Fetch-Dest: document`，`Sec-Fetch-User: ?1`
   - `navigation_click`：`Sec-Fetch-Site: same-origin`，`Referer`
   - `navigation_script`：同源但通常无 `Sec-Fetch-User`
   - `image`：`Accept: image/jxl,...`，`Sec-Fetch-Mode: no-cors`，`Sec-Fetch-Dest: image`
   - `fetch_cors`：`Accept: */*`，`Sec-Fetch-Mode: cors`，`Sec-Fetch-Dest: empty`
   - `fetch_cors_post`：`Content-Length` 前缀，`Content-Type` 在 hints 之间，`Origin` 在 `Accept` 后
   - `form_navigation`：`Cache-Control: max-age=0`，`Origin`，`Content-Type: application/x-www-form-urlencoded`
   - `media_*`：`Accept: */*`，`Sec-Fetch-Dest: video/audio`，`Accept-Encoding: identity`，`Range` 最后
   - `signed_fetch`：签名头作为 map 成员，不追加
2. PDF/XLSX/DOCX 仍按 `navigation_document` 处理；预览/下载由响应 `Content-Type` / `Content-Disposition` 决定，不是请求头。
3. `platform` 必须与 profile capture 的平台一致；不要用 Windows capture 配 Linux UA。为每个平台生成独立 plan。

### P4：H2 与门禁（Python plan 已由 Core runtime 检查替代）

1. 增加 `profiles/chrome_<major>/h2/plans.json`。
2. H2 线序单独抓 `HTTP2_SESSION_SEND_HEADERS`：伪头、全小写、末尾 `priority`（导航是 `u=0, i`，OKLink XHR 是 `u=1, i`，值取决于请求优先级）。
3. 把逐字节对比接入测试门禁；没有通过就不允许把 `header_model="browser"` 设为默认。

### 代码级改造清单

| 文件 / 接口 | 改动 |
|---|---|
| `bindings/python/chrome_client/_python_impl/header_plan.py`（历史原型，现已删除） | `HeaderContext`、`HeaderPlan`、语义 header 集合、自动上下文推断 |
| `bindings/python/chrome_client/_python_impl/header_order.py`（新增） | `BlinkHeaderMap`、`HashString24` / case folding / 容量与探测；按名字集合缓存 |
| `bindings/python/chrome_client/_python_impl/browser_headers.py` | 只保留 capture 数据和值替换；删除 `full_header_order()` 作为默认排序入口 |
| `bindings/python/chrome_client/_python_impl/models.py` | `PreparedRequest.wire_headers()` 改为 `plan.semantic_pairs()` → `order_engine()`；`header_order` 降级为显式调试覆盖 |
| `bindings/python/chrome_client/_python_impl/sessions.py` | `_browser_headers()` 不再把 capture 和 caller 分两段；`_reorder_wire_prefix()` 只保留旧兼容路径 |
| `core/abi/minicronet.h` | 追加 `MN_HEADER_INPUT_PREORDERED` 或 `mn_request_set_ordered_headers()`，升 ABI 版本，保持旧字段兼容 |
| `core/source/request.cc` | preordered 时跳过 `BrowserHeaderSet` 注入，按传入顺序构造 `block`；`Referer` 仍走 `SetReferrer()` |
| `profiles/chrome_<major>/{h1,h2}/plans.json`（新增） | 每个 context / platform / HTTP 版本的 `map_seed`、`map_headers`、`post_map`、`prefix` |
| `tests/header_order/`（新增） | 线级 golden、单头增删、OKLink 14 头、H1/H2、Windows/Linux 矩阵 |

### 排序器伪代码

```text
function order_headers(context, profile, platform, http_version, pairs):
    plan = load_plan(context, profile, platform, http_version)
    map = BlinkHeaderMap()

    # 1. 按 Blink 代码的插入顺序建立浏览器头
    for slot in plan.map_seed:
        map.set(slot.name, resolve(slot.value))

    # 2. 调用方头进入同一张表；同名替换，不追加
    for (name, value) in caller_pairs_in_chrome_insertion_order:
        map.set(name, value)

    # 3. 表迭代顺序就是 net 层 extra_headers 顺序
    block = []
    for (name, value) in map.buckets_in_ascending_index_order():
        block.append((name, value))

    # 4. 可后置字段：Referer 不入 block，交给 Core 的 SetReferrer；
    #    Cookie 由 Core 追加；Accept-Encoding / Accept-Language 放在末尾，
    #    URLRequestHttpJob 的 SetHeaderIfMissing 不会再补一份。
    for name in plan.post_map:
        if name in ("Referer", "Cookie"):
            continue
        if name not in block:
            block.append((name, value_for(name)))

    return block
```

Core 侧仍保留真实 `URLRequestHttpJob` 和 `HttpNetworkTransaction`，所以 `Host`/`Connection`/`Content-Length` 前缀、`Referer` 重加、`Cookie` 追加不需要在 Python 重写；Python 只负责 `extra_headers` 的正确顺序。

### 抓包数据怎么用：编译期输入 + 验收基线，不是运行时模板

抓到的完整 headers 不会被废弃，但也不能在运行时原样重放。它在方案里有三个用途：

1. **生成 plan**：构建期把 capture 拆成 `prefix`、`map_headers`、`post_map` 和值规则，写入 `profiles/.../plans.json`。
2. **提供真实值**：`Accept`、`Sec-Fetch-*`、`sec-ch-ua`、媒体 `Accept-Encoding` 等值直接来自抓包，不靠猜。
3. **做逐字节验收**：运行时生成的最终线序必须和 capture 完全一致；不一致就是回归。

不能直接重放 capture 的原因：

- `Host`、`Content-Length`、`Referer`、`Cookie` 是动态的，必须由 net 层按当前 URL、body、referrer、cookie jar 重新生成；
- 抓包只代表某个固定头名集合的最终顺序；调用方新增一个签名头后，Blink 哈希表顺序会整体变化，固定 capture 顺序不再成立；
- 不同 context、platform、Chrome major、H1/H2 的 capture 不能混用。

所以 capture 是**证据和 golden**，`BlinkHeaderMap` + `HeaderPlan` 才是运行时 generalization。两者缺一不可：只有 capture 无法处理任意新头，只有算法没有 capture 无法证明与真实 Chrome 一致。

### “自动”到底自动在哪一层

开发者不需要传 `Sec-Fetch-*`、`Referer`、`Accept`，也不需要指定 header 顺序。默认流程是：

```python
session.get(url)                 # 自动按 navigation_document 处理
session.request("GET", url)      # 自动按 fetch_cors 处理
session.post(url, json=payload)  # 自动按 fetch_cors_post 处理
session.get(url, stream=True)    # 自动按 media_* 处理（可按响应/请求意图细化）
```

`HeaderContextResolver` 根据调用入口、method、body、stream 和调用方已有 headers 选择 context；`HeaderPlan` 自动补全浏览器默认字段；`BlinkHeaderMap` 自动把调用方新增头插入正确位置。`request_context=` 只作为歧义场景的显式覆盖，例如“用 `Session.get()` 调 JSON API”也可以强制 `fetch_cors`，但不需要手动补任何 header。

如果要求 Python 直接生成包含 `Host`、`Cookie`、`Referer` 的完整 wire 列表，技术上可以做，但不建议作为默认路径：这些字段会被真实 net 层再次改写，且要自己处理重定向、cookie 分区、认证和 H2 伪头。当前分层是“Python 决定语义和 map 顺序，net 决定协议字段”，不是把排序工作交给开发者。

## 六、测试与验收

必须同时有单元测试和线级测试：

1. **单元测试**：`BlinkHeaderMap` 对固定名字集合的迭代顺序，和 Chromium 源码算法一致；用 `{a,b,c}`、14 个 OKLink 头名做 golden。
2. **线级测试**：本地 raw server 记录 request line + 原始 header 行；对每个 context 比较完整序列，不只比较集合或值。
3. **单头增删测试**：每个 context 加一个 `x-probe-N`，再删掉；断言其他头的位置变化与真实 Chrome 一致。这是防止实现退化成“特判已知名字”的关键。
4. **调用方零补头测试**：高层 API 不手动传 `Sec-Fetch-*` / `Referer` / `Accept`，仍能得到该 context 的完整头集和顺序。
5. **H1/H2、Windows/Linux、200/206/403** 矩阵。
6. 保留现有 `header_policy`、`header_order` 兼容测试；但 `header_order` 只作为显式调试覆盖，不再是默认路径。

验收标准：

- 对每个 context，线级 header 序列与真实 Chrome 逐行一致；
- 任意新增/删除一个调用方头名，序列变化与 Chrome 一致；
- 默认 `Session.get()` 与 `Session.request()` 不再发送同一套导航头；
- `header_policy="profile"` 过滤后，剩余头仍保持 Chrome 的相对顺序。

## 七、风险与边界

1. **版本漂移**：`HTTPHeaderMap` 的哈希和容量是 Chromium 内部实现，不是稳定 API。每个 Chrome major 必须独立生成 plan 和跑 golden；不能拿 158 的顺序套 146。
2. **平台混用**：Windows capture 必须配 Windows UA/`sec-ch-ua-platform`；Linux 同理。`platform="auto"` 不能跨平台复用 capture。
3. **H2 顺序**：H2 的 `HttpHeaderBlock`/HPACK 路径与 H1 vector 不同，必须单独抓；不能假设 H1 顺序自动适用于 H2。
4. **Cookie / 认证 / 重定向**：这些字段由 CookieMonster、AuthController、redirect 逻辑后置修改；排序器只负责进入 `extra_headers` 的字段，不能覆盖这些运行时行为。
5. **重复头**：Blink 的 `HTTPHeaderMap` 是 map，同名会合并/替换；项目 `Headers` 支持重复行。排序器必须先定义同名策略，否则顺序对了但行数不对。
6. **禁止头**：`Host`、`Cookie`、`Content-Length`、`Transfer-Encoding`、`Accept-Encoding`、`User-Agent`、`Accept-Language` 等由 Core 拥有；不要让“自动排序”变成绕过现有 `header_policy` 的后门。

## 八、源码位置索引

Chromium `158.0.8127.108`：

- `third_party/blink/renderer/platform/network/http_header_map.h:59-68`
- `third_party/blink/renderer/platform/loader/fetch/url_loader/request_conversion.cc:308-312`
- `net/http/http_request_headers.cc:191-195, 303-310`
- `net/url_request/url_request_http_job.cc:466-494`
- `net/http/http_network_transaction.cc:1449-1497`
- `third_party/blink/renderer/platform/wtf/hash_table.h:670-675, 947-952, 1218-1258`
- `third_party/blink/renderer/platform/wtf/text/case_folding_hash.h`
- `third_party/blink/renderer/platform/wtf/text/string_hasher.h`
- `net/spdy/spdy_session.cc:1078-1120`（H2 `SEND_HEADERS`）

当前项目：

- `bindings/python/chrome_client/_python_impl/sessions.py:592-636`（`_reorder_wire_prefix`）
- `bindings/python/chrome_client/_python_impl/sessions.py:2753-2908`（`prepare_request` / `_browser_headers`）
- `bindings/python/chrome_client/_python_impl/models.py:502-520`（`wire_headers`）
- `core/source/request.cc:288-317`（profile capture + caller `SetHeader`）
- `bindings/python/chrome_client/_python_impl/browser_headers.py:189-315`（`browser_headers` / `full_header_order` / `header_order`）

云端源码检出方式（实际执行）：

```bash
git clone --filter=blob:none --no-checkout --depth 1 \
  --branch 158.0.8127.108 \
  https://github.com/chromium/chromium.git /home/user/chromium-158
cd /home/user/chromium-158
git sparse-checkout init --cone
git sparse-checkout set \
  net/http net/url_request net/spdy \
  services/network/public/cpp services/network/url_loader \
  third_party/blink/renderer/platform/network \
  third_party/blink/renderer/platform/wtf \
  third_party/blink/renderer/platform/loader/fetch \
  third_party/blink/renderer/platform/exported \
  third_party/rapidhash
git checkout
```

## 九、本轮实现状态（2026-12-03）

已落地的是 **Chrome 158 / H1 / Windows 的上下文计划**，不是哈希表模拟器。原因不是跳过源码结论，而是源码结论指出：最终线序依赖 `HTTPHeaderMap` 完整插入集和删除历史，而抓包只能看到最终字段；在无法观测中间集合的情况下复刻哈希，会把“看起来像”当成“逐行一致”。因此计划表直接以真实 158 抓包为 golden，并把“自定义头如何进入内建头之间”变成可测的锚点，而不是调用方排序。

实现内容：

- 最初新增 `bindings/python/chrome_client/_python_impl/header_plan.py`：
  - `NAVIGATION_DOCUMENT` / `NAVIGATION_CLICK` / `IMAGE` / `FETCH_CORS` /
    `FETCH_CORS_POST` / `SIGNED_FETCH` / `MEDIA_VIDEO` / `MEDIA_AUDIO` /
    `FORM_NAVIGATION` 九种上下文；
  - 导航、点击、图片、fetch/XHR、JSON POST、签名、媒体和 OKLink 的字段值与顺序来自
    158 抓包；`navigation_click` 的唯一抓包是 `/hotlink.pdf`（保留
    `Upgrade-Insecure-Requests`，无 `Sec-Fetch-User`）；
  - `form_navigation` 没有 158 表单 POST 抓包，是显式覆盖项，不是 golden，也不参与
    自动推断；不能把它当作“已实测”；
  - OKLink 的 14 个签名头按 H1 原始线序做锚点（`SIGNED_OKLINK_ORDER`），不再统一塞到尾部；
  - 单个未知自定义头放在 `Connection` 后、`sec-ch-ua-platform` 前；这是保守槽位，
    不是 158 抓包锚点——现有 158 证据没有未知自定义头，真实位置需要单独的自定义头抓包，
    不能把该测试通过说成“与 Chrome 逐行一致”；
  - 无调用方显式 `header_order` 时，计划直接给出 `Headers` 的插入顺序，`PreparedRequest.wire_headers()` 不再按 rank 重排。
- `Session.get()` / `request()` / `post(json=...)` / `stream=True` 自动推断上下文；
  文档后缀带 `Referer` 时按 `/hotlink.pdf` 的点击形状推断，无 `Referer` 时仍按顶层导航；
  `request_context=` 只用于歧义覆盖，调用方仍不需要手写 `Sec-Fetch-*`、`Referer`、`Accept` 或排序。
- `Accept-Language` 对带 profile 的会话使用该 profile 的抓包值，交给 Core 在 `Referer` 后补齐；这样图片/JSON 的 `Referer` 位置与抓包一致。`default_headers=False` 不设置该默认值。
- 实施状态（2026-12-19）：Chrome 158 的上下文计划已迁入 Core，ABI 升为 v19。
  Python facade 只传调用方字段与 suppressed_headers，Core 统一完成上下文推断、默认值、
  Origin、Sec-Fetch-*、媒体 Range 和字段顺序；同步、异步及其他绑定共用这份实现。
  显式 extra_fp.header_order 继续走原兼容排序路径。Host、Connection、
  Content-Length、Referer、Cookie 仍由真实 net 层处理。

验收结果（云主机，`chrome_158` + `platform="windows"`，本地 probe 记录原始请求行）：

- 顶层导航：`Host, Connection, sec-ch-ua, sec-ch-ua-mobile, sec-ch-ua-platform, Upgrade-Insecure-Requests, User-Agent, Accept, Sec-Fetch-Site, Sec-Fetch-Mode, Sec-Fetch-User, Sec-Fetch-Dest, Accept-Encoding, Accept-Language`，逐行一致。
- 点击导航（`/hotlink.pdf` 形状）：`Host, Connection, sec-ch-ua, sec-ch-ua-mobile, sec-ch-ua-platform, Upgrade-Insecure-Requests, User-Agent, Accept, Sec-Fetch-Site, Sec-Fetch-Mode, Sec-Fetch-Dest, Referer, Accept-Encoding, Accept-Language`，无 `Sec-Fetch-User`，与抓包一致。
- 图片：`Host, Connection, sec-ch-ua-platform, User-Agent, sec-ch-ua, sec-ch-ua-mobile, Accept, Sec-Fetch-*, Referer, Accept-Encoding, Accept-Language`，逐行一致。
- JSON POST：`Content-Length` 在 `Connection` 后，`Content-Type` 在 `sec-ch-ua` 与 `sec-ch-ua-mobile` 之间，`Origin` 在 `Accept` 后，逐行一致。
- 签名 API：OKLink 14 个自定义头与内建头交错位置逐行一致（`Cookie` 由 Core 追加）。
- 媒体：`Accept-Encoding: identity`、`Sec-Fetch-Dest: video/audio`、`Range: bytes=0-` 正确；带 `Referer` 时 Core 会在 `Accept-Encoding` 之后重加 `Referer`，这是当前 ABI 的唯一顺序偏差，字段值不受影响。

测试：

- `bindings/python/tests/test_header_plan_158.py`：当时 15 个用例，覆盖导航、点击、图片、JSON POST、签名锚点、OKLink、单个自定义头、媒体、上下文推断和显式表单顺序。Core 接管上下文后，保留的 live Core 线路回归继续放在该文件。
- 云端 Python 全量：`697 passed, 9 skipped, 192 subtests passed`（全项目审查新增的流式
  `Content-Length`、per-call `cert=`、per-call 空 profile + `header_policy="profile"`、
  自定义 adapter 传输默认，以及 adapter 子类/异步 adapter/response hook 回归也包含在内）。

仍未覆盖：

- 任意未在锚点表中的自定义头名，仍走“放在 `sec-ch-ua-platform` 前”的保守槽位；它不会再被静默追加到尾部，但不能声称与每个未知头名的 Blink 桶位完全一致。
- H2 导航已有 `profiles/chrome_158/h2/captures.json` golden，H2 签名 API 有 OKLink 实测证据；H2 图片/媒体/JSON/表单尚未逐个抓 `SEND_HEADERS`。`priority` 的值取决于请求优先级，不是头名 plan 能固定的。
- 媒体带 `Referer` 的字段位置受 Core 的 `SetReferrer` 影响，若要逐行一致需要 Core 提供“Referer 后置”的可配置路径。

## 十、H2 如何处理（2026-12-03 补充）

结论：**H2 不需要再复制一套九种上下文表，但必须单独做 H2 golden，不能拿 H1 的 wire capture 代替。**

源码链已经说明原因：

- `net/spdy/spdy_http_utils.cc:199-237` 的 `CreateSpdyHeadersFromHttpRequest` 先按固定顺序插入
  `:method`、`:authority`、`:scheme`、`:path`，然后逐项迭代 `HttpRequestHeaders`，跳过
  `connection`、`proxy-connection`、`transfer-encoding`、`host`，最后在没有显式 `priority` 时
  追加 `priority`。
- `net/spdy/spdy_session.cc:1078-1125` 的 `SpdySession::CreateHeaders` 只把已经排好的
  `quiche::HttpHeaderBlock` 放进 `SpdyHeadersIR` 并序列化；它**不重新排序**。
- 因此 H2 的额外头顺序与 H1 plan 相同，H2 专有的是：四个伪头、字段名全小写、H1 transport
  字段被剔除、`priority` 在最后、`content-length`/`cookie` 仍由 net 层插入。

已经存在的真实 H2 证据：

- `profiles/chrome_158/h2/captures.json`：6 个 158 H2 导航 capture，HEADERS 顺序为
  四个伪头 + `sec-ch-ua` 到 `accept-language` + `priority: u=0, i`。
- `header_evidence/oklink_h2_api_headers.txt`：OKLink 签名 API 的 H2 HEADERS，顺序为
  四个伪头 + H1 `SIGNED_OKLINK_ORDER` + `cookie` + `priority: u=1, i`。

新增测试：

- `bindings/python/tests/test_header_plan_h2_158.py`（后被 Core 运行期 H2 采集测试替代并删除）：读取
  `profiles/chrome_158/h2/captures.json`，断言
  `伪头 + build_plan(navigation_document) + priority` 与真实 HEADERS 逐项相等；
  另断言 Python plan 不携带 `Host`/`Connection`/`Transfer-Encoding`/`Content-Length`，
  这些由 net 层写。
- 云端实测（本地 H2 TLS probe）：导航、图片、媒体、JSON POST 的 HEADERS 字段与顺序均符合
  上述公式；导航与 158 H2 capture 完全一致。

仍需明确的边界：

- H2 `priority` 的**值**由 `RequestPriority` 和 `priority_incremental` 决定，不由头名 plan
  决定。当前默认请求得到 `u=0, i`，而 OKLink 的 XHR capture 是 `u=1, i`；要逐行复现后者，
  需要把请求优先级（包括 incremental）暴露为请求配置，不能靠往 plan 里塞一个固定
  `priority` 头，否则会覆盖所有上下文。
- H2 的图片/媒体/JSON/表单上下文目前只有 H1 的真实 capture；H2 的顺序由共享
  `HttpRequestHeaders` + 固定伪头/priority 公式保证，但没有为每个上下文单独抓 H2
  `SEND_HEADERS`。如果要求“每个上下文都有 H2 独立 golden”，需要按同样的 probe 方法补抓，
  而不是把 H1 数据改名为 H2。
- 媒体带 `Referer` 的偏差在 H2 同样存在：实测 H2 是
  `accept-encoding, accept-language, referer, range`，而真实 Chrome 是
  `referer, accept-encoding, accept-language, range`；这是 Core 的 `SetReferrer` 行为，
  与 H1 共用，不是 H2 block 的排序问题。

## 十一、86–158 的自动选择与证据边界（2026-12-03 补充）

不能把 chrome_158 的 header 表当成所有版本的默认值。真实 capture 给出的导航分组是：

| 协议 | 版本 | 字段形状 |
|---|---|---|
| H1 | 86–89 | 无 `sec-ch-ua`；`Upgrade-Insecure-Requests`、UA、Accept、Sec-Fetch、编码、语言 |
| H1 | 90–92 | 增加 `sec-ch-ua`、`sec-ch-ua-mobile` |
| H1 | 93–158 | 再增加 `sec-ch-ua-platform` |
| H2 | 86–89 / 90–92 / 93–123 | 分别为 H1 三组字段 + 四个伪头，无 `priority` |
| H2 | 124–158 | 同上，但 net 在末尾增加 `priority: u=0, i`（导航） |

这些值不是从 158 反推的：每个 profile 的
`profiles/chrome_<major>/h1/captures.json` 和 `h2/captures.json` 都有自己版本的真实
capture。运行时由 `browser_headers(profile)` 选择该版本的 H1 字段集；H2 的伪头、
小写化、transport 字段剔除和 124+ 的 `priority` 由
`CreateSpdyHeadersFromHttpRequest`/`SpdySession::CreateHeaders` 负责。ABI 和 Core
不需要为“高版本/低版本”增加分支。

新增 `bindings/python/tests/test_profile_header_matrix.py`：

- 遍历 86–158 全部 73 个 profile；
- H1 与每个版本的 `h1/captures.json` 逐项相等；
- H2 与每个版本的 `h2/captures.json` 逐项相等（含 124+ 的 `priority`）；
- 单独钉住 86/90/93 三个字段集边界。

验收：`3 passed, 146 subtests passed`（云端）。

**没有证据的部分不自动编造：**

- 图片、JSON/API、媒体、表单这些上下文，项目里真实的多上下文 capture 只有两份：
  - `header_evidence/chrome158_windows_requests.jsonl`：Chrome 158 Windows，14 个路径，
    覆盖导航、图片、fetch/XHR、JSON POST、签名 fetch、视频/音频、PDF/XLSX/DOCX；
  - `header_evidence/chromium146_linux_run1.jsonl` / `run2.jsonl`：Chromium 146 Linux，
    15 个路径，覆盖导航、图片、fetch/XHR、JSON POST、签名 fetch、视频/音频、PDF/XLSX/DOCX；
    这份记录里没有表单导航。
  其余 86–145、147–157 没有对应上下文的真实 capture。146 的 Linux 值也不能直接套到
  Windows 146 或其它版本：`profiles/chrome_146` 的导航 capture 是 Windows，而
  `chromium146_linux_run*.jsonl` 是 Linux；146 Linux 图片是 `image/heif`，158 是
  `image/jxl`；146 媒体是 `identity;q=1, *;q=0`，158 是 `identity`，字段位置也不同。
  旧 profile 仍走其 navigation capture 的兼容路径；要逐行支持其它版本上下文，需要先用
  对应版本、对应平台的真实二进制抓该上下文的 H1/H2 `SEND_HEADERS`，不能靠版本号或跨平台
  记录推断。146 这份证据可以做 Chromium 146 Linux 的独立上下文 plan，但不能直接接到
  `chrome_146` 这个 Windows profile。
- H2 `priority` 的**值**同样不能按版本号硬编码：它取决于请求的
  `RequestPriority` / `priority_incremental`。当前默认导航是 `u=0, i`，OKLink 签名 XHR
  实测是 `u=1, i`（`priority="medium"`）；这是请求优先级维度，不是 header 字段维度。
- 云端当前只有 Chromium 146 可执行；86–158 的其它版本不能在没有真实二进制和 capture
  的情况下声称已验证。


> 实施状态（2026-12-19）：Chrome 158 上下文计划已迁入 Core，ABI 为 v19；Python 仅传调用方字段、删除意图和兼容的显式 header_order。
