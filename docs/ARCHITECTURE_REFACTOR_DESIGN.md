# chrome_client 当前架构审计（0.2.x 基线）

> 本文记录当前实现和 0.2.x 的分析建议。0.3.0 目标设计已重新设定，本文中要求保留当前分层/执行模型的建议不再是设计约束。请以 [0.3.0 目标架构设计](ARCHITECTURE_REFACTOR_DESIGN_0.3.0.md) 为准。

日期：2026-12-17。本文完成架构分析与设计，不改变请求语义、协议实现或 ABI。结论依据本仓库源码、`cyCronet` 本机源码、Python 3.12 的 PyPI 安装结果和已记录的基准数据；按章节和措辞区分源码事实、测量观察、推断与未验证项。

## 结论

目前不应替换执行模型、增加 Chromium 网络线程或通过增加 Engine 来追求并发。源码显示，`chrome_client` 已把同步阻塞等待与 asyncio 通知分开，同时共享请求准备、Core 请求与生命周期管理；Chromium Core 是唯一 TLS/HTTP/QUIC 实现。基准测试尚未定位吞吐平台期的根因，PyPI 包对比还存在 cache key 和缓存策略不一致，不能据此宣称任一项目架构更快。

推荐设计是保留这条分层与两种等待方式，先修正对照实验并补齐跨层耗时、队列和背压观测，再针对实测瓶颈做小步改动。这样可以控制指纹与兼容风险，也避免把偶然的基准差异固化为架构决策。

## 证据范围与限制

- 本机 `cyCronet` 源码用于检查其绑定和调度路径；本机 bundled Cronet 是 144.0.7506.0。源码构建得到的扩展曾因 `Cronet_WebSocket_Destroy` 未由 bundled `.so` 导出而无法导入，因此那次本机源码构建没有可用的网络或性能结果。
- Python 3.12.3 的干净环境执行 `python -m pip install -U chrome-client cycronet`，解析到 `chrome-client==0.2.24` 与 `cycronet==157.0.2`，两个模块都能导入。PyPI wheel 与本机 `cyCronet` 源码/二进制不是同一个可审计构建；不能把源码观察直接套到该 wheel 的内部实现。
- 本机源码基线（`tools/load-matrix.py`，distinct query URL）在 c=32 观察到 sync 2,462–2,867、async 2,525–2,825 req/s；c=128 为 sync 2,171–2,379、async 2,326–2,636 req/s。它描述的是该本机构建、loopback、HTTP/1.1、小响应，不是通用吞吐承诺。
- PyPI wheel 对照报告里的 loopback 数字来自 `tools/bench-concurrency.py`，所有请求使用同一 `/ok` URL，仅变化 `X-Nonce`。`chrome-client` 默认启用 HTTP cache；另一侧没有记录并对齐等价缓存设置。本仓库已有证据说明同 cache key 请求可能被 Chromium 串行化。因此这组结果是一次观察，不是公平的架构排名。公网 HTTPS 对照失败率高，也不能用于排名。
- `python3 tools/audit-layer-ownership.py` 在本轮已通过，现有层归属例外已登记。新下沉或移除绑定层逻辑时仍须按仓库门禁重新审计。

详细的源码审计、原始基线和 PyPI 结果分别见[架构审计记录](ARCHITECTURE_REFACTOR_AUDIT.md)与[PyPI 对照记录](perf/pypi-compare-py312-20261217.md)。

## 当前执行架构

~~~mermaid
flowchart TD
    API[Python Session / AsyncSession API] --> PREP[共享请求准备与 RequestExecution]
    PREP --> SYNC[同步等待适配器]
    PREP --> ASYNC[异步事件通知适配器]
    SYNC --> PY[PyO3 facade]
    ASYNC --> PY
    PY --> RUST[minicronet Rust: handles / callbacks / cancellation / timeout / errors]
    RUST --> ABI[稳定 C ABI v19]
    ABI --> CORE[libminicronet / Chromium: 唯一协议栈]
    CORE --> RT[进程级共享 MiniCronetNet 网络线程与 Chromium ThreadPool]
    CORE --> CTX[每 Engine 独立 URLRequestContext 与连接状态]
    CTX --> NET[TLS / HTTP1 / HTTP2 / HTTP3 / QUIC / proxy]
    ASYNC -. token 批量唤醒 .-> LOOP[Python asyncio loop]
~~~

