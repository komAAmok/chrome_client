# 并发压测、性能归因与内存泄漏排查

## 0.3.0 Core shard 负载敏感复测（2026-12-30）

`tools/bench-core-baseline.py --concurrency-only --mode sync|async` 跳过顺序请求与流吞吐，
并让每个并发模式/配置在独立进程中运行；JSON 记录逻辑 CPU、CPU affinity 和 1/5/15 分钟
load average。

本机 Linux x86_64、CPython 3.12.3、ABI v20 / Core 0.2.26，8 个逻辑 CPU，默认 socket cap，
HTTP/1.1 独立子进程 fixture；每格 768 个不同 URL，请求并发 sync=64、async=128。比较
1/4 Engine × 1/4 Core shards，三轮交换矩阵顺序：

| Engine | Shards | Sync req/s（三轮） | Async req/s（三轮） | Sync p99 ms | Async p99 ms |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1 | 4,239 / 4,463 / 4,635 | 5,187 / 5,324 / 5,623 | 12.91 / 15.62 / 11.93 | 28.17 / 28.88 / 24.35 |
| 1 | 4 | 3,960 / 3,481 / 3,659 | 5,408 / 5,329 / 4,883 | 19.43 / 16.29 / 16.38 | 29.16 / 28.18 / 28.29 |
| 4 | 1 | 4,159 / 4,977 / 4,063 | 3,541 / 4,986 / 6,027 | 16.39 / 10.72 / 13.34 | 69.50 / 38.83 / 29.75 |
| 4 | 4 | 3,925 / 4,220 / 3,822 | 4,778 / 4,729 / 5,566 | 14.50 / 16.39 / 21.82 | 50.76 / 48.70 / 40.40 |

每 mode 独立进程后三轮中位数仍不支持 shard=4：1 Engine 下 sync 为 4,463→3,659 req/s
（−18.0%），async 为 5,324→5,329（持平）；4 Engine 下 sync 为 4,159→3,925
（−5.6%），async 为 4,986→4,778（−4.2%）。4 Engine 的 CPU/request 在 4 shards 时
更高（sync 0.457→0.529 ms，async 0.397→0.450 ms），p99 也没有跨模式一致改善。
本机 load average 约 2.6–2.7 / 2.7 / 3.2，桌面进程活跃，因此不把这些 loopback 样本
外推为所有负载都更慢；它们足以说明目前没有依据改默认值或声明加速。后续需在空闲/隔离
机器和真实 H2/H3 部署负载复测。指纹约束排除把 H1 默认每 host 连接上限提高作为提速手段。

完整 JSON 样本：[`core-shard-load-20261230.json`](perf/core-shard-load-20261230.json)。

## HTTP 与 WebSocket 并发复测（2026-12-25）

本轮比较 `4afbcf9` 与本次改动。Linux x86_64、CPython 3.12.3、现代 release 扩展、
同一份 ABI v20 Core。每条路径使用一个 Engine、一个网络分片、默认连接池上限，
服务端在独立本机进程运行。完整样本及中位数见
[concurrent-io-20261225.json](perf/concurrent-io-20261225.json)。

| 负载 | 并发 | 基线每秒操作数 | 本轮每秒操作数 | 吞吐变化 | 客户端每次操作 CPU 变化 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 同步 POST 256 KiB | 64 | 966.30 | 1,003.35 | +3.8% | −6.4% |
| 异步 POST 256 KiB | 64 | 970.30 | 1,019.65 | +5.1% | −5.4% |
| 同步 WS 256 B 回显 | 64 | 1,358.30 | 1,370.60 | +0.9% | −29.3% |
| 异步 WS 256 B 回显 | 64 | 1,335.85 | 1,350.80 | +1.1% | +0.5% |
| 同步 GET 1 KiB | 64 | 1,385.80 | 1,387.20 | +0.1% | −1.1% |
| 异步 GET 1 KiB | 128 | 1,367.60 | 1,375.80 | +0.6% | −0.7% |

每组各跑六轮，奇数轮先跑基线，偶数轮先跑候选。每个工具、每个版本单独启动 Python，
按各组中位数计算相对变化。每轮每种模式预热后完成 512 次 POST 和 4,096 次 WS 回显，
校验上传与回显内容。每条 WS 连接一次只等一条回显。同步接收设 5 秒超时，异步按整组限时。
同步额外读取线程由 64 降至 0，只统计名为 `chrome-client-websocket` 的 Python 线程，
不含调用方线程池、Core 和服务端线程。GET 使用 1,536 个不同的缓存键，同步 p99 中位数
从 55.285 降至 53.360 ms，异步从 104.51 升至 104.75 ms。各组吞吐样本范围有重叠，
不能据此推断公网、TLS、HTTP/2、HTTP/3 或其他平台的增幅。

### 重跑方法

从项目根目录运行。在不同版本之间切换时，`PYTHONPATH` 要指向该版本的 facade，
其中的原生扩展也应来自同一次构建。两个版本都使用本次提交中的压测工具。

```bash
export LD_LIBRARY_PATH=core/binaries/linux-x86_64
export PYTHONPATH=bindings/python
python3 tools/bench-binary-io.py --workers 64 --post-rounds 8 --ws-rounds 64
python3 tools/bench-core-baseline.py --requests 1536 --sync-levels 64 \
  --async-levels 128 --stream-chunks 256 --skip-isolation
python3 tools/bench-retained-responses.py
python3 tools/bench-core-baseline.py --requests 128 --sync-levels 64 --async-levels 128 --probes 20
python3 tools/leak-probe.py --requests 40
```

### 内存、泄漏与隔离

内存另做三轮交替对照。预热后保留 512 个 1 KiB 成功响应，保持未使用的 Cookie 容器未访问，
同步使用 64 个工作线程，异步分四批，每批 128 个。GC 后 `tracemalloc` 记录的存活分配
中位数同步从 3,227,278 降至 2,746,626 字节（−14.9%），异步从 3,240,706 降至
2,765,134 字节（−14.7%）。统计包括仍存活的 Python 会话状态，不涵盖大部分 Rust/C++
分配。要判断进程内存是否持续增长，需要同时检查 RSS 和文件描述符。

本轮候选单独运行六种泄漏探针，每批 40 次请求，第二批相对第一批的 fd 增量均为 0，
RSS 增量均在探针阈值内。暂停一个流的消费后，同一 Engine 和另一 Engine 各完成 20/20 次
请求，最大延迟分别为 2.61 和 5.35 ms。单次隔离检查不能代表长期尾延迟。

## 绑定与 WS 批处理复测（2026-12-26）

本轮比较 `2c988f4` 与随报告保存的候选，Linux x86_64、CPython 3.12.3、现代 release
扩展、ABI v20、一个 Engine、一个 Core shard。六轮采用新进程交替顺序，另做六轮相邻
对照。1 KiB GET 的序列结果在候选侧低 5.9%（同步）和 6.7%（异步），同步 p99 高
27.4%；相邻对照的 GET 吞吐则分别高 1.1% 和 0.6%，p99 约持平。POST、单消息 WS
回显和 16 帧接收窗口的相邻对照也在约 ±2.4% 内。两组方向不一致，不能据此认定
普通 HTTP 或单消息 WS 有稳定吞吐变化。

单独的 64 连接预置帧压力中，每次客户端读取前服务端会在一个 WebSocket 回显后发送
64 帧。同步吞吐中位数由 12,366.5 升到 27,819.4 次操作/秒（+125.0%），客户端
CPU/操作下降 62.3%；异步吞吐由 14,296.8 升到 15,133.2（+5.9%），CPU/操作下降
7.7%。这项结果对应接收回调合批，不能外推到单消息往返、公网或 H2/H3。请求准备
微基准的 GET/POST 客户端 CPU 分别下降 21.1% 和 19.2%，512 个保留响应的 Python
存活分配约下降 12.8%。

所有上传和 WS payload 都做了内容校验；报告另含慢消费者隔离与六种泄漏探针。完整
配置、原始样本和各项结果见
[2026-12-26 原始报告](perf/concurrent-io-20261226.json)。相邻对照显示普通负载接近
持平，批量接收负载出现明显收益；这两项应分开解读。

## AsyncSession gate 竞争微基准（2026-12-27）

初版（审查修复之前）的微基准对比当时 `_SessionGate` 与一个保留相同许可协议、但在
状态锁释放后重新加锁调度唤醒的参考实现。每轮 128 个协程各循环 250 次，许可容量为 8，
持有许可时 `await asyncio.sleep(0)` 以制造竞争，10 组交替顺序成对运行并分别取中位数。CPython
3.12.3、Linux x86_64 本次结果为合并锁区 1,845.416 ms，分离锁区 2,465.992 ms，前者
用时低 25.17%。两臂绝对用时会随机器负载变化，完整样本和环境见
[`session-gate-20261227.json`](perf/session-gate-20261227.json)。当前工具的命令如下（现输出三臂对照，初版两臂测量以旧 JSON 为准）：

