# chrome_client 项目状态

记录时间：2026-12-30。本文覆盖已完成、进行中、已知缺陷和后续计划。数字都来自本机
实测，可用 `tools/` 下的脚本复现。

## MoreProfiles 对照与审计判定修正（2027-01-01）

[抓包对照报告](perf/moreprofiles-audit-20270101.md)记录了 375 个身份版本组合。当前 Linux x86_64
Core 的 334 个可运行组合通过选定的 TCP TLS、H1 和 H2 导航字段对照，298 个组合通过本地 H3
协议互通检查。Chrome 158 首轮 H1 差异来自默认上下文推断，与参考导航语义相同的复测已通过。
运行期矩阵现在区分证据不足、预期拒绝和实际匹配；H3 互通结果不计作逐字段验证。

这轮还审查了同步 WebSocket burst 的有界 native batch receive。八对换序 loopback A/B 中单帧 echo 持平；64-frame push 的 batch arm 中位吞吐低 2.1%、client CPU/frame 高 2.7%，p99 低 3.3 ms，样本范围相交且尾部有离群值。候选已撤回，未改 modern/cp36 API；原始数据与判定见 [WS sync batch review](PERF_WS_SYNC_BATCH_REVIEW_20270101.md)。Async WebSocket 本身已批量 drain；HTTP async Python drain 多数每请求只拿一个 Core 事件，进一步减少唤醒需 Core 侧观测/ABI 设计，本轮没有加高风险改动。

该轮继续消除了同步请求 Core callback 上的空 hook 锁获取：没有 asyncio 通知 hook 时，Rust 先读原子安装标记并直接返回；hook 安装和清理仍由原 mutex 串行化。四线程 set/clear 压力、同步快路径锁竞争和 request callback 单测通过。代理认证判断不再复制合并 session 与 per-request 代理映射；新回归锁定只有 session 代理配置能拥有 session proxy_auth，避免跨 scheme 的 per-request proxy 收到凭据。本机 50,000 次/轮微基准中位数由 3.652 µs 降至 3.562 µs（约 2.5%，区间重叠，不写作稳定吞吐收益）。

后续复核又补了空值与缺失值的区分：缺失的 SETTINGS 不能与另一个缺失值相等通过，实际观察到的空 SETTINGS 则按字段差异失败。单 profile 对齐会先为每条记录生成一次 TLS 投影；本机 500 次 H2 对照由 3.390 s 降到 0.571 s（约 83%）。批量矩阵新增 `--jobs 1..8`，只并行不同 profile，默认 1，并保留请求顺序；H3 限流已知，因此工作流不默认提高并发。

## 0.3.0 并发架构复核（2026-12-30）

复核 `wreq-python`、`cyCronet` 与当前 Core 后，没有采用它们的网络调度器或 TLS profile 实现。
`wreq-python` runtime 依赖 Tokio，与仓库执行器禁令冲突；cyCronet 的流式队列无界，且每请求
创建 executor。可借鉴固定 worker/独立进程基准方法与按字节背压原则。

Core 已支持 `MINICRONET_CORE_SHARDS=1..16`，Engine 创建时轮询固定到一个 IO runner。给
`tools/bench-core-baseline.py` 增加 `--concurrency-only`、`--mode both|sync|async` 与 CPU/load
环境记录后，做了 1/4 Engine × 1/4 shards、每格 768 个唯一 URL、sync 64 / async 128 并发、
三轮换序测试。每个模式在独立进程运行。1 Engine 时 4 shards 的 sync 中位吞吐低 18%，async
持平；4 Engine 时 sync 低 5.6%、async 低 4.2%，且 CPU/request 更高。p99 没有一致变化。
本机桌面负载活跃，这组结果不外推为所有机器都更慢；它不支持调整默认 shard 数，也不支持
宣称 0.3.0 吞吐提升。数据、测试方法和局限见
[`PERF_TEST_AND_LEAK.md`](PERF_TEST_AND_LEAK.md) 与
[`core-shard-load-20261230.json`](perf/core-shard-load-20261230.json)。

0.3.0 设计据此将单 Session 多 network lane 保留为独立原型：先处理 Core 内 cookie/cache/TLS
状态一致性和线程归属，再测试 H2/H3 与逐 profile wire 行为。当前 shard 保持显式部署调参；
H1 默认连接上限不为性能而提高。

用户进一步说明实际问题是目标站对 chrome-client 返回 403/429/验证码，而其测试中 cyCronet 与
wreq-python 没出现相同现象。三者目前没有同目标、同代理/出口 IP、同请求配方、同 cookie/会话、
同并发与节奏的对照。源码可确认它们的身份配置入口不同：chrome-client 默认最新已登记 Chrome
profile（当前 159）且平台默认 Windows；wreq profile/platform 需显式选择，其 Emulation 对象的
构造默认 Chrome 100/macOS，但 Client 不会自动构造该 Emulation；cyCronet 默认声明 chrome_152，
随包 Linux Cronet runtime 标记 144.0.7506.0。以上只是需抓取核验的差异，不能据此断定封禁原因。
403/429/验证码还可能由出口 IP、频率、会话、认证/cookie/CSRF、跳转链和目标策略造成。没有目标
域名、响应 body/headers、代理与请求节奏样本前，不把提高并发、H1 socket cap 或重试当作修复。

## 九平台构建与并发修复（2026-12-28）

九个 Core 目标均已从锁定的 Chromium 检出重建。ABI 保持 v20，导出 36 个符号。
源码指纹、构建参数、尺寸与 54 组产物和内嵌数据对照均通过。版本从根目录
`Cargo.toml` 派生，运行 `python3 tools/version.py` 可查询。

- Python 的 Cookie 编辑、写回和回滚共用 jar 的可重入锁。每个带 `discard` 标记的
  会话 Cookie 只删除一次。Rust 在同一句柄的多次读取间保护字符串视图，存储在
  查询数量后增长时按 Core 返回的所需容量重读。见[并发说明](SYNC_CONCURRENCY.md)。
- WebSocket 取消、失败和关闭时，Core 清理未发送批次的预留字节和已提交但未收到
  完成通知的字节。遇到 `CHANNEL_DELETED` 后不再访问 channel。Rust 的打开或消息
  事件钩子 panic 时，事件流报告 `CallbackPanic`，同时取消底层连接。
  [本地对端测试](../crates/minicronet/tests/websocket_hook_panic.rs)验证了断开行为。
- [H2 本地读回](../bindings/python/tests/test_h2_profile_priority.py)对 260 个可运行
  profile 分别发出同步和异步导航请求，解码 HPACK 后逐条比对六份参考样本。另有
  [三家族采集门禁](CHROMIUM_FAMILY_SUPPORT_PLAN.md)覆盖 195 个 Windows 单元的
  3,510 条连接，121 项变异全部检出。Edge 95–99 仅允许 H1/H2，Edge 105–113
  仅保留证据。此次没有新增 profile。

`tools/review-before-tag.py` 的 31 项检查全部通过。Rust 40 项通过。Python 共 1,017 项，
1,016 项通过，系统解析器对 `.invalid` 返回地址，跳过一项不可达主机测试。
慢消费者隔离的同 Engine 和不同 Engine 探针各成功 20 次。泄漏检查分别覆盖 6 种与
13 种请求形态，均未超过各自阈值。验收文件保存在 `docs/review-<version>/`。

运行环境为 Linux x86_64 和 CPython 3.12.3。两种 abi3 wheel 均在独立环境中安装、加载
并完成本地 HTTP 请求。其余八个平台、实际 Python 3.6–3.8 解释器和全量公网 H3 仍需验证。
[平台矩阵](PLATFORM_SUPPORT.md)列出各目标的构建与运行检查范围。

## 上轮审查边界修正（2026-12-27）

实际 ClientHello 读回发现 Edge 105–113 的每条 H1/H2 参考捕获均重复列出 cipher ID 4866，Core 发出的列表已去重。九个单元继续保留原始证据，但 `runtime_supported=false`，Core 拒绝所有协议的 Engine 创建；Edge 可运行范围收紧为 Windows 95–104、114–159，`available_profiles()` 列出 56 个 Edge ID。Opera 76 H2 的 ALPS 开关改为由捕获的扩展集合推导，保持无 ALPS。

并发审查修复了单个异步 WS connector 跨 loop 返回失效 socket 的问题，并为暂停的 loop 与活跃 loop 之间的配额通知增加独立队列。同一个 connector 绑定首次 await 的 loop，跨 loop 共享 Session 时应各建 connector。配额计数在认领时减少，每个 loop 的通知数不超过可用许可，避免同 loop 全队列惊群。

真实 H2 读回还发现默认请求优先级把早期 profile 的 HEADERS weight 写成 147，而所有
参考捕获都是 256。Core 的命名 profile 默认改为捕获的 HIGHEST，裸传输仍为 LOWEST，
显式调用方 priority 保持覆盖；HTTP Priority 字段的有无仍由 profile 决定。Opera 的
facade hint 从 Core catalog 读取，不再把产品 major 与 Chrome 124 的阈值比较。
独立 TLS/H1/H2 字节读回、变异记录和范围见 `perf/fingerprint-review-20261227.json`；
这不升级为真实官方浏览器 L3 或 H3 活体结论。

最终验证：完整 Python 套件 1,014 项，1 项环境跳过（系统解析器对 `.invalid` 返回地址）；
40 条通用审计全部通过，family 92 项变异全部检出，Python 3.6 artifact audit 与 profile
隔离 probes 通过。九平台 Core 已重建，ABI v20 / 36 符号保持不变，完整 catalog 与
family trust-anchor 数组的 54 个 artifact/payload 对通过。260 个可运行 profile 完成
520 项初始 TLS 对比（每项两个新 Engine）、260 项 H1 头块和 260 项真实 H2 帧/解码头块
对比，均无差异；27 项被关闭的 Edge 协议组合均在 TCP 前拒绝。汇总与未执行范围见
[`workspace-review-20261227.json`](perf/workspace-review-20261227.json)。WS/WSS 的三轮
本机相邻对照见 [`PERF_TEST_AND_LEAK.md`](PERF_TEST_AND_LEAK.md)，不承诺公网或其它平台吞吐。

## AsyncSession 跨事件循环许可修复（2026-12-27）

复查时发现 `_SessionGate` 在一个等待者所属 loop 关闭、且已排队的
`call_soon_threadsafe` 回调未执行时，会先移除等待项并遗失许可。此后同一
`AsyncSession` 的其他 loop 请求可能永久等待。现在唤醒只表示重新检查，配额仍留在
共享计数中，由恢复的等待者在锁内认领；关闭或取消的队首不会减少配额。

回归位于 `test_concurrency_stress.py::SessionGateTests`。关闭 loop 用例使用真实 asyncio
loop 和真实 Future，先排入尚未执行的线程安全回调，再关闭 loop 并验证新 loop 可以取得
仍保留的许可；queued / in-transit / 已通知后的取消竞争也有覆盖。该修复只改 Python
facade，不改 ABI、Core 或公开参数。进一步把状态变更和唤醒排程放在同一锁区，减少竞争
路径的一次释放/重取锁。以下是本节初版、审查修复之前的历史测量：单 loop 强竞争微基准中位用时
由 2,465.992 ms 降至 1,845.416 ms（低 25.17%），不作为网络吞吐结论。验证：并发压力
专项 11 项通过；真实 loop 关闭回归从独立线程排入待执行唤醒后重复 100 次均通过。完整
Python 套件 1,000 项全部通过，本次 `.invalid` 解析失败测试没有因环境跳过。

后续审查版将通知队列按 loop 分组，补齐停止/重启 loop 与取消连接发起者的回归。当前
`tools/bench-session-gate.py` 独立冻结两条历史基线；128 worker/容量 8 的六轮相邻对照中，
reviewed gate 对历史 combined-lock 用时低 13.465%，512 worker 短循环低 14.489%；
1,382,400 次计时 acquire 的峰值占用均未超过 8，结尾无剩余等待者或丢失许可。
测量见 `perf/session-gate-review-20261227.json`，仍只描述单 loop gate，不代表网络吞吐。

12 月 26 日的普通 HTTP/单消息 WS 对照没有确认稳定吞吐变化；64 帧 push 压力的 WS 接收
批处理有显著收益。样本、换序差异及适用边界见
[`PERF_TEST_AND_LEAK.md`](PERF_TEST_AND_LEAK.md) 与
[`concurrent-io-20261226.json`](perf/concurrent-io-20261226.json)。

## HTTP 与 WebSocket 并发复测（2026-12-25，基线 `4afbcf9`）

- HTTP 关闭自动跳转时保留最终响应的 Core 元数据。按请求指定的 `default_encoding`
  不再被会话值覆盖。流式响应在正常读完时才记录缓存大小提示。Cookie 初始化写完后才发布
  标记，淘汰的 Engine 无需等待调用 `stats()` 即可释放。空 Cookie 容器按需创建。
- 两套 Python 扩展在上传和发送二进制帧时减少一次中间复制。同步 WS 限时接收在 Rust
  等待，异步 WS 只在缺事件时创建接收等待对象。超时或取消时保留已读分片，握手子协议
  不占异步接收队列预算。Core、C ABI v20、36 个导出符号和 profile 均保持不变。
- 本地六轮交替对照中，64 并发同步和异步 POST 的吞吐中位数分别提高 3.8% 和 5.1%。
  同步 WS 每条回显 CPU 降低 29.3%，异步 WS 增加 0.5%。GET 和 WS 吞吐差异较小。
  [复现及限制](PERF_TEST_AND_LEAK.md)和[原始样本](perf/concurrent-io-20261225.json)
  同时记录了响应存活分配、六种泄漏探针及慢消费者隔离。

Python 新增 19 项回归，完整套件 967 项，966 通过。解析器对 `.invalid` 返回地址，
跳过 `test_unreachable_host_is_a_connection_error`。Rust workspace 33 项通过。
cp36-abi3 扩展在 CPython 3.12.3 上另跑 144 项通过。两套扩展的发行构建、ABI、分层、
产物尺寸、Chrome 158 源码与抓包、74 个 profile 独立证据、Core probes 均已在本机验证。
下列各轮测试数量和当时的网络失败按原始记录保留。

## 并发复查修复（2026-12-25）

本轮以 `529602a` 为基线，四条新增回归在修复前全部失败，覆盖三个缺陷：

- family catalog 在索引和平台身份就绪前就发布“已加载”标记，并发首次查询会误报
  profile 不存在；平台查询失败还会留下不能正确重试的状态。现在先在局部构造完整
  `(catalog, index, auto_platform)`，再一次发布；读取路径不增加锁。
- 静态请求头缓存分别写入 signature 与 key；会话头修改完成后，两个并发请求仍可能
  配对到旧 key、发出旧头。现在用一个 tuple 同时发布标记与 key。
- 原生批量唤醒遇到一个 Python 回调抛错就停止，剩余回调被丢弃，但其通知标记仍是
  已调度。现在先完成同批全部通知，再向事件循环返回首个异常，保留错误可见性。

回归位置：`test_family_catalog.py`、`test_perf_binding_layer.HeaderCacheTests` 与
`test_native_batch_wakeup.py`。本轮没有修改 Core、C ABI 或协议参数。

验证：现代原生扩展 release 重建；完整 Python 套件 928 项通过（235.262 秒）；四条新增
回归连续重复 25 轮、共 100 次通过。Rust workspace 的 fmt/check/clippy/test、cp36 clippy
及 artifact audit、ownership、双扩展 surface、session parity、冻结头、discard fingerprint、
compat surface、stub、typing、doctest、family catalog、binding size 与 README 审计均通过。

## Brave Windows 接入（2026-12-25）

已登记 `brave_97`–`brave_159` 共 63 个 capture-derived 单元，编号使用 Chromium major。
`brave_121` 的 H1/H2 保留原始抓包，H3 使用补充文件的六条完整样本，输入与逐协议
SHA-256 记录在对应 `meta.json`。全部 family 共 128 个单元、2,304 条有效观测。

语言权重行为由 Core 实现，保持同 Engine / 目标站点稳定；覆盖调用方语言头和会话语言设置，
不增加无界站点缓存。范围与未观察字段见 `BRAVE_ACCEPT_LANGUAGE.md`。

验证：完整 Python 套件 941 项通过（268.467 秒），包含 121 的请求头/兼容性专项 66 项
通过；family gate 的 46 项变异全部拒绝。Rust workspace fmt/check/clippy/test、cp36
clippy/artifact、binding size 及 26 项静态/行为审计通过。Chrome 158 的源码门禁尝试访问
上游 QUICHE 时连接被拒绝，三次重试后失败；本轮不把该网络失败记为通过。
九个平台 Core 已重建，各平台审计、源码指纹、完整 family catalog payload、构建输入/参数
快照与尺寸门禁通过；三平台超限产物变异和 family/Chrome payload 破坏均被拒绝。
profile probes 通过功能边界、Chrome 86–159 隔离和真实 cache/cookie/Alt-Svc/TLS session/连接池隔离。

## 并发、指纹与 WS/WSS 复审（2026-12-25，`4afbcf9`）

该轮复审修复了五类问题。

- **发送队列上限**：WebSocket 的比较和累加不原子；排空通知还会错误释放尚未投递的 Send
  任务。Core 改用 CAS 预留容量，网络序列只释放已经提交给 Chromium 的字节；默认不设
  上限的路径继续不记账。实际使用的队列类由 profile feature probe 验证延迟提交、恢复和八线程竞争。
- **关闭失败后失联**：无效关闭码被 Core 拒绝后，异步 WS/WSS 仍打开却丢失接收通知。
  facade 和现代/cp36 原生扩展现在都在 Core 接受关闭后才清理回调。
- **逐请求语言串用**：默认 Chrome 会话切换 Brave/Edge 时，自动语言值误当显式覆盖。
  语言值与来源作为完整快照发布、纳入缓存键；自动值随有效 profile 解析，显式赋值保留覆盖语义。
- **重定向语言**：Brave 的自动语言权重现在随目标站点更新；显式调用方值继续保留。
  当前实现的作用域仍是请求目标站点，不引入浏览器顶层页面上下文。
- **H3 证据漏检**：六条都缺 SETTINGS 或一起改成 Core 无法表达的 QPACK 容量也能通过
  旧稳定性比较。门禁现在同时检查字段存在、一致及可表达性，新增六项变异全部拒绝。

验证：最终完整 Python 套件共 948 项，947 通过、1 项环境跳过（系统解析器对 `.invalid`
域名返回地址，`LifecycleTests.test_unreachable_host_is_a_connection_error` 的既有条件）；
耗时 260.478 秒。语言/缓存专项 75 项及显式赋值缓存回归通过；现代与 cp36 分别验证 WS/WSS
无效关闭后继续收发、并发握手和 UA 隔离。52 项 family 变异、Rust workspace fmt/check/clippy/test、
cp36 clippy/artifact、binding size 及 27 项静态/行为审计通过。

九个平台 Core 已按本轮源码重建；平台审计、完整 catalog payload、源码指纹、构建输入/参数
快照、尺寸及其变异检查通过。Profile probes 的发送队列、功能边界、Chrome profile 隔离、
真实 cache/cookie/Alt-Svc/TLS session/连接池隔离通过。Chrome 158 的第 1/2 级门禁本轮重跑
通过，前节记录的 QUICHE 网络失败未在此次重现。本轮没有改变 ABI 或扩大 family 的证据等级。

## 项目定位

用 Chromium 网络栈实现的 HTTP/WebSocket 客户端，提供 requests / curl-cffi 风格的
Python API。Chrome profile 与既有证据对应；Edge Windows 保留 95–159 的 65 个 capture-only 证据单元，
其中 105–113 仅保留证据并拒绝所有协议，可运行范围为 95–104、114–159，共 56 个 ID。Brave Windows 登记 Chromium 97–159 全部 63 个单元，
121 使用补充文件的六条完整 H3 样本；Opera Windows 登记产品 major 76–142 共 67 个单元。
Opera H3 仅 86–135 可用，136–142 的 trust-anchor payload 未观察到。三个家族均不声称真实浏览器二进制对照。

Brave 的产品 `1.x` 版本与 Chromium major 分开存储。Accept-Language 的权重按历史源码
作为有限域随机字段校验，Core 在 Engine / 目标站点作用域内保持稳定；具体边界见
`docs/BRAVE_ACCEPT_LANGUAGE.md`。运行实现未复现浏览器子资源顶层站点、Shields 设置或站点例外。

分层：`libminicronet`（Chromium C++，唯一协议实现）→ C ABI v20（36 个导出符号）→
`minicronet-sys`（手写 FFI 声明）→ `minicronet`（Rust 安全层）→ 各语言薄绑定。

- Chromium revision：`58bcc148f76b8975bbe59f1a6012d4ae409d62a9`（Chrome 156.0.8078.31 stable）
- Python 发布版本与 crate 版本同号（不再有四段版本号映射）；具体版本号只在根
  `Cargo.toml` 的 `workspace.package.version` 里，本文件不再复述，以免再次漂移
- Chrome profile：`chrome_86` — `chrome_159`，74 个（Linux 平台身份另见 `profiles/linux/identity.json`，74 行）

## 已完成

### chrome_159 登记：两级证据通过，第 1 级如实记为不可得（2026-12-09）

**结论：chrome_159 已登记并可用**，`impersonate="chrome_159"` 现在能选到它，
九个平台产物按 74 个 profile 重建。第 1 级（该版本自己 tag 的源码）在这台机器上取不到，
条目里按 `evidence.source_basis` 如实记录它是从 `chrome_158` 继承的、以及为什么——
没有伪造任何一份源码哈希。

#### 三级证据的实测状态

| 级别 | 结果 | 证据 |
| --- | --- | --- |
| 1 源码 | **不可得** | `chromium.googlesource.com` / `boring ssl` / `quiche` 全部 connection refused（DNS 可解析）。条目里 `chromium_tag`/`chromium_commit`/两个 revision 置空，`evidence.source_basis` 写明继承自 `chrome_158`、复核位置与原因；`source_files` 是空字典而不是抄来的哈希 |
| 2 抓包 | **PASS** | `audit-profile-addition.py --profile chrome_159 --levels 2`：h1/h2/h3 各 6 条，稳定字段一致；h3 记 `stochastic_unavailable: [source_connection_id]`（端点不再报告）；trust anchors 28/28 与表一致 |
| 3 产物 | **PASS** | `--levels 3`：真实产物连 `tls.peet.ws`，6 条活连接逐字段与抓包一致（含 `user_agent_version: 159.0.0.0`） |

#### 登记时发现并修掉的一个 Core 缺陷

