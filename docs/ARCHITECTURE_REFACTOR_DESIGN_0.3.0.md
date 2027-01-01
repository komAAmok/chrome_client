# chrome_client 0.3.0 目标架构设计

日期：2026-12-30。本文取代 `ARCHITECTURE_REFACTOR_DESIGN.md` 中把当前实现边界当成目标约束的部分。0.3.0 是重新设计；不以保留当前模块、ABI、调度器、API 形状或实现语言为前提。唯一验收目标按优先级是：

1. 高并发、高吞吐，降低延迟和资源消耗；
2. 相对可达到的最低额外开销，尽量消除每请求的多余调度、分配、复制和语言边界往返；
3. 同一 Chrome profile 下 TLS、HTTP/1.1、HTTP/2、HTTP/3/QUIC、WebSocket 等稳定协议行为与随机生成规则不偏移；
4. Core 二进制更小；
5. 相同负载下 RSS 和每请求内存更低。

这些目标会互相牵制，不能用未经测量的架构偏好替代结果。绝对“零开销”对 Python 网络 API 不可能成立：网络、Python 对象和最终 `bytes` 都有不可消除的成本。本文把它定义为**不增加可避免的每请求开销**，并要求报告相对同一 control 的每请求 CPU、分配次数/字节、复制字节、任务/唤醒数、排队时间和差值；没有统一 workload、重复轮次和误差区间时，不把单次结果称为收益。本文以 0.2.26 / ABI v20 的工作树为现状基线；旧轮次仍保留为历史证据，不能替代本轮复测。

## 现状证据（基线，不是设计禁令）

- 当前路径是 Python facade → PyO3 → Rust → C ABI v20 → Chromium Core。Core 承担协议行为；Rust 管理请求状态和回调。
- Chromium Runtime 可在首个 Engine 创建前配置 1–16 个 `MiniCronetNet` IO runner（`MINICRONET_CORE_SHARDS`，默认 1）；每个 Engine 在创建时轮询绑定一个 runner，并有自己的 `URLRequestContext`。因此配置多个 shard 不会把一个 Engine 拆开：单 Engine Session 仍固定在一个 runner，多 Engine 才可能分布到多个 runner。每个 Request 另有一个 `SequencedTaskRunner` 作为 callback runner（`core/source/request.cc`）。现有 body 路径每个 chunk 有 callback runner 与 network sequence 间的两个 task post；自适应 32/128 KiB read buffer 的四轮 loopback 中位数实验把 16 MiB 流吞吐从 97.0 提到 204.4 MiB/s、network-thread CPU/MiB 从 6.17 降到 3.28 ms，同时避免固定 128 KiB 对 1 KiB 响应的分配成本（小响应组 sync-8 为 −4.2%）。这是已测的 chunk 调度/缓冲收益，说明候选派发优化必须与 read size 联合对照，不能把收益单独归因于 shards。
- 同步完整响应已在一次 PyO3 `start_and_read()` 调用中等待并读完 body，期间释放 GIL；不能把再造一个“单次 native request API”当作天然优化。异步接口有按 ABI v16 token 批量唤醒路径，也有逐请求通知 fallback；历史 drain-64 实验中 96% 的唤醒只有一个事件，因此不能预设 batch 合并率高。
- Rust body 队列的 1 MiB 是暂停水位，可被一个已到达 chunk 超过；它不是完整响应、Chromium 内部缓冲或整个进程的硬内存上限。启用 `take_body_buffers` 能避免 Core→Rust 的一次拷贝，但会让 Core 每 chunk 新分配 read buffer；ABI 里的 64 MiB 本地流测量记为总墙钟约改善 0.7%（其中复制占 1.6%，本地传输占 95%），而 2026-12 的 5 轮端到端 A/B 没有稳定收益。因此它不是默认吞吐优化的证据。`bytes` 结果仍要形成 Python 所有的内存。历史 8 MiB×4/8 并发实测，非流式 RSS 增量中位数约 66/122 MiB，流式约 44/69 MiB。
- `EngineCache` 是每 Session 有界 LRU；它复用 URLRequestContext，但多建 Engine 不会自动增加网络线程或网络并行度。虽然 Core 允许 Engine 分散到多个 runner，同一 Session 请求是否稳定获益仍取决于 Engine 数量、请求形状与机器负载。
- 当前源码 c=32/128 loopback 基线与 PyPI wheel 对照使用了不同 harness。PyPI 对照的固定 URL 和缓存设置不齐，不能据此判断架构优劣。
- Core 构建已有 `-Oz`、ThinLTO、ICF、dead-section elimination 与 strip。历史体积实验显示可安全收益依赖平台和目标；HSTS preload 表是大块候选，但移除会改变 Chrome 可观察行为。拆 SKU 可减小某个 wheel/Core，却不等于完整能力集合的总分发体积变小。二进制文件变小也不自动降低进程 RSS，必须分别测文件尺寸、映射页和稳态内存。
- 历史并发调查已排除两个容易重犯的方向：同 URL 并发造成的 HttpCache ActiveEntry 排队被 unique URL 基准修正；在特定旧负载中增加 Engine 数量曾未提高吞吐。unique URL 后历史并发 32 为 737→1,294 req/s，128 为 377→1,227 req/s；1/2/4 Engine 在该轮都约 2,250 req/s。另一次 asyncio drain-64 插桩中 96% 的唤醒只有一个事件可取，未见收益并已丢弃。它们否定的是这些具体方案/工作负载，不能据此否定新的 batch API。出处：`docs/PROJECT_STATUS.md` 的“阶段 3 第二项：并发倒挂已定位”与 ABI v16 验收。