```bash
LD_LIBRARY_PATH="$PWD/core/binaries/linux-x86_64" \
  PYTHONPATH=bindings/python python3 tools/bench-session-gate.py
```

这是单事件循环、强制竞争下的 gate 微基准，仅说明本地许可路径用时，不代表 HTTP/WS
端到端吞吐或多 loop 扩展性。回归专项 11 项通过；真实 asyncio loop 关闭回归从独立线程
排入待执行唤醒后重复 100 次均通过。完整 Python 套件 1,000 项全部通过，本次系统解析器
对 `.invalid` 返回解析失败，因此没有跳过不可达主机测试。

后续审查发现暂停的 loop 仍可能挡住活跃 loop，因此当前实现按 loop 分组并限量通知。
`tools/bench-session-gate.py` 现独立冻结历史 combined-lock/split-lock 两臂，与当前
reviewed gate 成对交替运行，不再让历史基线继承会变化的运行时 helper。
六轮相邻对照：128 worker × 250 次、容量 8，历史 combined-lock 中位 1,272.360 ms，
对应 reviewed gate 1,101.038 ms（−13.465%）；512 worker × 50 次为 1,027.563 对
878.676 ms（−14.489%）。全部 1,382,400 次计时 acquire 完成，峰值占用 8，结尾
许可回到 8 且无等待者。原始样本、类哈希和范围见
[`session-gate-review-20261227.json`](perf/session-gate-review-20261227.json)。这些数据
仍只衡量单 loop 许可竞争；多 loop 取消/停止/重启正确性由并发回归单独验证。

## 本次审查的 WS/WSS 相邻对照（2026-12-27）

同一 host Core、同一原生扩展，以 HEAD 的 `sessions.py` / `websockets.py` 与审查版
facade 做三轮相邻换序比较。64 连接单消息 WS 回显吞吐中位数：同步 1,569.9 对
1,570.3 次/秒（+0.03%），异步 1,529.7 对 1,540.2（+0.69%）；128 连接 WSS 回显
为同步 2,060.7 对 2,024.0（−1.78%），异步 1,890.8 对 2,019.6（+6.81%）。64 连接、
每次触发接收 64 帧的 push 为同步 67,932.6 对 70,612.8 帧/秒（+3.95%），异步
64,639.9 对 65,094.0（+0.70%）。全部 payload 和每批顺序均经过校验。

这些样本只支持普通回显大体持平、该本机批量负载保持吞吐的结论；三轮的差值不代表
统计上稳定的加速，更不能推广到公网、其它操作系统或实际旧 Python 解释器。
首次与其它验证重叠的测量波动较大，最终报告使用验证完成后单独运行的相邻对照。
具体参数、全部样本、p99/CPU 和基线 commit 见
[`concurrency-review-20261227.json`](perf/concurrency-review-20261227.json)。该测量的 Core
早于单独的 H2 默认优先级修正，测量负载不使用 H2 stream priority；后者以真实 H2 帧
回归和读回单独验证，不将两种证据合并成一个吞吐声明。

## 早期压测矩阵与诊断方法

下文保留 ABI v11 时的 Linux x86_64、8 核、8 GiB 历史实验及工具说明。

| 文件 | 作用 |
| --- | --- |
| `tools/perf_harness.py` | 线路级故障注入服务器 + RSS/fd/线程/CPU 采样器 + 统计 + 两种驱动 |
| `tools/load-matrix.py` | 并发梯度 × 请求形态 × 故障注入的矩阵，输出 JSON |
| `tools/prof-attr.py` | 分层归因：线程状态/wchan、syscall、原生栈、Python 热点、perf 可用性 |
| `tools/leak-hunt.py` | 逐形态的增长斜率（含后半程斜率）、fd 种类归因、最小复现生成器 |
| `bindings/python/tests/test_resource_release.py` | 泄漏缺陷的回归测试（含变异验证） |
| `bindings/python/tests/test_client_alias.py` | `Client`/`AsyncClient` 别名与本次修复的行为回归（含变异验证） |
| `bindings/python/tests/test_max_clients_gate.py` | `max_clients` 门边界（两种模式）的实测门禁（含变异验证） |
| `bindings/python/tests/test_stream_active_budget.py` | `max_active_streams` 到 body 关闭的预算、EOF/取消/超时/超限/构造失败/重复 close 回归 |
| `bindings/python/tests/test_stream_queue_contract.py` | 调用方固定 worker + 有界队列的 wait/reject 契约、排队取消、下一批可用、许可与 inflight 归零 |

`tools/leak-probe.py`（发布门禁用）与 `tools/bench-core-baseline.py`（基线）保持原样：
它们回答「平不平」和「快不快」，本文的工具回答「为什么」和「哪一条路径」。

一次改动前后的对照记录在 `docs/perf/ab-gate-0.2.11/README.md`，配套探针
`tools/concurrency-ab.py`（并发矩阵）、`tools/mtls-concurrency.py`（mTLS 连接复用）、
`tools/perf-ab-summary.py`（从原始 JSON 重算中位数与配对比值；`--swapped` 才给得出
跨序列结论）、
`tools/loop-lag-check.py`（单 URL vs 不同 URL 的 event-loop lag，T-6 的复现探针）。

`leak-hunt.py` 的晚期窗口至少保留 3 个采样点（`LATE_WINDOW`）：两点永远能精确拟合，
斜率不含信息。绝对门槛按每批请求数缩放，所以 `--requests 20` 与 `--requests 40` 的
结论必须一致——这条由 `bindings/python/tests/test_leak_verdict.py` 守住。

那份记录里有一条值得单独记住的**方法论教训**：第一序列固定「新代码先跑」，两个臂
出现 5/5 一致的「退化」；换序复测后二者同时反号。**配对实验必须交换臂顺序**，
否则符号检验这种看起来很硬的判据，量到的可能只是固定偏差。

---

## 0. 库的基本信息（按本仓库实测填写，不是假设）

原问题里留空的五项，按代码与产物填：

| 项 | 实际值 | 证据位置 |
| --- | --- | --- |
| 语言/运行时 | Chromium C++ Core（`libminicronet`）+ Rust 安全层 + PyO3 abi3-py39 绑定 + Python facade。无独立执行器 | `core/source/engine.cc`、`crates/minicronet/src/lib.rs`、`bindings/python/Cargo.toml` |
| 同步实现方式 | **调用线程阻塞**在 Rust `Condvar` 上，等 Core 回调线程投递事件；阻塞期间通过 `py.detach` 释放 GIL。不是「每请求一线程」，也不是协程池 | `crates/minicronet/src/request.rs:193-196`、`bindings/python/src/lib.rs` 的 `py.detach` |
| 异步实现方式 | asyncio `Future` + `loop.call_soon_threadsafe`；`max_clients` 落到 `asyncio.Semaphore`；**没有**自带事件循环，底层与同步共用同一个网络线程 | `sessions.py` 的 `AsyncSession`、`_AsyncState` |
| 底层 IO | Chromium `MessagePumpLibevent`（epoll）+ 全局 `ThreadPoolInstance` + 单条 `network_thread_`（`MiniCronetNet`） | `core/source/engine.cc:253-276` |
| 连接管理 | **每个 Engine 一整个 `URLRequestContext`**：独立 socket 池、H2/H3 池、TLS session cache、DNS cache、内存 HttpCache。Session 默认 `max_engines=20` 且 LRU 淘汰。keep-alive 由 Chromium socket 池自己维持，facade 的 `upkeep()` 是 no-op | `engine.py:DEFAULT_MAX_ENGINES`、`sessions.py` 的 `upkeep` |
| 依赖 | Chromium `58bcc148…`（156.0.8078.31）、BoringSSL、QUICHE、PyO3 0.30.1 | `CHROMIUM_REVISION`、`docs/PROJECT_STATUS.md` |

这一节决定了后面的每一个测试选择。两条最重要的推论：

1. **吞吐上限不由「客户端并发数」决定，而由单个网络线程 + Engine 数量决定。**
   同一 Engine 上 N 个并发请求全部排队在一条 IO 线程上；要更多并行度只能开更多
   Engine（多线程共享 Session 时靠不同的 per-request 配置命中不同 slot）。
2. **同步与异步不是两套实现**，只是同一栈上的两种等待方式。因此两者的数字必须能
   互相解释；如果异步突然慢 20 倍，那是驱动方式的问题，不是「异步实现慢」。

---

## 1. 测试矩阵

矩阵是**梯度**，不是清单：单点跑「高并发」无法区分「客户端饱和」和「fixture 饱和」。

### 1.1 请求形态（`tools/load-matrix.py --shapes`）