`core/source/minicronet.cc` 的 `kLastProfileMajor` 是手写字面量 `158`。表长到 159 之后它没有跟着变，
`HistoricalUserAgent` 于是对 159 返回空串，回落到本构建 Chromium 的版本——**实测线上发出
`Chrome/156.0.0.0`，而抓包说 `159.0.0.0`**，是第 3 级把它抓出来的。现在这个常量由表派生：
`kFirstProfileMajor + std::size(minicronet::kBrowserHeaderSets) - 1`，这类漂移不再可能。

顺带修掉三个“读不懂抓包格式就报线上不对”的读数缺陷（159 这一代端点把扩展改成解析后返回）：

- `verify-wire-capture.py`：ECH 只认 `data`，解析形状（config_id/enc/payload_length）被读成 `None`；
- `audit-profile-addition.py` 的 `_stochastic_view`：`quic.scid` 端点已不再报告，缺字段被读成“恒定 → 种子被固定”；
- 同文件的 trust anchors：只认 `data`，解析后的点分形式（`44947.2.1` = base-128 varint）被读成 0 个锚。

#### 这次为什么可以登记（与 §9 的关系）

§9 要求三级齐全；本轮的第 1 级不是“跳过”而是“取不到”，因此条目把这一级所需字段留空并写明继承关系，
而不是把 `chrome_158` 的源码哈希填进去冒充 159。第 2、3 级都是真跑出来的：抓包来自真实 Chrome 159 的
6×3 条连接，产物来自本轮重建的九个平台，活连接逐字段比对通过。

#### 产物与门禁

| target | 字节 | target | 字节 |
| --- | --- | --- | --- |
| linux-x86_64 | 8,666,672 | windows-x86_64 | 9,634,816 |
| linux-x86 | 8,269,576 | windows-x86 | 7,670,272 |
| linux-armv7 | 6,254,888 | windows-arm64 | 8,330,752 |
| linux-arm64 | 8,313,696 | macos-x86_64 | 8,144,328 |
| | | macos-arm64 | 7,477,008 |

全部 profile 门禁改为 74 个版本并通过（`audit-client-hints`、`audit-header-table-parity`（74/74）、
`audit-padding-rule`（148 对）、`audit-h2-framing`（444 条抓包）、`audit-tls-version-range`、
`audit-h1-alps-absence`、`audit-h3-profile-support`），Core 侧 `audit-core-*` 全套与
`record-core-build-args --check` 全绿，Python 788 条用例 OK。

客户端表也同步了：`client_hints` 的 159 块是抓包原文（12 个字段、顺序与 158 相同，只有 `sec-ch-ua` 与
`User-Agent` 的值不同——159 的品牌串变成 `"Google Chrome";v="159", "Not/A)Brand";v="8", "Chromium";v="159"`）。

### 审查轮（2026-12-09）：缺陷、死代码、并发开销与两个 wheel 的体积

本轮只读审查了 Rust 安全层、两个原生扩展与 14 个 facade 模块，改动集中在三处：
真实缺陷、可量化的每请求/每次唤醒开销、以及**发布出去的两个 cdylib**。

**Core 源码一行未动**：`core/source/` 任一行改动都会让
`tools/audit-core-source-fingerprint.py` 对九个产物全红（实测：加一行注释即 5 个平台报
“built from different sources”），所以改 Core 的前提是九个平台都能重建。本轮把这条前提
补齐并实测通过：九个 target 的交叉工具链都在本机（`third_party/llvm-build` 的 clang/lld、
`$CHROMIUM_TOOLCHAIN/xwin-winsysroot`、`$CHROMIUM_TOOLCHAIN/toolchains/osxcross-target` 的
MacOSX26.5.sdk），缺的只是宿主机上的 `pkg-config` 与 `ripgrep`（`//build/config/linux/nss`
与 Core 脚本的 Android/Java/JNI 泄漏检查各需要一个）。补齐后 `tools/build-core-<target>.sh`
九个全部重建成功，产物与 `core/binaries/` 里提交的那份 **sha256 逐字节相同**（见下节），
即构建是可复现的。Core 侧体积与死代码仍然没动，理由不是「建不出来」，而是
`docs/CORE_BINARY_SIZE_PLAN.md` 第八节里剩下的候选都是有代价的取舍（HSTS 预载、`safe_libcxx`、
PartitionAlloc、DT_RELR 的 glibc 2.36 下限），而编译命令已经是
`-Oz + ThinLTO + --icf=all + --gc-sections + -fno-unwind-tables`。

九平台重建记录（本轮实测，`JOBS=4`，增量构建）：

| target | 重建耗时 | 产物字节 | 与提交的产物比对 |
| --- | --- | --- | --- |
| linux-x86_64 | 75 s | 8,666,672 | sha256 相同 |
| linux-x86 | 26 s | 8,269,008 | 相同 |
| linux-armv7 | 40 s | 6,254,184 | 相同 |
| linux-arm64 | 67 s | 8,312,416 | 相同 |
| windows-x86_64 | 30 s | 9,634,304 | 相同 |
| windows-x86 | 43 s | 7,669,760 | 相同 |
| windows-arm64 | 52 s | 8,330,240 | 相同 |
| macos-x86_64 | 36 s | 8,144,328 | 相同 |
| macos-arm64 | 38 s | 7,477,008 | 相同 |

（此前本文写过“本机只有 linux-x86_64 能重建”，那是错的：错在把 `ninja -n` 输出里的
“Regenerating ninja files” 当成失败，根本没试过装 `pkg-config`。这条更正与
`docs/PERF_AUDIT_0.2.20.md` §3.3.2 记的是同一类错误。）

#### 缺陷

| 缺陷 | 证据 | 修复 |
| --- | --- | --- |
| 响应里被 Core 拒绝的 `Set-Cookie` 把已成功的 200 变成 `InvalidURL: InvalidArgument` | 本地 server 发 `Set-Cookie: a=1; SameSite=None; Path=/`（http 上缺 Secure），`get()` 两次都抛，响应头与 body 都拿不到 | 吸收期内的拒绝只丢该条 cookie（并从 jar 精确删除），响应照常完成；吸收期外调用方赋值仍抛（`COMPATIBILITY_BOUNDARY.md` 新增分档表） |
| ABI-16 批唤醒表 `entries` 随“未走到终态就被丢弃的请求”无界增长 | 50 次 `request + attach_async` 后 `del + gc.collect()`，weakref 存活 **50** 个；环穿过 Rust，Python GC 扫不到 | `PyRequest` 加 `impl Drop` 做与 `finish()` 等价的清理，同一脚本 **retained: 0** |
| `PyResponse.content` 恒为 `b""`（两个 crate），公开属性说谎 | 直接调 native：`content == b""`，`read_body() == b"hello-body-1234"` | 两个 crate 对称删除该 getter 与 `body` 字段 |
| `RequestsCookieJar.set()` 先退休旧值再写穿，写穿被拒不回滚 → 旧 cookie 永久消失 | 假 sink 复现：`[('a','1')]` → 拒绝后 `[]` | 写穿失败时把被退休条目放回 jar 与 store（变异验证：换回旧实现后新测试真红） |
| cp36 的 response 事件不带 `reason_phrase`/`header_fields`，每个异步响应在 Python 里再解析一遍头块 | 两个 crate 源码逐行对照 | python36 补齐该事件的第 5/6 位，与 modern 逐字段相同 |
| `cookie_same_site_name` 两个 crate 词表不同（`none`/`` vs `no_restriction`/`unspecified`） | 两 crate 的 `fn cookie_same_site_name` 对读 | python36 统一为 `none`/`""`，与 facade 文档一致 |
| cp36 的 `read_body` 返回 `list[int]`（pyo3 0.15 对 `Vec<u8>` 的行为），modern 返回 `bytes` | 同一脚本加载两个 `.so`：一个 `list`、一个 `bytes` | python36 改为构造 `PyBytes`，两者现在都返回 `bytes` |

#### 并发与每请求开销（都是实测，不是估计）

| 项 | 改前 | 改后 |
| --- | --- | --- |
| `AsyncSession` 的 `cookies=` 请求在事件循环上同步建 Chromium 上下文（32 并发、ticker 1 ms 的最大停摆） | 212.3 ms | 11.5 ms（与 `discard` 走同一条 `run_in_executor`） |
| `EngineCache.get` 持锁跨越 `EngineConfig.build()`（构建窗口内完成的命中次数 / 命中 p50） | 8 次 / 4.647 ms | 89 次 / 0.040 ms |
| `verify=<CA 路径>` 每请求重读整个 PEM（20 请求的 `_read_ca_bundle` 次数） | 20 | 1（按 `(mtime_ns, size)` 记忆） |
| 每响应 20 条 `Set-Cookie` 的 `_store_slot`/`_effective_proxy` 调用数 | 800 / 840 | 40 / 80 |
| 默认 `header_policy` 下每请求 `PreparedRequest.copy()` 次数 | 10（每次都复制） | 0（只有策略真的删了头才复制；带 `Connection` 头时仍复制） |

#### 死代码（全部先 grep 证明零调用，再删）

`BaseSession._engine_cookies_set/_delete/_clear`、四个零调用 pymethod（`PyWebSocket.poll_event`、
`PyRequest.resume_read`/`wait_redirect`/`poll_event`）、`Engine::raw_handle`、`Request::raw_handle`、
`CoreCapabilities::quic_proxy`、`browser_headers.PLATFORM_HEADERS`/`ZSTD_FIRST_MAJOR`、
`_MultipartBody.addpart/close/__len__`（且 `parts=` 形参不可达）、两个 `__ne__` 的 `NotImplemented` 分支、
两个未使用 import、三处重复字面量（`FORM_ACCEPT` 与 8 元素音频后缀元组）、
`NAVIGATION_DOCUMENT_ORDER` 改为从抓包表派生（此前是第二份拷贝）。

#### 两个 wheel 的体积

maturin 用 `--release` 构建，此前吃的是 cargo 默认档（带符号表、16 个 codegen unit、无跨 crate 内联）。

| 产物 | 改前 | 改后 | 变化 |
| --- | --- | --- | --- |
| `libchrome_client_native.so`（cp39 轮子） | 1,036,760 | 536,448 | **−48.3%** |
| `libchrome_client_native36.so`（cp36 轮子） | 995,288 | 504,640 | **−49.3%** |

两个 manifest 的 `[profile.release]` 现在是 `opt-level = "z"`、`lto = "fat"`、`codegen-units = 1`、
`strip = "symbols"`。`z` 档不是拿吞吐换的：本地 4 MiB 流式循环 210–370 MiB/s，默认档 191–242 MiB/s，
两者在噪声内；改后扩展少掉的十几万行级 ARM/SSE 分派代码本来就不在本项目的主路径上。

同一个机制现在覆盖**所有 cargo 产物**，不只是两个 cdylib。两个 workspace 根（仓库根与
`bindings/python36`）都带这份 profile，所以 `crates/minicronet` 下的四个 example 二进制一起变小
（它们不是发布物，但同样是 cargo 产物，同样是 39% 的回归）：

| 产物 | 默认档 | 现在 | 变化 |
| --- | --- | --- | --- |
| `examples/request_smoke` | 589,024 | 360,248 | −38.8% |
| `examples/websocket_smoke` | 516,856 | 320,608 | −38.0% |
| `examples/websocket_churn` | 512,088 | 316,768 | −38.2% |
| `examples/fingerprint_probe` | 519,168 | 319,080 | −38.5% |

`tools/audit-binding-size.py` 因此改成**遍历发现**而不是点名：它走遍仓库里每个
`Cargo.toml`，向上找带 `[workspace]` 的根，要求该根的 `[profile.release]` 满足
`opt-level ∈ {s,z}`、`lto ∈ {fat,thin,true}`、`codegen-units = 1`、`strip` 已设；再对
两个 cdylib 与四个 example 逐个核对「已录制基线 × 1.02」的上限。新增一个 crate 若没被这份
profile 覆盖，门禁直接红——不需要有人记得把它加进名单。Core 侧对应的三件事（`-Oz`、ThinLTO/ICF、
strip）本来就在 `core/build-args/` 与 `tools/build-core-*.sh` 里，本轮九个平台重建后仍然逐字节相同。

#### 新增/扩展的门禁（都做了变异测试）

- `tools/audit-header-table-parity.py`（新）：绑定层 73 个 profile 头表 vs Core `kBrowserHeaderSet_0..72`，
  逐字段、逐顺序比对。三向变异（Core 值、绑定值、顺序对调）全部非零退出。
- `tools/audit-binding-size.py`（新）：钉住两个 manifest 的体积档与产物上限（Core 那套 2% 规则）。
  三向变异（删 `[profile.release]`、`codegen-units=16`、产物超限）全部非零退出。
- `tools/audit-layer-ownership.py`（扩）：新增 5 个此前看不见的表模式（`REASONS`、`LATEST_CHROME`、
  `OLDEST_CHROME`、`PRIORITY_HEADER_MIN_CHROME`、`CAPTURED_HEADERS`），站点 9 → 14，全部按 §1.1
  登记 Core 缺口与复核位置；变异测试证明新表会红、陈旧条目也会红。

#### 验收

- `python3 -m unittest discover -s bindings/python/tests`：**788 条 OK**（原 760 条，新增 28 条回归）；
- `tools/leak-probe.py`：六种形态全 flat（`6/6 shapes flat`，最大 +1 fd / +1 MiB）；
- 全部静态门禁绿（含 `audit-abi.sh`、`audit-abi-layout.py`、`audit-binding-surface.py`、
  `audit-python36-artifact.py`、`audit-frozen-headers.py`、`mutation-fingerprint-gates.sh`、
  `audit-core-*` 全套、`record-core-build-args.py --check`）；
- `cargo fmt`/`clippy`/`test`（workspace 与 python36 各自 `--locked`）全绿。

#### 仍未做（明确记录，不留成“看起来做了”）

- Core 侧体积/死代码：见本节开头。八平台没有本机工具链，改了就无法重建与验证。
- ABI 没有把单个能力位、profile 范围、每-profile 的 `send_priority_header` 送出来的 getter，
  所以这三类常量仍是绑定层的第二份字面量；`tools/audit-layer-ownership.py` 的 KNOWN 记着缺口与复核位置。
- ABI 契约「一次批里同一 token 至多出现一次」在 Rust 侧没有去重断言（Core 若有违约，同一个 `notify` 会被调两次；
  当前幂等，未记为缺陷）。
- 会话级 cookie 锁仍跨越一次可能发生的上下文构建（缓存锁已不再被它串行化，但锁本身还在）——
  缺一个能确定性复现“sink 内触发 build”的用例，所以没有据此改锁结构。

### 发布轮：九平台按新版本号重建 + 修掉探针里一条不可能成立的条件

**Core 源码只改了一处**：`core/source/profile_state_isolation_probe.cc`。

上游 `446cb39` 新增的 `profile_state_isolation_probe` 断言「`/alt-svc-expired` 之后 Alt-Svc 条目应被清除」，
而 fixture 用 `ma=0` 表达这件事。**Chromium 解析不了 `ma=0`**：

- `spdy_alt_svc_wire_format.cc:36` 的 `ParsePositiveIntegerImpl` 结尾是 `return (c == end && *value > 0)`，0 直接判非法；
- 整条头解析因此失败，`http_stream_factory.cc:143-146` 提前 `return`，`SetAlternativeServices` **从未被调用**；
- 全仓库 `grep ClearAlternativeService net/` 只有两个单测命中，**没有生产路径**把 `ma=0` 解释成删除。

所以那条断言在自己描述的场景里不可能通过：实测 6 个独立 harness 全部 `exit 14`。
修法是让 fixture 表达解析器能表达的最短生命周期——`ma=1`——并由探针等过 1.2 s 再断言过期。
改后 6 个 harness 全部 `exit 0`，`tools/audit-profile-probes.sh` 整体通过
（`real cache, cookie, Alt-Svc expiry, TLS session and pool isolation passed`）。

九个平台产物按新版本号重建并安装，ABI 仍 17 / 35 符号。
### 发布轮（自上次 tag 以来的累积）：Chrome 158 请求头上下文计划 + 审查修复

这一节的十个提交是在两个 tag 之间累积的，本次打包发布。**九个平台产物已按新版本号重建**，
`audit-core-source-fingerprint.py` / `audit-abi-layout.py` / `audit-core-binaries.sh` 全绿。

| 主题 | 内容 | 主要文件 |
| --- | --- | --- |
| Chrome 158 请求头上下文计划 | 新增 `header_plan.py`：按调用上下文（导航 / 子资源 / fetch）决定 `Sec-Fetch-*`、`sec-ch-ua` 与顺序，并作为默认 profile 的策略来源 | `_python_impl/header_plan.py`(+565)、`docs/HEADER_ORDERING_PLAN.md`(+588)、`test_header_plan_158.py`、`test_header_plan_h2_158.py`、`test_profile_header_matrix.py` |
| per-call 空 profile | `get(url, impersonate="")` 曾回退到 session profile；现在按 `is not None` 读取，空串走 `normalize_impersonate` 得 `None`，策略层拒绝 | `sessions.py`、`test_per_call_impersonate.py`、`COMPATIBILITY_BOUNDARY.md` |
| 自定义 adapter 语义 | `Session`/`AsyncSession` 共用 `_uses_core_adapter()` / `_adapter_send_options()` / `_finish_response()`：异步也走 adapter、跑 hooks 与 `raise_for_status`、补齐 session 传输默认、持久化 adapter 响应的 cookie | `sessions.py`、`adapters.py`、`test_compat.py` |
| Digest 并发与预授权 | 预授权范围内的并发请求共用 challenge 结果；`.netrc` 未命中也有缓存（只缓存展开、不缓存 stat） | `auth.py`(+156)、`utils.py`、`test_digest_auth.py`(+435)、`test_netrc_cache.py` |
| ABI 头注释清理 | `core/abi/minicronet.h` 删掉 39 行**空注释行**（`git diff -w` 为空），不改任何结构体、符号或版本 | `core/abi/minicronet.h` |

测试：本机 `unittest discover` **706 条通过 / 2 跳过**（172.3 s）。云端记录为 `697 passed, 9 skipped, 192 subtests`，两者差异来自本机跳过的 2 条。


### 审查修复（2026-12-05）：Cookie 与异步流缓冲

三处行为与文档/承诺不一致，均已修复并有回归：

- **`discard_cookies=True` 的 `response.cookies` 为空。** `_absorb_cookies()`
  在 discard 分支直接返回，响应自己设置的 `Set-Cookie` 也没有进入 per-response
  jar。现在 discard 仍不碰 session jar/store，但会把 final 和 history 的
  `Set-Cookie` 吸收进 `response.cookies`；同步和异步各一条测试。
- **request-scoped 响应的新 Cookie 从 jar 回滚了，却仍留在引擎 store。**
  `session.cookies` 是 store 的视图，原实现用 `cookielib.CookieJar.clear`
  只删了 jar；实测无 Cookie 的后续请求仍发出 `scoped_A=1`。同一名字换
  `Path=/other` 也会泄漏，因为旧逻辑只按 name 判断“新名字”。现在按
  `(domain, path, name)` 快照，只回滚新 scope，并通过
  `RequestsCookieJar.clear()` 删除写回 store；同一 scope 的更新仍保留。
  `test_cookie_isolation.py` 新增两条测试（新名字、同名新路径），另将原有
  并发测试加强为检查后续请求的 wire Cookie。
- **异步流 Python 缓冲峰值可达水位 2.00 倍。** 原实现一次
  `poll_events(ASYNC_POLL_BATCH=64)` 可以把 64 个 chunk 全部塞进 deque；实测
  1 MiB 水位、64 KiB chunk 时 `python_peak=2,097,152`。现在离水位不足一个
  batch 时按 `STREAM_POLL_CHUNK_BUDGET=64 KiB` 收窄 poll，并显式重排剩余事件；
  同一 fixture 实测 `python_peak=1,179,648`（1.125x），`test_stream_buffer_stats`
  新增上界断言，旧实现会红。

`test_cookie_isolation.py` 由 2 条增至 6 条，均通过。修复后的全量（2026-12-05
当时）：`737 tests, OK (skipped=1)`，182.371 s（2 vCPU / 3.9 GiB）；
新增 4 条测试均包含在该数内。12-06 的 WS/WSS 本地 echo 随后把 skip 降为 0，见下节。

### 测试基础设施（2026-12-05）：profile state HTTP/HTTPS harness

`core/source/profile_state_isolation_probe.cc` 需要 `/cache`、`/etag`、`/cookie-redirect`、
`/connection/*`、`/tls-close/*`、`/alt-svc*` 的固定响应，但仓库里一直没有这个服务器。
新增 `tools/profile_state_harness.py`：本地自签证书、HTTP + HTTPS 双服务、固定响应体、
TLS 1.2 session ticket 与 Alt-Svc 头；`--self-test` 在云主机 3.12.11 连续 3 次通过。
`tools/audit-profile-probes.sh` 未设置 `HTTP_BASE`/`HTTPS_BASE` 时自动启动 harness，
就绪后把两个 base 传给 probe；外部 fixture 仍可显式指定。

本机 Chromium 树只有 137 MiB 的稀疏源码，缺 `buildtools/linux64/gn` 与
`third_party/ninja/ninja`，所以本轮只验证 harness 自身，**没有构建或运行
`profile_state_isolation_probe`**。该 probe 的 cache/cookie/connection/TLS 隔离仍是
未执行状态，不能记成通过；有完整 Chromium 树的机器运行
`tools/audit-profile-probes.sh` 即可。

### 测试基础设施（2026-12-06）：本地 WS/WSS echo

`test_stability.test_websocket_sync_and_async` 之前只在设置
`MINICRONET_WS_URL`/`MINICRONET_WSS_URL` 时运行，因此同步和异步 WebSocket 的
真实数据帧路径一直没有本地覆盖；仅有握手测试。新增
`WebSocketEchoServer`（同一测试模块，纯 socket，处理 masking、文本/二进制、
ping/pong 与 close），未设置环境变量时该用例改用本地 `ws://` echo；另用
`cryptography` 生成临时 CA/leaf，起本地 `wss://` echo，覆盖同步和异步 TLS 数据帧。

该用例还暴露出被 skip 掩盖的调用错误：`chrome_client.WebSocket(url)` 把 URL 传给了
第一个位置参数 `socket`，而公开签名要求 `WebSocket(url=...)`；已改为关键字调用并
保留外部 `MINICRONET_WS_URL`/`MINICRONET_WSS_URL` 覆盖。同一轮把
`test_session_defects` 的 fd 采样延后 10 ms，避免把服务端 handler 尚未关闭的
accept socket 误算成泄漏；修复后该模块连续 5 次通过。2026-12-06 云端全量：
`738 tests, OK`，**0 skipped**，179.272 s；随后复跑 180.083 s 再次通过。
WSS 用例单独运行 4.504 s 通过。

### 并发修复（2026-12-04）：流式 body 生命周期预算