2026-12-30 用 `tools/bench-core-baseline.py --concurrency-only --mode sync|async` 对 1/4 Engine × 1/4 shards 做了三轮换序 loopback 矩阵，每格 768 个唯一 URL 请求；每个 mode 和组合都在自己的子进程测量。本机 8 个逻辑 CPU，affinity 为 8，load average 约 2.6–2.7 / 2.7 / 3.2，桌面/浏览器进程仍运行。1 Engine 下 1→4 shards：sync 中位吞吐 4,463→3,659 req/s（−18.0%），async 5,324→5,329（持平）；4 Engine 下 sync 4,159→3,925（−5.6%），async 4,986→4,778（−4.2%）。4 Engine 的 CPU/request 在 4 shards 时更高（sync 0.457→0.529 ms，async 0.397→0.450 ms）；p99 没有跨模式一致改善。该轮**不支持**改 shard 默认值或宣称 0.3.0 并发收益。原始数据见 `docs/perf/core-shard-load-20261230.json`。

桌面参考项目也没有解除这一证据缺口。`wreq-python` 的可借鉴项是明确的 runtime/client 所有权、按字节限额的流队列和固定 worker 基准方法；它依赖 Tokio，不能移植到本仓库。`cyCronet` 的 callback-to-Future 形式与现有 Rust token/wakeup bridge 已解决的问题重叠，其无界流队列、每请求 executor 与可定制 TLS profile 不适合作为范本。可迁移的是调度职责和队列预算要清楚、测量要固定，不是换掉 Chromium Core 或复制其 profile 逻辑。

用户补充的真实问题是 chrome-client 在高负载时触发 HTTP 403/429/验证码，而两个桌面参考项目在其测试中没有观察到限制。当前仓库、两个参考项目和其本机记录里**没有同目标、同 IP/代理、同 URL/方法/请求头/cookie、同请求数/并发/RPS/突发节奏的三方对照**；因此“参考客户端不受限制”尚不是可比较的性能或协议证据。wreq 文档里的 tls.peet.ws/本地 echo 基准只验证诊断端点或本地吞吐；cyCronet README 的规避/匹配说法也不等于目标站验收。

对应用层拒绝，先检查请求身份和工作负载：chrome-client 未指定 profile 时选择本仓库最新 Chrome profile（当前 159），默认身份平台为 Windows；wreq 的 profile/platform 是可选且其 Emulation 构造默认 Chrome 100 + macOS；cyCronet 的 Python 默认 chrometls="chrome_152"，但随包 Cronet Linux runtime 标记为 144.0.7506.0。版本、平台、TLS/ALPN/H2/H3、请求头和重定向序列因此可能不同，但实际 wire 结果需要抓取，不能仅凭配置推断。429/验证码也可能来自请求速率、短时突发、会话或出口 IP 信誉；403 还可能来自缺失认证、cookie、CSRF/referrer、目标策略或跨站跳转行为。

并发数不是速率。chrome-client 的 AsyncSession `max_clients` 是可选的在途请求准入数，不是 requests/second；未设置时无该准入上限。它也不限制 `asyncio.gather()` 预先创建的 Task，流式请求的该许可在响应头返回时释放。wreq 暴露 runtime/worker 与连接池配置但无目标站速率限制参数；cyCronet 的 `active_requests` 是监控计数，不是并发 semaphore，流队列无界。因而相同 worker 数、并发数或请求总数仍可形成不同的实测 RPS 和 burst；比较前必须按时间窗口测出实际完成速率、在途峰值和突发分布。调用方可用固定 worker + 有界队列限制提交，再按目标服务允许的节奏发请求；这属于负载控制，不应伪装成网络指纹优化。

### GitHub 参考候选：Context-identity Routing + Bounded Admission Scheduler