| 形态 | URL | 它测的是什么 |
| --- | --- | --- |
| `small-1k` | `/small?size=1024` | 每请求固定开销：引擎查表、头解析、响应包装 |
| `body-64k` | `/small?size=65536` | 单次 socket 读；隔离 body 拷贝成本 |
| `chunked-4m` | `/chunked?chunks=64&size=65536` | 分块重组 + Rust body 队列背压 |
| `delay-10ms` | `/delay?ms=10` | 延迟主导：低并发测 fixture 定时器，高并发测「能否同时挂住 N 个事务」 |
| `status-500` | `/status?code=500` | 错误构造路径（无 body） |

流式（`stream=True` + `iter_content`）单独在 §4 的 H6 里测，因为它改变的是消费者
行为而不是服务端行为。

### 1.2 并发梯度

`--ladder 1,8,32,64`（`1,4,16,32,64,128` 是完整梯度）。每格请求数默认
`max(64, 8*concurrency)`，保证高并发格有足够样本算 p99（p99 需要至少 100 个样本才
不是插值出来的）。

同步用 `ThreadPoolExecutor`，异步用 `AsyncSession(max_clients=N)`——**驱动库自己的
限流器**，而不是在 harness 侧再套一层，否则测的是 harness。

### 1.3 payload / 超时 / 错误注入

| 维度 | 取值 | 为什么 |
| --- | --- | --- |
| payload | 1 KiB / 64 KiB / 4 MiB（分块与不分块各一） | 跨越 64 KiB 会跨过 socket 读边界 |
| 超时 | 无 / 10 s（正常形态）；0.05 s（故障形态） | 0.05 s 用来把「超时路径」变成主路径 |
| 故障 | `stall`（收下请求不回）、`reset`（SO_LINGER 0 发 RST）、`truncate`（Content-Length 撒谎）、`refused`（拒绝端口）、`status-503`、`redirect-loop`（50 跳） | 每种都要在**线路上**发生，见 §2 |

### 1.4 一条必须遵守的纪律

**每个并发请求用不同 URL**（`&n=i` 去重）。Chromium 的 HttpCache 会把同 key 的事务
串行化，所以打同一个 URL 测到的是「缓存串行化」而不是并发度。
`--single-url` 保留了这个串行化形态，专门用来对照。

---

## 2. 工具选型：为什么不是 wrk / vegeta / JMeter

**被测对象是客户端。** wrk、vegeta、JMeter、ab、siege 都是**服务端**压测器：它们
产生负载打向一个服务器。这里要压的是客户端本身，外部压测器无法驱动它——最多只能
给「服务端」测出一个上限，然后这个上限会和客户端上限混在一起，无法归因。

所以选**自研 in-process harness + 独立 fixture**，理由有三条：

1. **故障必须发生在协议层。** `BaseHTTPRequestHandler` 表达不了「Content-Length 写
   两倍但只发一半」或「用 RST 而不是 FIN 关闭」。在 Python 对象层模拟的故障，测出来
   的是客户端对着一个谎话的反应，不是它对真实网络的反应。因此 fixture 是手写的
   socket 服务器（`perf_harness._Handler`），逐字节写响应。
2. **必须有对照组。** 本机 `http.client` 直接连同一个 fixture，得到「不含被测库的
   天花板」。没有这个数，任何平台期都不能归因（`docs/LESSONS.md` 第 19 条：公网服务
   限流曾被误判为并发缺陷）。实测对照（1 KiB，`/small?size=1024`）：

   | 并发 | http.client 对照组 | 本库 sync | 本库 async |
   | --- | --- | --- | --- |
   | 1 | 2733 req/s | 351 | 303 |
   | 8 | 1020 req/s | 585 | 702 |
   | 32 | 1208 req/s | 322 | 635 |
   | 64 | 1090 req/s | 449 | 640 |

   对照组始终在 1000–2700 req/s，说明 **fixture 不是瓶颈**；本库的 300–700 req/s
   是客户端栈的真实成本，不是被 fixture 压住的结果。
3. **必须能在进程内采样。** RSS、fd 种类、线程数、CPU 都在被测进程里读，外部压测器
   看不到这些。

**什么时候仍然用外部工具**：验证服务端契约、或者验证「客户端在真实网络路径上的
行为」。那时用 `vegeta`/`wrk` 打目标服务，用本库做客户端，两者分开报告。

---

## 3. 指标与采集方法

全部由 `perf_harness.Sampler` 在**后台线程按 50 ms 采样**，而不是跑前跑后各读一次：
一个「峰值时才泄漏、结束时已经关掉」的描述符问题，端点测量看不见。

| 指标 | 采集方式 | 判读要点 |
| --- | --- | --- |
| QPS | `requests / wall` | 必须与对照组同格比较，否则是绝对数无意义 |
| 延迟 p50/p90/p99/p999 | 最近秩百分位（不插值） | 100 个样本的 p99 就是第 99 个真实样本 |
| **queue_ms（排队）与 service_ms（服务）** | 同步：提交时刻→拿到 worker；异步：`Semaphore` 准入前后各打一次点 | 见下方「一个真实的测量陷阱」 |
| CPU | `/proc/PID/stat` 的 utime+stime，换算成「用了几个核」 | 单网络线程的栈通常停在 1–2 核，见 §4 H3 |
| RSS | `/proc/PID/status` 的 `VmRSS`，取**峰值** | 只看末值会把中间峰值漏掉 |
| fd 总数 | `/proc/PID/fd` 计数 | 与「种类」一起看 |
| **fd 种类** | `readlink` 每个 fd，归类为 socket / dev-shm / memfd / anon-inode / eventpoll / eventfd | socket 增长=连接池；dev-shm/memfd=共享缓冲；anon-inode=定时器/eventfd |
| 线程数 | `/proc/PID/status` 的 `Threads` | 每请求新建线程会线性增长 |
| 每线程状态与 wchan | `/proc/PID/task/TID/{stat,wchan}` | `futex` 平 CPU = 停锁；`ep_poll` = IO 线程空转 |
| GC | Python：`gc.get_count()`/`gc.get_stats()`；分配用 `tracemalloc` | 本项目无 GC 压力（见 §4 H8），但**GC 是泄漏的掩盖者**，见 §5 |
| goroutine | 不适用（非 Go） | — |

### 一个真实的测量陷阱（已修，写进工具里）

第一版异步驱动在 `asyncio.gather` 里从**协程启动**开始计时，于是 gate=1、48 个请求
时报告 p50=98.8 ms，而同一请求的真实服务时间是 2.3 ms——测到的是信号量排队时间。
修复方式是把计时点移到**准入之后**，并把排队时间单独报告：

```
small-1k async c=1  qps=303  p50=2.797  p99=7.501  queue_p50=119.067
```

验证：`tools/prof-attr.py pyhot` 里 `session.get` 的 tottime 与 service p50 应当一致；
若不一致，说明计时点还在队列里。

---

## 4. 瓶颈假设清单与验证手段（含实测结论）

每条假设都给出**验证命令**和**本次实测结果**。结果为「不成立」的同样有价值：它把
优化预算从错误的方向上拿回来。

### H1 客户端栈的每请求固定开销在 facade（Python 层）

- 验证：`tools/prof-attr.py pyhot --concurrency 8 --requests 160`
- 实测：160 请求 / 2.196 s（含 fixture 线程），facade 侧最热的是
  `isinstance`(14471 次)、`dict.get`(12009 次)、`urlsplit`(480 次)、
  `_prepare_call`(0.114 s cumtime)。**单请求约 2.4 ms，其中 Python 侧可见部分
  远小于 1 ms**，其余时间在 `start_stream`/`await_response` 的 C 调用里。
- 原生栈（`tools/prof-attr.py stacks`，gdb 全线程 bt，sync c=4）把它钉死：

  ```
  6  __libc_recv
  5  futex_wait
  5  __GI___lll_lock_wait
  5  PyEval_RestoreThread
  4  ___pthread_mutex_lock
  3  <pyo3::marker::Python>::detach::<…PyResponse>
  3  <chrome_client_native::PyRequest>::__pymethod_start_stream__
  2  epoll_wait
  ```

  `start_stream` 的 `py.detach` 之后就是 `__libc_recv`：**每个请求的绝大部分墙钟
  时间在原生 recv 上**，Python 帧只在 detach/attach 的边界上出现。
- 结论：**不成立**（facade 不是主瓶颈）。继续优化 Python 层的收益上限是几十微秒。
- 但发现一个可测的子项：`trust_env` 每请求调用 `get_netrc_auth`，其中
  `os.path.expanduser` 每次触发 `getpwuid`（0.055 ms/请求）。实测
  `trust_env=True` 2.01 ms vs `False` 1.97 ms——**占 2%，不值得改**，
  但记在这里，因为它在容器里（无 passwd 条目）会变成 syscall 风暴。

### H2 单网络线程（`MiniCronetNet`）是吞吐天花板