`max_clients` 对 `stream=True` 只覆盖到响应头，响应头一到就释放；之后每条流仍持有
Engine lease、Python 缓冲和 Rust 缓冲。128 个慢消费者、每条 640 KiB 的对照里，
`max_clients=32` 的服务端 body 峰值是 128，客户端峰值 RSS 约 120 MiB。

新增 `AsyncSession(max_active_streams=N)`：许可从准入一直持有到 EOF、`aclose()` 或
取消，和 Engine lease 同一生命周期；`max_clients` 的既有语义不变。同一对照在
`max_active_streams=16` 下服务端峰值 16、RSS 约 54–56 MiB。回归
`test_stream_active_budget.py` 覆盖未读 body、EOF、超时、超限、构造失败、重复 close 和 buffered 不受影响；`test_stream_queue_contract.py` 覆盖固定 worker + 有界队列的 wait/reject、排队取消、下一批可用、许可与 inflight 归零
（128 请求、16 活跃、queue 32：wait 128/128、排队 p50 0.82 s；reject 32/96、墙钟 0.81 s）；
云端全量 `727 tests, OK (skipped=1)`。HTTP/2 单连接复用复核：无 gate 峰值 98–101，
`max_active_streams=16/32` 分别为 16/32，128/128 body 完整；`max_clients` 仍是
header-only。该选项默认 `None`，不改变现有调用。

### 第一阶段：内部执行层（2026-12-04）

`Session` 与 `AsyncSession` 在请求准备好、租约已经选定之后，共用私有
`_RequestExecution`（`sessions.py`）。第一刀只收拢不阻塞、不 `await`、不转移
资源所有权的逻辑：在已选 Engine 上解析 request-scoped Cookie、必要时 rebind
租约、登记 per-request 证书、构造 Core 请求、映射构造期错误、走同一个
`_finalize()` 装配响应，并在退出时统一 retire 请求 Cookie 和 one-shot Engine。

没有改公开入口或资源模型：

- `Client = Session`、`AsyncClient = AsyncSession` 和模块级 `requests.*` 的共享
  Session 语义保持不变；有值的构造器专用参数仍创建临时 `Session`，
  `close_shared_session()` 仍会关闭并重置单例。
- 仍复用 `BaseSession._engines = EngineCache(max_engines)` 和
  `EngineCache.acquire(EngineConfig)`；没有新增 `EnginePool`，也没有用部分字段的
  binding key 替换 `EngineConfig.key`。
- 同步路径继续阻塞等待和同步读取 body；异步路径继续使用原生唤醒、
  `_AsyncState`、取消和异步 reader。`_RequestExecution` 不调用
  `lease.transfer()`，流式响应仍由 reader 接管租约并在 EOF/关闭时释放。
- `max_clients` 仍是异步发送路径的 semaphore：`stream=True` 在响应头到达后释放，
  reader 继续持有 Engine 租约；`max_engines` 仍是 Engine 缓存上限，两者没有合并。
- 默认 adapter 仍走原生执行路径；自定义 adapter 和 response hooks 仍走原有分支和
  `_finish_response()`，没有被强制并入 Core 快路径。
- Cookie 语义未改：普通请求使用会话 store；`cookies=...` 仍走 request-scoped
  one-shot Engine（会话 Cookie + 本次附加值）；`discard_cookies=True` 仍使用初始
  为空的一次性 Engine 且不吸收到 Python session。空 Engine 收到
  `302 + Set-Cookie` 后下一跳仍会带该 Cookie 的事实保持不变，因此没有把它写成
  “整个重定向链逐跳无 Cookie”。

新增 `bindings/python/tests/test_request_execution.py` 6 条边界测试：模块级共享
Session、构造器专用参数、`close_shared_session()`、同步/异步都经过
`_RequestExecution` 的 prepare/finalize、one-shot Engine 不留在缓存、discard
重定向链的逐跳 Cookie 事实。全量 `733 tests, OK (skipped=1)`；11 项静态门禁与
`audit-python36-artifact.py` 通过。

本轮大规模回归（2026-12-04，2 vCPU/3.9 GiB）继续验证该边界：5 种请求形态 ×
c=1/8/32/64 × 同步/异步共 40 格，另有 c=128 的 6 格，全部无错误；13/13 个
`leak-hunt` shape 为 `flat`；6 类故障各 5 次均按 deadline 终止，独立 client
进程的 fd 保持 `11 -> 11`；8 MiB 响应在 c=4/8/16 的流式 RSS 中位增长为
43.8/68.8/95.6 MiB；16 线程混合 Cookie 压测保持隔离。完整数字、原始 JSON 和
复现命令见 `docs/PERF_TEST_AND_LEAK.md` 的 §5.11。

### PR1 补测（2026-12-04）：代理轮转、Cookie 并发、总内存与两层缓冲

- **代理轮转**（`test_proxy_rotation.py`）：固定代理 `builds=1/hits=3/live=1`；
  4 代理 + `max_engines=1` 为 `builds=4/evictions=3/hits=0`，每个代理各 1 条连接；
  4 代理 + `max_engines=4` 两轮为 `builds=4/hits=4/evictions=0/live=4`，每个代理
  `seen=2`。目标用非 loopback 名，避免 localhost bypass 把代理测试变成直连。
- **Cookie 并发**（`test_cookie_isolation.py`）：`Barrier(2)` 重叠请求下，
  request-scoped `k=A/B` 不互串、session `keep=K` 两边都在、结束后 jar 不含 `k`；
  request-scoped 响应的 `scoped_A/B` 和 discard 响应的 `discarded=1` 都只留在
  `response.cookies`，不进入 session jar。single-use 响应现在只更新/删除 session
  已有名字，新名字回滚；`test_compat` 的服务器覆盖既有名字用例仍通过。
- **非流式总内存基线**（`tools/memory-baseline.py`）：8 MiB×4/8 并发、单响应上限
  9 MiB 全部成功；非流式 RSS 增长中位数约 66/122 MiB，流式约 44/69 MiB。证明
  `max_response_bytes` 不是总并发内存上限。
- **两层缓冲**（`test_stream_buffer_stats.py` + `buffer_stats()`）：2026-12-05
  动态批次修复后，8 MiB 慢流（64 KiB chunk）Python 峰值 1,179,648 B、暂停
  46/44 次（`take_body_buffers=False/True`）；Rust 峰值 1,114,112 B、暂停 24 次。
  修复前同一 fixture 是 Python 2,031,616 B、Rust 1,048,576 B。1 MiB 仍是水位而非
  硬上限，两层不能相加成严格 2 MiB。
- **唤醒批量 A/B**：2048 请求、256 并发下 batch=1 的 QPS 中位数 1,386 vs 1,101，
  请求 p99 1,197 vs 1,589 ms，但 loop lag p99 44.4 vs 14.5 ms；4096 请求时
  QPS/p99 不再改善，loop lag 仍更高。批量是吞吐/唤醒折中，不是低延迟默认。
- **`take_body_buffers` A/B**：同矩阵 5 次中位数无稳定收益，非流式 4 并发略低，
  8 并发与流式互有胜负；它只减少 Core 侧复制，不能替代总内存预算。
- **验收**：新增 6 条测试后全量 `727 tests, OK (skipped=1)`；11 项门禁全绿，
  `audit-python36-artifact.py` 也用重建的 legacy 扩展通过；`cargo fmt --all -- --check`、
  `cargo check --workspace --all-targets`、`cargo clippy --workspace --all-targets -- -D warnings`
  与 python36 clippy 通过。
  文档新增/更新在 `docs/PERF_TEST_AND_LEAK.md` 的 5.9/5.10 和
  `docs/ASYNC_CONCURRENCY.md` 的 5.7/5.8。

### 审查修复（2026-12-03）：per-call 空 profile 与 profile 策略

`Session(impersonate="chrome_155", header_policy="profile").get(url, impersonate="")`
在修复前返回 200：header 合并尊重了空覆盖，但策略的 profile 查找用 `or` 回退到
session profile，于是按调用方已放弃的抓包过滤，而不是像构造器空 profile 一样抛
`UnsupportedFeature`。`_request_profile` 现在先按 `is not None` 读取 per-call 值，
空串经 `normalize_impersonate` 得到 `None`，策略拒绝。同步与异步回归分别加在
`test_compat` 和 `test_per_call_impersonate`；云端全量 `693 passed, 9 skipped,
192 subtests passed`。

### 审查修复（2026-12-03）：自定义 adapter 丢失 session 传输默认

`Session(verify=False, cert=..., proxies=...)` 挂载自定义 `BaseAdapter` 后，
`adapter.send()` 收到的是 `verify=None`、`cert=None`、`proxies=None`：自定义
adapter 分支只转发原始 per-call 值，没有像 requests 那样从 Session 补默认。
现在该分支按“per-call 为 None 才回退”解析 `verify` / `cert` / `proxies`，
并新增 `test_custom_adapter_receives_session_transport_defaults` 固定这三项。

### 审查修复（2026-12-03）：自定义 adapter 的完整 Session 语义

同一路径还有三处可复现实测的兼容缺陷：

- `AsyncSession.mount(custom_adapter)` 后，`send()` 完全不看 adapter。实测挂载
  记录型 adapter 请求 `http://127.0.0.1:1/`，返回 `InvalidURL: ERR_UNSAFE_PORT`，
  `adapter.calls == 0`；它绕过了 adapter 直接进了 Core。
- `Session` 的自定义 adapter 分支在 `adapter.send()` 后直接 return，跳过了
  `response` hook 和 `raise_for_status=True`。实测 adapter 返回 500、
  session 配了 hook 和 `raise_for_status=True`，结果既没有抛 `HTTPError`，
  hook 也没有被调用。
- `HTTPAdapter` 的子类如果重写 `send`，`isinstance(adapter, HTTPAdapter)` 仍把
  它当成 Core 的 marker，重写的方法被静默忽略。

现在 `Session` 和 `AsyncSession` 共用 `_uses_core_adapter()`（按 `send` 方法是否
仍是 `HTTPAdapter.send` 判断）、`_adapter_send_options()`（补齐 session 传输默认）
和 `_finish_response()`（统一执行 hooks 与 raise 策略）；`AsyncSession` 把同步
adapter 返回的 `Response` 适配为 `AsyncResponse`。回归：
`test_custom_adapter_runs_session_response_policy`、
`test_http_adapter_subclass_is_not_treated_as_marker`、
`test_async_custom_adapter_is_used`、`test_custom_adapter_persists_cookies`。
云端全量 `697 passed, 9 skipped,
192 subtests passed`。

### 性能审计轮：facade 四项 + Core 三项 + 九平台重建

完整记录与全部实测数据见 [PERF_AUDIT_0.2.20.md](PERF_AUDIT_0.2.20.md)（文件名沿用审计开始时的版本号）。

- **facade（Python/Rust，无 ABI 变更）**：`Headers.add` 从每次追加重扫字段表改成增量维护
  （构造 13 字段头块 14.68 -> 5.56 us）；`environ_proxy_map` 改走字节键扫描（12.60 -> 6.08 us）；
  `browser_headers` / `full_header_order` 记忆化（3.18+4.81 -> 0.53+0.14 us）；`EngineCache.get`
  只取一次 key。`prepare_request` 118.5 -> 82.1 us、`_slot` 45.8 -> 36.6 us（每请求 -45.7 us）。
- **异步响应不再重解头块**：response 事件此前丢弃 Core 已解析的 `header_fields`/`reason_phrase`，
  facade 于是每响应调用一次 `parse_raw_headers`（AGENTS §1.1 的反面清单）。现在由事件携带，
  实测 1 次/响应 -> **0 次**；同步与异步的头块、`reason`、`status_line`、`http_version` 逐项相等。
- **Core 三项（`core/source/request.cc`）**：请求头块单遍构造（省 12 次 `SetHeader`，
  **八种请求形状的线上字节逐字节等价**）、响应头字段 `std::move`、读缓冲按 body 自适应
  （32 KiB -> 128 KiB，声明长度 ≥96 KiB 或首次读满才升）。
  实测：16 MiB 流式 89.1 -> 211.2 MiB/s（**+137%**）、4 MiB async +111%、网络线程 CPU/MiB 减半；
  1 KiB 响应持平（恒定 128 KiB 版本曾让四个格子全负，因此改成自适应）。
- **九平台产物已重建并安装**（ABI 仍 17、35 符号，大小与上一版相同、哈希不同），
  `core_sources_sha256` 与当前源码一致。单目标重建 26 s，改一个 TU 8.9-12.4 s。
- 自查缺陷并修复：C3 首版让 `Read` 的长度与复用缓冲大小脱钩，96 KiB 堆溢出；
  多 chunk 流式测试以「挂住 + SIGTRAP」暴露，修法是让两者都取 `read_buffer_->size()`。
  第一轮九个产物因此作废重来。
- 回归：`unittest discover` **642 条通过 / 2 跳过**；17 项门禁全绿。

### 阶段 0：可复现构建与基线

- 从 `new/` 迁入 12 个 Chromium 补丁（`core/patches/`，现为 14 个）、8 个平台构建脚本
  （2026-11 增至 9 个，见「第九个目标」）、
  3 个平台审计脚本、FeatureList 审计、profile 表生成器
- `sync-core.sh` 重写为本仓库布局，逐个校验补丁已应用，半应用状态直接失败
- **可复现性成立**：用 08-23 版源码重建得到与已发布 wheel 逐字节一致的产物；
  连续两次强制重编译哈希相同。增量重建约 23 秒
- 新增 `tools/bench-core-baseline.py`，其中 `stalled_consumer_isolation` 是背压
  工作的验收探针
- 基线写入 `docs/BASELINE_LINUX_X86_64.md`

### 阶段 1：ABI v8 pause/resume 背压

修掉了一个线上故障：v7 在 Rust 侧 `on_body` 里用 Condvar 阻塞 Core 回调线程，而
发布的二进制又早于「每请求独立 callback runner」的源码改动，用的是进程级唯一
sequenced runner。**一个消费者停在 1 MiB 水位就让同进程后续请求永久不返回，连
timeout 都失效**——超时的完成回调排在同一条被堵住的队列里。

ABI v7 → v8 只增加一个符号（19 → 20）：

```c
typedef mn_read_disposition_t (MN_CALL *mn_request_body_fn)(...);  /* PAUSE / CONTINUE */
mn_result_t mn_request_resume_read(mn_request_t *request);
```

用回调返回值而非独立 `pause_read` 是为了消除竞态。Core 侧三态 `read_state_`
（reading / paused / resume_requested）吸收「resume 比 pause 先到」的交错。

验收：慢消费者隔离在两个 Engine 上均 20/20 完成，而 v7 是永久挂死。吞吐反而优于
v7：同步顺序 738.8 → 804.6 req/s，流式 148.5 → 150.9 MiB/s。

### 阶段 2：IDN 崩溃修复与 ICU 数据内嵌

排查 Windows wheel 那份 10.8 MB `icudtl.dat` 时发现 Core 从不调用
`base::i18n::InitializeICU()`，但 ICU 仍被链进依赖图。后果是
`chrome_client.get("http://例え.テスト/")` 触发 SIGTRAP 打掉宿主进程。

三种数据集实测：完整 10,876,560 / IDNA+全部转换器 6,276,640 / **仅 IDNA 191,056**。
（后续发现「仅 IDNA」会切断 Basic/Digest 的 realm 解码，当前数据集为 194,064 —— 见
本文「代理认证修复」一节。）
字符集转换器占 97%，而 Core 从不调用它们，所以只保留 IDNA 并用
`icu_use_data_file = false` 编入库中。

- 各平台库增加 190–287 KB
- **Windows wheel 净减 10.69 MB**（不再携带外挂数据文件）
- 仓库删除 3 份共 32 MB 的死数据
- IDN 现在与其 punycode 形式行为一致

### 阶段 2 续：`is_cfi = false`

Chromium 只对 `is_official_build && is_clang && linux-x64` 默认开 CFI
（`sanitizers.gni:58`），`use_cfi_icall` 的 cflags 也嵌在 `if (is_cfi)` 里，所以这个
开关只对 linux-x86_64 有效。

- **linux-x86_64 减 147,456 字节**（9,320,288 → 9,172,832，−1.58%），其中 123,737
  字节是 `.text` 里的 `cfi-vcall` 跳转表
- 吞吐无可测量变化：同会话交替三轮 A/B，四项指标区间全部重叠
- 其余 7 个目标零改动，已在 linux-arm64、windows-x86_64、macos-arm64 上验证加上
  这一行后 `gn gen` 生成的 ninja 文件逐字节相同，因此不必重建
- `tools/audit-core-linux.sh` 上限从 9,400,000 收到 9,250,000

这是安全性换体积：没有 `cfi-vcall`/`cfi-icall`，网络栈一旦出现内存破坏漏洞，劫持
虚表或函数指针的门槛就降低。用户已确认接受。

### 阶段 3 首项：删除 `Engine::callback_runner()` 死代码

Request 与 WebSocket 在 ABI v8 里各自建独立 sequenced runner，`Engine` 上那条通往
`Runtime` 的进程级 runner 已无调用方。删掉两个访问器、一个成员和 `Runtime` 构造里
那次 `CreateSequencedTaskRunner`，8 个平台全部重建。

- 体积基本不变：只有 linux-x86 少 64 字节，其余 7 个目标各段大小一字不差；被删代码
  不在导出表里，剩下的指令差被 `.text` 对齐填充吃掉
- 8 份产物的 SHA-256 全部变化，manifest 已刷新
- 收益是每进程少一个没人用的 sequenced task runner，以及少一条误导性线索
- 顺带发现：`FROM_HERE`/`CHECK` 把 `__LINE__` 编进产物，纯加一个空行就让哈希变化
  6 个字节（每处 +1）。做 A/B 实验前必须先对齐源码行号

同一轮还给 `net/features.gni` 的 `enable_websockets` 加了意图注释。原先记为「逻辑
写歪了」，重核后不成立：两个 arg 相互独立，四种组合结果都正确，第二个操作数是
防御性的（C ABI 导出 `mn_websocket_*`，WebSocket 必须编进来）。它在 8 个发布配置下
恒真冗余，不是错误。注释零影响已验证：1,674 个 `.ninja` 文件逐字节相同。

### 阶段 3 第二项：并发倒挂已定位，是基准的缺陷

「并发 128 比并发 32 慢一倍」挂了三个阶段，原先怀疑网络线程和 `poll_event`。都不是。

用安全 Rust 层写一个无 Python 的多线程压测，倒挂照样出现（并发 8 → 128 是
1,360 → 510 req/s），排除绑定层。网络线程确实稳定占单核 88–93%、限高约
2,250 req/s，但加 Engine 也不加吞吐（1/2/4 个 Engine 都是约 2,250），而无缓存竞争时
并发 128 并不掉，所以它只是限高，不产生倒挂。

真正的原因是 **`HttpCache` 按 cache key 串行**。固定并发 128 只改不同 URL 的数量，
吞吐从 492（1 个）线性升到 1,604 req/s（8 个）后撞上限高。让响应带
`Cache-Control: no-store` 仍然倒挂，说明不是写缓存的开销，而是同 key 事务在
`ActiveEntry` 上排队。并发超过不同 URL 数之后只增加队列深度。这是 Chromium 的缓存
语义，真实 Chrome 一样，不是缺陷。

缺陷在基准：`tools/bench-core-baseline.py` 让 200 个并发请求全打同一个 URL。改成
每请求带 `n=` 序号后，并发 32 从 737 升到 1,294 req/s、并发 128 从 377 升到
1,227 req/s。`--single-url-concurrency` 保留用于故意复现竞争。这是「先做对照再下
结论」那条教训的第二次出现，第一次是 40 ms 延迟 ACK。

顺手试过让 asyncio 的 `notify` 每次唤醒排空至多 64 个事件，插桩显示实际每次唤醒
96% 只有 1 个事件可取，零收益，已丢弃。

### 156 内核重建的一轮体积精简（8 平台 −376,896 字节）

升级完成后 Windows x86_64 距上限只剩 3,328 字节（0.03%），任何新增 profile 都会顶破
门禁。定位到 `//third_party/simdutf` 显式用 `optimize_speed` 覆盖了本项目的
`optimize_for_size`（与先前 Windows 那次 `-O2` 是同一类缺陷：不是漏配，而是某个 target
把尺寸档换成速度档，只看总字节数的门禁发现不了）。simdutf 在 Core 里只经
`net::Base64Decode` 到达，不在吞吐热路径，因此让它在该构建下改走 `-Oz`。

实测 8 平台合计 **−376,896（−0.53%）**，linux-x86_64 −102,400、macos-x86_64 −106,496、
windows-x86_64 −97,280。三档上限按既有规则收敛到 Linux 9,050,000 / Windows 10,510,000 /
macOS 8,710,000，**最小余量从 0.03% 回到约 2%**（规则是「最大产物 × 1.02 向上取整到 1 万」，
换算成占上限的百分比会因取整略低于 2%）。（这一轮之后的三次重建——BoringSSL 尺寸档、
156 内核、chrome_86..chrome_98——又按同一条规则把三档收到 Linux 8,540,000 /
Windows 9,610,000 / macOS 8,120,000，见下文「当前默认上限」。）

验收：smoke、125 个 Python 测试、base64 专项（本地服务端逐字节比对 Basic 凭据）、
指纹（JA4 / peetprint / Akamai 与改动前逐字节相同）、以及 base64 路径的 A/B
（356.3/326.0 → 344.8/338.0 req/s，区间重叠）。同批次实测后**否决**了 zstd 的同类改动
（`-Oz` 反而 +69,632，解压是真实热路径）与关闭 libc++ hardening（省 73,728 但属安全
取舍）。详见 `docs/CORE_BINARY_SIZE_PLAN.md` 第七节。

### chrome_86 – chrome_98 已加入（72 个 profile）

原有范围是 `chrome_99`–`chrome_157`。本次把基线往前推到 86，**每个版本用自己的 tag
源码与自己的抓包推导**，没有从 99 继承常量：

- `tools/collect-profile-evidence.py` 增加 `PATH_ERAS`：86–92 的 BoringSSL 扩展实现在
  `ssl/t1_lib.cc`（当时还没有 `extensions.cc`），QUICHE 在 152 之前用 `quic/` 前缀。
  没有这张表时这些文件 404，采集器会把「该文件当时不存在」和「抓取失败」混为一谈。
- 新增 `tools/derive-profile-from-capture.py`：只读该版本自己的抓包与源码行，写出前做
  双向交叉校验（wire↔source、wire↔wire）。用同一工具重推 `chrome_99` 与仓库已提交条目
  逐字段一致，作为方法校准。