该图中的“进程级共享网络线程”和“每 Engine 独立上下文”同时成立：Core 的 `Engine::task_runner()` 返回共享 Runtime 的网络 task runner，而每个 Engine 创建自己的 `URLRequestContext`。增加 Engine 会增加上下文及缓存状态，不会因此得到独立的 Chromium 网络线程。每个 Core Request 另有 sequenced callback runner；它是任务序列，不应描述成每请求独占一个 OS 线程。

### 请求路径与资源范围

| 范围 | 当前职责与源码观察 | 设计处理 |
| --- | --- | --- |
| 进程 | Chromium Runtime 提供共享网络线程和 ThreadPool。 | 保持一个 Core 网络实现；只有队列和 CPU 采样证明其饱和后才讨论调度改造。 |
| Session | 有界 `EngineCache`（默认最多 8 个 slot）按传输配置复用 Engine/`URLRequestContext`；slot 租约避免请求在执行中被回收，并支持延迟淘汰与 fork 后重置。 | 保持会话隔离、配置 key、复用和租约语义；不以盲目增加 Engine 代替瓶颈分析。 |
| Request | `_RequestExecution` 协调请求状态；Rust/Core 持有请求资源、回调、取消、超时与 body 数据。 | 同步与异步继续共享请求语义和收尾路径。 |
| 同步调用 | `Session.request → send → _send_once → _RequestExecution → start_and_read`；PyO3 在 `py.detach` 中等待并读取 body，释放 GIL；同步等待不经过 Python facade 的 `run_in_executor`，Core 仍可使用 callback runner。 | 保留调用线程直接阻塞的同步路径；避免先构造 asyncio Future 再同步等待。 |
| 异步调用 | 普通请求共享 Core 请求；启用 ABI v16 wakeup batch 时，token 批量通知经 `call_soon_threadsafe` 送到 loop，未启用时保留逐请求回调路径。`max_clients` 与 `max_active_streams` 分别限制配置了对应选项的请求和未消费流。 | 保留原生事件通知和 loop 边界；普通请求不通过 Python facade 的 `run_in_executor`，Core callback runner 仍存在。 |
| 流式 body | Rust 请求队列有暂停/恢复水位；async facade 还有自己的流队列上限。 | 两层背压和流响应资源租约都属于行为契约，优化时保持上限、取消传播与关闭时序。 |

上述路径依据 `bindings/python/chrome_client/_python_impl/sessions.py`、`bindings/python/src/lib.rs`、`crates/minicronet/src/request.rs` 和 `core/source/{engine,request}.cc`。完整行号见审计记录。`AsyncSession` 的 `discard_cookies` 与 request-scoped cookie 分支会通过 Python executor 创建临时 Engine；同步路径直接构造 throwaway slot；这是特定隔离语义，不代表普通 async 请求依赖 Python executor。

## 与 cyCronet 的可借鉴范围

本机源码可核实：cyCronet 的同步接口释放 GIL 并阻塞等待 oneshot，异步接口通过 `future_into_py` 暴露 Rust future，二者共用完成状态；`PyCronetClient` 创建 Tokio 多线程 Runtime。源码中的 Cronet executor runnable 是 inline 调用，stream 通过 unbounded channel 逐 chunk 复制；Session Drop 会轮询等待，超时后泄漏 Engine 以避免悬空访问。检查的 `send_request` 路径没有看到与目标相同的请求并发闸门。

可借鉴的是让同步和异步 API 共享请求完成状态，并分别采用适合调用方的等待方式。不能照搬 Tokio（本仓库禁止引入其他执行器）、无界流队列、inline callback 或轮询式关闭策略。当前 PyPI `cycronet` wheel 是 157.0.2，其内部实现未按本机源码逐行审计；以上比较仅指本机源码版本。

## 目标架构与约束

目标是让模块职责清晰，同时延续已经存在的低层执行边界：

1. **Python facade**：保留 requests/curl_cffi 风格 API、Python 类型和异常表达、Session 与 asyncio 生命周期表达。共享请求语义继续集中在 `_RequestExecution` 一带；同步、异步只保留等待和通知适配差异。
2. **PyO3 / Rust**：负责参数与类型跨界、Engine/Request 所有权、回调、取消、超时、错误映射及有界 body 队列。不得加入 HTTP/TLS 规则表、协议重试策略或第二个 executor。
3. **C ABI**：`core/abi/minicronet.h` 是唯一契约来源。Core 已知而 ABI 未提供的协商状态，应通过 ABI 增补；绑定不得自行解析或推测。当前 ABI 为 v19，结构布局和 exports 变更遵守仓库同步规则。
4. **Core**：继续由 libminicronet/Chromium 单独负责 TLS、HTTP/1.1、HTTP/2、HTTP/3、QUIC、代理和连接池。请求级、Engine 级与进程 Runtime 状态分别留在其真实所有者处。
5. **资源治理**：对配置了 `max_clients` 的异步请求数、配置了 `max_active_streams` 的活动流，以及 body bytes 使用现有机制；同步路径没有同名请求信号量。并发取消或关闭必须释放对应 lease，不影响同 Session 的其他请求。跨 Session 的 cookies、代理、headers、缓存与 TLS 状态不得串扰。