- 验证：`tools/prof-attr.py threads --concurrency 8 --requests 120`，看
  `MiniCronetNet` 的 state/wchan 与 CPU ticks 增量；再看矩阵里 CPU 核数
- 实测：`MiniCronetNet` 全程 `ep_poll`，CPU ticks 增量 13/100 个 tick；整进程
  峰值 1.9 核。**网络线程没有饱和**。
- 结论：**部分成立**。饱和点不在 IO 线程，而在「每请求的 C++/Rust 往返 + Python
  等待唤醒」这条链上（见 H3、H4）。

### H3 锁竞争（Rust `Condvar`/`Mutex`）

- 验证：`threads` 子命令里 Python 线程若长时间 `futex_do_wait` 且 CPU 平，即为
  停锁；再用 `strace -f -c -e trace=futex` 看 futex 次数与 `read` 次数的比例
- 实测（`threads` 子命令，sync c=8）：Python 工作线程 24 条全部停在
  `futex_do_wait`，`MiniCronetNet` 停在 `ep_poll`，CPU ticks 增量个位数。
- 实测（`syscalls` 子命令，`strace -f -c`，sync c=8 × 64 请求，全进程合计）：

  | syscall | 次数 | 占 syscall 时间 |
  | --- | --- | --- |
  | `futex` | 6812（1302 次 EAGAIN 重试） | 68.4% |
  | `recvfrom` | 685（610 次 EAGAIN） | 21.7% |
  | `poll` | 8 | 5.6% |
  | `epoll_wait` | 509 | 1.6% |
  | `read` / `sendto` | 700 / 132 | 0.5% / 0.2% |

- 判读：`futex` 次数 ≈ 10× `epoll_wait`，但**这不是锁争用**。判据是「谁在等、
  谁在跑」：等待方（Python 工作线程）在 `futex`，被等待方（`MiniCronetNet`）在
  `ep_poll` 且 CPU 低。争用的形态相反——等待方和被等待方都在 `futex`，且 CPU 打满。
- 结论：**不成立**（是条件变量等待，不是互斥锁争用）。真正的成本是**每次事件唤醒
  都要跨 Rust→Python 一次**：`futex` 占 68% 的 syscall 时间，与 §8 结论 1
  「每请求往返开销」一致。

### H4 同步模式的「线程数 = 并发数」带来调度开销

- 验证：矩阵里 `threads_peak` 与 QPS 的关系
- 实测：sync c=1→8：线程 13→26，QPS 351→585（+67%）；c=32→64：线程 50→49，
  QPS 322→449。**线程数不是线性增长的**，因为 `ThreadPoolExecutor` 复用；
  且 QPS 在 c=32 反而下降（322 < 585）——这是**同一 Engine 的排队**，不是线程开销。
- 结论：**不成立**；真正的现象是「同一 Engine 上并发超过某点后 p99 恶化」，
  见 H5。

### H5 同一 Engine 上的并发会排队（HttpCache / socket pool 串行化）

- 验证：`--single-url` 对照 + `Session.stats` 的 `builds`/`hits`
- 实测：每个请求不同 URL 时 c=8 达到 585 req/s；c=32 掉到 322 且 p99 从 25 ms
  升到 60 ms。加并发反而更慢，是**同一 Engine 内部的串行化**在起作用。
- 结论：**成立**。缓解手段是增加 Engine 数（不同 per-request 配置命中不同 slot，
  上限 `max_engines`），而不是加线程。
- 注意反向陷阱（`docs/LESSONS.md` 29）：**每次请求换配置**会让每个请求重建一个
  Chromium 上下文。实测 `config-rotation`（`max_engines=1` + 交替 `verify`）：
  40 个请求产生 41 次 build、40 次 eviction。

### H6 大 body（4 MiB）的成本在分块重组

- 验证：同一 4 MiB 用三种方式发送/消费，并对比 `cache=True/False`
- 实测（顺序，同一 4 MiB，五种发送/消费方式；p50 of 5）：

  | 形态 | cache=True | cache=False |
  | --- | --- | --- |
  | Content-Length 4 MiB（一次发完） | 75.8 ms | 44.8 ms |
  | chunked 64 × 64 KiB | 82.8 ms | 47.2 ms |
  | chunk 大小 4 KiB / 16 KiB / 64 KiB / 256 KiB | — | 49.1 / 37.2 / 44.2 / 41.2 ms |
  | `iter_content` 消费块 4 KiB / 64 KiB / 1 MiB | — | 47.2 / 37.6 / 40.9 ms |
  | 并发 16 × 4 MiB chunked（总耗时） | 907 ms | 433 ms |

- 结论：**分块重组不是瓶颈**（同 cache 设置下只比 Content-Length 贵 9%；chunk 从
  4 KiB 换到 256 KiB 只差 8 ms）；**内存 HttpCache 才是**——同一个 body，开缓存贵
  69–109%（并发 16 时 907 ms vs 433 ms）。缓存对「同一 body 反复下载」是纯亏损：
  需要离线复用就保留，需要吞吐就 `cache=False`。
- 验证：`Session(cache=False)` 后重跑 `chunked-4m` 格，p50 应降到一半。

### H7 故障路径会挂住或泄漏描述符

- 验证：`tools/load-matrix.py` 的 `faults` 段（每故障 5 次，带 deadline，
  记录 `fd_before/after` 与结果分类）
- 实测：

  | 故障 | 结果 | fd 增量* | p50 |
  | --- | --- | --- | --- |
  | stall（不回包） | `Timeout` ×5 | 0 | 10010 ms（= deadline） |
  | reset（RST） | `ConnectionError` ×5 | 0 | 1.0 ms |
  | 截断 body | `IncompleteRead` ×5 | 0 | 1.1 ms |
  | 拒绝端口 | `ConnectionError` ×5（ERR_CONNECTION_REFUSED） | 0 | 0.7 ms |
  | 503 | `HTTP 503` ×5 | 0 | 0.8 ms |
  | 重定向 50 跳 | `TooManyRedirects` ×5 | 0 | 5.9 ms |

- 结论：**全部按 deadline 终止，没有挂起，没有描述符泄漏**。
  `*` fd 增量来自独立的 client 进程探针（fixture 在另一进程），并在测基线前
  先预热一次正常 Session：预热会一次性建立进程级 Core 网络线程的 eventpoll /
  eventfd / socket，之后六类故障的 fd 均回到同一基线（`11 -> 11`）。
  `load-matrix.py` 在同一进程内跑 fixture 与 client，fixture 的 accept socket 会
  计入该进程，所以它的 `stall` fd 增量（本次 +2）不能当作客户端泄漏。
- 2026-12-04 修正：旧表用 `http://127.0.0.1:1/` 做“拒绝端口”，Chromium 在
  URL 层就返回 `InvalidURL: ERR_UNSAFE_PORT`，根本没有走到 TCP connect；现在改用
  `http://127.0.0.1:65000/`，结果才是真正的 `ConnectionError:
  ERR_CONNECTION_REFUSED`。`tools/load-matrix.py` 同步修正。

### H8 GC 是吞吐瓶颈

- 验证：`gc.get_stats()` + 矩阵里 RSS 的锯齿
- 实测：Python 侧每请求分配很小，整进程 RSS 在 `sync-get` 200 请求内 +0.03 KiB/请求
  （= 噪声）。**但 GC 是泄漏的掩盖者**——见 §5。

---

## 5. 内存泄漏的排查路径

### 5.1 通用路径（先分清「泄漏」与「缓存」）

1. **先要一条曲线，不是一个点。** 跑 5–8 批，每批等量请求，每批后记录
   RSS / fd 总数 / fd 种类 / 线程数。
2. **用后半程斜率判定。** 缓存会收敛（前几批涨、之后平），泄漏不会（一直涨）。
   `tools/leak-hunt.py` 同时报告全程斜率和后半程斜率，判据只看后半程。
3. **要求复现。** 单条序列的正斜率可能只是一次抖动：实测 `async-gather` 一次报
   `grows:fd`，下一次是 `9,9,9,9,9,9,9,9,9`。所以 `--repeat 2`，只有全部运行
   一致才算增长。
4. **末点尖峰不是泄漏。** 采样点正好落在「socket 还没关完」的瞬间，会让最后一点
   抬高一档：实测 `async-gather` 出现 `9,9,9,9,9,9,15`，最小二乘读成
   0.09 fd/请求并判定为泄漏。处理办法是**对相邻两点取最小值**再拟合——泄漏会抬高
   地板，单点尖峰不会。这条改动之后同一形态三次运行都是 `flat`，而人为恢复缺陷
   仍然被判定为 `fd/req=1.0, rss/req=522 KiB`（变异测试见 §5.3）。
5. **按 fd 种类归因。** 「多了 8 个 fd」不是结论；「多了 8 个 socket」才指向连接池，
   「多了 8 个 dev-shm」指向共享内存缓冲。