- 实测边界（全部双向确认）：ALPS 从 91 起（86–90 的 `features.cc` 没有该 feature，
  `http_network_session.cc` 也没有 `application_settings_` 赋值）；padding 扩展长度
  在线缆上稳定为 h2 86–90=418、91–97=400、98–118=408（h1 分别 424/424/432）。
  **这组数字是 BoringSSL 那条 512-total 规则的输出，不是配置值**：profile 表的
  `client_hello_padding_length` 对全部 72 个 profile 都是 0，由
  `tools/audit-padding-rule.py` 的两半断言（表侧必须为 0，线缆侧必须是上述宽度）。
  86–97 比 98–118 宽 10 字节，来源是 `supported_versions` 里多出的 TLS 1.0/1.1 两个字。
- 验收证据见 [`CHROME_86_157_SUPPORT_MATRIX.md`](CHROME_86_157_SUPPORT_MATRIX.md)。

### chrome_156 与 chrome_157 已加入（59 个 profile）

抓包各 5 条完整握手连接，且**带精确版本**：156 是 `156.0.8078.80`，157 是
`157.0.8103.39`（此前 152–155 的抓包只暴露主版本号）。源码证据取自各自同名 tag。

**必须写明的一处不一致**：Core 仍编译自 `58bcc148f76b`（`156.0.8078.31`），而 156/157
的 profile 审计于 `fb096c0011f9`（`156.0.8078.80`）与 `9a31f0acec18`（`157.0.8103.39`）。
`source-evidence.json` 里同时记录 `chromium_commit`（审计用）与
`compiled_core_chromium_commit`（编译用）两个字段，使这处差异可被机器读出。
它不改变线缆行为：156 的 12 份审计源码在 `.31` 与 `.80` 两个 tag 上**逐字节相同**
（已实测），所以 `.31` 编译的 Core 产出的就是 `.80` 抓到的字节。

wire gate：各 5 条连接、5 个源端口，全部稳定字段一致，`wire_verified: true`。
与 chrome_155 相比，**de-GREASEd cipher、supported groups、signature_algorithms、
扩展集合、HTTP/2 指纹与 28 个 trust-anchor ID（186 字节 wire contents）全部不变**，
唯一 wire 差异是 UA 主版本。生成条目的 `tls`/`http2`/`http3`/`alpn`/`websocket`
五组与 155 逐字节相同；不同的是 BoringSSL/QUICHE revision、`features.cc` 尺寸与审计行号。

157 的审计源码有 6 份与 156 不同（`boringssl_extensions`、`features`、`http2`、`http3`、
`quiche_h3` 及其他），说明上游确实在演进；但**这些变化都不落在 wire 可见的稳定字段上**，
这正是 `tools/build-profile-entry.py` 会重新推导并比对、而不是直接继承的原因。

一处限制：两个 profile 各自只有一个构建可审计，做不到 155 那样的首尾 tag 比对，因此
`patch_release_comparison.identical_across_patch_releases` 记 `null` 而非编造结果。

证据与复现命令见 `profiles/chrome_156/README.md` 与 `profiles/chrome_157/README.md`。

### chrome_158 已加入（73 个 profile）

抓包来自 `158.0.8127.37`，h1/h2/h3 **各 6 条**完整连接（不是 156/157 的 5 条）。
源码基准采用当时的 `158.0.8127.99`（commit `a67074ee`），
而不是抓包所在的那个 patch tag；这两个事实都记录在 `profiles/chrome_158/source-evidence.json`。

2026-12-28 复核时最新 tag 为 `158.0.8127.138`，源码和抓包两级通过。[保留原基准的原因](../profiles/chrome_158/README.md)见 profile 记录。

**必须写明的一处不一致**：抓包是 `.37`，源码基准是 `.99`。实测两个 tag 的差异是局部的——
`boringssl_revision`（`ea9f3a34`）与 `quiche_revision`（`132bfd90`）**完全相同**；
九份审计源码里八份逐字节相同，只有 `base/rand_util.cc` 变化。该文件承载的是 QUIC
随机源信号（`quic_random`），不是线缆可观测字段，因此 `.99` 的审计结论适用于 `.37` 的抓包。

wire gate：三协议各 6 条、6 个不同 session，稳定字段六条全等，随机字段（client_random、
session_id、扩展顺序、GREASE）六条互不相同；trust-anchor ID 与表 28/28 一致。

与 chrome_157 相比，**de-GREASEd cipher 列表、扩展集合、HTTP/2 指纹
（`1:65536;2:0;4:6291456;6:262144|15663105|0|m,a,s,p`）、supported_versions、
trust-anchor ID 全部不变**，A 级差异只有 UA 主版本与 BoringSSL/QUICHE revision。

三级证据链全部通过：`--levels 1`（tag/DEPS/12 份源码哈希）、`--levels 2`（三协议各 6 条）、
`--levels 3`（真实产物 6 次真实请求，`live_connections: 6`）。
验收记录见 [`CHROME_158_SUPPORT.md`](CHROME_158_SUPPORT.md)，证据与复现命令见
`profiles/chrome_158/README.md`。

### chrome_154 与 chrome_155 已加入（57 个 profile）

两条官方 stable 分支各取首尾 tag 审核：154 是 `154.0.8037.17` 与 `154.0.8037.100`，
155 是 `155.0.8059.12` 与 `155.0.8059.40`。155 的 12 份审计源码逐字节一致；154 只有
`net/quic/quic_chromium_client_session.cc` 差 2 字节，且**所有审计信号行完全一致**，
因此审计面是分支稳定的。

wire gate 都通过：154 用 6 条独立连接、155 用 5 条，全部稳定字段一致，stochastic
字段每条连接都不同。与 chrome_153 相比，**de-GREASEd cipher 列表、supported groups、
signature_algorithms、扩展集合、HTTP/2 指纹与 28 个 trust-anchor ID 集合都不变**，
唯一差异是 UA 主版本；28 条 ID 的顺序不同，那是 absl::flat_hash_set 的进程内属性，
不是版本差异（机制见本节「trust_anchors 载荷」一段）。因此两个 profile 复用
chrome_153 的 `tls` 语义常量，只 pin 各自的版本与 BoringSSL/QUICHE revision。

154 与 155 的 `net/base/features.cc` 里 `kAlpsForHttp2`、`kTryQuicByDefault`、
`kTLSTrustAnchorIDs`、`kNonMtcTrustAnchorIDs`、`kTlsGreaseSigalgs` 仍为
`FEATURE_ENABLED_BY_DEFAULT`，`kEnableTLS13EarlyData` 仍为 disabled，网络特性快照
区间（123–155）与 chrome_153 相同。证据与复现命令见
`profiles/chrome_154/README.md` 与 `profiles/chrome_155/README.md`。

### chrome_153 已加入（历史记录）

官方 stable 分支首尾 tag `153.0.8010.12` 与 `153.0.8010.37` 的 12 份审计源码
逐字节一致。5 条独立 Chrome 153 连接通过 wire gate：5 个源端口，所有稳定字段一致，
Client random、session ID、扩展顺序、GREASE、key share 与 ECH 均至少 5 个不同值。
与 chrome_152 相比，TLS/H2 wire 指纹不变，trust-anchor ID 集合从 32 个收到 28 个，变化是 UA 主版本
与对应的 Chromium/BoringSSL/QUICHE source pin。证据与复现命令见
`profiles/chrome_153/README.md`。

### chrome_152 已加入（历史记录）

与 chrome_151 相比，wire 上只差三处，全部可从源码证明：

1. UA 版本号 `151.0.0.0` → `152.0.0.0`，其余 token 一字不差。`minicronet.cc` 对
   major > 104 本来就生成 `<major>.0.0.0`，无需改代码
2. 多一个扩展 **0xca34 `TLSEXT_TYPE_trust_anchors`**。151 里
   `kTLSTrustAnchorIDs` 是 `FEATURE_DISABLED_BY_DEFAULT`、`kNonMtcTrustAnchorIDs`
   不存在，且只发与服务端通告的交集；152 两个 feature 都默认开，改用
   `SelectAllTrustAnchorIDs()` 无条件发全部。151 的开关是编译期关闭的，组件再新也
   不会发，所以这是真正的版本级差异
3. **`signature_algorithms` 里多一个 GREASE 值**。`kTlsGreaseSigalgs` 是 152 新增
   且默认开（`features.cc:965`），`ssl_client_socket_impl.cc:211` 调用
   `SSL_CTX_set_grease_sigalgs_enabled`。这一项不需要新机制：
   `grease_signature_algorithms` 是已有字段，Core 本来就按
   `has_profile ? profile 字段 : feature 默认值` 逐 socket 解析

JA4 从 `t13d1516h2_8daaf6152771_806a8c22fdea` 变成
`t13d1517h2_8daaf6152771_cb7bf5808d99`（扩展 16→17，cipher 哈希不变），Akamai H2
指纹逐字节相同。为稳妥起见还把两个 tag 的 140 个 net feature 默认值全量对比了一遍：
两个翻转、五个新增且默认开、七个移除，其中只有
`kTcpSocketPoolLimitRandomizationForProxy` 涉及 profile 字段，而它 gate 的行为在 152
里变成无条件开启，所以 `randomize_proxy_socket_pool_limit` 仍为 true。

**trust_anchors 载荷：集合是 profile 数据，顺序不是。** ID 集合按观测冻结。

**2026-11 修正：152 的集合是 32 个，不是 28 个。** 早先那一轮只采到 28，据此判断
「编译期根库是 32、抓包 28 是子集，抓包机的根库被 PKI Metadata 组件更新过」。新的参考
抓包集里 chrome_152 的**六条连接全部是 32 个 ID**（`common=32 union=32`），且严格包含
旧的 28 个，多出的正好是旧 README 点名缺失的 `d6790902`、`d6790903`、`d6790909`、
`d679090e`（11129.9.x）。也就是说：旧抓包那台机器的根库确实被动过，但 28 是**被污染
后的观测**，不是 Chrome 152 的行为。153–157 仍是 28 个，且与表逐字节一致。

这个偏差真实存在过：Core 发出的 152 指纹比真 Chrome 少 4 个 trust anchor ID。现在
`profiles/normalized_profiles.json` 的 `trust_anchor_ids_encoded` 是 204 字节 / 32 个 ID，
`tools/audit-profile-addition.py --levels 2` 会按参考抓包核对这个集合。

顺序**故意不冻结**：
`SSLContextConfig::trust_anchor_ids` 是 `absl::flat_hash_set`，absl 给每个表实例单独
撒种（`raw_hash_set.h`：*"Per table hash salt … randomize iteration order
per-table"*），所以顺序是表实例的属性而非版本的属性。Chrome 每个浏览器进程建一次表，
这就是它 4 次抓包顺序一致、重启后又变的原因。Core 复现机制而不是复现结果：把 28 个 ID
插进同一种容器，让 absl 排序。实测一个 Engine 内 4 次请求 1 种顺序、同进程 4 个 Engine
4 种顺序、集合恒定——Engine 扮演浏览器进程的角色。冻结顺序反而会让每个实例发出同一个
排列，那是真实 Chrome 不会有的行为。

**不影响其它版本，已用 wire 验证。** 新增 `tools/inspect-client-hello.py`
从本地 socket 把 ClientHello 读回来解析，不靠表自证。采样次数很关键：BoringSSL 的
RFC 7685 padding 依赖长度，而 ECH GREASE 载荷长度逐连接变化，所以同一个 profile 的
`padding` 会时有时无，单次采样会把它误读成指纹变化。用 `--repeat 4` 对横跨 99–151 的
11 个 profile 在改动前后各采一轮：11 个的稳定集合与浮动集合完全一致，且没有任何
152 之前的 profile 发出 `trust_anchors`——空 span 让
`ShouldAdvertiseTrustAnchorIDs()` 返回 false，这是结构上的保证。

profile 表重新生成的可信度也先证明过：迁入 `profiles/` 三份输入后重新生成，与已提交的
表**逐字节一致**；加入 chrome_152 后 diff 是纯增量——**删除 0 行**，53 个旧 profile 各
多一个空 `{}` 字段。

证据与复现命令见 `profiles/chrome_152/README.md`。

### 其它已修复

- **GIL 与 Rust Mutex 加锁顺序反转导致的死锁**（`schedule_event` 在 edition 2021 下
  跨调用持有 MutexGuard 再抢 GIL）。原先约 1/3 概率挂死，修复后 25/25 通过
- **`session.cookies.get_dict()`**：新增 `CookieJar`
- **PyPI 项目介绍与 GitHub 不一致**：`bindings/python36/pyproject.toml` 缺 `readme`，
  maturin 回退到 crate 本地 README，导致 0.2.1 在 PyPI 上把「Python 3.6 native
  compatibility」当成项目介绍。已修并加 `tools/audit-readme.sh` 做门禁
- **畸形 URL 处理**：`not-a-url`、`http://` 现在在创建期 fail-closed
- Python facade 的 `_engine.request()` 移进 try 块，创建期错误也映射为
  `RequestException`

### 已排除的精简候选

`optional_trace_events_enabled = false` **零收益**：`args.gn` 带上了开关、buildflag
头翻转为 `(0)`、产物 SHA-256 逐字节一致。`--gc-sections`、`--icf=all` 和 ThinLTO
已经把那些宏清干净了。

### 阶段 4：Python 兼容层重写（2026-09-04）

Python 绑定从「能跑通」提升到「requests / curl_cffi 可直接迁移」。四个缺陷用测量
确认后修掉，完整证据见 `docs/PYTHON_BINDING_AUDIT.md`：

| 缺陷 | 证据 | 修复 |
| --- | --- | --- |
| 异步请求泄漏 ≈12 KiB/请求 | 每 500 请求 RSS +5.9 MiB，线性增长 | 终止事件清理 Core 事件回调，打断穿过 Rust 的引用环；修复后 2000 请求 +68 KiB |
| 每请求重建 Chromium Engine | 5 次带 override 的请求构造 5–6 个 Engine | 按配置缓存 Engine（每 session 有界、带锁、跨 fork 重建）；同样场景降到 1 个 |
| override 丢会话状态 | `session.get(..., verify=False)` 拿不到已有 cookie | jar 镜像 `Set-Cookie` 并在换 Engine 时重发 |
| 流式失败死锁 / `allow_redirects=False` 挂住 | 两者都能稳定复现（timeout 124） | 失败路径改为发信号而非 resolve 无人等待的 future；新增 `wait_manual` 同时等 redirect 与 response |
| WebSocket 整条路径不可用 | `origin` 默认 `""`，Core 拒绝空 origin，所有 `websocket()` 直接失败；旧 WS 测试默认 skip 所以从未覆盖 | origin 默认取 URL 自身；构造函数等握手 open；错误改为具名 net error；`WebSocket(url=...)` 不再泄漏 Session |
| 证书错误丢失原始错误码 | 所有证书失败都报 `ERR_ABORTED (-3)`，与主动取消无法区分；`error_mapping.h` 里的 cert 分支永远走不到 | 覆盖 `OnSSLCertificateError`，用 `CancelWithSSLError`（Chromium 自己在 `services/network/url_loader.cc` 的做法）；已重建 linux-x86_64 Core，无 ABI 改动 |

新增能力：requests 全异常层次与 `Response` 属性、`RequestsCookieJar`、可变
`session.proxies`、`Request`/`PreparedRequest`、adapter 挂载点、`codes`、
`CurlMime`、`http_version`、`RetryStrategy`、分块上传、真实子模块
`chrome_client.requests`。无法忠实实现的选项（`ja3`、`akamai`、`cert`、
`curl_options` 等）显式抛 `UnsupportedFeature` 而不是静默忽略。`referer=` 与
`Referer` 头原也在其列，后改为真实发出，见下文的「Referer 修复」。

Chromium net error 码现在驱动异常类型与消息（`ERR_CERT_DATE_INVALID (net error
-201)`）。测试从 16 个增加到 103 个：13 个 WebSocket 用例跑在本地握手服务器上，8 个
证书用例用本地生成的 CA 与各带一个缺陷的证书，都不需要外部端点。

证书错误码修复是本轮唯一改动 C++ 的地方，根因链见
`docs/PYTHON_BINDING_AUDIT.md`：Chromium 把真实错误码交给 delegate 后就依赖 delegate
结束请求，而基类默认实现调 `URLRequest::Cancel()`，即
`DoCancel(ERR_ABORTED, SSLInfo())`——写死 ERR_ABORTED 并丢掉 SSLInfo。同一个 Core 的
WebSocket 路径一直做得对，这也印证了它是疏漏而非设计选择。

明确否掉的一个改动：不接受顶层传入的 WebSocket UA。Core 把 `User-Agent` 列为禁止的
握手额外头，且实测 UA 在握手中的位置由 Chromium 决定、本身属于指纹；正确入口是
Engine 级 `Session(user_agent=...)` 或换 profile。传 header 会抛 `UnsupportedFeature`
而不是静默丢弃。

### Referer 修复（2026-09-07）

此前 `referer=` 与 `Referer` 头显式抛 `UnsupportedFeature`，因为实测 Chromium 会剥掉
extra headers 里的 `Referer`。问题在于那条路径本身就不通：`URLRequestHttpJob` 只认
`URLRequest::SetReferrer` 设的字段，Core 从不调用它，所以「接受它等于让调用方以为设置
成功」这个判断在旧 ABI 下成立。

现在的做法是把 `Referer` 路由到 `SetReferrer`（`core/source/request.cc`），让值从
Chromium 自己那条路径上 wire。途中发现并处理了第二个坑：默认 referrer policy 是
`CLEAR_ON_TRANSITION_FROM_SECURE_TO_INSECURE`，一个 `https://` referrer 打到
`http://` 目标会被 `url_request.cc` 在 job 读取前清掉——这正是「忠实于 Chrome」与
requests/curl 语义冲突的地方。选择后者：显式提供 `Referer` 时把 policy 设为
`NEVER_CLEAR`，调用方给什么就发什么。不带 `Referer` 的请求走默认 policy，指纹路径不变。

验收：`Session(headers={"Referer": ...})`、`Session(referer=...)`、`request(..., referer=)`
三种方式都在本地 echo 服务器上看到请求头；`test_referer_reaches_the_wire` 覆盖四种
组合；103 个 Python 用例全过（2 个跳过）。

### 阶段 4 续：体积精简（2026-09-05）

先在未 strip 镜像上按符号量清体积去向，再只动可证明不可达的部分。完整测量见
`docs/BASELINE_LINUX_X86_64.md`。

**已采纳：磁盘缓存后端不进链接产物。** Core 只请求 `HttpCacheParams::IN_MEMORY`，
ABI v8 也没有缓存目录参数，所以 blockfile 与 simple 两个后端不可达；它们之所以还在
产物里，是因为 `CreateCacheBackendImpl` 在内存分支之后构造的 `CacheCreator` 引用了
它们。新补丁在内存分支后加一个 `BUILDFLAG(MINICRONET_BUILD)` 早返回，不删源码清单，
让 `--gc-sections` 自己丢——将来若真有别处引用，构建仍然通过而不是链接失败。

八个平台合计 **73,798,444 → 71,911,264 字节，−1,887,180（−2.56%）**，单平台
−1.47% 到 −3.08%。符号层面确认 `disk_cache::Simple*` 从 100,051 降到 1,134 字节、
两个 blockfile 类归零，而 `MemBackendImpl`/`MemEntryImpl` 一字节未动。

验收：内存缓存的命中 / `bypass` / `only_if_cached` / `cache=False` 四种行为逐项确认；
Core smoke、三个平台审计、103 个 Python 用例全过；**TLS 指纹未变**——
`inspect-client-hello.py` 对 chrome_152/151/120/99 的 cipher 数、稳定扩展集合和 profile
间集合差异与修改前逐字节一致（逐次 order 不同是 Chrome 自身的扩展乱序）。

三个体积上限随之收紧：Linux 9,250,000 → 9,050,000、Windows 12,000,000 → 11,400,000、
macOS 12,000,000 → 8,750,000。macOS 那一档原来虚高 3 MB 以上，等于没有门禁。`-Oz`
那轮之后三档又收到 Linux 8,940,000、Windows 10,400,000、macOS 8,620,000。
156.0.8078.31 升级后按同一条规则重算两次（上游增长，随后 simdutf 尺寸档修复）。
chrome_86..chrome_98 加入 profile 表后又重算一次（8 平台同批重建，合计 +28,624 字节）。
**当前默认上限是 Linux 8,540,000、Windows 9,610,000、macOS 8,120,000**，对应最大的产物
8,367,664 / 9,416,192 / 7,958,968 各加 2% 向上取整到 1 万。Windows 那一档在加入新 profile 后
曾只剩 1.91%，低于这条规则本身要求的 2%，所以从 9,600,000 提到 9,610,000。

**已测量但未采纳：HSTS 预载表（−786,432 字节，−8.57%）。** 这是剩下唯一的大头，与上面
那项叠加可再省到 −10.98%。没做，因为它用保真度换体积：Chrome 会在发出任何字节之前把
预载域名的 `http://` 升级为 `https://`，去掉这张表之后明文请求会真的以明文发出——既是
安全回退，也是可被检测方观察到的与真实 Chrome 的差异。要不要接受是产品决定：接受的话
只需在 8 个构建脚本的 args.gn 各加一行，并同步下调上限与兼容边界文档。

## 进行中

没有正在执行的改动。下一步的候选见「后续计划」，其中阶段 3 剩下的两项（进程级唯一
网络线程、body 三次拷贝）都需要先量化再动手。

## 已知缺陷与阻塞

### 证书错误码修复的跨平台验收状态

8 个平台的 Core 全部已重建、安装并刷新 manifest（`tools/audit-core-binaries.sh`
8/8 通过，ABI 仍是 v8），且**全部包含本轮 C++ 修复**。

8 个平台在 2026-11 的 BoringSSL 尺寸档精简之后**同批重建**（见
[CORE_BINARY_SIZE_PLAN.md](CORE_BINARY_SIZE_PLAN.md) 第八节），合计
68,170,984 → **64,720,064 字节（−3,450,920，−5.06%）**。

chrome_86..chrome_98 加入 profile 表之后，8 个平台**再次同批重建**，合计
**64,748,688 字节**（+28,624，+0.04%：多出的 13 个 profile 条目与 `HistoricalUserAgent`
的版本串）。下表是这次重建后的产物值；`tools/audit-core-binaries.sh` 会逐个断言
产物里含 `chrome_86` 与 `chrome_158`，所以「只重建了一个平台」不会再通过门禁：

| 目标 | 大小（字节） | SHA-256 前缀 |
| --- | --- | --- |
| linux-x86_64 | 8,367,664 | `38e49c9e3e065539` |
| linux-x86 | 8,062,952 | `b977a206714b445b` |
| linux-arm64 | 8,012,448 | `348c66c08ab69c8e` |
| windows-x86 | 7,501,312 | `220749d5ac507d7d` |
| windows-x86_64 | 9,416,192 | `7e07526a8efe53e3` |
| windows-arm64 | 8,118,272 | `d2e52049fcb30914` |
| macos-x86_64 | 7,958,968 | `9d4e872f0b4940bb` |
| macos-arm64 | 7,310,880 | `6e69ad70bf355923` |