EngineCache 暂不迁移到 Rust，也不调整默认 slot 数。现有实现承担 Session 级资源复用和租约生命周期，这符合 Python API 的 Session 生命周期表达；当前数据没有证明它是吞吐瓶颈。只有层归属审计和受控性能证据共同支持时，才评估改变归属。

## 待验证瓶颈与判定方法

| 假设 | 当前证据 | 下一步证据 |
| --- | --- | --- |
| 同一 Core 网络线程限制并发 | 所有 Engine 共用该 task runner；但 Core 另有 ThreadPool，现有线程快照没有证明网络线程饱和。 | 采集网络线程忙闲、排队时间、请求投递到首回调延迟，并与吞吐平台期对齐。 |
| Python/GIL 限制吞吐 | 同步原生等待期间释放 GIL；async 通知仍需 Python loop 消费。尚无 Python CPU 火焰图或 GIL 等待归因。 | 按请求阶段采样 Python CPU、GIL 等待和 loop lag；区分请求准备、通知与 body 消费。 |
| EngineCache 锁竞争明显 | cache hit 涉及锁、进程 id 与传输配置 key；源码基线没有将其与请求总耗时分离。 | 单独测冷/热 cache lookup、等待锁时间、构建去重等待；控制并发和 Engine 配置。 |
| 回调 task runner / wakeup 分发成本高 | 请求创建 sequenced runner，async wakeup 已按 token 批处理；未有每请求阶段成本或批大小分布。 | 记录 runner 创建/排队时间、单批 token 数、跨线程 wakeup 次数和 loop 调度延迟。 |
| body 复制或背压造成平台期 | 两层队列有明确上限；已知 inline body callback 会破坏慢消费者隔离。 | 同时压测 0B、1KiB、1MiB 和慢消费者；记录复制 bytes、暂停时长、队列高水位与 RSS。 |

## 实施顺序

1. **先建立公平基准**：每请求用不同 query URL；禁用双方可禁用的 cache 或明确对齐 cache 行为；先用本地 HTTP/1.1 fixture，并将 TLS/H2/H3 作为独立场景；冷连接与热连接分开；轮换测试顺序、重复运行、报告成功数、吞吐、p50/p99、CPU、RSS、线程数。每种库在可支持的参数上明确记录，不能假定默认值等价。
2. **再增加观测**：用可关闭的诊断采样拆分 Python 准备、cache/lease、Rust 请求启动、Core 排队、首回调、body drain、async loop 唤醒等时间；记录队列深度/水位与取消清理。采样数据需与未插桩基准分开。
3. **只改被数据指向的层**：每次改一个成本点，维持公开 API、ABI 和 wire profile。只有需要 ABI 暴露 Core 事实时才扩 ABI；不得为抽象统一而强制 sync/async 共用等待器。
4. **重构模块边界**：性能改动稳定后再移动文件或拆模块，确保审查 diff 能将行为变化与纯结构变化分开。触及绑定/Core 归属时运行 `tools/audit-layer-ownership.py`；触及协议/ABI/profile 时执行 `AGENTS.md` 中对应门禁及三级证据规则。

在取得可比较数据前，明确暂缓增加 Engine/socket group、改成 inline body callback、恢复 await-head ABI 方案或引入 Tokio。前两项在历史实验中没有稳定收益或损害背压隔离；await-head 方案曾被评估后拒绝；引入 Tokio 违反当前架构约束。

## 本轮结论的适用边界

这里的设计不是“指纹完全一致”或“高并发瓶颈已解决”的声明。本轮没有改网络逻辑，也没有建立重构前后抓包对照。任何后续行为改动都需要相同配置下的 h1/h2/h3 证据；随机字段需检查互异性，稳定字段需与基线逐项比较。当前可确认的是执行路径、所有权边界、已有背压，以及尚不足以支持某种调度重写的测量状态。