6. **分路径测。** 泄漏是**按路径**的。测试套件里测到的那条正好是唯一干净的那条，
   是最坏情况。`leak-hunt` 覆盖 11 条：`sync-get`、`sync-stream`、
   `sync-abandon`、`sync-error`、`sync-timeout`、`async-gather`、
   `async-abandon`、`session-churn`、`churn-nogc`、`config-rotation`、
   `discard-cookies`。
7. **把 GC 关掉再测一次。** 这是本次找到真凶的关键一步：引用环会被循环回收器
   周期性收掉，于是曲线呈锯齿、斜率接近 0，看起来「平」。`gc.disable()` 之后
   同一个循环变成一条直线。
8. **抓引用链。** `gc.get_objects()` 找到目标对象，`gc.get_referrers()` 逐层向上，
   直到看到一个属于 session/cache 的容器。
9. **最小复现。** `tools/leak-hunt.py --repro <shape>` 直接生成一个自包含脚本
   （自带服务器、自带 fd 种类打印），脱离 harness 也能跑。

### 5.2 本次定位到的两个缺陷（已修）

两个缺陷叠在同一个用户可见症状上：**反复 `Session() → get() → close()` 会让
描述符和 Chromium 上下文持续增长**。

#### 缺陷 A：`_SessionJarSink` 强引用 session，构成引用环

```
Session ──cookies──▶ RequestsCookieJar ──_sink──▶ _SessionJarSink ──_session──▶ Session
```

处于环中的对象**引用计数永远不为 0**。`Session` 自己没有 `__del__`
（`Session.__del__ is None`，已实测），它的资源是**属性**：`_engines`（EngineCache）
→ `EngineSlot` → `PyEngine` → Chromium `URLRequestContext` → socket 池。引用计数
不归零，这条链就一直被持有，socket 也就一直开着，直到循环回收器访问到那一代。

实测（`gc.disable()`，200 次 create/request/close）：

```
sockets at start=2  gc disabled
after 200 sessions with gc DISABLED: sockets=403 (+401)
after gc.collect(): sockets=3
```

修复：`_SessionJarSink` 用 `weakref.ref` 持有 session，并新增 `_owner()` 解析
（session 已被回收时抛 `SessionClosed`，与 `BaseSession._ensure_open` 的语义一致）。

#### 缺陷 B：`close()` 没有释放 `_seeded_slots` 里的强引用

`close()` 清空了 `EngineCache`，但 `_seeded_slots`（记录「哪些 slot 已经用 jar 播种
过」的 set）是对同一批 `EngineSlot` 对象的**第二份强引用**，而它只在**出现一个尚未播种的
slot**时（`_seed_store_from_jar` 的未命中分支）才被 `_prune_seeded_slots` 修剪。

实测（`gc.disable()`，60 次循环）：

```
unpatched : sockets +121  engines +60
patched   : sockets +0    engines +0
```

修复：`close()` 里 `self._seeded_slots.clear()`。语义安全：session 关闭后不会再
发请求，播种记录没有读者。

#### 修复前后对照（`tools/leak-hunt.py`）

| 形态 | 修复前 | 修复后 |
| --- | --- | --- |
| `churn-nogc`（GC 关闭，20/批×6 批） | fd **+1.0/请求**，RSS **+522 KiB/请求** | fd 0.0，RSS 0.2 KiB（后半程） |
| `session-churn`（GC 开启） | 靠 GC 掩盖，看似平 | 平，且不依赖 GC |
| `sync-get`/`sync-stream`/`sync-abandon` | 平 | 平 |
| `async-gather`/`async-abandon` | 平 | 平 |
| `config-rotation` | 平 | 平 |
| `discard-cookies` | 平 | 平 |

**为什么原来的门禁没抓到**：`tools/leak-probe.py` 只比较两批等量请求的差值，而
GC 会在两批之间把环收掉；`test_async_requests_do_not_leak` 只覆盖异步回调一条
路径。两条门禁都是对的，但它们都没有关掉 GC，也没有覆盖「反复创建/关闭 session」。

### 5.3 回归测试（含变异验证）

`bindings/python/tests/test_resource_release.py` 三条（该文件现在 7 条，本条只列与本节改动对应的三处）：

| 测试 | 断言 | 变异后 |
| --- | --- | --- |
| `test_close_empties_the_seeded_slot_set` | close 后 `len(_seeded_slots)==0` | 去掉 clear → `AssertionError: 1 != 0` |
| `test_a_closed_session_is_collectable_without_the_cyclic_collector` | `weakref` 在 `del` 后为 None | 恢复强引用 → `AssertionError: <Session …> is not None` |
| `test_churn_with_the_collector_disabled_does_not_grow` | 60 次循环 fd 增长 ≤ 8 | 同上两处变异 → 失败 |

AGENTS.md 第 6 节要求「没做变异测试的检查不算检查」，三条都做了。

---

## 5.4 Client / AsyncClient：别名不是免检的理由

```python
Client = Session           # sessions.py:3127
AsyncClient = AsyncSession # sessions.py:3128
```

两个名字是**同一个对象**（`cc.Client is cc.Session` 为 `True`），所以「别名和类会不会
行为不一致」这个问题在定义层面不存在。但**通过别名调用的那些功能**仍然可能错，而最初的
泄漏测试只用了 `Session`/`AsyncSession`，别名一条都没跑。补测后又找到两处真实缺陷
（记作第三、第四处，前两处在 §5.2）。

### 补测覆盖（16 条，`tests/test_client_alias.py`）

| 组 | 覆盖 |
| --- | --- |
| 同一性 | `Client is Session`、`AsyncClient is AsyncSession` |
| 生命周期 | `with`/`async with` 退出后 `_closed`；`close()` 幂等；关闭后 `get()` 抛 `SessionClosed`；关闭后**在飞的流仍能读完** |
| 并发 | 8 线程共享一个 `Client`（0 错误）；`close()` 与并发流量竞态（无线程挂起）；`max_clients` 在**服务端**观测到的峰值 |
| 异步 | 事件循环复用（两次 `asyncio.run`）；`cancel()` 后会话仍可用；`aiter_content`/`aiter_lines`；`async with` 中关闭 |
| 资源 | `Client`/`AsyncClient` 各 40 次 create/get/close（GC 关闭）后 engines/fd 不增长 |
| 协议面 | 9 个 verb、body/json/params/headers、重定向链与逐跳 cookie、`iter_lines`、`response.json()`、hooks、`max_response_bytes` |
| 类型存根 | `Session` 拒绝 `max_clients`；`AsyncSession`/`async_session()` 接受；`SessionOptions` 不再列 `max_clients` |

### 第三处缺陷：每个重定向跳共享同一个 `PreparedRequest`

`Response.history` 在 requests 里是「每次跳转的响应 + 产生它的请求」，调用者据此判断
哪一跳设了哪个 cookie。原实现把调用者的 `prepared` 直接赋给每一跳：

```
hops=3
  final.req.url  = /redirect?n=3
  hist[0].req.url = /redirect?n=3
  hist[1].req.url = /redirect?n=3     <-- 错：这一跳实际请求的是 n=2
  hist[2].req.url = /redirect?n=3     <-- 错：n=1
```

修复：每跳 `hop.request` 用上一跳的 `copy()` 并把 `Location` 应用上去（`sessions.py`
的 `_finalize`）。修复后逐跳 URL 正确：

```
hist[0].req.url = /redirect-cookie?n=3
hist[1].req.url = /redirect-cookie?n=2
hist[2].req.url = /redirect-cookie?n=1
```

**为什么只跑一跳的测试抓不到**：一跳时「共享的请求」和「本跳的请求」URL 相同，
断言恒真。回归测试因此用 **两跳**；变异测试确认——把 `hop.request` 改回共享，
`test_history_requests_differ_per_hop` 立刻失败。

### 第四处缺陷：类型存根宣称 `Session` 接受 `max_clients`

`SessionOptions`（`Session` 与 `AsyncSession` 共用的 TypedDict）列了 `max_clients`，
但只有 `AsyncSession` 有这个参数：

```
Session(max_clients=4)            -> TypeError: BaseSession.__init__() got an
                                     unexpected keyword argument 'max_clients'
chrome_client.session(max_clients=4) -> 同样的 TypeError
```

按 AGENTS.md §7「文档里的可验证事实必须与代码一致」和 §8「无法实现的选项必须抛错」，
这是存根说谎而不是运行期缺陷，所以修的是存根与生成器：

- `_types.pyi` 的 `SessionOptions` 删掉 `max_clients`，并在 docstring 写明它为什么不在；
- `tools/expand-verb-signatures.py` 里 `async_session` 的签名原来只由
  `BaseSession.__init__` 推导，于是**也漏了** `max_clients`；现在给它显式补上这一项，
  并注明理由。`--check` 仍然通过（幂等）。