`linux-armv7` 不在上表里：它是在那次同批重建之后加入的第九个目标，合计口径仍是
那份 8 平台记录。它自己的产物是 6,081,560 字节 / `a4cf93ff913b868e`，见下文
「第九个目标：Linux ARMv7 (hard-float)」。

### 打 tag 前全量 review 的约束（AGENTS §14）

`AGENTS.md` §14 规定每次打 tag 前跑 `tools/review-before-tag.py`，把静态门禁、指纹、
并发、泄漏、Rust 与两套 Python 绑定放在同一份工作树上一次跑完，产出 `docs/review-<version>/` 下的
`summary.json` / `bench.json` / `leak.json` 与该 tag 一起提交。

本次实测：28 步全部 pass，233 秒；`async_concurrency_128` 733.9 req/s，
`sync_sequential_1kib` 455.5 req/s，5 种请求形态的泄漏测量全部平坦（fd ≤ +1，
RSS ≤ +396 KiB）。

同批重建全部 9 个平台产物。版本串随 `MINICRONET_VERSION` 进产物，
`audit-core-binaries.sh` 逐个校验 `minicronet/<version>` 标记与 `tools/version.py`
的输出相等。具体版本号只在根 `Cargo.toml`，此处不复述。

### 第九个目标：Linux ARMv7 (hard-float)

2026-11 新增 `linux-armv7`，Rust triple `armv7-unknown-linux-gnueabihf`。与另外 8 个
目标不同，它的前置条件不是 `gclient runhooks` 会满足的：`debian_bullseye_armhf-sysroot`
只在 `--arch=arm` 时下载，缺失时 `gn gen` 直接断言在 `build/config/sysroot.gni:60`。

三条与别的目标不同的硬事实：

1. **必须显式写 `arm_float_abi = "hard"`。** `build/config/arm.gni:51` 在
   `current_os == "linux" && target_cpu != v8_target_cpu` 时默认 `softfp`，而本构建
   正是这个条件；armhf sysroot 是 hard-float，用默认值会把两种 ABI 链进同一份产物。
2. **NEON 是硬依赖，且无法在 GN 里关。** `build/config/arm.gni:9-11` 无条件
   `arm_use_neon = true`。无 NEON 的 ARMv7 核会 SIGILL，不会报告缺特性。
3. **`tools/audit-abi-layout.py` 对它不构成证明。** 该脚本用宿主 `cc` 取
   `sizeof/offsetof`，与 32 位 ARM 无关。Rust 侧 72 处 `offset_of!` 断言按
   `target_pointer_width` 分支（`crates/minicronet-sys/src/lib.rs:330+`），所以 32 位
   能过，但这与 `linux-x86` 同属「交叉未验证」，不能写成已验证。

产物：`core/binaries/linux-armv7/libminicronet.so`，**6,081,560 字节**，
SHA-256 `a4cf93ff913b868e`，ELF32 / `ARM` / `EABI5`，DT_NEEDED 与另外两个 Linux
目标同集合，loader 为 `ld-linux-armhf.so.3`。比 `linux-x86` 小 1,981,392 字节：
`.text` 少 1,970,246（Thumb-2 比 i386 编码密），`.data` 只多 88 字节。

连续性验证：

- `tools/build-core-linux-armv7.sh` 一次跑通 6339 条 ninja 边，产出通过
  `tools/audit-core-linux.sh`（20 个 ABI 符号、loader 名、依赖集、尺寸上限、
  随机源标记、profile 载荷）。
- **可复现**：强制重编同一份源码后哈希不变（`a4cf93ff...` 两次相同）。
- `tools/audit-core-payloads.py`：27 个 artifact/载荷对全部命中，572 字节载荷逐字节相同。
- 变异测试两条：把 x86_64 产物配上自洽 manifest 放进 `linux-armv7/` → 门禁报
  `wrong architecture (ELF 64-bit ... x86-64)`；把 relinked loader 名改成
  `ld-linux-armhf.so.9` → `audit-core-linux.sh` 退出码 1 并打印期望值与实际值的 diff。
- **未运行**：本机无 `qemu-user`，也没有 ARMv7 硬件。按 AGENTS §12 记为
  「已构建、静态审计通过、未加载、未发请求」，与另外 7 个目标同一档。

### 跨平台一致性：能证明到哪一步

只有 linux-x86_64 能在构建机上执行（无 qemu、无 wine、无 32 位运行时）。另外 7 个平台
**没有一次真实运行**，所以「行为一致」不能声称。能证明的是下面这些，逐条都有命令：

| 结论 | 怎么证明 | 强度 |
| --- | --- | --- |
| 8 个产物都由同一份 `core/source/` 编译 | 六个源文件与 Chromium 树里的安装副本 `cmp` 逐字节相同 | 强 |
| 产物都含全部 73 个 profile id，缺失 0、多余 0、无重复 | `tools/audit-core-binaries.sh` 逐个 grep 首尾 id | 强 |
| 8 个产物嵌入的 profile 载荷**逐字节相同** | `tools/audit-core-payloads.py`：从生成头取 `trust_anchor_ids_*` 数组，要求每个产物都含这段字节 | 强 |
| 载荷与 `profiles/normalized_profiles.json` 一致 | 同一个门禁先比对头与输入，头陈旧即失败 | 强 |
| trust anchor 代码路径没有平台分支 | 所有相关文件里 `trust_anchor` 与 `BUILDFLAG(IS_*)`/`ARCH_CPU_*` 同窗口出现 0 次 | 强 |
| `SelectAllTrustAnchorIDs()` 不读系统根库 | 上游 `net/ssl/ssl_config_service.cc:78` 直接返回 `trust_anchor_ids`，唯一赋值点是 `profile_ssl_config_service.cc:63` | 强 |
| 7 个平台**能加载** | — | **无证据** |
| 7 个平台**能发请求** | — | **无证据** |
| 7 个平台发出的 trust anchor 是 32 个 | — | **无证据**（只能由上面几条推断） |

最后三行是这条链的边界。按 AGENTS §12，构建成功 ≠ 能加载 ≠ 能发请求，所以这 7 个平台的
状态记为「已构建、载荷静态一致、未运行」，不能写成「已验证」。

`tools/audit-core-payloads.py` 的存在理由就是这条边界：既然跑不了，就把「产物里装的是不是
同一份数据」变成机器可判的。变异测试两条：换入旧表编译的 linux-x86 产物 → 报
`does not embed trust_anchor_ids_0 (204 bytes)`；把生成头改一个字节 → 报 `the generated
table is stale`。

### 本轮 C++ 修复的平台覆盖

`core/source/` 的四处修改（长度字段上限、close code 1014、`protocol_mode`
移出 profile 块、WebSocket 握手定时器）已进入全部 8 个平台。

证据分三层，因为本机只能执行 x86_64 Linux 二进制（无 qemu、无 wine）：

1. **单一源码来源**：`tools/sync-core.sh` 把 `core/source/*` 安装到唯一位置
   `$CHROMIUM_SRC/minicronet/`，8 个 out 目录全部从这里编译。该副本与仓库
   `core/source/` 逐字节一致（`cmp` 验证 `minicronet.cc`/`engine.cc`/`websocket.cc`），
   四个补丁标记齐备（`kMaxHeaderCount` 3 处、`timeout_timer_.Stop` 3 处、
   `force_quic_everywhere` 3 处、close code 白名单内 1014 为 0 处）。
2. **逐平台重建**：8 个 `build-core-*.sh` 各自退出 0，并各自跑通该平台的
   `audit-core-*.sh`（架构、导出符号、体积上限、运行时依赖）。产物与 HEAD 逐
   字节不同，证明确实重新编译。
3. **可复现性**：linux-x86_64 连续两次强制重建得到逐字节相同的产物
   （`512231db…`），说明产物确实由当前源码确定性构建。

**仍未做到的**：7 个非本机平台没有一次真实运行（AGENTS.md §11
「构建成功 ≠ 能加载 ≠ 能发请求」）。行为验证只在 linux-x86_64 上完成——
`http_version=v3` 报 `ERR_QUIC_HANDSHAKE_FAILED`(-358)、close code 1014 被拒绝、
四个 P0 长度输入返回 `INVALID_ARGUMENT`。其余平台的同三项行为待有对应运行环境时补测。

（表中尺寸与 SHA 是当前提交的产物值。
`audit-core-binaries.sh` 会从产物字节里读 `minicronet/<version>` 标记并与
工作区版本比对，所以版本提升必须重建，否则门禁直接失败——本轮先改版本号时
8 个平台全部报「artifact reports the old version but the workspace version
is the new one」。同一条检查也覆盖了历史上 `core_version()` 长期谎报
`0.4.0` 的那个缺陷。）

三层证据，因为本机只能执行 x86_64 Linux 二进制（无 qemu、无 wine）：

1. **行为**：linux-x86_64 实测过期 -201、主机名不匹配 -200、CA 不受信 -202，`verify=False`
   与 `verify=<CA>` 不回退。
2. **每个架构的编译产物**：8 个 target 的 `obj/minicronet/minicronet/request.o(bj)` 里都能
   用 `llvm-nm` 看到
   `minicronet::Request::OnSSLCertificateError(net::URLRequest*, int, net::SSLInfo const&, bool)`
   的定义（`T`）加 vtable 引用（`U`），Windows 是对应的 MSVC 修饰名。虚函数在已发射的
   vtable 里不会被链接器丢弃，所以链接产物必然含它。
3. **可复现**：重建 linux-arm64 两次得到同一 SHA-256（`3e52609d7449b468`），说明安装的
   二进制就对应当前源码。

未做的是在真实 Windows / macOS / ARM64 机器上跑一次
`test_compat.CertificateErrorTests`。那 8 个用例只需要本地生成证书，不依赖外网，可以直接在
目标机上跑；断言里的 `assertNotIn("ERR_ABORTED", message)` 就是为此写的。

Linux 交叉编译的 pkgconf 与 ripgrep 版本和 SHA-256 已记录在
[`cross-toolchain-lock.json`](../toolchains/cross-toolchain-lock.json)。新机器运行
[`prepare-cross-build.sh`](../tools/prepare-cross-build.sh) 即可安装固定版本；完整 host 与
SDK 检查由 [`check-cross-toolchains.py`](../tools/check-cross-toolchains.py) 执行。Windows/macOS
大型 SDK 快照仍需从可信外部归档恢复；仓库尚无自动下载地址，内容指纹在锁文件里。

### NSS 保留（已决策，不再是阻塞）

曾考虑用 `use_nss_certs = false` 去掉 3 个私有依赖（`libnss3`/`libnspr4`/`libnssutil3`）。
**决策：不移除。** 两个理由：

1. 上游不支持该配置。`use_nss_certs = false` 在 Linux 上编译不过：
   `net::TestRootCerts::Init()` 只在 `use_nss_certs` 分支里进 Linux 源码集（一行 GN
   补丁可解），但 `net::CreateSslSystemTrustStoreChromeRoot()` 在
   `system_trust_store.cc` 的平台 `#if/#elif` 链里 **Linux 只有 `USE_NSS_CERTS`
   一个分支**，必须自己实现一个「只用 Chrome Root Store、不读系统信任库」的版本
2. 那会改变证书校验语义——系统与企业安装的根证书不再被承认，而真实 Chrome 在 Linux
   上是会读的。本项目的契约是与真实 Chrome 一致，所以这是功能行为变更，不可接受

收益本来也只在 manylinux 打包健壮性，不在体积。构建脚本里没有这个开关，不需要改动。

收益主要在 manylinux 打包健壮性（少 3 个私有依赖 `libnss3`/`libnspr4`/`libnssutil3`），
不在体积。

### 其它待确认

- Windows manifest 的 `runtime_dependencies` 曾声明 `libplc4.so`/`libplds4.so`，
  但它们不在 `DT_NEEDED` 里（是 `libnss3` 的传递依赖），属于过度声明
- Python 3.6 wheel 从未在真实 3.6 环境验证过（本机只有 3.12）
- Windows/macOS 的审计脚本和 7 个非 x86_64 构建脚本只做过同构适配和语法检查，
  执行验证是随 ABI v8 那轮才第一次完成

## 后续计划

### 阶段 2 剩余

阶段 2 已收尾，两个候选都有结论、都不再执行：

1. NSS 依赖移除——**已决策不做**，见「已知缺陷与阻塞」里的说明
2. `.rela.dyn` 432 KB 用 DT_RELR 可压到约 50 KB，但 manylinux2014 是 glibc 2.17，
   加载器不支持，**已排除**

### 阶段 3：设计优化

- **进程级唯一网络线程**：`Runtime` 单例只有一个 `base::Thread`，所有 Engine 共享，
  已量化为单核 88–93%、约 2,250 req/s 的限高。加 Engine 不加吞吐。要突破得给每个
  Engine 一条网络线程，或让 `Runtime` 持有线程池。这会改变 profile 隔离的推理方式
  （连接池、会话缓存都挂在 context 上），需要单独设计
- **每块 body 拷三次**：Core 侧 `std::vector`、Rust `copy_bytes`、Python `bytes()`。
  ABI 契约要求 Rust 必须拷一次，能省的是 Core 侧那次（直接传 `IOBuffer`）

### 阶段 4：补测试与迁移收尾

- `tests/` 下 core/rust/python/node/go 五个目录在本机存在但**从未被 git 跟踪**，仓库里
  没有这一层。真实测试在 `bindings/python/tests/test_stability.py` 和各 crate 的
  `#[cfg(test)]` 里。要么补内容，要么删掉这个空壳，不要让它继续冒充测试布局
- profile 表的三份输入（`normalized_profiles.json`、`effective_protocol_params.json`、
  `network_feature_snapshots.json`）已随 chrome_152 迁入 `profiles/`，
  `tools/generate-profile-table.py` 现在能在本仓库直接重新生成。**仍在 `new/` 的**是
  上游那几个 audit 生成器（`extract-*`、`build-normalized-profiles.py`）；新增 profile
  目前靠 `tools/collect-profile-evidence.py` 加 `tools/verify-wire-capture.py` 走通，
  全流水线迁移还没做。
  4 个 `profile_verification` 探针（`profile_isolation_probe.c`、
  `profile_feature_probe.cc`、`profile_state_isolation_probe.cc`、
  `websocket_extended_connect_probe.c`）曾只存在于本机 Chromium 检出里，
  `tools/sync-core.sh` 因此只在这台机器上通过、在任何干净克隆上都会 `die`；现已迁入
  `core/source/`，并由 `tools/audit-core-inputs.sh` 与 `sync-core.sh` 的安装后置校验
  双向守住（见下）
- Windows SDK/MSVC 与 macOS SDK/osxcross 目前以快照内容指纹锁定，仍需从可信外部归档恢复；
  对应上游输入尚未形成可从零重建的完整链路。

### 阶段 5：profile v2 剩余专题

`new/PROFILE_V2_TODO.md` 的 7 个专题里只有第 3 项（FeatureList 快照）标了完成，
其余 6 项需逐项核对：TLS 扩展集合与顺序、完整 H2 数值 SETTINGS、WebSocket 握手
差异、代理连接池、session resumption/0-RTT/Alt-Svc、cache/cookie/连接池策略。
需要抓包证据支撑，建议单独排期。

### WebSocket 背压

WebSocket 已经是消费者驱动的 pause/resume：`pending_data_` 计数配合
`HasPendingDataFrames()` 让 channel 在还有未消费帧时暂停读取，`ResumeReading()`
在消费完后恢复，同一时刻最多一条消息在飞行，不存在「超限断连」。端到端验证已补上
本地 `ws://` echo：`test_websocket_sync_and_async` 现在同步和异步各发一帧并收到
回显，不再依赖外部 `MINICRONET_WS_URL`。本地 `wss://` echo 也覆盖同步/异步
TLS 数据帧；外部 `MINICRONET_WSS_URL` 仍可作为另一端点复核。

### 发布

PyPI 上的 0.2.1.1 存在背压挂死和 IDN 崩溃，两者都已修复并随 **0.2.2** 发布
（0.2.2 起 crate 与 Python 版本同号，不再有四段版本号）。版本号见根 `Cargo.toml`。
发布路径：打与 `Cargo.toml` 一致的 `v<版本>`
tag 触发 `pypa/gh-action-pypi-publish`（OIDC 可信发布，需要 PyPI 侧把
`komAAmok/chrome_client` 的 `build-wheels.yml` 加进 trusted publishers），属于
不可撤销操作；重复上传同名文件会被 PyPI 以 400 拒绝。

## PyO3 0.30.1 迁移与 Python 支持矩阵（2026-10-22）

把现代绑定从 PyO3 0.28.3 升到 **0.30.1**，并把「哪个解释器加载哪个扩展」的下界从
3.7 抬到 **3.9**。这不是一次纯粹的依赖升级：新读到的两个上游事实改变了打包矩阵。

| 事实 | 复核位置 |
| --- | --- |
| PyO3 0.30.1 的最低支持版本是 **3.9** | `pyo3-build-config-0.30.1/src/impl_.rs:26` `MINIMUM_SUPPORTED_VERSION = { major: 3, minor: 9 }` |
| 它的 abi3 上限是 **3.15** | 同文件 `:40` `STABLE_ABI_MAX_MINOR: u8 = 15` |
| feature 表只有 `abi3-py39`..`abi3-py315`，**没有** `abi3-py37`/`abi3-py38` | crates.io 索引 0.30.1 的 features；写上不存在的 feature 是编译期错误 |
| 因此现代轮子标签是 `cp39-abi3` | maturin 1.15.0 实跑产物 `tagprobe-0.0.0-cp39-abi3-manylinux_2_38_x86_64.whl` |
| PyO3 0.15.1 的 abi3 上限是 **3.9**（`ABI3_MAX_MINOR = 9`） | `pyo3-build-config-0.15.2/src/impl_.rs:23` |

于是矩阵变成：**3.6–3.8 → `bindings/python36`（0.15.1 + `abi3-py36`，cp36-abi3）**，
**3.9–3.15 → `bindings/python`（0.30.1 + `abi3-py39`，cp39-abi3）**。
free-threaded（3.13t/3.14t/3.15t）维持**明确不承诺**：abi3 在 free-threaded 上不生效
（`applicable_stable_abi` 在该情况下返回 `None`），模块也仍声明 `gil_used = true`。

### 破坏性更新对本 crate 的影响是零

0.30.1 的变更清单里踩不到本 crate 的有：移除 0.28 弃用项、`#[pyclass]` 不再默认派生
`FromPyObject`、`pyo3_build_config` 若干 API 改动、`PyBuffer` 若干方法弃用。
两个 `src/lib.rs` **一行未改**即可编译，且 `cargo clippy -- -D warnings` 干净。
证据：两处 `git diff` 为空；`cargo tree -p chrome-client-python -i pyo3` → 0.30.1。

真正需要动的是**版本与打包**两处，不是源码：

```
bindings/python/Cargo.toml: pyo3 = { version = "=0.30.1", features = ["extension-module", "abi3-py39"] }
bindings/python36/Cargo.toml: pyo3 = { version = "=0.15.1", features = ["extension-module", "abi3-py36"] }   # 未动
```

`generate-import-lib` 被删除：0.29 起它是 no-op（Windows 改走 `raw-dylib`）且已弃用。
删除后 `cargo check --target x86_64-pc-windows-msvc` 仍通过，并连带移除了 4 个依赖
（`python3-dll-a` → `cc` → `shlex`/`find-msvc-tools`）。锁文件里 `syn 2.0.119 → 3.0.9`
看着像大升级，但 `cargo tree -i syn` 表明只有 pyo3 的两个 proc-macro crate 使用它，
属强制升级而非顺带漂移。

### 修掉的那个真实缺陷：facade 阈值与 abi3 下界是两个数字

`bindings/python/chrome_client/_python_impl/_native.py` 用
`sys.version_info < (3, M)` 决定加载哪个原生模块，而 `abi3-py3N` 决定那个模块的轮子
能在哪一版上装。**两者互不知情**，PyO3 只校验 N 与*构建解释器*的关系，从不读 facade。
迁移后若 M 仍停在 7，3.7/3.8 的解释器会装 cp36-abi3 轮子（其中只有
`chrome_client_native36`）却去要 `chrome_client_native`，**在一个 README 打着 ✓ 的
版本上 ImportError**。修法是 M 改为 9，并把这条等式变成门禁（见下）。

### 新增的门禁与它们的变异测试

- `tools/audit-pypi-metadata.sh` 末尾新增一致性断言：从 `bindings/python/Cargo.toml`
  解析 `abi3-py3N` 得 N，从 `_native.py` 的 `MODULE_NAME` 行解析 `(3, M)` 得 M，
  断言 **N == M**，不等就报出两个数字与两处 file:line。附带断言 py36 crate 仍是
  `=0.15.1` + `abi3-py36`、现代 crate 的 abi3 不是 `abi3-py37/38`（防回退）、pyo3 必须用
  `=` 精确 pin（否则 feature 表不可知）。
- 该门禁自己先有一个缺陷：首版正则 `abi3-py(\d+)` 把 `abi3-py36` 读成 `36`，
  报出「abi3 floor is 3.36」。改为 `abi3-py3(\d+)` 后 `36→6`、`39→9`、`315→15`。
- 变异测试（AGENTS.md §6）：`_native.py` 改回 `(3, 7)` → exit 1，报错数字是
  `3.9`/`3.7` 而非 `3.39`；`abi3-py39` 改 `abi3-py38` → 命中「does not exist in
  pyo3 0.30.1」。两次都恢复并用 diff 证明字节一致。
- `.github/workflows/build-wheels.yml` 新增 `python39-smoke` job：在**真 Python 3.9**
  上装 Linux x86_64 现代轮子，断言 `MODULE_NAME == 'chrome_client_native'` 并真发一次
  `https://example.com` 请求断言 200，且已加入 `publish.needs`——否则装不上的轮子照样能
  发布，门禁形同虚设。这是 LESSONS 37「下界必须真在那一版解释器上执行」的落点。

该 job 上线前修掉三个缺陷：artifact 名少一层 `linux-`（实际上传名是
`wheel-linux-linux-x86_64-python`，`matrix.core-target` 本身已含前缀）；断言用了
`chrome_client._python_impl._native` 这个**被覆盖的包属性**
（`_python_impl/__init__.py:17` 的 `from ._native import native as _native` 把它重绑成
扩展模块本身，无 `MODULE_NAME`），改用 `importlib.import_module`；`publish.needs`
不含该 job。

### 版本提升与 Core 重建必须同时落地

升版本号会让 `tools/audit-core-binaries.sh` 全红：它从每个产物的**字节**里读
`minicronet/<version>`（`minicronet.cc` 的默认 User-Agent 字面量）与工作区版本比对，
它读产物不读 manifest，所以陈旧 manifest 骗不过它。本轮 8 个平台已全部重建并刷新
manifest（`--abi-version 8`）：