这是一条组合思路：先按不可变线路/状态身份将请求送到其 Core Engine/URLRequestContext，再由独立 admission scheduler 决定排队、在途许可和可选请求启动速率。当前每个 Session 的 EngineCache 已以完整 EngineConfig 复用 context；本候选首先要求保持这条身份路由，不是新建 process-global context/connection pool。不同 CookieMonster、HTTP cache、TLS session cache 或 proxy/profile identity 的 context 不得合并；同一 Session 也不得为扩并发而复制状态 context。

[CEF request context](https://github.com/chromiumembedded/cef/blob/master/libcef/browser/request_context_impl.cc#L719-L813) 按现存共享对象或 cache path 复用 BrowserContext，否则创建隔离 context；[Electron Session::FromPartition](https://github.com/electron/electron/blob/main/shell/browser/api/electron_api_session.cc#L1816-L1839) 用 partition 选择可复用的 BrowserContext。可移植的原则是“上下文身份定义状态归属，请求在归属上下文内调度”。本仓库用自己的 per-Session EngineCache 与 Engine/URLRequestContext 表达该边界；不引入 CEF/Electron UI、BrowserContext 或 StoragePartition。参考代码复用 context 的存在也不能作为共享 Cookie/cache/TLS 状态语义相同的证明。

[curl_cffi AsyncSession](https://github.com/lexiforest/curl_cffi/blob/main/curl_cffi/requests/session.py#L1200-L1219) 与 [其有界 Curl handle 队列](https://github.com/lexiforest/curl_cffi/blob/main/curl_cffi/requests/session.py#L1303-L1338) 将 max_clients 作为可复用 handle/在途容量，并把 handle 到 Future 的登记交给 AsyncCurl。可借鉴有界容量、复用与完成状态分离；不可借鉴其 libcurl/TLS/HTTP 实现。该项目也没有证明相同高负载下不会触发目标站限制。

在这层上，再独立评估以下准入信号：最大 pending 数、最大 in-flight 数，以及显式配置的 start rate/burst。取消要能移除 pending work，pending 上限到达要明确拒绝或背压，且队列等待不能占住 Chromium network sequence。这个模型兼容现有 EngineCache，但不把 max_engines 或 Core shards 当请求速率限制器。

参考 [p-queue 的启动速率选项](https://github.com/sindresorhus/p-queue/blob/main/source/options.ts#L40-L103) 与 [Scrapy AutoThrottle 的反馈规则](https://github.com/scrapy/scrapy/blob/master/scrapy/extensions/throttle.py#L100-L125)，为 0.3.0 评估一个**Core-owned、默认关闭、按 origin 分组**的请求准入器。p-queue 把并发与 interval start cap 分成独立预算，并指出固定窗口会在窗口交界处瞬间翻倍，严格滑动窗口需要保存每次启动时间；因此候选应优先评估单调时钟令牌桶（显式 start rate + burst capacity），或在必须严格限制任意窗口时评估有界滑动窗口。Scrapy 的错误响应保护有同一条经验：非 200 页面很小、返回很快，不能据此缩短 delay 让请求更快。

候选 ABI 契约按三项分别表达：最大在途请求数、每 origin 的请求启动速率/可用 burst、等待队列上限。它们不能揉成一个 concurrency 数。排队必须不阻塞 Chromium network sequence；取消要从等待队列移除；队列满时返回明确 backpressure 结果。Core 负责 URL origin 分组、单调时钟与启动顺序，Rust 负责新增 ABI 的所有权/取消/错误映射，绑定只传配置和呈现结果。无参数时行为与当前完全一致；不加入 Python/Tokio limiter，也不按隐藏启发式替调用方设目标速率。

第一步只做低开销观测：按 origin 输出 queue wait、开始时间、1 秒/10 秒实际 start RPS、窗口 burst 峰值、active peak、最终状态、Retry-After 和 redirect count；凭据、Cookie、挑战 token 与完整 body 不进入遥测。第二步才允许调用方 opt in 设置预算。收到 429 时可在显式策略下暂停该 origin 后续新准入，Retry-After 仅作等待建议并按上限解析；当前 429 响应原样返回，**不自动重试**。403、验证码不会触发自动降速或重试，避免把业务身份/挑战错误当成速率信号。可参考 [urllib3 Retry-After 解析](https://github.com/urllib3/urllib3/blob/main/src/urllib3/util/retry.py#L346-L378)，但不复制其 retry 行为。

该思路是负载控制与观测，不是反指纹机制，也不证明原问题由速率导致。只有同目标、相同出口、相同请求和会话配方下，固定并发并改变显式 rate/burst 后，目标的 403/429/挑战比例与真实 RPS/突发可重复变化，才支持把它列为解决该限制的手段。实现门槛包括时间预算精度、不同 origin 隔离、取消/关闭/队列溢出、跨语言一致性、Retry-After 秒数和 HTTP-date 边界，以及 profile wire 字段逐项不变。

0.3.0 的限制诊断应保留原始状态码、响应头与可读 body，并按 redacted 形式记录 Retry-After、Set-Cookie、挑战/验证码标记、最终 URL、redirect hop、所用 profile/platform、协商协议、实际 RPS、1 秒/10 秒窗口内的最大突发、在途峰值、请求总数和持续时间。相邻 A/B 要先固定相同出口、请求配方和实际速率/突发，仅变更一个变量；TLS/H1/H2/H3 读回用于证明 wire 差异，目标响应才用于证明拒绝行为。真实目标的验收数据缺失时，不得把提高 shard、H1 连接上限、添加请求重试或更换 TLS 参数写成修复。

更完整的源码路径与原始数据见[现状审计](ARCHITECTURE_REFACTOR_AUDIT.md)、[此前 PyPI 对照](perf/pypi-compare-py312-20261217.md)和[Core 体积分析](CORE_BINARY_SIZE_PLAN.md)。

## 0.3.0 候选总图

~~~mermaid
flowchart LR
    API[Python API adapter] --> PLAN[一次归一化的 RequestPlan]
    PLAN --> STATE[Native request state machine]
    STATE --> SYNC[Sync waiter: caller thread / GIL released]
    STATE --> ASYNC[Per-interpreter / per-loop async driver]
    STATE --> ADMIT[Session/global in-flight byte budget]
    ADMIT --> SHARD[Core lane router: affinity under test]
    SHARD --> LANE1[Chromium network lane 0]
    SHARD --> LANEN[Chromium network lane N]
    LANE1 --> CTX1[Lane 0 URLRequestContext / connection pools]
    LANEN --> CTXN[Lane N URLRequestContext / connection pools]
    CTX1 --> PROTO[Chromium TLS / HTTP / QUIC / WebSocket / proxy]
    CTXN --> PROTO
    LANE1 -. ordered native events .-> STATE
    LANEN -. ordered native events .-> STATE
~~~

这是待比较的目标候选，不是已验证实现。lane 使用独立 context/连接池，状态因此会分片。尤其 Core 多 lane 需要先证明 Chromium 的线程归属、cookie/cache/TLS session 状态与连接池隔离可以满足现有语义；若不能，就由单 lane 方案胜出。

## 目标模块与数据流

### 1. API adapter 与 RequestPlan

Python 只负责公开 API 的输入/输出表达。将选项归一化一次为紧凑 `RequestPlan`，并在调用 native 前完成必要的语言类型转换。协议解析、header 规范判断、重试语义和协商结果不得在绑定里复制。若 0.3.0 选择破坏兼容，先以明确的迁移表列出 API 删除/改名，不允许静默改变参数含义。

### 2. 一个请求状态机，两种等待器

每个请求只保留一份 native 状态：response head、body reader、redirect、终态、取消和超时。同步等待器在调用线程阻塞并释放 GIL；async loop driver 从该 interpreter/loop 的 ready-token 队列取出通知并唤醒对应请求。这样共享状态与生命周期，但不把同步包装成 Future，也不让 Core callback 进入 Python/GIL。另做一个**独立请求批量提交 API**原型：一次 Python/native 边界提交一组已归一化的请求，Core 按请求逐个创建独立状态并启动。它适用于调用方已经拥有一批互不依赖请求的场景；cookie 更新、redirect、请求顺序有依赖时仍按原语义逐项串行。批量 API 只减少调用边界和启动往返，不能把 response/callback 或 HTTP 工作合并掉。

异步桥接的设计目标是消除每请求的 Python `notify` callable 和相关强引用环；请求 token 到状态的映射仍然必需，可评估 generation-tagged 紧凑 slab，不能用裸请求指针代替。优先测试**每 Python interpreter × 每 event loop 一个 driver**：同 loop 上的多个 Session/Request 共用 drain；Session 自己保留 admission、Python API 配置与策略状态，cookie 的存储与协议语义仍由 Chromium/Core 管理。请求必须回到创建它的 loop；Core/Rust 不持有 Python 对象，任何 trampoline 都须附着到拥有目标对象的 interpreter。若 0.3.0 不支持 subinterpreter 或一个 Session 跨多个 loop，应在 API 中明确拒绝，而不是把回调投到错误 loop。token 只有在 Core 终态已到达、in-flight callback 已退出、driver 已确认终态通知后才能回收；Future cancel 不是 Core 完成确认。generation counter 防止旧事件误命中新请求（ABA）。

有界 MPSC 的正确性不能只靠一个全局“有待 drain”位：入队失败时该位没有说明哪个 token 丢了。必须满足以下至少一种：队列容量覆盖 admission 上界内所有唯一 ready token；或另有无丢失的 overflow list/ready bitmap，并在 drain 清位与 producer 发布之间使用可证明的同步协议。每请求最多排一个 ready token；body 队列满时暂停该请求的后续读取，终态/错误/redirect/cancel 则走预留控制槽或每请求终态槽，不能被 body 数据挤掉，也不能阻塞 Core 回调线程。drain 需在清通知状态后重查 ready 状态并原子重排通知。用并发压力与故障注入证明不丢唤醒、不重复终态和安全回收。Core 已有 ABI v16 批 token 能力可作基线；新队列只有测得锁、分配和排队成本更低且通过上述正确性门槛才替换。

### 3. Core 回调派发：固定分片 vs 当前每请求 runner

当前每 Request 创建 `SequencedTaskRunner`。0.3.0 比较三种派发：A) 固定数量的 sequenced callback shards，按 request id 固定映射；B) callback 在网络序列上只发布紧凑 ready event 到有界 MPSC 队列，由固定 dispatcher shards 批量消费；C) Rust-only、无阻塞、无分配的事件发布直接在 Core 回调栈执行，不再单独 PostTask。三种都要保持单请求 response/body/complete 顺序，并测 callback 排队与跨请求 head-of-line blocking。固定 shard 可能让一个慢 callback 拖住同 shard 上其它请求；callback 只允许有界的轻量状态发布，不能等待 Python/GIL 或 consumer。分片数须实测，不能假设它会减少 PostTask、任务分配或调度成本。C 只允许快速 native 状态更新/队列发布；若它增加 network sequence 忙时、改变读时机或损害慢消费者隔离，就淘汰。body 数据队列满时只对对应 request 暂停/延后读取；终态、错误、redirect、cancel 等控制事件必须通过预留槽发布，不能丢弃或阻塞 Core 回调线程。所有方案都要报告每请求 PostTask、分配、唤醒数，以及 callback 排队 p99。

事件可采用拥有型小事件记录：head/header/redirect 的内存由事件持有并一次转移；body 通过 Core buffer lease 传递。减少 `deque<string> → vector/header → Rust String/Vec → Python object` 的重复复制。ABI 事件必须包含明确定义的所有权、有效期、释放函数、排序和取消契约，不能传递跨回调的裸借用指针。buffer lease 需计入池化内存和 pinned bytes；若消费者长期持有 view 导致 pool 无法复用，RSS 可能高于复制后及时释放，必须将持有时间分布纳入实验。

### 4. 并行网络 lane：高并发的高收益/高风险原型

若观测证明单一 `MiniCronetNet` sequence 是饱和点，继续验证 1/2/4/N 个 Chromium network lane，每 lane 绑定其 URLRequestContext 与连接资源；现有 Core 已有 Engine→runner 轮询分配，尚未提供同一逻辑 Session 的跨 lane 并发池。先测 session-sticky：同一 Session 的请求固定到一个 context，能保留该 context 的 cookie/cache/TLS 状态，但不会并行化同一 Session 的 network sequence。origin-sticky 会把一个 Session 的状态分散到多个 context，不能在未解决共享状态前当作等价方案；它只能作为 Core 内共享状态或明确隔离语义的独立原型。多 runner 对多 Engine 曾在 2026-12-20 / 22 的有限本机样本中表现更快，但 2026-12-30 的每 mode 独立进程矩阵未复现收益，反而观测到更高 CPU/request；因此现阶段把 shard 数视为部署调参，不作为 0.3.0 默认优化，也不把增加 Engine 当成等义的单 Session 扩容。

多 lane 只有在以下条件都过关后才可成为默认架构：Chromium 对象满足 lane thread affinity；跨 lane 的 cookie、cache、proxy、TLS session 与证书状态符合产品语义；RSS 增长可接受；相同连接生命周期下 wire 验证通过。Cookie、SameSite、partition、redirect 与 TLS/cache 规则必须继续由 Chromium/Core 实现；Python coordinator 不得复制或模拟 cookie jar。若现有 Core 无法安全共享这些状态，origin-sticky 方案就不满足等价语义，应淘汰或先在 Core 实现并验证共享机制。跨 lane redirect 要保留重定向链、认证隔离与必要顺序；基准要覆盖同 Session 同 origin、多 origin、多 Session 与并发 cookie 更新。否则保留单 lane 并优化 callback/event path。不得假设“Engine 多了”就等于“网络并行了”。

### 5. 端到端内存预算与低拷贝流

增加 Session/global 的 library-owned response-body budget，覆盖 sync 与 async，限制客户端内部尚未消费的 body buffers，避免 `每请求水位 × 并发数` 无界累加。读前 credit 是候选：必须在现有 `ReadMore()` 调用 `URLRequest::Read()` **之前**按当次 `read_buffer_size_` 预留 credit；该 buffer 当前按响应长度自适应为 32 KiB 或 128 KiB。Core 在 credit 未授予时不得分配/发起该次 read。若 Chromium 内部缓冲、socket/TLS、解压、H2/H3/QPACK 状态或在途 chunk 不受该 credit 控制，必须单独测量，不能把它宣称为进程 RSS 硬上限。消费/释放 buffer lease 后归还 credit，再按公平队列恢复读取。为避免死锁，控制事件使用独立容量或保留槽；body 队列满只暂停对应请求的下一次读取，取消/关闭仍可完成。预算需计入 Rust/Python 自有队列副本与 pinned lease，另列 Chromium 内部 RSS 与单次读取超额。

预算不能违反完整响应 API 的语义：返回完整 `bytes` 的请求最终至少要容纳响应体大小；内部排队预算只能暂停尚未被消费的在途数据，不能让一个大于 budget 的 eager 响应永久等待，也不能把调用方保留的已完成 `bytes` 算作可回收的库内存。需要明确 eager response 的单响应上限、并发准入/公平规则和超限错误；stream-first 才能在应用持续消费时把在途 body 内存压低。实现要定义取消/关闭的 credit 归还时机，并防止慢流令其它流饥饿。

对流式接口提供持有 Core buffer lease 的 buffer-protocol view，让调用方消费时避免 Rust `Vec` 与 Python `bytes` 的中间副本。低拷贝路径要显式定义 exporter 生命周期：每个导出的 view/派生 view 持有 buffer lease 与有效的 ABI Request 引用；最后一个 view 释放时恰好归还一次，取消不能使已导出的 view 失效。用户可能长期保留 view，因此 pinned-byte 超预算时需拒绝继续借出或退回复制路径，并测试这两种策略的 API 行为；不能因为 Response/Session 关闭就释放仍被 view 使用的 buffer。若仍返回 `bytes`，最终 Python 所有副本仍不可避免。

### 6. Core 体积：完整 SKU 与精简 SKU 分别核算

对完整功能 SKU，保留 TLS、H1/H2/H3、QUIC、WebSocket、proxy 和已支持 profile 的行为，先用当前 GN/LTO/ICF 基线做符号与 section 归因，再逐项删除不可达实现或静态数据。可补测支持的链接器/运行时下限下 DT_RELR 等重定位编码：仓库历史分析记录 `.rela.dyn` 18,545 条 relative relocations，约 390 KB 可压到约 50 KB，但旧 wheel 的 glibc 2.17 目标不支持，必须作为放宽 Linux ABI 下限的独立 SKU 提案并验证加载器兼容。删 HSTS preload、压缩字典、信任根或 QUIC 不是“无行为变化”的体积优化。

若单一完整 Core 已到可证明的精简边界，可评估 capability-sliced SKU：每个精简 wheel 必须有机器可读的能力清单，并对缺失能力 fail-closed；完整 wheel 仍提供完整能力。分别报告单个 Core、wheel、所有 SKU 合计分发体积、安装占用、首次加载映射 RSS，不能把拆成多个动态组件后主文件变小冒充总占用下降。已知 HSTS preload 表约 0.75 MiB，移除会让预载域 HTTP 不再自动升级，与真实 Chrome 行为不同；信任根、Brotli、QUIC/H3、WebSocket 等裁剪也会改变校验语义或能力。`use_partition_alloc_as_malloc=false` 的旧实测只给出约 336,559 B 的符号上限，实际净收益未测，且会改变分配器并失去 BackupRefPtr 的 UAF 缓解；`enable_safe_libcxx=false` 的旧 Linux 测量约省 73,728 B，同时关闭 libc++ extensive hardening。它们是安全/运行时行为取舍，必须独立列为非默认 SKU 候选并对照崩溃、内存、性能与大小，不能写成无行为变化的精简。具体数值来自 `docs/CORE_BINARY_SIZE_PLAN.md` 的历史构建，重测前不得当成当前产物承诺。完整能力、同一 wheel 的显著缩小和行为完全一致可能无法同时达成，必须分清 SKU 目标。

## 六种架构候选与选型

**当前建议**：0.3.0 保留 Chromium Core 单一协议实现，暂不改变默认 IO shard 数、H1 连接行为或 Engine cookie/cache 所有权。单 Session 同 origin 的短请求优先用已验证 profile 的 H2/H3 多路复用，并让调用方以固定 worker + 有界队列控制提交规模；已有工具与测试能覆盖这两项，且不靠增大 H1 socket cap 改指纹。Context-identity routing + bounded admission 是最贴近高负载症状的设计方向：继续命中各 Session 现有 EngineConfig 对应的 context，再按观测结果评估 opt-in pending/in-flight/rate/burst；不另建跨 Session 状态池，也不自动复制 Engine 来扩大单 Session 并发。单 Session 的 Core 多 lane 是后续高并发原型，须先设计 Core-owned 的 cookie/cache/TLS 状态协调和 lane affinity，再谈默认启用。对多 Session/多 Engine，保留显式 `MINICRONET_CORE_SHARDS` 调参，但生产建议只能从匹配部署负载的复测得出。此候选不能预先承诺解决未证实的指纹或账户策略问题。

| 候选 | 主要变化 | 预期收益（待测） | 主要代价 |
| --- | --- | --- | --- |
| A. 固定 callback shards + interpreter/loop async driver | 目标移除每请求 Python notify callable；单 Core 网络 lane | 可能减少 Python 对象与通知开销，具体 PostTask/分配变化待测 | 同 shard 队头阻塞、控制事件保留、队列正确性和 loop 归属需重证 |
| B. 多 Chromium network lanes | lane 绑定独立 network sequence/context，sticky routing | 多核并行和不同 origin 吞吐可能增加 | context/RSS 增长；cookie/cache/TLS session 和连接池分片；wire 时序变化 |
| C. capability-sliced Core | 多种能力清单的构建/发布 SKU | 精简 SKU 的 Core 和安装体积可能显著下降 | 功能矩阵、构建/发布/测试成本增加；不再有单一完整 wheel |
| D. Native batch submit | 一次 FFI 提交多条独立 RequestPlan；同步/async 共用 batch 创建器 | 大批短请求时减少 GIL 切换、Python→PyO3 调用和计划对象过渡 | 不减少每请求网络工作；批内依赖、错误返回、取消和部分失败需要清晰契约 |
| E. 读前 byte credits + leased buffers | 在可控的客户端 body buffer 上做读前准入；stream 以 buffer view 消费 | 限制 library-owned body buffers，减少部分中间复制 | 不代表进程 RSS 上限；慢消费者 pin buffer；read pacing 可能改变 H2/H3 flow-control 观测 |
| F. Context-identity routing + bounded admission | 复用当前 per-Session immutable identity 对应的 Engine/URLRequestContext，并分离 pending、in-flight、rate/burst | 让并发与目标请求速率独立可控，减少同一 Session 内错误建/丢 context 引起的连接与 TLS cache churn | 不能把隔离状态合并成池；队列、取消、公平性和跨语言契约复杂；相同并发不保证同样目标 RPS |

目标设计可组合 A–F，但每个增量必须分别度量。A/D/E 主要削减每请求成本与内存；B 是突破网络序列上限的激进候选；C 针对单个精简 SKU 的尺寸；F 管 context 复用与提交负载，不改变 TLS/HTTP 序列化。最终选型按 Pareto 前沿：任何候选必须在吞吐或资源一项有可重复收益，同时稳定 wire 行为不偏移；目标冲突时公开量化代价，不隐藏回归。

## 审核结论与优先级

遇到 HTTP 403/429/验证码时，先执行上文的限制响应诊断与同配方 A/B；它和本地吞吐优化是两个验收目标。不得通过提高并发、socket cap 或重试次数来掩盖 429，也不得把单个指纹诊断端点正常误写成目标站可用。

当前设计仍有优化空间，**现有证据不足以选定多 lane、固定 callback shards 或 leased memoryview 为默认实现**。建议按以下顺序决策：

1. 先统一 control 基准和低干扰指标，避免把固定 cache key、缓存状态差异或插桩开销误判为架构收益。
2. 先验证异步 token/控制事件队列的正确性，再测每 interpreter × loop driver 是否实际减少 Python callable、分配、唤醒及 p99；已测过的 drain-64 在 96% 唤醒中只有一个事件，不能直接复用其批量假设。
3. 用 1/2/4 lanes 独立验证 Core 的 thread affinity 和每 Session 状态语义。session-sticky 保状态但不提升同 Session 的 lane 并行；origin-sticky 若仍需 Python 复制 cookie 语义就不合格。
4. 对内存先区分 eager `bytes` 的不可避免响应体占用与 stream 的可控在途 buffer；memoryview 只有在 lease 生命周期安全且 pinned-byte 收益真实时才采纳。
5. Core 体积先用当前配置重新生成 map。除 dead-section/静态数据归因外，可单独评估启用 DT_RELR 并提高 Linux/glibc 运行时下限的兼容性/体积收益。已知 HSTS、PartitionAlloc、libc++ hardening 的节省伴随可观察行为或安全保护变化；只有作为明确标注的精简 SKU 才能继续评估，不能列为完整 SKU 的无代价优化。

因此最可能不偏移指纹的近期收益在减少重复语言边界对象/通知、流式内存控制和 dead-section/静态数据归因；最大并发潜力在多 network lane，但它同时是状态语义与 wire 行为风险最高的候选。任何优化只要无法通过逐 profile wire 门槛，即使吞吐或体积改善也不进入完整能力 SKU。

## 验收指标与硬门槛

统一报告以下结果，按 sync/async、并发级别、body 大小、stream/non-stream、冷/热连接分别测量：

- 吞吐 req/s、成功/错误数、p50/p95/p99 延迟、loop lag；
- CPU 时间/request、每请求调度任务数、线程数及上下文切换；
- RSS 在固定并发下的峰值与稳态，in-flight body bytes、分配数和复制字节数；
- Core 每平台产物字节数、wheel 压缩与解包尺寸、启动和加载时间；
- 每阶段等待：Python prepare、cache/admission、Core lane queue、callback queue、loop dispatch、body pause。

**指纹硬门槛**：同一 Chromium profile/tag、平台、请求、连接暖/冷状态和目标端下比较 TLS ClientHello 稳定字段、ALPN、session resumption；H1 header 内容/顺序；H2 SETTINGS、pseudo-header 顺序、窗口更新/帧行为；H3/QUIC transport parameters、grease 与随机字段；WebSocket handshake/帧。profile evidence 将字段分为稳定值与随机/概率行为：稳定字段逐项一致；随机值必须由 Chromium/BoringSSL/QUICHE CSPRNG 生成，并按该 profile 已记录的规则检验，不能把“每个随机字段六次都互异”推广成不适用的通用断言。HTTP/2/3 flow-control 轨迹受读取节奏影响，优化若使基线中稳定可复现的帧/窗口行为改变，就不满足当前指纹目标，即使最终响应相同。调度、buffer、lane 或优化等级变化都不能豁免此门槛。包时延与调度抖动单独统计，不把它们伪装成稳定指纹字段。

**公平基准门槛**：不同请求用唯一 URL/query，缓存行为显式对齐，避免固定 cache key；相同 fixture、payload、连接复用状态和请求总数；进程隔离并随机轮换运行顺序，至少多轮报告区间。当前固定 `/ok` 的 PyPI 数字不能作为门槛基线。

## 实施路线

1. 建立 0.3.0 统一基准与 wire baseline：保留当前实现作为 control；增加 cache-key 公平的 H1/H2/H3、冷/热连接、sync/async、流/非流场景。保存原始 captures 和机器环境。
2. 加入低干扰计数器/采样：每个阶段耗时、队列长度、callback 数、body bytes/copies、RSS/CPU；插桩与正式性能数据分开。
3. 隔离实现 A/B/C/D/E 的最小原型并逐项比较：A 测派发，B 单独测网络 lane，D 测大批独立短请求，E 测并发大 body；C 先计算 SKU 体积与能力边界。只有各原型有单独 control、正确性证据和可回退构建后才组合，不能把多项变化捆在一起导致收益归因不清。不能因为 A 较小就先验认定 B 收益不足。
4. 依据 profile 分别比较 c=1/8/32/128/512 的吞吐、p99、CPU、RSS 与 wire；对多 lane 从 1→2→4 增量扩展，测同 origin 和多 origin。
5. 做 Core size map；对完整 SKU 只采纳已证明不改变行为的裁剪。若完整功能无法显著变小，单独计算 C 的 wheel 总体积和能力边界。
6. 将胜出的架构作为 0.3.0 API/ABI 设计；届时可破坏性升级，不要求保留 v18 布局，但必须有版本协商、清晰所有权、取消/超时/背压契约和迁移说明。

## 当前可以确认与仍未知

可以确认：现有请求同步 full-body 已做单次 PyO3 wait/drain；Core 每请求有 callback runner；Engine 共用网络 task runner；body 多层复制和每请求内存存在优化空间；Core size 常规优化已相当充分。

仍未知：callback inline native publish、callback shards、共享 async driver 的净收益；batch submit 对实际 Python workloads 的收益；网络 lane 的扩展效率和 Chromium thread-affinity 可行性；读前 byte credits 对 p99 与 H2/H3 窗口节奏的影响；leased view 的真实内存收益；完整 Core 能在保持全部 wire 行为时再减多少。

因此本文选择的是**候选架构与决策方法**，不是虚构的性能承诺。每个实现收益都要由相同 control、原始数据、真实构建产物和逐协议 wire 证据支持。