### 一个**曾经被我判错**的文档说法（结论：文档成立，措辞已收紧）

第一轮我用 `/concurrency?ms=200` 测「`stream=True` 是否逃出 `max_clients` 的门」，
服务端观测峰值是 1，于是判定 `COMPATIBILITY_BOUNDARY.md` 写错了。**那个测法本身是错的**：
该端点是先 sleep 再发 header，客户端在 header 到达前一直卡在门里，当然看不到 body 阶段的
并发。

换成「立刻发 header、然后慢速滴 body」的 `/slowbody`，并让服务端计数器覆盖
**整个响应**（header + body），用服务端峰值作判据：

| 场景（`max_clients=1`，两个 0.4 s body） | 服务端峰值 | 墙钟 |
| --- | --- | --- |
| `stream=False` | 1 | 0.78 s |
| `stream=True` + 完整消费 body | **2** | 0.39 s |

所以原文的**结论成立**：请求在 header 处返回并把门释放，body 的后续读取在门外。
但原文措辞把「请求」与「body 读取」混成一句，读起来像「流式请求不受限」，而且没有说
清楚两种模式的分界点。已在 `docs/COMPATIBILITY_BOUNDARY.md` 改成按模式分开陈述：

- 门在**准入**时获取、在 facade **停止等待该请求**时释放；
- `stream=False`：等到整个响应到齐才释放 → 端到端受限；
- `stream=True`：header 到齐即释放 → 只有 header 阶段受限。

同时对齐了三处载体（AGENTS.md §6 的「扩展扫描范围」）：

| 载体 | 改动 |
| --- | --- |
| `docs/COMPATIBILITY_BOUNDARY.md` | 按模式分开陈述 + 给出测法与门禁文件 |
| `README.md` / `README.en.md` | 「限制同时在途的请求数」→「限制**同时被准入的请求数**」，并说明两种模式的分界 |
| `bindings/python36/README.md` | 逐字节镜像 `README.md`（门禁要求） |

### 这条结论现在有门禁

新增 `bindings/python/tests/test_max_clients_gate.py`（4 条），服务端计数器覆盖整个响应：

| 测试 | 断言 | 变异后 |
| --- | --- | --- |
| `test_session_does_not_accept_max_clients` | `Session(max_clients=…)` 抛 `TypeError` | — |
| `test_buffered_requests_are_bounded_end_to_end` | 峰值 = 1 | 去掉 `gate.acquire()` → `AssertionError: 2 != 1` |
| `test_streaming_requests_are_bounded_only_up_to_the_headers` | 峰值 = 2 | 让流式也等整个 body → `AssertionError: two streaming requests deadlocked…` |
| `test_streaming_is_not_slower_than_serialised` | 墙钟 < 串行化 × 0.75 | 同上 |

**写这条测试时踩到的两个坑，都记在代码里**：

1. **计数器必须覆盖整个响应。** 只数 header 之前的阶段，任何模式都报 1，等于什么都没证
   ——这正是这条说法长期没人验证的原因。
2. **两次测量之间必须等 fixture 排空。** 上一格的流式响应还在 handler 里 sleep，
   它的计数会漏进下一格：实测让一个正确的峰值 1 被报成 3。
3. 断言「不串行化」时要给 `asyncio.wait_for` 加上限：门被错误地覆盖到 body 阶段时，
   gather 会**永久阻塞**，测试表现为 CI 挂住而不是失败。

### 5.6 慢消费者：1 MiB 上限是否真的让 Core 停止读取

`crates/minicronet` 在 `body_bytes` 达到 `BODY_BUFFER_LIMIT`（1 MiB）时向 Core 返回
`MN_READ_PAUSE`（`request.rs:897`），Core 收到后 `PauseRead()`，消费者取走数据时再
`mn_request_resume_read`。**枚举返回正确不等于连接被停住**：一个只返回枚举、却继续
把连接读干的实现，会让内存在消费者停住时照常增长，而单测看不出来——它只观察返回值。

`tools/slow-consumer-probe.py` 测量后果而不是返回值。服务端全速写 100 MiB，客户端
读完指定量后停住 5 秒，期间同时采样 RSS 与服务端已写入字节数。三个臂只差消费者行为：

| 臂 | 消费者 | 停住期间服务端推进 | 后半程推进 | RSS 变化 |
| --- | --- | --- | --- | --- |
| `park-1MiB` | 读 1 MiB 后停 | **0.875 MiB** | 0.000 MiB | +2.00 MiB |
| `drain-fast` | 立即读完全部 | 0.000 MiB | 0.000 MiB | -0.00 MiB |
| `park-late` | 读 40 MiB 后停 | **0.875 MiB** | 0.000 MiB | +0.75 MiB |

0.875 MiB 是内核 socket 缓冲区在 TCP 背压形成前吸收的量；「后半程推进」是 0，
因为这点吸收在停住的前一半就完成了。`park-late` 同样只有 0.875 MiB 余量，说明这个
上限是**队列深度**，跟着消费者走，不是流里的某个绝对位置。

**变异测试**：把 `request.rs:905` 的 `MN_READ_PAUSE` 改成 `MN_READ_CONTINUE`（枚举
仍按上限计算，只是不再让 Core 停读），重新构建后同一探针输出：

| 臂 | 停住期间服务端推进 | RSS 变化 |
| --- | --- | --- |
| `park-1MiB` | **96.562 MiB** | **+98.11 MiB** |
| `park-late` | **57.625 MiB** | **+52.72 MiB** |

探针退出码 1。两个数量级差 100 倍以上，说明这条测量确实在测「Core 有没有停读」，
而不是碰巧通过。恢复后重新构建，三条断言回到 True。

这也解释了为什么 README 原先写的「超限由 ABI v8 暂停读取」需要更正：机制成立，
但暂停判定在 Rust 层（`BODY_BUFFER_LIMIT`），ABI 只提供 `MN_READ_PAUSE` 这个返回值
与 `mn_request_resume_read` 这个函数，版本号也已是 v11。

```bash
LD_LIBRARY_PATH=core/binaries/linux-x86_64 \
  PYTHONPATH=bindings/python python3 tools/slow-consumer-probe.py
```

### 5.7 `max_active_streams` 在 HTTP/2 复用下的对照

HTTP/1.1 的 128 连接实验只能证明每连接一条 body 的预算；HTTP/2 把 128 个请求复用到
一条 TLS 连接，`max_clients` 仍然在响应头处释放，body 阶段的峰值可以远高于它。临时
Node `http2` 源站（TLS/ALPN=h2，单连接，`connections_peak=1`；每响应 640 KiB =
10×64 KiB、40 ms/块；客户端每块消费后睡 5 ms）测得：

| 配置 | 服务端 body 峰值 | 客户端 RSS | 墙钟 |
| --- | ---: | ---: | ---: |
| `max_clients=32`，无 active gate | 98–101 | 约 114–116 MiB | 1.02–1.10 s |
| 同上 + `max_active_streams=16` | 16 | 约 54 MiB | 3.28 s |
| 同上 + `max_active_streams=32` | 32 | 约 66 MiB | 1.67 s |

三次运行的 128/128 body 均完整；HTTP/2 无 gate 的峰值被 Chromium 单连接并发流上限
截在约 100，而不是 128。与 HTTP/1.1 的 128 连接实验（无 gate 峰值 128、约 120 MiB、
0.711 s；gate16 峰值 16、约 54 MiB、3.282 s）相比，active gate 的效果一致，且
`max_active_streams=32` 是这次测量里的折中点：相对无 gate 少约 50 MiB RSS，墙钟只从
约 1.06 s 增至 1.67 s；16 则把峰值压到 16，墙钟约 3.28 s。这仍是 **per-session**
预算，且不等同于提交侧队列；`max_clients` 的 header-only 语义在 h2 下没有改变。

该实验使用临时 Node 源站，未纳入仓库工具；TLS 证书只用于本机，服务端统计的是
「已开始写 body 到写完 body」的流数。

### 5.8 调用方有界队列：wait 与 reject

库内没有 `max_pending`；有界提交由调用方固定 worker + `asyncio.Queue(maxsize=N)`
完成。用 16 个 worker、queue 32、`max_active_streams=16`，仍是 128 个 640 KiB 慢流：

| 策略 | 提交/完成 | 拒绝 | 活跃峰值 | 队列峰值 | 排队 p50/p95 | 网络 p50/p95 | 墙钟 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| wait | 128 / 128 | 0 | 16 | 32 | 0.82 / 0.84 s | 0.41 / 0.41 s | 3.28 s |
| reject | 32 / 32 | 96 | 16 | 32 | 0.015 / 0.40 s | 0.38 / 0.42 s | 0.81 s |