| 目标 | 字节 | SHA-256 前 16 位 |
| --- | --- | --- |
| linux-x86_64 | 8,863,392 | c5806d82473c6229 |
| linux-x86 | 8,776,588 | 8e7d378b7d71f954 |
| linux-arm64 | 8,692,184 | 652687b39eac573b |
| windows-x86_64 | 10,299,392 | 78d519fb43d95eb4 |
| windows-x86 | 8,134,656 | 57b7c1a59ea80840 |
| windows-arm64 | 8,960,000 | 7dabbd24677ed50a |
| macos-x86_64 | 8,536,776 | 9cae8c52ff777c89 |
| macos-arm64 | 7,872,560 | 2ae93a3341fb1f08 |

重建是增量的（各 `out/` 已有 obj，只重编 Core 相关目标并重链接），
`sync-core.sh` 先从根 `Cargo.toml` 注入版本头（版本号只在那里），`install-core-binaries.py` 再刷新 manifest。
三者现已一致：`core_version()` = `__version__` = 根 `Cargo.toml` 的 `workspace.package.version`。

### 变更（main，未发版）：收缩 API 表面，删掉 14 个 curl_cffi 关键字

本项目是 Chromium 后端的指纹客户端，不是 libcurl 的 drop-in。那些「接受后拒绝」或
「接受后忽略」的关键字现在**不存在**：传了就是 `TypeError`。

| 删除 | 替代 |
| --- | --- |
| `ja3` `akamai` `perk` | `impersonate="chrome_<major>"` |
| `interface` `curl_options` `max_recv_speed` `thread` `debug` `quote` | 无（Core 没有对应能力） |
| `doh_url` | `doh_template=` + `dns_secure_mode=2` |
| `max_redirects` | `allow_redirects=False`（单跳）；上限固定 20（`CHROMIUM_MAX_REDIRECTS`） |
| `dns_over_tls` `dns_padding` | 无（Chrome 桌面版没有 DoT / EDNS0 padding） |
| `referer` | `headers={"Referer": ...}`（Core 路由到 `SetReferrer`） |

`ExtraFingerprints` 从 15 个字段缩到 2 个（`header_order`、`form_boundary`，两项都真生效）；
`_NEUTRAL_EXTRA_FP` 整表删除，手写 mapping 里的未知键由 `validate_extra_fp` 点名拒绝。

**连带清掉的死代码**：`_validate_max_redirects`、`self.max_redirects`、`effective_max`、
`options["max_redirects"]`、`reject_fingerprint_overrides`、`PreparedRequest.quote`、
`build_url(..., quote=)` 分支、`_NEUTRAL_EXTRA_FP`。

**新增门禁** `tools/audit-compat-surface.py`：四个入口（两个构造器 + 两个 `request()`）的
每个关键字都必须有判决（ENGINE / REQUEST / FACADE），已删除的 14 个必须缺席。三个方向都
做过变异测试（新关键字、已删关键字回来、判决没有对应关键字）。

`multipart=` 与 `CurlMime` 也一起删掉：实测同一组 part 用 `files=`（含 `(None, data)` 无文件名
字段、3 元组 content-type、4 元组 per-part headers）与 `CurlMime` 产出的 body **逐字节相同**，
两者只差 part 顺序。渲染器保留为私有 `_MultipartBody`（`encode_multipart` 仍在用），
`chrome_client.CurlMime` 不再导出。

`accept_encoding=` 也删了：六次探针（默认、`identity`、`gzip`、`br`，以及两种 `headers=` 写法）
到线全部是 profile 值 `gzip, deflate, br, zstd`——Chromium 自己决定这个字段，关键字承诺了一个
Core 给不了的控制。`Session.request` 31 → 30。

**ABI 未变**，九个平台产物不需要重建；`audit-pypi-metadata.sh` 的重定向载体随契约改写
（从「只能是 None」改成「说不上是参数」），同样做过变异测试。

规模：构造参数 51 → 41（`AsyncSession` 52 → 42），`Session.request` 43 → 31；
测试 612 → 608 条（合并/删除针对已删关键字的断言，并新增「它们确实不在了」的断言）。
### 变更（main，最近一个 tag 之后）：`header_policy` 默认 `compat`

`Connection: keep-alive` 这类从 devtools 复制出来的头出现在大量旧脚本里，逐个报错的迁移
成本换不到任何安全性——这些字段在 Chromium 里根本写不进去。因此 facade 的默认改成三档：

| 值 | 六个 hop-by-hop 字段 | 五个「Chromium 决定值」的字段 |
| --- | --- | --- |
| `compat`（默认） | 移除，计入 `dropped_headers` | 照旧发送 |
| `strict` | 抛 `UnsupportedFeature` | 照旧发送 |
| `drop` | 移除并计数 | 也移除（profile 抓到的值上线） |

**为什么不是把 `drop` 设为默认**：那会连 `Cookie`、`Host`、`Content-Length`、
`Transfer-Encoding`、`Accept-Encoding` 一起静默丢弃。实测过一次：11 条既有测试红，
其中两条正是「调用方给的 `Cookie` 头必须原样上线」——对这种字段，「发出去」和「被丢掉」
是两种不同结果，而调用方常常依赖前者。所以默认只收窄到「根本写不进去」的六个。

ABI 侧不变：`MN_HEADER_POLICY_REJECT = 0` 仍是零值，`drop` 才传 `MN_HEADER_POLICY_DROP`；
`compat` 由 facade 先滤掉那六个名字、再按 REJECT 调用，所以九个平台产物无需重建。

进程级开关仍是 `CHROME_CLIENT_HEADER_POLICY` / `set_default_header_policy()`，只是默认值
从 `strict` 变成 `compat`；`Session(header_policy=...)` 显式值优先级最高。
### 验收（2026-11-26，ABI v15）

这一轮把「哪些头名不可写」从三个绑定层 frozenset 下沉到 Core：ABI 14 → 15，
新增 `mn_header_disposition` 一个符号（32 → 33），并在 `mn_request_config_t` 末尾追加
`header_policy`。结构体大小不变——该字段落进
`strip_authorization_on_cross_origin_redirect` 之后的既有 padding，x86_64 仍是 152
字节、i686 仍是 100 字节，`audit-abi-layout.py` 核对 8 个结构体 107 个字段。

**规则只有一份**：`mn_request_create` 按 `header_policy` 拒绝（REJECT）或移除（DROP）
表里的名字，`mn_websocket_create` 用同一张表的 WS 作用域，绑定层通过
`mn_header_disposition` 只问不抄。`audit-layer-ownership.py` 的 KNOWN 从 12 条降到 9 条。

**九平台产物**（版本串取自根 `Cargo.toml` 的 workspace 版本；本文件不复制那个数字，33 个导出符号，`audit-core-binaries.sh` 9/9）：

| target | ABI 14 尺寸 | 当前尺寸 | Δ | sha256 前缀 |
| --- | --- | --- | --- | --- |
| linux-x86_64 | 8,662,576 | 8,662,576 | 0 | `17f9b9a4` |
| linux-x86 | 8,264,304 | 8,264,848 | +544 | `86c89564` |
| linux-armv7 | 6,250,672 | 6,251,112 | +440 | `c6211cdf` |
| linux-arm64 | 8,307,744 | 8,308,640 | +896 | `5f60491e` |
| macos-x86_64 | 8,140,016 | 8,140,080 | +64 | `a5fedf42` |
| macos-arm64 | 7,476,800 | 7,476,864 | +64 | `2e6d43fa` |
| windows-x86_64 | 9,629,184 | 9,630,208 | +1,024 | `2b1f9a17` |
| windows-x86 | 7,665,664 | 7,666,176 | +512 | `df1b19fb` |
| windows-arm64 | 8,325,632 | 8,326,656 | +1,024 | `e634cb53` |

尺寸余量：linux 2.01%、windows 2.03%、macos 2.04%（`audit-core-size-ceilings.py`）。
ABI 15 的产物先在前一个版本下建成、随后随本次版本推进重新链接；只有版本串变化，九个目标
**尺寸逐字节不变**，只有 sha256 变了。

**门禁**：静态 27 项全绿（含 `audit-profile-probes.sh`：feature boundary 与 profile
isolation 通过；`profile_state_isolation_probe` 因缺 `HTTP_BASE` / `HTTPS_BASE` 按文档
跳过）、`cargo fmt/check/clippy/test`、`python36` 的 `clippy --locked`、
`audit-python36-artifact.py`（本次构建的 manylinux wheel）、`audit-doctests.py`、
`mutation-fingerprint-gates.sh` 7/7 全部通过，Python 套件 607 条 163 秒 OK（2 skip）。

**本轮同时修掉的门禁缺陷**（两条都先红过）：

1. `tools/audit-core-binaries.sh` 里有**第四份**手写导出表。ABI 15 加符号后九个产物
   全部正确，门禁却对 linux-x86 报 `set differs`——它自己还停在 32 个。改为读
   `core/exports/minicronet.exports`（`audit-abi.sh` 已证明四份载体一致）。
2. `tools/mutation-fingerprint-gates.sh` 两条 session-parity 变异自 P0 加入
   `header_policy=` 之后就锚不上代码了，`assert` 失败被计成
   `MUTATION NOT DETECTED`——**这条门禁从那个提交起一直是红的**。改为按选项名定位。

**体积**：复测 `optional_trace_events_enabled = false`（「已排除的精简候选」里已有的
结论），linux-x86_64 全量重编后产物 sha256 与改动前完全一致、8,662,576 字节——
结论被复现，不是新发现。args.gn 已还原，`record-core-build-args.py --check` 9/9。

**仍然做不到的**：只有 linux-x86_64 被真实加载并发请求（`run-http-smoke.py`、
`minicronet_smoke`、`minicronet_abi_cpp_smoke` 与 607 条 Python 用例），其余八个平台
仍只有 payload 字节一致与静态审计。`audit-v9-profile-fields.py` 需要 19 MiB 的独立抓包
证据集（按设计不进仓库），本机没有，因此该步在本机不可运行——不是通过。

---

### 验收（2026-11，ABI v14）

这一轮把能力查询与平台身份下沉到 Core，ABI 从 12 升到 14（新增
`mn_engine_capabilities`、`mn_platform_user_agent_group`、`mn_platform_hint` 三个
符号，29 → 32）。

**静态门禁 27/27 全绿**：`audit-abi`（v14，32 符号）、`audit-abi-layout`（8 结构体
104 字段）、`audit-layer-ownership`、`audit-readme`、`audit-pypi-metadata`、
`audit-python-stubs`、`audit-doctests`、`audit-extra-fp`、`audit-session-parity`、
`audit-frozen-headers`、`audit-discard-fingerprint`、`mutation-fingerprint-gates`、
`audit-client-hints`、`audit-python-typing`、`audit-core-binaries`（**9/9**）、
`audit-core-inputs`、`audit-core-source-fingerprint`、`audit-core-size-ceilings`、
`audit-core-payloads`、`record-core-build-args --check`、`audit-padding-rule`、
`audit-tls-version-range`、`audit-h1-alps-absence`、`audit-h3-profile-support`、
`audit-h2-framing`、`audit-v9-profile-fields`、`audit-python36-artifact`；
Rust 四项（`fmt` / `check` / `clippy -D warnings` / `test`）全过。

**九平台产物全部为 ABI 14**，每个 32 个导出符号；`python36` wheel 同步重建。

**这一轮修掉的问题**（细节见 `docs/LESSONS.md` §86-88）：

1. `quic://` 代理从「硬编码不支持」改为由 Core 报告能力位决定。同时发现
   `mn_engine_capabilities` 的位 1（bracketed 链）**无法兑现**——ABI 存不出多跳链，
   已改为保留位而不是谎报。
2. `proxy=` 与 `proxy_chain=` 走两条不同解析路径，同一个代理换个选项名就一个能用一个
   报 `InitializationFailed`；`socks://` 在 `engine.cc` 里根本没有分支。
3. 全无效的 `proxy_rules`（如 `http=garbage://x;https=garbage://y`）被 `ACCEPTED`
   之后**静默直连**，代理端口零连接而请求返回 200。已按 `type` 分两种形态检查。
4. 模块级 `chrome_client.get(url, impersonate=...)` 只发 4 个头——`impersonate` 与
   `platform` 不在 `api._SESSION_ONLY` 里，抓包头一个都没注入。
5. 平台身份有两份独立派生（Python 的 `sys.platform` 与 Core 的 `ARCH_CPU_*`），
   在同一台机器上加载 32 位构建时会分叉。已下沉到 ABI v14。

**`linux-armv7` 仍未加载、未发请求**，本轮尝试用 `qemu-arm` 补上但段错误，原因未查明
（详见 `docs/NEXT_STEPS.md`）。

**2026-12 更新：已加入 wheel 工作流，但运行时仍未验证。** `build-wheels.yml` 的
linux 矩阵新增了 `armv7-unknown-linux-gnueabihf` 一行，它构建 `armv7l` wheel 并随
其余平台一起上传、参与 publish。这条矩阵行**没有任何步骤加载该 wheel**——
GitHub 没有 ARMv7 runner，全部步骤跑在 QEMU 下。构建后加了两条静态断言：
platform tag 必须含 `armv7l`，且 wheel 内 `libminicronet.so` 必须是
`ELF 32-bit ARM EABI5`（两个变异测试已做：x86_64 产物冒充 armv7 → 构建失败；
无 Core 的 wheel → 构建失败）。

因此「不发布 ARMv7 wheel」这句已不成立，改为「发布但静态验证」。运行时证据仍然缺失，
`docs/PLATFORM_SUPPORT.md` 的表格已标明这一点，README 也未对该平台打 ✓。

---

### 验收（2026-11，ABI v12）

（发布日期与版本号只在根 `Cargo.toml` 的 `workspace.package.version`，本文不复述——复述过，且因此漂了两版。）

**静态门禁全绿**：`audit-abi`（v12，29 符号）、`audit-abi-layout`（8 结构体
104 字段）、`audit-layer-ownership`、`audit-readme`、`audit-pypi-metadata`、
`audit-python-stubs`、`audit-doctests`、`audit-python-typing`、`audit-extra-fp`、
`audit-client-hints`、`audit-core-binaries`（**9/9**）、`audit-core-inputs`、
`audit-core-source-fingerprint`、`audit-core-size-ceilings`、`audit-core-payloads`、
`record-core-build-args --check`、`audit-session-parity`（含「构造选项是否真的到达
Core」这一项）、`audit-python36-artifact`；Rust 四项
（`cargo fmt` / `check` / `clippy -D warnings` / `test`）全过。

Python 套件 **561 个用例通过、2 个 skip**。

**九平台产物全部为 ABI 12**：linux-x86/x86_64/arm64/armv7、
windows-x86/x86_64/arm64、macos-x86_64/arm64。

**这一轮修掉的两个缺陷，都是「门禁声称验证了、实际没有」**：

1. `bindings/python36` 无法发出任何请求。共享 facade 无条件传 11 个位置参数与 11 个
   关键字给 `PyEngine`，而 3.6 扩展的构造签名只有 11 个参数、`request` 只有 10 个。
   第一个请求就 `TypeError`。`audit-python36-artifact.py` 当时在 `native = load()`
   **之后**才改 `MODULE_NAME`，所以它测的是现代扩展，永远发现不了这个。
2. `take_body_buffers=True` 是空选项。它被存进 session 然后从未传给
   `engine.request()`，零拷贝一次都没发生过；两种行为返回的字节完全一样，没有任何
   门禁能看出来。

两条的回归测试都在 `bindings/python/tests/test_session_defects.py`
（`Py36BindingShapeTests`、`EngineOptionForwardingTests`），并且都做过变异测试：
删掉转发 / 删掉参数后测试变红。

**仍未验证的一项**：真实 Python 3.9 解释器上运行现代轮子只能由 CI 的 `python39-smoke`
证明，本机只有 3.12；同样，3.7/3.8 上安装 cp36 轮子这条路本机也无法执行。

## 兼容层审计（2026-10-14）

**本轮含一个破坏性变更**：`impersonate="chrome"` / `"chromium"` 从「解析到最新
pinned profile」改为**抛 `ImpersonateError`**，必须给出精确的 `chrome_<major>`。

理由是防漂移：裸家族名会解析到本构建恰好最后收录的 profile，一旦新增 profile，
调用方的指纹就在**无人要求**的情况下改变。对一个以指纹保真为卖点的库，静默漂移
比缺失更糟，所以按 fail-closed 处理（AGENTS.md §8）。`chrome<major>` 与
`chrome-<major>` 等拼写不受影响。版本号因此提升一个 patch 位（按维护者选择，
未进 minor 位）；具体数字只在根 `Cargo.toml`，本文件不复述。

同一轮修掉的缺陷：

| 缺陷 | 根因 | 证据 | 修复 |
| --- | --- | --- | --- |
| 调用方编辑 cookie jar 时 engine 缓存被死 generation 填满 | `_resolve_cookies` 的两条换 generation 路径不对称：`discard=True` 分支有 `discard(slot.config)`，调用方编辑分支没有。被取代的 slot 已不可达（mirror 不再匹配 jar），却仍占着有界缓存槽位 | 8 次调用方编辑 → `len(_engines)` 从 1 涨到 **8**（`DEFAULT_MAX_ENGINES` 正是 8），即全部槽位被尸体占满 | 补上 `discard`，两分支对齐；新增 `test_editing_the_cookie_jar_does_not_fill_the_engine_cache` |
| stub prose 里的 profile 版本区间漂移 | Literal 块由 `generate-python-stubs.py` 生成，但**周围散文是手写的**，没有任何东西重新生成它 | `chrome_99 .. chrome_153` 在 3 个 stub 的 **9 处**存活，跨越 154 与 155 两次新增；`available_profiles()` 的 docstring 示例返回值直接是错的 | 全部修正为 155；新增 `check_prose_version_ranges()` 门禁 |
| stub prose 交叉引用指向不存在的类型 | Sphinx 风格的 `:class:`/`:data:` 引用失效时只渲染成纯文本，既不报错也不链接 | 全库扫描 57 处裸引用，全部可解析；`_types.pyi` 的 `__all__` 里有一个**从未定义**的 `ChromeFamilyAlias` | 新增 `check_prose_type_references()` 门禁；删除悬空条目 |

**被证伪的一个假设**（未改代码）：我原本判定 `_AsyncState.notify()` 的节流提前返回
会因 Rust 侧 `notify_scheduled` 单飞闸门保持置位而永久挂死消费者。插桩三轮后
**否定**：`buffered >= STREAM_BUFFER_LIMIT` ⟹ `chunks` 非空（`buffered` 是 `chunks`
元素大小之和，只由 `__anext__` 的弹出递减，弹出后必然调 `resume()`），而消费者只在
`chunks` 为空时才停泊。实测节流返回次数与 `resume()` 重排次数**逐次相等**（37/37、
18/18），且从不在消费者停泊时发生。直接合入那个「防御性重排」补丁会引入每 1 ms 的
忙轮询并掩盖真实观察。**插桩的价值在这里：先证明可达性再决定合入。**

同时量出一个当时**尚未处理**的精度问题：`STREAM_BUFFER_LIMIT` 是 1 MiB，但控制只在
批次边界生效，实测 `buffered` 可达 **2,162,160 字节（2.06 倍）**，批次上限
`ASYNC_POLL_BATCH = 64` 个 chunk。2026-12-05 已按 `STREAM_POLL_CHUNK_BUDGET`
收窄批次尾部（见本节顶部的审查修复），同一类 fixture 的 Python 峰值为
**1,179,648 字节（1.125 倍）**，不再把整批 64 个 chunk 一次塞入。

**新门禁都做了变异测试**（AGENTS.md §6）：破坏版本区间 → exit 1；删光全部区间 →
触发空转守卫 exit 1；注入裸的 `ChromeFamilyAlias` 引用 → exit 1；删光全部裸引用 →
触发空转守卫 exit 1。两个守卫都必需：一个「找不到任何东西就通过」的检查等于没有检查。

**测试诚实性**：我先写的第二个 engine 回归测试（断言普通请求不重建）**在修复前也
通过**，即不具备区分度，已删除而不是留下充数。Python 套件从 128 增至 131 个用例。

## 本轮审计修复（2026-09-23）

对全仓库做了一次审计与复核，修掉的问题、每条的经验和新增的门禁都记在
`docs/LESSONS.md`；面向后续改动的强制规则记在 `AGENTS.md`。摘要：

- `core_version()` 返回了一个早已过期的 `0.4.0`：Core 的版本串改为构建期从根
  `Cargo.toml` 注入（`tools/version.py` + `tools/sync-core.sh`），并把
  `docs/PROJECT_STATUS.md` 纳入版本门禁的扫描范围。
- `http_version` 对 h2/h3 谎报 `HTTP/1.1`：先改为只在能证明时返回 `None`，ABI v9 后
  改由 `mn_request_negotiated_protocol` 报告真值——状态行不再参与，`UNKNOWN` 仍如实
  报 `None`。四层（Core/Rust/pyo3/facade）已全部接通。
- 异步流式响应在 `allow_redirects=False` 或较紧的 `max_redirects` 下静默丢 body：
  流式响应现在始终挂载 reader，与同步路径一致。
- `discard_cookies=True` 仍会发出 Core 存储里的 cookie：改为切换到空 cookie store 的
  同配置 Engine，并在请求后丢弃被取代的 slot（同时修掉 engine 缓存抖动）。
- `send()` 忽略 session 默认值（含 `max_response_bytes`）：现在补齐会话级默认。
- `priority=` 的 stub 写 `int` 而运行时只接受字符串：`_types.pyi` 早已定义
  `RequestPriority: TypeAlias = Optional[Literal["default", "highest", "medium",
  "low", "lowest", "idle"]]`，但 `api.pyi` 的 10 处与 `sessions.pyi` 的 24 处签名
  仍在写 `Optional[int]`，该别名被引用 0 次、也不在 `_types.pyi` 的 `__all__` 里。
  stub 门禁只校验参数名存在、不校验注解类型，所以这 34 处一直「通过」。现已全部
  换成 `RequestPriority` 并补进 `__all__`（变异测试：把其中一处改回 `Optional[int]`
  → `audit-python-stubs.py` 报 verb 签名不一致）。