`reject` 的 96 是队列满的显式拒绝（`QueueFull`），不是网络错误；`wait` 则让提交方
在 `queue.put()` 处等待。两组的服务端 body 峰值都不超过 16，128/128（wait）或
32/32（reject）body 均完整。排队时间与网络时间分开记录：wait 的中位排队约 0.82 s，
而单请求网络阶段约 0.41 s，不能把墙钟全部归因于网络。

`bindings/python/tests/test_stream_queue_contract.py` 锁住 wait/reject、排队中取消、
以及两批之后仍能继续；它不是库内队列，也不改变公开 API。

### 5.9 非流式大响应的总并发内存基线（2026-12-04）

`max_response_bytes` 是每条响应的上限，不是进程或并发的总内存上限。用
`tools/memory-baseline.py`（独立 server 进程 + 每轮独立 client 进程）测 8 MiB
响应、`max_response_bytes = 9 MiB`、`max_active_streams = 并发数`，每组 5 次取
中位数：

| 模式 | 并发 | RSS 增长 | RSS 峰值 | CPU / MiB | 请求 p99 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 非流式 | 4 | 68,024 KiB（66.4 MiB） | 93,984 KiB（91.8 MiB） | 7.1 ms | 161.6 ms |
| 非流式 | 8 | 124,864 KiB（121.9 MiB） | 150,828 KiB（147.3 MiB） | 6.6 ms | 418.2 ms |
| 流式 | 4 | 44,552 KiB（43.5 MiB） | 70,760 KiB（69.1 MiB） | 5.0 ms | 117.9 ms |
| 流式 | 8 | 70,252 KiB（68.6 MiB） | 96,216 KiB（94.0 MiB） | 4.8 ms | 326.9 ms |

4×8 MiB 的总 body 是 32 MiB，8×8 MiB 是 64 MiB，全部轮次 `ok=true`，校验和与
长度一致：单响应上限 9 MiB 没有、也不应该阻止总 body 达到 32/64 MiB。非流式的
RSS 增长约为 body 总量的 2.0–2.1 倍，流式约为 1.1–1.4 倍；这个数包含 Python
解释器、Chromium 共享库、分配器 arena 等基线，不是“净 body 占用”，只作为同一台
机器上的相对基线。它证明需要独立的总内存/并发预算，不能拿
`max_response_bytes` 代替。

`take_body_buffers=True` 的同矩阵 5 次中位数（非流式 4/8、流式 4/8）分别为
65,356/113,288/46,172/73,120 KiB 增长，91,360/139,120/72,264/99,204 KiB 峰值，
6.3/6.7/5.8/4.8 ms/MiB，147.1/473.2/133.2/341.5 ms p99。与关闭组相比，非流式
4 并发有小幅下降，8 并发和流式则互有胜负、落在噪声内；没有稳定的端到端收益。
该选项只减少 Core 侧复制，不能把 Python 峰值变成零拷贝，也不能替代总内存上限。

复现：

```bash
LD_LIBRARY_PATH=core/binaries/linux-x86_64 PYTHONPATH=bindings/python   python3 tools/memory-baseline.py --mode nonstream --concurrency 4 --runs 5
LD_LIBRARY_PATH=core/binaries/linux-x86_64 PYTHONPATH=bindings/python   python3 tools/memory-baseline.py --mode stream --concurrency 8 --runs 5 --take
```

### 5.10 PR1：代理轮转与 Cookie 并发（2026-12-04）

**代理轮转**（`test_proxy_rotation.py`，3 条）用 4 个本地 HTTP/1.1 代理和固定的
非 loopback 目标 `http://proxy-target.test/hello`，避免 Chromium 对 localhost 的
隐式 bypass；同时读 `session.stats` 和代理侧 accept 计数：

| 配置 | builds | hits | evictions | live | 代理连接 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 固定代理，`max_engines=1`，4 次串行 | 1 | 3 | 0 | 1 | 每个 1 |
| 4 代理轮转，`max_engines=1` | 4 | 0 | 3 | 1 | 每个 1 |
| 4 代理轮转，`max_engines=4`，两轮 | 4 | 4 | 0 | 4 | 每个 1，各 seen=2 |

第二行说明池容量不足时命中数不会掩盖重建；第三行说明稳定热点工作集同时保住了
Engine 和 TCP 连接。

**Cookie 并发**（`test_cookie_isolation.py`，2 条）用 `threading.Barrier(2)` 让两个
请求真正重叠：两个请求分别带 `cookies={"k":"A"}` / `{"k":"B"}` 和 session cookie
`keep=K`，各自只看到自己的 `k`，两边都保留 `keep=K`，结束后 session jar 只有
`keep`；两个 request-scoped 响应的 `Set-Cookie: scoped_A/B` 只进入
`response.cookies`，不进入 session jar。普通请求与 `discard_cookies=True` 并发时，
普通请求仍收到 `keep=K`，discard 请求收到空 Cookie，discard 响应的
`Set-Cookie: discarded=1` 不进入 session jar。

实现上，single-use engine 的响应不再无条件写穿 session jar：**已存在的名字**
仍允许响应更新/删除（`test_compat` 的 “server set cookie outranks the restore”
仍绿），**新名字**在吸收后按精确 triple 回滚，避免一次 request-scoped 覆盖给
后续请求留下新 cookie。回归总数因此从 721 增加到 727。

### 5.11 内部执行层的大规模回归（2026-12-04）

环境：Linux x86_64，2 vCPU，约 3.9 GiB 内存，无 swap；Python 3.12.11，Chrome
158；所有负载走 loopback HTTP/1.1，矩阵默认每个并发请求使用不同 URL。该机器的
绝对 QPS 不能和文档里 8 核机器的历史数字直接比较，本节只使用同机梯度、错误数、
fd/线程/RSS 斜率和 p99。

全量回归：`733 tests, OK (skipped=1)`，177.290 s。`test_session_defects` 的
描述符断言本次没有触发；解释器退出时仍会打印测试 fixture 的
`ResourceWarning: unclosed socket`，但独立 client 进程的故障探针没有看到对应的
持续 fd 增长。

**并发梯度**（`tools/load-matrix.py --ladder 1,8,32,64 --requests 64 --mode both`）：

| 形态 | c=8 sync / async | c=64 sync / async | c=128 sync / async* |
| --- | ---: | ---: | ---: |
| small-1k | 1,329 / 1,387 QPS | 1,258 / 1,367 QPS | 1,184 / 1,340 QPS |
| body-64k | 916 / 796 QPS | 808 / 810 QPS | 862 / 987 QPS |
| chunked-4m | 38.6 / 38.2 QPS | 39.5 / 38.7 QPS | 未跑（内存） |
| delay-10ms | 508 / 472 QPS | 456 / 434 QPS | 490 / 479 QPS |

`*` c=128 是单独的 `--ladder 128 --requests 256` 补跑，只测 small-1k、body-64k、
delay-10ms；因为 128 × 4 MiB 的 chunked 会把这台 3.9 GiB 机器的内存压力误判成
客户端问题。

- 40 个 c≤64 矩阵格和 6 个 c=128 补跑格全部 `errors={}`；fd 峰值分别不超过
  25/28，异步线程峰值 17，同步线程峰值 145（c=128 delay）。
- `chunked-4m` 从 c=1 到 c=64 的 QPS 基本平在 38–41，说明瓶颈是单网络线程上的
  4 MiB body 处理，不是并发数不足；p99 在 c=64 为 1.56 s（sync）/ 1.62 s
  （async），没有超时或错误。
- 对照组的 `http.client` 在 c=1/8/32/64 为 10,163 / 6,079 / 6,142 / 5,859 QPS，
  说明库的数字受 2 vCPU 和单网络线程共同约束；本轮结论只取梯度形状。

**故障清理**（6 类 × 5 次，deadline 10 s；client 独立进程）：

| 故障 | 结果 | client fd |
| --- | --- | ---: |
| stall | `Timeout` ×5 | +0 |
| reset | `ConnectionError` ×5 | +0 |
| truncate | `IncompleteRead` ×5 | +0 |
| refused（65000） | `ConnectionError` ×5 | +0 |
| 503 | `HTTP 503` ×5 | +0 |
| redirect-loop | `TooManyRedirects` ×5 | +0 |

预热一次正常 Session 后基线为 11 个 fd，六类故障结束后仍是 11；`stall` 的 p50
10,010 ms 就是 deadline。`load-matrix` 同进程跑 fixture 时会多出 fixture 侧
accept socket，不能拿它的 `fd+2` 当作客户端泄漏，原因和复现见 §4 H7。

**泄漏扫描**（`tools/leak-hunt.py --requests 20 --batches 6 --repeat 2`）：
13/13 个 shape 全部 `flat`，0 failures；覆盖 sync-get/stream/abandon/error/timeout、
async-gather/abandon、session/client/asyncclient churn、`churn-nogc`、
config-rotation 和 discard-cookies。每个 shape 两次重复的 late slope 都一致；
`sync-abandon` 的 late fd slope 为 0.025/request，属于该 shape 的噪声上界，不是
逐请求线性增长。