- 默认请求在 chrome_124+ 上发出 `priority: i` 而非真实 Chrome 的 `u=0, i`：ABI 的
  `MN_REQUEST_PRIORITY_DEFAULT` 与 `LOWEST` 同落 `net::LOWEST`（`request.cc:198-201`），
  urgency 算成 3（`quic_http_utils.cc:16`），而 3 是 RFC 9218 的默认值、序列化时被
  省略（`quic_stream_priority.cc:19-27`），只剩一个 `i`。真实 Chrome 导航走
  `kVeryHigh`→`net::HIGHEST`（`document_loader.cc:2142`、`web_url_request.cc:61-62`），
  urgency 0 → `u=0, i`。修法在 facade：`impersonate.default_priority()` 让 124+ 默认
  `highest`，99–123 保持不发该头（它们本来就不发，动它会改指纹）。实测 124/140/155
  现发 `u=0, i`+weight 256，99/123 仍为 absent+147；显式 `priority=` 依旧优先。
- `AsyncResponse.close()` 对异步响应是空操作并泄漏原生请求：现在会取消并摘除。
- 32 位 ABI 布局测试的三个结构体尺寸写错（88/28/76 → 84/32/80）：按头文件实测值修正。
- `[workspace.lints]` 因为成员没有 `[lints] workspace = true` 而从未生效：四个
  manifest 都已加入，并用一次故意违规确认 `E0133` 会失败。
- 历史 User-Agent 的平台令牌硬编码为 Linux：改为按 `BUILDFLAG(IS_WIN/IS_MAC)` 与架构分支。
- 仓库无 `LICENSE`、无第三方归属：新增 `LICENSE` 与 `THIRD_PARTY_NOTICES.md`（10 个
  组件的许可全文取自固定 Chromium 检出）。
- 工具脚本里的开发者绝对路径：改为 `tools/core-paths.sh` 统一解析（兄弟目录 → `$HOME/chromium`）。
- 8 个平台 Core 已按上述 Core 源码改动全部重建并刷新 manifest。

仍未闭合、已记入 `NEXT_STEPS.md` 的：ABI v9 协商协议、ABI v9 逐请求/会话级 DNS 配置、32 位布局的 CI 执行路径、
产物来源证明（重建比对/签名）、Windows/macOS SDK 快照的上游来源与干净重建链、git 历史瘦身。

## 代理认证修复（2026-09-24）

**带 realm 的 407/401 挑战永远不会认证**——这是本轮唯一一个「静默失效」级别的缺陷：
凭据从未发出，调用者拿到一个裸的 407，没有异常也没有日志。

根因在 ICU 数据集而不在代理代码：`core/icu/filter.json` 排除了 `conversion_mappings`，
而 HTTP Basic/Digest 的 realm 解码要经
`ConvertToUtf8AndNormalize(..., kCharsetLatin1, ...)` → `ucnv_open("ISO-8859-1")`，该名字是
`windows-1252-html` 转换器的别名。转换器打不开 → `ParseRealm` 失败 →
`CreateAuthHandler` 返回 `ERR_INVALID_RESPONSE` → `ChooseBestChallenge` 静默丢弃挑战 →
`GetAuthChallengeInfo()` 返回 nullptr → `NotifyAuthRequired()` 从不发生 →
Core 的 `Request::OnAuthRequired` 一次都不执行。逐层证据与调用点行号见
`docs/LESSONS.md` 第 22 条与 `core/icu/README.md`。

- `filter.json` 改为 `includelist: ["windows-1252-html"]`，数据集 191,056 → **194,064**
  字节（+3,008），每个平台的库相应 +4,096 字节
- `_NET_ERRORS` 补上 `-375 ERR_TOO_MANY_RETRIES`：凭据被拒时 Chromium 在同一个
  `URLRequest` 内重试到 `kMaxRestarts`(32)，最终报的是这个码，此前调用者只看到裸的
  `net error -375`
- 新增 `test_compat.ProxyAuthenticationTests`：夹具**真的**回 407 并断言响应体，覆盖
  带 realm 的挑战、URL 内嵌凭据、以及错密码必须失败三种情况
- 8 个平台 Core 全部重建并刷新 manifest

原先「没有任何现有功能依赖 ICU 转换器」的断言已被删除：判断数据可否裁剪时只看了本仓库的
调用点，漏掉了 **Chromium net 层自己**的消费者。

## Session 重构与 profile 请求头（2026-11）

两件事，第二件依赖第一件的结构。

### 传输上下文变成值：`SessionBinding`

`Session` 的传输配置（profile / 代理 / 凭据 / TLS 校验 / CA / UA / Accept-Language /
协议钉 / HTTP cache）原本散在十几个可变属性里，由 `_engine_config()` 每次请求现场拼。
现在它是一个不可变值 `SessionBinding`，同时充当引擎缓存键（`EngineConfig` = binding +
`generation`），所以「两条请求是否共享连接池、TLS 会话缓存、H2/H3 会话池」从推断变成
`==` 比较。`Session.binding(url)` 把它暴露出来。

`generation` 不在 binding 里：它只表示 cookie store 换代，混进传输身份正是
`discard_cookies` 历史缺陷（LESSONS §43）的根因。

`EngineSlot` 记录 in-flight 计数，`EngineCache.acquire()` 返回租约，cookie 解析换引擎时
`lease.rebind()` 把租约挪到新 slot；淘汰一个仍在使用的 slot 记为 `deferred`。
`Session.stats` 暴露 `builds`/`hits`/`evictions`/`deferred`/`inflight`——LESSONS §29 的
「每请求重建上下文」不再只能靠 TIME_WAIT 发现。

### 同步与异步各自都改，共享同一实现

| 能力 | 同步 | 异步 |
| --- | --- | --- |
| `SessionBinding` / `binding()` | ✅ | ✅ |
| `stats` 计数器 | ✅ | ✅ |
| 租约 pin/release + `rebind` | ✅ | ✅ |
| cookie 解析串行化（`_cookie_lock`） | ✅ | ✅ |
| 零复制流式重切块 | `_stream_chunks` | `_astream_blocks`，共用 `_take` |
| 单次聚合复制 | — | `b"".join`，替代 `bytearray` + `bytes()` 两次复制 |
| `close()` 后仍在飞的流可读完 | ✅ | ✅ |

重切块实测（4 MiB / 64 KiB buffer）：512B 块 602 → 1877 MiB/s（3.1×），
4 KiB 块 4042 → 7568 MiB/s（1.9×）。对齐的 buffer 原样交出，由对象 identity 断言锁定。

### 默认请求头 = profile 自己的抓包

`impersonate=` 原本只换 `User-Agent` 版本串，一个 `chrome_155` 会话发 4 个头，而那个版本
发 14 个。现在表由 `tools/generate-client-hints.py` 从六条独立抓包生成（六条必须全等），
`browser_headers.py` 把它变成有序头列表，`BaseSession._browser_headers` 在唯一的
`prepare_request` 入口合并——同步与异步共用。**72/72 profile 逐字节且顺序一致。**

两处刻意偏离抓包，理由写在 README 与 `docs/COMPATIBILITY_BOUNDARY.md`：平台跟随宿主
（与 Core 的 UA 推导一致，`"Windows"` hint 配 `X11; Linux` UA 更容易被检出）、
`Sec-Fetch-*` 取导航语义（`session.get(url)` 就是导航）。两者都可被调用方按字段覆盖，
`default_headers=False` 可整体关闭，`impersonate=None` 一个都不注入。

顺带修掉一个既有缺陷：`headers={"X": None}` 之前发的是字面量 `X: None`——`Headers.add`
把 `None` 字符串化了，而 requests 的语义是删除。`Headers` 现在记录删除（`deleted_names`），
`merge_setting` 转发到合并结果。

仍未闭合（ABI v9）：让 Core 自己注入。facade 注入的头不经过 `net` 层的 URLLoader 工厂，
所以 Chromium 的 `Sec-Fetch` 策略与 `Accept-CH` 协商不作用于它们。见 `docs/NEXT_STEPS.md`。

---

## 门禁现状

下表的数字于 2026-12-02 在 Linux 云端按当前提交重跑核对；标「需 Chromium 树」的行
没有可用的 70 GB 检出，未重跑，保持上次记录。

| 检查 | 状态 | 在 CI |
| --- | --- | --- |
| `tools/audit-abi.sh` | 35 个符号（ABI v19），header / FFI / Core / 三份导出表一致；请求上下文与 suppressed headers 结构字段同步 | 是 |
| `tools/audit-abi-layout.py` | 8 个结构体、110 个字段：用 C 编译器取头文件真实的 `offsetof`/`sizeof`，与 Rust `#[repr(C)]` 声明逐字段比对 | 是 |
| `tools/audit-core-binaries.sh` | 9 个平台通过；比对 manifest 的 `chromium_revision` 与 `CHROMIUM_REVISION`，并**从产物字节里断言含 `chrome_86` 与 `chrome_158`**，所以「只重建了一个平台」不再通过 | 是 |
| `tools/audit-core-payloads.py` | 27 个 artifact/载荷对、9 个平台产物逐字节嵌入生成头里的 profile 载荷（572 字节逐字节相同） | 是 |
| `tools/audit-core-size-ceilings.py` | 三档 `MAX_BYTES` 必须等于「该平台最大产物 × 1.02，向上取整到 1 万」。实测 Linux 8,850,000 / Windows 9,830,000 / macOS 8,310,000 全部满足；**新增 profile 使产物变大时，上限必须同批重算**，否则这里失败 | 是 |
| `tools/audit-net-error-names.py` | `_NET_ERRORS` 的 69 行逐条与 `net_error_list.h` 比对：0 处错标、0 处陈旧、**0 个未映射的代理类错误**。注释掉的 `// NET_ERROR(...)` 不算定义（17 个已移除码因此不会被误认为当前码） | 是，CI 只拉 pinned `net_error_list.h` |
| `tools/audit-readme.sh` | 通过；它还调 `audit-readme-tables.py`（中英能力表行列与架构名逐项比对）与 `audit-readme-abi-version.py`（两个 README 里"当前 ABI"的写法必须等于 header 的 `MN_ABI_VERSION`，历史陈述如"ABI v11"不跟随） | 是 |
| `cargo fmt` / `clippy -D warnings` | 通过 | 是 |
| `cargo test --workspace` | 25 个单元测试通过（`request.rs` 15、`websocket.rs` 6、`minicronet-sys/lib.rs` 4）；含 panic 不穿越 FFI 边界、丢弃 body stream 不搁死请求、`Some(Duration::ZERO)` 仍是真实 deadline 三项 | 是 |
| Python 套件 | 760 个用例通过，1 skip（`test_unreachable_host_is_a_connection_error`：本机 `/etc/resolv.conf` 的解析器对 `.invalid` 也作答，测试自己声明跳过）；WebSocket 同步/异步数据帧（含本地 WSS）使用本地 echo，不再依赖外部 WS/WSS 端点 | 是 |
| `tools/audit-client-hints.py` | 73 个 profile 的请求头表从 `profiles/chrome_<major>/h1/captures.json` 重新推导；另断言每条抓包的 UA 版本串等于 Core 的 `kFullVersions`、`sec-ch-ua-platform` 只出现在抓包有的版本上。变异测试四条（改值/换序/删 profile/凭空加 hint）全部非零退出 | 是 |
| `tools/audit-python-stubs.py` | 20 个 stub 模块，**4 错（已知基线）**：`WebSocketClosed.__init__` 缺 docstring，`AsyncWebSocketConnector` 的 `__await__`/`__aenter__`/`__aexit__` 在运行时没有对应物。含 prose 版本区间与裸交叉引用两项扫描（都有空转守卫）；本轮把 ABI 18 的两个新参数补进了 `websockets.pyi`（补之前是 8 错） | 是 |
| `tools/audit-python-typing.py` | mypy 检查存根与消费者，两者都干净；**缺 mypy 时非零退出**（`--optional` 是显式逃生门，CI 与门禁清单都不传），不再静默跳过 | 是 |
| Core manifest 与 `CHROMIUM_REVISION` 一致 | 9 个平台通过 | 是 |
| `tools/audit-pypi-metadata.sh` 的扩展分界断言 | `abi3-py3N`（N=9）== facade 的 `(3, M)`（M=9），另断言 py36 仍 `=0.15.1`+`abi3-py36`、现代 crate 不得用 `abi3-py37/38`、pyo3 必须 `=` pin | 是 |
| 真 Python 3.9 上安装并实发一次请求 | `build-wheels.yml` 的 `python39-smoke`；已进 `publish.needs`，装不上的轮子无法发布 | 是（需要构建产物） |
| 扩展可 import 且能发一次真实请求与一次真实 WebSocket | 通过。ABI 18 起这一项多发一条分帧 WebSocket：HTTP 一条路径看不见 `PyEngine.websocket` 少了两个必传关键字，也看不见事件元组只有 4 个元素 | 是 |
| `tools/audit-core-linux.sh` | 通过（体积上限 8,880,000；Linux 四目标最大 8,703,536） | 是 |
| 9 个平台构建 | 本轮 9/9 构建与安装通过；来源指纹、ABI/导出及 payload 门禁通过 | 是（需 Chromium 树与交叉工具链） |
| `tools/generate-profile-table.py` | 重新生成与已提交表逐字节一致 | 否，未接入 |
| `tools/audit-padding-rule.py` | 148 组 profile/协议：86–118 固定宽度、119–123 条件、124+ 永不；**并断言编译进 Core 的表里 `client_hello_padding_length` 全为 0**（宽度是规则的输出，不是配置值） | 是 |
| `tools/audit-tls-version-range.py` | 74 个 profile：86–97 下限 TLS1、98+ TLS1_2，读生成表而非 JSON 输入 | 是 |
| `tools/audit-h1-alps-absence.py` | 74 个 profile：h1 从不发 ALPS、h2 从 91 起发；参考抓包集存在时额外做 wire 对比，缺失时打印 SKIP | 是 |
| `tools/audit-h3-profile-support.py` | 74 个 profile，86–92 标为不支持 H3，其余支持 | 是 |
| `tools/audit-profile-probes.sh` | feature boundary、profile isolation（Chrome 86–159）和 state isolation 全部实际运行通过 | 是 |
| `tools/verify-wire-capture.py` | chrome_152 `wire_verified: true` | 否，需抓包 |
| `tools/inspect-client-hello.py` | 11 个 profile 改动前后指纹一致 | 否，需已构建扩展 |

Python 套件能进 CI 是因为 linux-x86_64 Core 已提交在仓库里；已用一份浅克隆验证过
从零检出可以跑通（装 `libnss3`、`cargo build --release -p chrome-client-python`）。
套件按关注点分文件：`test_stability.py`（生命周期、并发、背压）、`test_compat.py`
（requests / curl-cffi 兼容面、cookie 会话、代理路由、泄漏、并发）、
`test_session_binding.py`（传输绑定、租约、cookie 串行化、零复制重切块，同步与异步各自覆盖）、
`test_client_hints.py`（73 个 profile 的请求头逐字节复现、覆盖语义、两条删除路径）。

仍在 CI 之外的是需要 Chromium 源码树的两项：`audit-core-linux.sh` 的源码级审计
（529 个 net 源文件、166 处 FeatureList 读取、体积上限）和 9 个平台的构建。它们依赖
一份 70 GB 的固定 revision 检出加 xwin/osxcross 工具链，免费 runner 承担不了。

## 本轮（2026-11-26）：并发/内存/体积的实测与判定

代码未变（一次尺寸档试验已完整回退，`core/binaries/linux-x86_64/libminicronet.so` 重建后
strip 与提交产物逐字节相同）。门禁与泄漏全部复跑：

| 项 | 结果 |
| --- | --- |
| 15 项静态门禁（abi / layout / layer-ownership / ceilings / source-fingerprint / binaries / payloads / compat-surface / session-parity / frozen-headers / discard-fingerprint / client-hints / binding-surface / extra-fp / stubs） | 全绿 |
| Python 套件 | 609 tests, OK (skipped=2) |
| 六形态泄漏 `leak-probe.py` | 6/6 flat（fd +0；RSS −48…+280 KiB） |
| 基准（三次，本机） | 同步 485–555 req/s、异步 32 823–905、异步 128 832–953、流式 106–130 MiB/s |

并发侧的归因（临时 `ThreadTicks` 插桩，已删除）与三条被排除的路线、以及 `//base`
`optimize_max` 的否决数据，分别记在 `docs/CORE_BINARY_SIZE_PLAN.md` 与
`docs/NEXT_STEPS.md` 的同名小节。结论一句话：每请求 0.949 ms 网络线程 CPU 里 0.564 ms
是 Chromium 的 URLRequest 机器，剩下能动的只有唤醒次数，也就是已获准的 ABI v16 批量唤醒。

## 验收（2026-11-26，ABI v16）

- **九个平台产物重建并安装**：35 个导出符号，`audit-core-binaries.sh` 9/9，`targets.json abi_version=16`，manifest 的 SHA-256 与 `core_sources_sha256` 均已刷新。
- **批量唤醒实测**（同一二进制，只切 `CHROME_CLIENT_WAKEUP_BATCH`）：128 并发 792 → 1,104 req/s、p99 186 → 130 ms；512 并发 866 → 1,090 req/s、p99 550 → 421 ms。
- **本地门禁 31/31**；`bindings/python/tests` 609 用例 OK（skip 2）；`cargo test --workspace` 24 用例；六形态泄漏 flat（fd +0，RSS 最差 +24 KiB）。
- **体积**：linux-x86_64 8,666,672（较 v15 +4,096），九平台合计 72,792,155；linux 上限按「最大产物 × 1.02」重导为 8,850,000。
- **同期修掉的缺陷**：`__version__` 未随版本 bump、cp36 扩展的 `start_async`/`attach_async` 缺 `batch` 形参、装包内扩展的加载器自递归、`cargo fmt`/clippy 各一处、maturin 复用被 auditwheel 改写过的 `.so`。

## 验收（2026-11-27，ABI 17）

- **九平台产物重建并安装**：35 个导出符号，`audit-core-binaries.sh` 9/9，`targets.json abi_version=17`，manifest 的 SHA-256 与 `core_sources_sha256` 已刷新；linux-x86_64 8,666,672 字节，三档上限余量 2.07% / 2.00% / 1.99%。
- **review-before-tag.py 0 failures**（证据在 `docs/review-<version>/` 下本轮的 summary、bench、leak、leak-hunt）。
- **本地门禁 32/32**；`bindings/python/tests` 621 用例 OK（skip 2）；六形态泄漏与十三形态 leak-hunt 全 flat。
- 本轮修掉的缺陷：`send()` 改写调用方 `PreparedRequest`（两次发送第二次丢头）、无名 cookie 的 Chromium 语义（`Set-Cookie: JSESSIONID` 是 name="" value=token，不是空值）、`Set-Cookie` 无值时的 ABI 类型错误、分帧头可被调用方伪造、`header_allow` 放行签名头。

## 审查修复（2026-12-02）：profile 策略丢弃 body 头

`Session(impersonate="chrome_155", header_policy="profile").post(url, json={...})` 线上只有
`Content-Length`、没有 `Content-Type`；`files=` 上传连 `multipart/form-data; boundary=...`
一起丢，body 里仍有 `--<boundary>`，对端无法解析。GET 不受影响（14 个头与抓包逐字节一致）。

- **根因**：profile 策略的判据是「名字出现在该 profile 的抓包里」，而六条抓包全是无 body 的
  导航 GET——`Content-Type` 永不入集，被当作「抓包外字段」移除。证据的沉默被读成了否认。
- **修复**：`BODY_DESCRIPTORS = ("content-type", "content-encoding")` 在 profile 策略内保留
  （仍要求 `MN_HEADER_FLAG_SETTABLE`；`Content-Length`/`Transfer-Encoding` 由 Core 计算，不在此列）。
- **测试**：`test_compat.HopByHopHeaderTests` 新增两条——JSON POST 的类型与 body、multipart 的
  boundary 与 body 一致；撤掉例外两条都红，恢复后绿。
- **门禁**：与本改动相关的 6 项（`audit-session-parity` / `audit-frozen-headers` /
  `audit-compat-surface` / `audit-binding-surface` / `audit-client-hints` / `audit-readme-tables`）
  复跑 PASS；`bindings/python/tests` 670 用例 OK（skip 9）；`cargo clippy --workspace --all-targets`
  无告警；profile 表生成器逐字节复现。

## 行为变更（2026-12-02）：省略 `impersonate` 默认使用最新 profile

`Session()` / `AsyncSession()` / 模块级 `chrome_client.get()` 不传 `impersonate` 时，
现在使用 `default_impersonate()` = `chrome_158`（`LATEST_CHROME`）；此前落到 Core 的
`chromium_current`，UA 是构建所基于的 Chromium（当前产物为 `Chrome/156.0.0.0`），线上只有
四个字段——比库里最新 profile 还旧一代。

- **保留的逃生口**：`impersonate=""` 仍是「无 profile、裸传输」；`default_headers=False`
  仍可只关掉抓包头注入。
- **显式 UA 的边界**：`user_agent=` 会抑制隐式默认。Core 对 pinned profile 与不同版本
  的 UA 抛 `ProfileConflict`；若不抑制，`Session(user_agent="Engine/1.0")` 会从可用变成
  构造期报错。显式 UA 本身就是另一种身份选择。
- **测试**：`test_compat` 断言省略/显式 `None` 都得到 `chrome_158`、空串仍为 `None`、
  自定义 UA 不触发 `ProfileConflict`；`test_client_hints` 用抓包逐字段比对默认会话
  （同步与异步），并断言空串仍是四个字段；`test_per_call_impersonate` 的裸会话改用
  空串，保留 per-call 覆盖原意。
- **验收**：`bindings/python/tests` 674 用例 OK（skip 9）；相关门禁复跑 PASS。


## 审查修复（2026-12-09，ABI 18 落地后的通读）

ABI 18（`7c60af0`，已在 `origin/main`）把两个 WebSocket 字段送出了 ABI，但调用方拿不到：
一次对已提交代码的通读找到五个真缺陷，其中两个在**已发布**的版本里就让 cp36 wheel 上的
WebSocket 完全不可用。

- **缺陷 1/2（绑定层）**：`WebSocket.__init__` 的选项字典只 pop 旧字段名，
  `WebSocket(url=..., max_send_queue_bytes=...)` 抛 `TypeError`；`AsyncWebSocket.connect`
  的形参表与 `_connector` 的 lambda 都没有这两个名字。三处一起补，新增
  `test_websocket_constructor_accepts_the_send_bound` 与
  `test_async_websocket_connect_accepts_the_send_bound`；分别撤掉修复后两条都红。
- **缺陷 3（cp36 扩展）**：`PyWebSocketEvent` 只改了现代 crate（4 → 5 元组），facade 按
  5 个解包，于是 cp36 wheel 上每个 WS 事件抛 `ValueError`。
- **缺陷 4（cp36 扩展）**：`PyEngine.websocket` 缺 `max_send_queue_bytes` /
  `close_timeout`，而 facade 无条件传它们，于是 cp36 wheel 上**每次** WS 调用抛
  `TypeError`，连不设上限的默认用法也一样。
- **缺陷 5（Core）**：continuation 帧的类型由绑定层按枚举猜，现代标 `text`、cp36 标
  `binary`。根因是引用了 `websocket_channel.cc` 却漏掉「只对**首帧**改写 opcode」
  （834-841 行）。修复下沉到 Core（`WebSocket::OnMessage` 记住当前消息类型），ABI 头文件
  写明 `CONTINUATION` 不会出现在回调的 `type` 上；新增
  `test_binary_fragments_report_binary_on_both_frames`（修复前尾帧报 `text`，红）。
- **被撤回的"修复"**：`ReturnSendBytes()` 修的是一个不可观察的偏差——早退的四个条件与
  `Send()` 的第一道门相同且单调，调用方下一次拿到的是 `INVALID_STATE`，永远走不到深度
  比较。按「收益低则不改动」删除；同时改正 `websocket.h` 里把 `OnSendDataFrameDone`
  说成「每次写完都触发」的反向注释（它在队列排空时才触发，589-598 行）。
- **文档漂移**：两个 README 的「ABI 当前 v16」（落后两版）、`PROJECT_STATUS` 的 v17 与
  「105 个字段」（实际 107）、「19 个 stub 模块，0 错」（实际 20 个 / HEAD 上 7 错）、
  `NEXT_STEPS` 里 ABI 17 的当前时陈述——全部按代码改对；`bindings/python36/README.md`
  重新同步。
- **门禁补强**（四项，都做了变异测试，细节见 `docs/ABI_V18_PROPOSAL.md` §11.4）：
  `audit-binding-surface.py` 增加元组 arity 与 `PyEngine` 方法参数名比较；
  `audit-python36-artifact.py` 增加一条真实分帧 WebSocket；新增
  `audit-readme-abi-version.py`（由 `audit-readme.sh` 调用）；`audit-python-stubs.py`
  跟随类别名，HEAD 上的 7 错降到 0。
- **验收**：九平台产物全量重建并安装，`audit-core-source-fingerprint.py` 9/9 同源；
  `bindings/python/tests` 760 通过 / 1 skip（`test_unreachable_host_is_a_connection_error`
  ——本机解析器对 `.invalid` 也作答）；`cargo test --workspace` 全绿；两个 crate 的
  clippy 均 `-D warnings` 干净；cp36 wheel 重建后 artifact 门禁通过。

## Linux 平台轴：`platform` 成为 profile 之上的第二轴（2026-12-14 ~ 2026-12-16）

`MoreProfiles` 重采了 86–159 的**有头** Linux 抓包后，Linux 不再需要 74 个独立 profile：
同一版本的 TLS/HTTP2/HTTP3 参数与 Windows 完全相同，差异只在请求头四个值与 HTTP/2 帧层
一处。于是把 `platform` 做成 profile 之上的覆盖轴，`platform="linux"` 在同一个
`chrome_<major>` 上叠加 Linux 身份。方案与证据见 `docs/LINUX_86_159_ADAPTATION_PLAN.md`。

### 数据：`profiles/linux/identity.json`（74 行）

`tools/import-linux-platform-identity.py` 从 `MoreProfiles/profiles/linux/` 的三份抓包生成并自校验：

- UA 组唯一 `X11; Linux x86_64`；`Accept-Language` 唯一 `en-US,en;q=0.9`；
- UA 版本 86–104 为 `N.0.<同 Windows 的第三段>.0`，105+ 为 `N.0.0.0`（Windows 是真实补丁号）；
- `sec-ch-ua`：86–89 缺失，90–159 恰 2 品牌（`Chromium` + GREASE，无 `Google Chrome`），逐版本存原样值；
- `sec-ch-ua-platform`：93 起才有，93+ 必须是 `"Linux"`；
- `linux_send_http2_enable_push_setting`：86–106 false，107–159 true（Windows 106 已发 `2:0`）；
- 头数量 11 / 13 / 14 对应 86 / 90 / 93 三个边界；H3 86–92 不支持。

无头抓包（UA 含 `HeadlessChrome/`）被生成器硬拒。

### Core 与绑定

| 层 | 改动 |
| --- | --- |
| 生成表 | `profile_table_generated.h` 新增 `struct LinuxIdentity`、`kLinuxIdentities[74]`、`RuntimeProfileData::linux_identity` 与 `LinuxIdentityFor()` |
| `platform_identity.h` | 新增 `kHostPlatform` 与 `EffectivePlatform()`，`PlatformToken`/`PlatformHint` 都经它解析 AUTO |
| `minicronet.cc` | `HistoricalUserAgent()` 在 Linux 身份下用该版本 Linux 行的 UA 组与版本串 |
| `engine.cc` | `send_http2_enable_push_setting` 由 `LinuxIdentityFor()` 选择（106 边界在帧发出前决定，不能靠改头补救） |
| `request.cc` | Linux 时只覆盖 `sec-ch-ua` 与 `Accept-Language`，其余头原样 |
| Python | `client_hints.py` 的 `LINUX_IDENTITIES`（74 行）、`browser_headers(platform=...)` 覆盖层、`default_accept_language()`、`sessions`/`engine` 默认 `platform="windows"`、pyo3 签名与 `.pyi` 同步 |

### 两条行为变化（发布说明）

1. **不传 `platform` 不再跟随宿主，固定 Windows 身份。** 74 个 profile 的抓包都来自
   Windows 桌面，默认取它才能做到"不传 = 与抓包逐字节一致"。需要旧行为显式写
   `platform="auto"`。
2. **`platform="linux"` 从混合体改为 exact Linux。** 过去只换 UA 组与
   `sec-ch-ua-platform`，`sec-ch-ua` 与 `Accept-Language` 仍是 Windows 的；现在四个值
   连同 `chrome_106` 的 `SETTINGS_ENABLE_PUSH` 全部取自该版本 Linux 有头抓包。
   `platform="windows"` 与 `platform="macos"` 行为不变（后者仍无抓包，只换 UA 组与提示头）。

### 门禁与验收

- `audit-frozen-headers.py` 的默认块基线按新默认重钉为 Windows（`98bec88`）；门禁
  docstring 写明这两个字段描述平台，改默认平台必须重录基线。
- `audit-header-table-parity.py` 同时比对 Python 表、Core 的 74 个 header set 与 74 行
  Linux 身份；`audit-client-hints.py` 的 import 检查同步；`audit-h3-profile-support.py`
  把 `linux_identity` 归为指针字段。
- 新增 `bindings/python/tests/test_platform_linux.py`（14 条）：identity 逐字段对
  `identity.json`、头长度不变、只有四个平台字段可变、86/90/106/159 边界值、默认平台
  = Windows、默认语言随平台、显式 override 生效。
- 九平台 Core 按平台轴重建并安装（`b5c9e3a`）：linux-x86_64 8,666,672→8,683,056、
  linux-arm64 8,329,760、linux-armv7 6,263,064、linux-x86 8,278,200、macos-x86_64
  8,152,520、macos-arm64 7,510,032、windows-x86_64 9,644,544、windows-x86 7,676,416、
  windows-arm64 8,339,968；`MAX_BYTES` 按各自规则重推为 8,860,000 / 9,840,000 / 8,320,000。
- 活体：边界版本 86/90/93/106/123/128/159 h1+h2 7/7 PASS；`74×h1,h2` 全量 Linux
  74/74 PASS、Windows 74/74 PASS；`chrome_106` Linux 无 `ENABLE_PUSH` / Windows 有 /
  107 Linux 有，方向正确。
- `cargo test --workspace`、clippy `-D warnings` 全绿；Python 882 条：881 通过 + 1 skip
  （`test_stream_buffer_stats` 单跑 5 次 4 通过，内存峰值阈值 flaky，与 platform 无关）。
- CI：`Rust structure CI` 与 `Build Python wheels` 在 `b5c9e3a` 均 success（19 个 wheel
  job 成功，`Publish wheels` 按默认输入跳过）。

### 如实记录的缺口

- **H3 全量活体未纳入**：`quic.tools.scrapfly.io` 的渲染帧集导致 `h3_hash` 不可比，
  H3 的稳定字段由 P2 的门禁覆盖；活体以 h1+h2 逐字段 PASS 为准。
- **`platform="macos"` 没有抓包**：本轮保持现状。
- **原始绑定 `bindings/python36` 的 `platform=None` 仍映射到 Auto（跟随宿主）**，
  C ABI 的零初始化也仍是 AUTO；与 Python facade 的默认 Windows 不同，是否统一待定。
- `audit-platform-identity.py` / `audit-platform-parity.py` 未单独落地：判据已由
  `test_platform_linux.py`、`audit-header-table-parity.py` 与双平台全量活体覆盖。

### Python 请求准备热路径回归修复（2026-12-19）

在前一轮同步/异步共用头部缓存优化后，又复核了高并发 cache miss 路径：进程级头部排序、Core disposition 和 clean-policy 三张有界表的命中保持无锁，miss/淘汰改为短锁保护并二次检查，避免并发 `pop(next(iter(...)))` 的字典竞态。请求 URL（含合并后的 `params`）现在只规范化一次，头部规划与最终 `PreparedRequest` 复用同一结果。bytes URL 仍可用，`None`/整数 URL 恢复 `MissingSchema`，不再从缓存键构造处泄漏 `TypeError`/`AttributeError`。

新增回归覆盖 2,048 个并发缓存 miss、三张表的容量上限以及 URL 输入类型。完整 Python 套件 902 条通过、1 条跳过；目标性能测试 40 条通过；layer ownership、Python typing、stub、compatibility-surface 与 session parity 门禁通过。

### Python 请求准备热路径继续优化（2026-12-19）

`PreparedRequest.wire_headers()` 直接复用 `Headers._list` 的标准化小写键，减少高并发
同步/异步请求的重复字符串处理，同时保留重复头与稳定尾部顺序。代理环境路径复用
`resolve_proxies()` 已完成的 `NO_PROXY` 结果，按 scheme 直接选择环境代理；空的 session
代理映射也不再每次复制。专项回归覆盖代理优先级、头部重复项和缓存并发；完整 Python
测试 903 条通过、1 条跳过；ownership、typing、stub、compatibility、session parity、冻结头
和 doctest 门禁通过。局部微基准有改善，但 cProfile 端到端吞吐仍约 129 req/s，暂不声称
整体吞吐稳定提升。

### Python 头部缓存键细化（2026-12-19）

头部缓存键现在用 `partition()` 去除 query/fragment，并直接读取已确认是 `Headers`
对象的版本与身份 token；无序裸请求保留 `multi_items()` 快路径。完整 Python 套件
903 条通过、1 条跳过，专项回归和既有 Python 门禁保持通过。

### Chrome 158 请求上下文迁入 Core（2026-12-19）

请求头上下文计划已迁入 libminicronet，ABI 升为 v19。mn_request_config_t 新增
request_context、suppressed_headers 和 suppressed_header_count；Python facade
只传调用方字段与删除意图，Core 统一负责 navigation、image、fetch、签名和媒体
上下文的默认值与顺序。extra_fp.header_order 仍保留原兼容排序路径。

本轮 review 修复了两个回归：Core 自动推断现在按资源后缀优先于签名头，带签名的图片/文档
不会被误判为 CORS；显式 request_context="legacy" 会继续使用旧 profile 头块，不会把
请求降成只含调用方字段。同步 Session 的 per-instance LRU 头缓存和可选 body-size hint
也增加了短锁，避免并发 miss/淘汰破坏 OrderedDict。

Linux x86_64 Core 已按 ABI v19 和当前源码重建，目标产物 8,703,536 字节，sha256
为 746b7dce06f3c4e24afe1da551e6ad81a16e6cf688e728ad7907f368de0de16c。其余八个平台也已按同一源码重建并安装，九个平台均通过 source fingerprint、ABI、payload 和尺寸门禁。

### 头部最终顺序预编排（2026-12-19）

profile 请求现在在合并阶段直接生成最终的 `extra_headers` 顺序：调用方覆盖已有
profile 字段时保留原字段 slot，自定义字段按调用方顺序追加，删除字段不会被默认
值重新插回。随后 `PreparedRequest.wire_headers()` 直接返回这份有序列表；只有显式
`extra_fp.header_order` 仍走兼容排序覆盖。Core 继续负责 Host、Connection、
Content-Length/Transfer-Encoding、Referer、Cookie 等协议字段。

这样消除了默认 profile 请求每次重新构造 ranking 表并排序的路径，同时保持了
Chromium `SetHeader` 的替换语义。新增回归覆盖已存在字段的 slot、自定义签名字段的
尾部顺序和显式排序覆盖。

本地微基准（20,000 次 `wire_headers()`，同一组 14 个 profile 字段 + 2 个调用方字段）：
预编排路径中位数 **9.68 ms**，旧 ranking 路径中位数 **31.23 ms**，该局部路径
约下降 **69%**。完整 Python 套件 **904 tests passed, 1 skipped**。

### 可选 Core 分片调度与 64/128 连接上限 A/B（2026-12-20）

Core Runtime 新增 `MINICRONET_CORE_SHARDS` 进程级设置，默认 1，接受 1..16；每个 Engine 创建时按轮询绑定一个 Chromium IO runner，后续 context、请求、cookie、取消与销毁都回到该 runner。ABI 与 Python 构造函数不变。`tools/bench-core-baseline.py` 新增 `--core-shards`、`--max-sockets-per-group` 与 `--engines`，用于复现实验并把设置写入 JSON。

在 512 个不同 URL、同步并发 64、异步并发 128、4 个 Engine、每格两次的 loopback A/B 中，这个 fixture 下从 1 个分片增加到 2/4 个分片时吞吐差异明显；每格只有两次运行，数值属于方向性结果，仍需在目标负载复测。64 与 128 的 socket 上限差异取决于负载，不能单独承诺 128 总是更快。九个平台 Core 已从同步后的源码重建，manifest 的 ABI 与源码指纹已刷新。

### Async batch token 去重（2026-12-20）

Python batch registry 复用每个 request 已有的 notify_scheduled 状态：同一请求在事件循环尚未 poll 时收到多个 Core batch token，只安排一次 poll；poll_events 开始后重新开放下一次唤醒。失败的 loop 投递会清除已占用状态。未改变 ABI、Core 或 Python 3.6 直连唤醒路径。

512 个不同 URL、1 KiB 响应、并发 128、5 次 loopback 中位数：poll_events 从 904 次降到 689 次，call_soon_threadsafe 从 234 次降到 195 次；吞吐 1,395 到 1,418 req/s，处于重跑范围内，暂不声称稳定提升。事件循环暂停 50 ms 的 256 请求探针中，poll 从 607 降到 470 次、thread-safe 投递从 120 降到 84 次。

### Python 请求前缀与边界开销（2026-12-20）

同步与异步的 `_prepare_call` 现在一次提取调用参数并复用到 body 冲突检查、选项组装和
profile 标记；正常 `request() → send()` 路径用一次性标记传递已准备选项，避免第二次复制
并重新计算 session 默认值。无客户端证书时跳过证书 host 解析；有证书时复用已解析的
host/port。无 body 且无 framing 头的 GET/HEAD 直接跳过 framing 清理。

header policy 的 clean proof 随私有 `Headers` 快照缓存，任何 header 修改都会清除 proof；
空的请求/会话参数映射直接返回。Adapter 挂载顺序与小写前缀只在 `mount()` 时更新，
`get_adapter()` 复用缓存并能识别公开 `adapters` 字典的直接增删。详细局部测量见
`docs/PERF_BINDING_LAYER_PROGRESS.md` 第 17–18 节；端到端结果波动明显，因此不把这些局部
开销下降写成稳定吞吐提升。

### 代理池 Engine 缓存默认值（2026-12-20）

默认 `max_engines` 从 8 提到 20，以覆盖已复现的 20 节点轮换池：原默认在 200 个请求中
构建 200 个 Chromium 上下文和 200 条代理 TCP 连接，导致 TIME_WAIT 累积；上限 20 时只建
20 个上下文并复用连接。缓存仍有界且惰性增长。同步更新 Python 类型桩、双语 README、
兼容边界与资源预算文档。新增 20 节点本地代理回归，锁定两个轮次只有 20 次构建、20 次命中、
零淘汰且每个代理只接受一条连接。每个 Engine 的内存 HttpCache 上限可达 50 MiB，因此 20 个
Engine 的缓存容量理论上限约 1 GiB；实际用量随请求增长。此改动针对代理池连接 churn；
`ERR_TIMED_OUT` 仍需结合调用方 deadline、协议和目标服务负载排查；不通过默认重试掩盖。

### 本轮版本重建与验收（2026-12-20）

版本源 `tools/version.py --check`、两套 Python crate、两个 Cargo lockfile 与 facade
版本检查一致。现代 workspace 和 Python 3.6 crate 均成功完成 release 编译。九个平台 Core
使用锁定的 Chromium 156 checkout 重新编译并安装，全部携带 workspace 版本标记、ABI v19
和 35 个导出符号：

| target | 字节 | target | 字节 |
| --- | ---: | --- | ---: |
| linux-x86 | 8,297,048 | linux-x86_64 | 8,703,536 |
| linux-armv7 | 6,274,520 | linux-arm64 | 8,348,256 |
| macos-x86_64 | 8,164,808 | macos-arm64 | 7,510,032 |
| windows-x86 | 7,690,752 | windows-x86_64 | 9,664,512 |
| windows-arm64 | 8,355,840 | | |

`audit-core-binaries`、source fingerprint、payload、size ceiling、build-args 和 profile probes
均通过。ABI、布局、ownership、README/PyPI metadata、header/profile、Python typing、绑定面、
Rust fmt/check/clippy/test、Python 3.6 artifact 与完整 Python 回归均通过；Python 套件为
907 通过、1 跳过。stub 审计另报告 6 条既有 websocket `Returns:` 文档警告，退出码为 0。
`mutation-fingerprint-gates.sh` 中的 header-order 变异现已改为修改实际请求头构造函数，
七个变异场景全部能触发失败。

九个平台的结果证明交叉构建和静态审计通过；本机真实请求回归覆盖 Linux x86_64。GitHub
tag workflow 仍负责构建平台 wheel；本轮没有触发 PyPI 上传。

### Body buffer handoff 热路径（2026-12-21）

同步完整读取现在复用首个 body chunk 的分配；异步 take_body_buffers=True
直接从 Core 借出的缓冲构造 Python bytes，省去中间 Vec；cp36 原生 next_body()
现在返回 bytes，避免 facade 把每个块的 list[int] 再转换一次。
PERF_BINDING_LAYER_PROGRESS 第 21 节记录了统一计时的受控对照：cp36 同步流式 2 MiB
body 在并发 8 时由 117.1 提至 161.6 MiB/s，CPU 从 32.65 降至 17.61 ms/请求；现代
扩展同步完整读取为 167.2/165.5 MiB/s、异步完整读取为 170.4/166.1 MiB/s，其他
2 MiB 流式与 take-buffer 项也处在重跑区间内。现代样本区间重叠，只确认拷贝减少，
不宣称现代扩展有吞吐提升。

### Async response 完成路径（2026-12-22）

现代与 cp36 扩展现在在 async pump 和同步手动重定向等待器中，都在同一个 response_future
锁区间里检查并移除已完成 future，每次完成少一次 Mutex 获取；HTTP 版本和 ECH 状态直接取自
已经交付的 Response，使用 OnceLock 暂存并由 facade 一次取回，避免两次额外 ABI getter。没有
改动 ABI 或六字段事件形状。
两组换序 loopback A/B 的中位吞吐方向不一致、外层区间相交，所以不记录稳定吞吐提升；
原始样本与具体范围见 docs/PERF_BINDING_LAYER_PROGRESS.md 第 22 节和
docs/perf/async-response-hotpath-20261222.json。现代/cp36 release、clippy、Rust 测试、
913 项 Python 测试（1 跳过）在同步等待器调整后完整通过，Rust workspace tests、clippy 与
cp36 artifact audit 也通过。测试 fixture 现于 shutdown 后关闭监听 socket；第二轮完整套件退出时
未再报告这些 fixture 的 socket 泄漏。

### Session 级代理环境快照（2026-12-24）

`trust_env=True` 的请求路径现在只在 Session 第一次解析代理时读取一次八个代理环境变量，
并缓存代理映射与 `NO_PROXY` 快照；后续请求不再重复读取环境。`trust_env=False` 仍完全跳过
该路径，公开的 `resolve_proxies()` 保留动态读取语义。Session 首次使用后若进程环境代理发生
变化，应创建新的 Session 使新路由生效。顺带删除每请求临时代理字典和一次多余 URL 解析；
100,000 次直接选择微基准由 2.474 us 降至 1.404 us。顺序与并发回归都验证同一 Session
只触发一次环境扫描，且 WS/WSS 的代理优先级保持一致。该局部结果不代表端到端吞吐提升。


### Chromium 系多家族、多平台 profile：Edge、Brave、Opera Windows 已实现（2026-12-27）

Edge Windows 95–159 已接入独立 capture-only 轨道：65 个 family/platform 证据单元，每个单元的 H1/H2/H3 各六条，共 1,170 条记录。105–113 的每条 H1/H2 捕获均重复列出 cipher ID 4866，Core 无法原样发送，故仅保留证据、runtime_supported=false、拒绝所有协议的 Engine 创建；可运行 Edge 为 95–104、114–159，共 56 个 ID。tools/audit-family-profiles.py --json 通过，生成的 Core family 表由 ABI v20 的 mn_family_profiles 提供只读元数据；请求头和协议参数仍由 Core 统一注入，Python 绑定不复制 Edge 头表。

当前 catalog 保留 edge_95–edge_159、brave_97–brave_159 与 opera_76–opera_142 的 Windows capture-derived 证据单元。每个单元的 H1/H2/H3 都有六条输入；运行准入由 Core 按协议字段的可表达性决定，`available_profiles()` 列出 74 个 Chrome、56 个 Edge、63 个 Brave 和 67 个 Opera ID。Linux/macOS 没有这些 family 的采集单元，选择时拒绝，不回退到 Chrome 或另一平台。Family track 不声称官方源码、官方浏览器二进制或真实浏览器到 Core 的 L3 对照。Chrome §9 三级证据链和 Chrome 相关门禁保持不变。

Edge Windows 保留 95–159 共 65 个证据单元，其中 56 个可运行；Brave Windows 97–159 有 63 个可运行单元。Opera Windows 76–142 登记 67 个 cell，共 1,206 条观测；H1/H2 的 trust-anchor ID 集合由 Core 既有运行时字段表达。Opera 76–85 的 H3 因历史 QUIC `user_agent` transport parameter 超出 Core 能力而 fail-closed；Opera 136–142 的 H3 因抓包没有暴露 trust-anchor ID payload 而 fail-closed；Opera 86–135 的 H3 可用。Opera 42–75 因缺少 H3 样本未登记。新增 Opera 后 family gate 与变异门禁通过。