**总内存基线**（8 MiB × c，3 次中位数；独立 server/client 进程）：

| 模式 | c=4 增长 / 峰值 | c=8 增长 / 峰值 | c=16 增长 / 峰值 |
| --- | ---: | ---: | ---: |
| 非流式 | 66.8 / 92.2 MiB | 122.8 / 148.2 MiB | 159.6 / 185.0 MiB |
| 流式 | 43.8 / 69.2 MiB | 68.8 / 94.3 MiB | 95.6 / 120.9 MiB |

全部轮次 `ok=true`，长度和 SHA-256 校验一致。c=16 的非流式三次增长为
150.7/163.5/189.1 MiB，波动明显，所以只报中位数；总 body 为 128 MiB 时仍没有
OOM。流式增长约为 body 总量的 0.7–1.2 倍，非流式 c=4/8 约为 2 倍，继续说明
`max_response_bytes` 不是进程总内存预算。

**异步 loop lag 与背压**：

- `loop-lag-check --requests 512 --shape both --cache-mode no_store`：one-url /
  distinct 的 QPS 均约 144，loop lag p50 0.09 ms、p99 1.07/1.02 ms、max
  166.9/155.0 ms；`--requests 1024 --shape distinct` 的 max 354.4 ms、p99 1.0 ms。
  max 是 `gather` 提交阶段的同步前缀，不是持续循环阻塞；p99 仍接近 1 ms。
- `async-diag slow-consumer --chunks 256 --consumer-ms 5`：消费 16 MiB，RSS
  增长 +6,848 KiB 后在约 16.4 MiB 平台走平，1 MiB `STREAM_BUFFER_LIMIT` 生效。
- `async-diag tasks --requests 256`：任务数 `1 -> 1`，没有悬挂 task。取消 256 个
  stalled 请求时 fd 从 10 到 270，是对端未关闭造成的 FIN-WAIT-2/CLOSE-WAIT；
  对端应答后会回收，详见 `docs/ASYNC_CONCURRENCY.md` §4。

**混合 Cookie 压测**（临时 16 线程 × 30 轮，每驱动 480 请求；同步和异步各一遍）：
普通请求、`cookies={"k": tag}`、`discard_cookies=True`，以及两种 `stream=True`
组合在 wire 上都保持隔离；同步 2.30 s、异步 2.07 s 完成，结束后 session jar 只有
`keep=K`，缓存 Engine 数为 1。该探针用于放大 `test_cookie_isolation.py` 的两线程
场景，不替代正式回归。

## 6. 复现命令

```bash
export LD_LIBRARY_PATH=core/binaries/linux-x86_64
export PYTHONPATH=bindings/python

# 1) 矩阵（含对照组与故障注入），约 4 分钟
python3 tools/load-matrix.py --ladder 1,8,32,64 --requests 64 --mode both \
    --shapes small-1k body-64k chunked-4m delay-10ms --out docs/perf/matrix.json

# 2) 分层归因
python3 tools/prof-attr.py threads  --concurrency 8 --requests 120
python3 tools/prof-attr.py pyhot    --concurrency 8 --requests 160
python3 tools/prof-attr.py syscalls --shape small-1k --concurrency 16
python3 tools/prof-attr.py stacks   --concurrency 16 --seconds 20
python3 tools/prof-attr.py perf        # 报告本机 perf/eBPF 是否可用

# 3) 泄漏（13 条路径，每条重复 2 次，只有全部一致才算增长）
python3 tools/leak-hunt.py --requests 20 --batches 6 --repeat 2 \
    --out docs/perf/leak-after-fix.json

# 4) 最小复现生成（自带服务器，脱离 harness 可跑）
python3 tools/leak-hunt.py --repro churn-nogc --requests 20 --batches 5
python3 docs/perf/repro_churn_nogc.py

# 5) 回归测试
python3 -m unittest bindings.python.tests.test_resource_release -v
```

```bash
# 变异测试（确认门禁能被证伪）：把 sessions.py 里 weakref.ref(session) 改回 session，
# 或删掉 close() 里的 self._seeded_slots.clear()，重跑第 5 步，必须失败。
```

---

## 7. 本机不可用的测量（如实声明，不记为通过）

| 手段 | 状态 | 原因 | 有权限时怎么做 |
| --- | --- | --- | --- |
| `perf record` | 不可用 | `/proc/sys/kernel/perf_event_paranoid = 4` | `sudo sysctl -w kernel.perf_event_paranoid=1` 后按 `prof-attr.py perf` 打印的命令 |
| `bpftrace` | 不可用 | 非 root | `sudo bpftrace -e 'profile:hz:99 /pid == PID/ { @[ustack] = count(); }'` |
| `valgrind` / `massif` | 未安装 | — | 装好后 `valgrind --tool=massif` 跑最小复现 |
| `py-spy` / `memray` | 未安装 | — | `py-spy record -p PID`；`memray run` |
| gdb 直接 `attach` | 不可用 | `yama ptrace_scope=1`：只能 trace 自己的子进程 | 已改为 gdb **自己启动**工作负载（`prof-attr.py stacks`），无需特权 |
| 火焰图 | 不可用 | 依赖 perf | 同上 |
| `audit-abi-layout.py` | 失败 | 本机 gcc 缺 `cc1`（`gcc -print-prog-name=cc1` 返回 `cc1` 但不存在） | 装 `gcc` 完整包后重跑；这不是本次改动引起的 |
| `test_compat.test_process_pool` | **已可跑** | 早先的 `BrokenPipeError` 是本会话 shell 没有 `PATH`（`len(os.environ)==2`）导致子进程拉不起来，不是库缺陷 | 用 `/usr/bin/python3` 显式启动后 195 条全过（skipped=1） |
| `review-before-tag.py` 的子步骤 | 需显式 `PATH` | 同上：`os.environ` 无 `PATH` 时子进程找不到 `python3` | `PATH=/usr/local/bin:/usr/bin:/bin /usr/bin/python3 tools/review-before-tag.py …` |

替代方案已落地：`prof-attr.py threads`（wchan 归因）、`pyhot`（cProfile）、
`stacks`（gdb 自启动 + SIGALRM 中断，全线程 bt）、`syscalls`（strace -c）
四者在无特权环境下给出分层答案，已在本机全部跑通并产出上面的证据。

---

## 8. 结论

1. **吞吐**：1 KiB 场景 300–700 req/s（对照组 1000–2700 req/s），CPU 峰值 1.9 核，
   网络线程全程 `ep_poll`。瓶颈是「每请求的 Python↔Rust↔C++ 往返」，不是 IO 线程、
   不是锁、不是 facade 的 Python 代码。
2. **并发**：加并发到某个点之后 p99 恶化且 QPS 下降，原因是同一 Engine 内部串行化；
   要更多并行度就开更多 Engine，而不是加线程。反过来，每次请求换配置会重建上下文，
   这是更贵的错误。
3. **大 body**：分块重组不是瓶颈；**内存 HttpCache 是**（4 MiB 场景贵 69–109%）。
4. **故障路径**：6 类故障全部按 deadline 终止，无挂起、无描述符泄漏。
5. **泄漏**：找到并修复两个真实缺陷（引用环 + close 未释放强引用）。修复后
   `--repeat 2` 的 11 条路径**全部为平**（`docs/perf/leak-after-fix.json`），
   其中 `churn-nogc` 修复前是 fd +1.0/请求、RSS +522 KiB/请求。三条回归测试做过
   变异验证，工具本身也做过变异验证（恢复缺陷后必须判红）。
6. **Client / AsyncClient**：两者是 `Session`/`AsyncSession` 的**同一个对象**
   （`is` 为真），但补测通过别名调用的功能后仍找到两处缺陷：重定向每一跳共享同一个
   `PreparedRequest`（`history[i].request.url` 全是原始 URL），以及类型存根把
   `AsyncSession` 独有的 `max_clients` 写进了两者共用的 `SessionOptions`。两处都已
   修复并加了变异验证的回归测试（`tests/test_client_alias.py`，16 条）。
   资源面：`Client`/`AsyncClient` 各 40 次 create/get/close（GC 关闭）后 engines 与
   fd 均不增长，异步 teardown 路径同样干净。
7. **门禁缺口已补**：原 `leak-probe.py` 与 `test_async_requests_do_not_leak` 都
   不关 GC、都不覆盖 session 生命周期，所以这两个缺陷都没被拦住。`tools/leak-hunt.py`
   补上了这两点，并已作为 `leaks` 组的第二步接入
   `tools/review-before-tag.py`（`--only leak-hunt` 实测 PASS，11/11 flat，
   报告写入 `{release}/leak-hunt.json`）。
