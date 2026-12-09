# ABI v18 提案：并发能力与 WebSocket 双线增量

本文件把两轮独立分析整理成一份**可排期、可验收**的 v18 提案：

- **线 A / 并发**：Core 网络线程、请求调度、回调路径的并发与资源结构；
- **线 B / WebSocket**：mn_websocket_* 能力补齐，重点是 per-message max_size。

v17 仍是冻结的事实，本文件只描述 v18 新增什么、为什么、以及怎么证明它成立。
本文所有数字要么是**本仓库/本机实测**，要么明确标注*待测量*——没有第三种。

写作基准：core/abi/minicronet.h（ABI 17，35 符号）、core/source/、
crates/minicronet/、bindings/python/，以及 Chromium 检出 $CHROMIUM_SRC
（M156.0.8078.31，chrome/VERSION = 156）。

---

## 0. 这份提案不做的事

先钉死边界，否则每一项都会被拉长成另一个话题：

| 不做 | 原因 |
| --- | --- |
| 改动任何 HttpNetworkSessionParams / QuicContext / spdy SETTINGS / TLS 扩展 | 那是指纹面。core/source/engine.cc:720-790 逐字段来自 profile 表 |
| 增加第二个网络 IO 线程 | Chromium 单线程模型；H2/H3 池与 HttpServerProperties 会撕裂 |
| 在 Core 回调线程上跑用户代码 | v7 线上故障（docs/PROJECT_STATUS.md:278-283），等价重开旧账 |
| 引入固定延迟来「攒批」 | 直接抬高 p50，docs/NEXT_STEPS.md:1046 已明令禁止 |
| 把 discard_cookies 的每跳换引擎改为复用 | 正确性取舍，见 docs/TBD_VERIFICATION.md T-1 |
| WebSocket 控制帧（真 RFC 6455 ping/pong） | SendFrameInternal 是 private（websocket_channel.h:326），公开的 SendFrame 强制 IsKnownDataOpCode（websocket_channel.cc:365-367）。要做必须加第 6 个 net 层补丁 |
| 关掉 permessage-deflate 或把它做成开关 | 请求侧硬编码在 websocket_handshake_stream_create_helper.cc:41-42，关掉即改握手字节 |

---

## 1. 现状基线（可复核）

### 1.1 每请求成本：分段实测（2026-12-08 重测）

`docs/NEXT_STEPS.md:1470` 的那张表来自一个更早的构建，本提案初稿直接引用了它。
在当前产物上重测后（见 [THREAD_A_DELIVERY_COST.md](THREAD_A_DELIVERY_COST.md)），
**本仓库占 0.48 ms，不是 0.347 ms，而且其中 0.298 ms 不是投递**：

| 段 | ms/请求 | 归属 |
| --- | --- | --- |
| `Request::Start`（调用线程） | 0.043 | 本仓库 |
| `StartOnNetworkThread` | 0.278 | 本仓库 |
| → Chromium 内部（推算） | ~0.75 | Chromium |
| `OnResponseStarted` | 0.042 | 本仓库 |
| `OnReadCompleted` ×2 | 0.090 | 本仓库 |
| `Complete` | 0.043 | 本仓库 |
| **本仓库合计** | **~0.48** | |
| **p50** | **2.15** | |

投递本身：**6.00 次/请求 × 1.1 µs = 0.0066 ms**，占 p50 的 **0.3%**。

**因此 A1（批启动）从第一优先降级**：并掉 `start` 那一次把 6 降到 5。
A2 撤回后它失去唯一理由，**一并撤回**（见第 3 节 A1）。
~~B2（body 累积）上升为唯一按比例削投递的项~~ —— **已实测证伪并撤回**
（THREAD_A_DELIVERY_COST.md 第 2.5 节）：块已达 111 KB / 128 KiB 缓冲，
分配层自适应已经在做这件事。

旧表（仅作历史记录）：

    段                            ms      归属
    --------------------------------------------------------------
    CreateRequest + 设置          0.039   本仓库
    抓包头合并                    0.010   本仓库
    request_->Start() 本体        0.220   Chromium（不可改）
    Start -> OnResponseStarted    0.344   Chromium（不可改）
    头 -> 首块 body               0.156   本仓库
    首块 -> Complete（一次投递）   0.142   本仓库
    --------------------------------------------------------------
    合计 0.949 ms/请求；本仓库可动 0.347 ms，其中 0.298 ms 是投递与头整理

**修正后的结论先行**：上面那句在三个落点里把权重放错了。实测是：

- **投递次数**：6.00/请求，成本 0.0066 ms，占 p50 0.3%。1 KiB 请求已接近下限，
  大 body 由 128 KiB 缓冲自适应压密——**没有可再削的空间**；
- **投递目标**（每条请求一个 sequenced runner）：真实成本在**对象数量**而不是投递，
  B1 的价值要按"每请求一个 TaskRunner"论证 —— 实测 0.14 µs，已否；
- **投递资源**：A2/A3/A4 都在这里，而且它们与投递无关（内存上限、定时器对象数、
  缓冲分配次数）。**这一格才是本仓库 0.48 ms 里剩下的可动部分**。

### 1.2 现有性能基线（docs/review-0.2.23/）

| 项 | 值 | 文件 |
| --- | --- | --- |
| async 128 并发 | 979 req/s | bench.json |
| async 32 并发 | 1003.7 req/s | bench.json |
| sync 1 KiB 顺序 | p50 1.87 ms / 480.9 req/s | bench.json |
| 64 MiB 流式 | 316.6 MiB/s | bench.json |
| stalled_consumer_isolation 同引擎 | p50 2.02 ms / 20 完成 / 0 失败 | bench.json |
| 六形态泄漏 | 全部 pass，fd +0，RSS ≤ +4 KiB | leak.json |

### 1.3 ABI v17 结构体尺寸（本机 gcc -I core/abi 实测）

    mn_engine_config_t          248   (64-bit)
    mn_request_config_t         152
    mn_request_callbacks_t       48
    mn_websocket_config_t       136   (timeout_ms 在 128，尾部 8 字节填充)
    mn_websocket_callbacks_t     56
    mn_header_t                  32
    mn_string_t                  16
    mn_cookie_t                  88
    mn_engine_config_t          140   (32-bit，见 crates/minicronet-sys 断言)
    mn_request_config_t         100
    mn_websocket_config_t        80
    导出符号                     35

### 1.4 已实测否决的方向（不要再试）

| 方向 | 实测 |
| --- | --- |
| 加引擎（1→8）换并发 | 598.4 / 682.3 / 626.8 / 621.7 req/s，驻留 561 KiB → 线性涨 |
| max_sockets_per_group 0/32/128/256 | 32/128/256 并发下 561-796 req/s，无单调关系 |
| 网络线程内联 body 回调 | 省 0.142 ms/请求，破坏 stalled_consumer_isolation |
| 合并首包等待（旧提案 1） | 实测 503.1 → 456.6 us（9%），代价是双路径首块语义，已整体撤回 |
| 加大 ASYNC_POLL_BATCH | 单响应 4 MiB 实测 156 次调用、批 {1:154}；队列空而非上限封顶 |

### 1.5 指纹面里已经存在的一个缺陷（P0，先修）

core/source/minicronet.cc:105 写死 kCurrentChromiumMajor = 157，而
core/binaries/*/manifest.json 记录的构建源是 **M156.0.8078.31**。
impersonate=None 时 UA 由这个常量拼出（minicronet.cc:117），于是默认会话宣称
Chrome/157.0.0.0，而同一条连接的 TLS/H2/H3 参数来自 M156。

**这不是文案问题，是「指纹偏移」本身。** 任何并发优化跑在它上面，测的都是一个已经漂移的基线。

---

## 2. 两条线共同的硬约束

| 约束 | 含义 |
| --- | --- |
| 指纹零偏移 | 只动「握手完成之后」的执行路径；握手字节、头顺序、TLS/H2/H3 参数一律不动 |
| fail-closed | 新选项无法实现时抛错或移除并计数，不静默接受（AGENTS.md 第 8 节） |
| 线程模型 | 单 IO 线程 + 每请求回调 runner 的隔离性，不得为了吞吐换回去 |
| 归属判据 | 换一个语言重写这段代码要不要再写一遍？要则留在绑定层 |
| 尺寸契约 | 结构体以 size+version 开头，两条都校验；out-param 在所有返回路径先置空 |

**归属判定示例（本提案里最容易被做错的一条）**：WebSocket 的 max_message_bytes
**不能**只在 Rust 或 Python 判。理由不是「看起来像协议」，而是主判据：
Go/Node 绑定会照着写一遍 → 属于 Core。而且时序上必须更早——见第 4.2 节。

---

## 3. 线 A：并发能力

### 3.0 三条车道的显式化

现在 Core 里三类投递混在一起、没有名字，所以每加一个用例就多一处特判：

    IO 车道    : 网络线程（MiniCronetNet），放 CreateRequest / Read / 取消
                 必须单线程（Chromium 模型），core/source/engine.cc:253-281
    回调车道   : 每请求一条 sequenced runner
                 core/source/request.cc:142、core/source/websocket.cc:186
    唤醒车道   : engine 的 token 批 + 绑定侧 loop 投递
                 core/source/engine.cc:512-595

v18 的全部并发改动都落在这三条车道上，不碰 URLRequestContext 的构建参数。

---

### A1 - 批量启动（IO 车道去抖）

**现状**：mn_request_start → 一次 PostTask 到网络线程（core/source/request.cc:163）。
512 个并发创建 = 512 次 IO 线程唤醒，每次做 CreateRequest +
SetExtraRequestHeaders + Start。

**提案**：

    mn_result_t MN_CALL
    mn_request_start_batch(mn_request_t *const *requests, size_t count);

- 一次 PostTask 排入 draining task，把队列里**当前已有**的全部 start 一次做完；
  后到的再排一次。
- **不引入固定延迟**：入队立即投递，能并的并，不能并的退回 mn_request_start。
- 顺序保持调用方给的顺序（决定同一 cache key 的排队先后，可复现）。
- 任一条失败按既有 mn_result_t 逐条返回，不整体失败。

**收益落点**：CreateRequest 段 0.039 ms 不变，但 IO 线程唤醒次数从 N 降到约 N/批，
并让调度器有机会按优先级排序而不是按「谁先被 PostTask」排序。

---

### A2 - 引擎级在飞准入【已撤回，见 THREAD_A_DELIVERY_COST.md 第 2.9 节】

撤回理由：**设计前提被隔离实验推翻**。

| 实验 | 结果 |
| --- | --- |
| 固定 8 线程，排队深度 64 -> 2048（1 MiB body） | RSS 只变 +6.1% |
| 多线程 256 并发 | RSS +198,244 KiB，额外 261 线程 |
| asyncio 256 并发（同 body） | RSS +53,884 KiB，额外 4 线程 |

256 并发下两者差 72.8%，差额来自**调用方线程**，不是 Core 的排队请求。
Core 没有为排队请求各持一份 body，所以 `max_inflight_requests` 省不到内存，
却给调用方增加了一个会阻塞的行为。**本项从 ABI v18 移除。**

### A3 - 定时器合并【降级为待证实，见 THREAD_A_DELIVERY_COST.md 第 2.6 节】

实测前提：默认 `timeout=None` 时 `armed_ratio = 0.000`（一个定时器都不建）；
显式传 `timeout` 时 400 个定时器在 RSS 噪声以内。它的假设收益是网络线程上的
任务数，**未测**，所以不进第一批。

**现状**：每请求 base::OneShotTimer，在 StartOnNetworkThread 里 Start
（core/source/request.cc:325-345）。万级在飞 = 万级定时器任务压在网络线程上。

**提案**：引擎内一个 DeadlineScheduler（小根堆 + 单次 delayed task 重挂），
Request 只登记 (deadline, request_id)；到点后在同一批里取消所有过期请求。

- 语义不变：仍由 Core 报 MN_ERROR_TIMEOUT，仍只触发一次（completed_ CAS 已保证）。
- 收益：定时器任务数 O(N) → O(1) 常驻 + O(log N) 堆操作。
- **风险**：PostDelayedTask 精度受线程池唤醒影响，需实测 p99 超时误差 ≤ 5 ms，
  未达标就回退。

---

### A4 - 读缓冲按引擎池化

**现状**：每请求 read_buffer_，小→大两档（core/source/request.cc:53-60，
32 KiB / 128 KiB），完成即释放。ReturnBufferAndContinue 的 else 分支直接丢弃
（request.cc:744-758）。

**提案**：引擎持有两档 size-class 的空闲链表（IOBufferWithSize scoped_refptr），
尺寸匹配时归还池而不是 drop。

**硬不变量（写进头文件契约）**：

- MN_READ_TAKE_BUFFER 取走的 buffer **永不回池**，直到 mn_request_release_buffer
  归还且尺寸匹配；
- 池内 buffer 数上限 = max_inflight_requests，防止池本身变成泄漏源。

---

### B1 - 回调车道策略【已实测否定，见 THREAD_A_DELIVERY_COST.md 第 2.8 节】

实测：runner 创建 0.14 µs/请求 = p50 的 0.007%，`live_at_exit = 0`（随 Request 释放），
peak 等于在飞数（256 线程 → 257）。收益 0.007%，风险是重开 v7 的共享队列故障。不做。

**现状**：每请求一条 sequenced runner。这是 ABI v8 的结论——v7 用进程级唯一
sequenced runner，一个停在 1 MiB 水位的消费者让**同进程后续请求永久不返回**，
连 timeout 都失效（超时完成回调排在同一条被堵住的队列里）。

**不要退回去。** 要的是第三条路：

    mn_engine_set_callback_lane(engine, lane, concurrency)

    MN_CALLBACK_LANE_PER_REQUEST  (0, 默认)  v17 行为，零变化
    MN_CALLBACK_LANE_PER_ENGINE   (1)        一引擎一条 sequenced runner
    MN_CALLBACK_LANE_SHARED_POOL  (2)        一引擎一个带并发的池，并发 = concurrency

**为什么现在第三条路安全**：Rust 绑定的 on_body 从不阻塞——它只加锁入队、算
disposition 后立即返回，背压靠 BODY_BUFFER_LIMIT + PAUSE
（crates/minicronet/src/request.rs:1186）。真正会停住的是 Python 的 notify()，
而它在**事件循环线程**上，不在 Core 回调线程上。

**配套强制条件**（否则这个选项就是新的 v7）：

- Core 计量每次回调墙钟时间，写入引擎统计（B4）；
- 某次回调超过阈值（默认 50 ms）连续 K 次 → **自动单向下调**该引擎到
  PER_REQUEST，并置 degraded 标志可查。不回弹。

---

### B2 - body 累积投递【已撤回，见 THREAD_A_DELIVERY_COST.md 第 2.5 节】

撤回理由不是收益小，而是**它要解决的问题在 Core 里已经解决了**。实测（60 请求/档）：

| body | 读次数/请求 | 平均块 | 最终缓冲 |
| --- | --- | --- | --- |
| 1 KiB | 1.00 | 1,024 | 32 KiB |
| 1 MiB | 9.44 | 111,077 | **128 KiB** |
| 8 MiB | 64.95 | 129,154 | **128 KiB** |

`read_buffer_size_` 的自适应（`request.cc:53-60`）已经把大 body 的投递密度压到
1 次/128 KiB。再加一层 `body_delivery_bytes` 只是在分配层之上再叠一个回调层，
而代价是一个 ABI 字段 + 一条与 `on_body` 并存的第二路径 + `MN_READ_TAKE_BUFFER`
的归属问题。**本项从 ABI v18 移除。**

**现状**：bindings/python/chrome_client/_python_impl/sessions.py:56-70 的注释已写明：
单响应 4 MiB 实测 156 次 poll_events、批 {1:154}，「队列空而不是上限封顶，加大这个数没用」。

**提案**（mn_request_config_t 尾部追加 uint32_t body_delivery_bytes）：

- 0 = 逐块投递（v17 行为）；> 0 = 攒够这么多或 EOF 再回调一次。
- 只对**非流式**语义有效：调用方声明 > 0 即表示「不要逐块」。
- 流式（PAUSE/CONTINUE）路径不动：回调返回 PAUSE 时，Core 立即以当前累积段投递
  一次再进入暂停，语义不破。

**收益估算（标注为待测）**：4 MiB body 从约 156 次投递降到 4 MiB / N。
N = 128 KiB 时 32 次；N = 1 MiB 时 4 次。**验收必须真测**，判据见第 6 节。

---

### B3 - wakeup 批覆盖 WebSocket【已撤回，见 THREAD_A_DELIVERY_COST.md 第 2.7 节】

实测：单 socket 帧间隔到达时 1.015 次唤醒/帧成立，但 203 次 drain 合计 3.03 ms，
占整个 run 的 0.3%；多 socket 时自然批处理已把它降到 0.627。收益小于风险，不做。

core/source/websocket.cc 全文件零次 NoteWakeup。一个装 200 条 WS 的进程现在是
每帧一次 loop 唤醒。v18 加 mn_websocket_set_wakeup_token，WebSocket 在
open/message/closing/closed/failure 之后 engine_->NoteWakeup(token)。

---

### B4 - 引擎统计（让「没泄漏 / 没漂移」从推断变成数字）

    typedef struct mn_engine_stats {
      uint32_t size; uint32_t version;
      uint64_t requests_started, requests_completed, requests_cancelled;
      uint64_t wakeups_delivered, tokens_delivered;
      uint64_t bytes_read, body_callbacks;
      uint64_t callback_time_us_total, callback_time_us_max;
      uint32_t inflight_peak, buffer_pool_peak, pool_allocs, pool_reuses;
      uint32_t lane_degraded;
    } mn_engine_stats_t;
    mn_engine_get_stats(mn_engine_t *, mn_engine_stats_t *);

这是「内存不泄漏」的现场证据：池分配/复用比、在飞峰值、回调耗时分布全部可读，
不必每次跑 leak-probe.py。

---

## 4. 线 B：WebSocket

### 4.1 现状盘点（逐条给位置）

| 事实 | 位置 |
| --- | --- |
| Core 导出 10 个 mn_websocket_* 符号，无 getter | core/abi/minicronet.h:916-929 |
| mn_websocket_config_t 只有 url/origin/protocols/headers/callbacks/timeout_ms | minicronet.h:896-909 |
| on_message 的 final 到 Rust 就被丢弃：PyWebSocketEvent 是 4 元组 | crates/minicronet/src/websocket.rs:531-535、bindings/python/src/lib.rs:42,382-397 |
| Python recv() **不做重组**，返回第一帧；recv_fragment() 才是逐帧 | websockets.py:410-428 |
| 唯一接近「上限」的是 Rust **总量**：4 MiB / 1024 条，超限**清空整个队列**再报错 | websocket.rs:21-22,142-166 |
| Chromium 层**没有** per-message 上限，只有帧头 INT32_MAX 硬顶 | net/websockets/websocket_frame_parser.cc:150-154 |
| ping() 是空 text 帧，不是控制帧（文档已如实写明） | websockets.py:369-384 |
| WS 完全不参与 ABI 16 批唤醒 | core/source/websocket.cc 全文 |
| 发送队列**无上限**：data_being_sent_ 非空时无界追加 | net/websockets/websocket_channel.cc:941-948 |
| 关闭握手超时硬编码 60 s | websocket_channel.cc:62（SetClosingHandshakeTimeoutForTesting 是 public，:158） |
| 请求侧扩展硬编码 permessage-deflate; client_max_window_bits | websocket_handshake_stream_create_helper.cc:41-42,55-56 |
| wss:// 会尝试 HTTP/2 WebSocket，对调用方不可见 | net/http/http_stream_factory_job.cc:135-136 |

### 4.2 per-message max_size 的归属与时序（关键判断题）

按 AGENTS.md 第 1.1 节主判据：**换一个语言重写这个绑定，这段代码要不要再写一遍？**
Go/Node 会各写一份 → **属于 Core**。

时序上更硬的理由：WebSocketChannel::HandleDataFrame 里 payload 是
base::span<const char>（零拷贝视图），到我们 OnMessage 才
std::vector<uint8_t> data(payload.begin(), payload.end()) 复制
（core/source/websocket.cc:390）。**超限判定必须在这句之前**，否则一个声明 2 GiB
的帧会先被逐帧读进来、复制、再在 Rust 队列里撞总量上限——内存已经付过了。

**Chromium 能提供什么**：WebSocketChannel 的 SendAddChannelRequest 非虚、没有
size 钩子，所以上限只能在 EventHandler::OnDataFrame 里按我们自己累计的
message 字节数实现。**这可行**，因为：

- OnDataFrame(final, type, payload) 就带 final（websocket_event_interface.h）；
- continuation 帧的 type 已由 Channel 归一成 TEXT/BINARY
  （websocket_channel.cc:837-843 的 opcode_to_send）。

所以 Core 能在不知道分片细节的前提下正确累计一个完整 message 的大小。

### 4.3 max_message_bytes 的精确定义（契约，防止三层漂移）

    判定单位 = 一个完整 message
      即 type=TEXT/BINARY 的帧开始，到 final=1 的那一帧为止
      累计的是各帧 payload_length 之和（解压后的字节，不是线上字节）

    超限行为由调用方选，不允许默认猜：
      MN_WS_OVERFLOW_FAIL   (默认) 关闭连接，close code 1009，
                                   on_failure 报 MN_ERROR_PROTOCOL + net_error
      MN_WS_OVERFLOW_DROP          丢弃该 message 到 final，继续读；
                                   「丢了几条」进 stats

**不提供 TRUNCATE**：截断的二进制帧是无效数据，截断的 UTF-8 文本帧会让上层解码出错，
等于把服务端的问题伪装成编码问题。

默认 FAIL（fail-closed）。顺带修掉一个真实缺陷：现在 Rust 是「队列总量超 4 MiB 就
清空 + 报错」，对所有消息一视同仁——一条坏消息毁掉一整批好消息。有了 per-message
上限后，单条超大被精确拒绝，队列里 1024 条正常消息不受牵连。

### 4.4 分片语义必须能到调用方（纯缺陷，零 ABI 风险）

final 在 ABI 里**已经存在**（minicronet.h:864-869），Core 正确传了，
Rust 存了（websocket.rs:533），Python 映射时丢了。修法：

1. PyWebSocketEvent 从 4 元组扩成 5 元组加 final: bool
   （私有类型别名，bindings/python/src/lib.rs:42，不影响 ABI）；
2. Python recv() 做真正的重组：循环到 final，中途累计；
3. recv_fragment() 保持逐帧（现有行为）；
4. max_size 在**累计过程中**检查，防止一条 2 GiB 的分片消息被拼出来。

**这一项应最先做**：纯缺陷修复、零 ABI 风险，而且 max_size 的正确性依赖它——
没有 final，Python 根本不知道一条消息何时结束。

### 4.5 握手信息：一半是绑定层缺陷，一半在 Chromium API 里确实拿不到

我此前写「数据已在 Core 里，只是没送出来」。**这句话只对了一半**，实测核对后：

| 数据 | 位置 | 结论 |
| --- | --- | --- |
| 响应头 `headers` | `WebSocketHandshakeResponseInfo::headers` | Core 已拿到，`websocket.cc:112-117` 丢弃了 → **绑定层/Core 送出即可，无需新 ABI** |
| 协商扩展 `extensions` | Rust 已完整捕获（`crates/minicronet/src/websocket.rs:502`），但 `open` 事件只传出 `protocol` | **纯绑定层缺陷，零 ABI** |
| 子协议 `protocol` | 已通过 `on_open` 与 `ws.subprotocol` 暴露 | 无需变更 |
| **协商 HTTP 版本** | `WebSocketHandshakeResponseInfo` 只有 `url/headers/remote_endpoint/response_time`，**没有版本字段** | **拿不到**，除非加 Chromium 补丁 |

所以 `mn_websocket_handshake_info` 里唯一真正需要新 ABI 的字段（`negotiated_protocol`）
**在现有 Chromium API 下无法填充**，而能填的字段本来就够不着 ABI 就能送出去。

**本项撤回**，改为两个绑定层的独立修复（见 THREAD_A_DELIVERY_COST.md）。

### 4.6 发送队列上限与关闭超时可声明

| 项 | 现状 | v18 |
| --- | --- | --- |
| 发送队列 | websocket_channel.cc:941-948，data_to_send_next_ 无界追加 | max_send_queue_bytes，超限 MN_ERROR_BACKPRESSURE |
| 关闭握手超时 | 硬编码 60 s（websocket_channel.cc:62） | close_timeout_ms，0 = 保留 Chromium 默认 |

关闭超时这一条**必须在注释里写明依赖 SetClosingHandshakeTimeoutForTesting**——
它名字带 ForTesting 但是 public 方法（websocket_channel.h:158），是现有 API 下唯一
可用的注入点。加一条 Chromium revision 变化时的编译期检查，避免升级后静默失效。

---

## 5. ABI v18 完整增量清单

### 5.1 新增符号（0 个，35 → 35）

七项候选中**没有任何一项需要新符号**。逐项依据：

| 候选 | 处置 | 依据 |
| --- | --- | --- |
| `mn_request_start_batch` | 撤回 | A1 只省 0.0011 ms；A2 撤回后失去唯一理由 |
| `mn_engine_set_callback_lane` | 撤回 | runner 创建 0.14 µs = p50 的 0.007% |
| `mn_engine_get_stats` | 撤回 | `buffer_stats`/`wakeup_stats` 已可用且无需 ABI |
| `mn_websocket_set_wakeup_token` | 撤回 | WS 唤醒共 3.03 ms = wall 0.3% |
| `mn_websocket_handshake_info` | 撤回 | 能填的字段不靠 ABI 就能送；要 ABI 的 `negotiated_protocol` 在 Chromium API 里不存在 |
| `mn_websocket_queue_stats` | 撤回 | 从未量过它要解决什么 |
| `mn_request_set_body_delivery_bytes` | 撤回 | B2：128 KiB 缓冲自适应已覆盖 |

### 5.2 尾部追加字段：两个，都有实测收益【已实现并验证】

| 结构体 | 追加 | 64-bit | 32-bit | 实测依据 |
| --- | --- | --- | --- | --- |
| `mn_websocket_config_t` | `uint32_t max_send_queue_bytes`、`uint32_t close_timeout_ms` | 136 -> **144**（gcc 实测） | 80 -> **88**（待 i686 复核） | 见下 |

**为什么只有这两个**（THREAD_A_DELIVERY_COST.md 第 2.10 节）：

| 字段 | 实测 | 结论 |
| --- | --- | --- |
| `max_send_queue_bytes` | 8000 x 256 KiB = **2 GiB 堆积，`send()` 全程无错误**（`queue_ratio` = 1.00x） | **保留** |
| `close_timeout_ms` | `close()` 立即返回，但 TCP 挂到 **+60.1 s** | **保留** |
| `max_message_bytes` | 接收侧已有 4 MiB 上限：推 300 MiB 只涨 **5,276 KiB**，读取抛 `BufferLimit` | 删除 |
| `flags` | 超限只有一种可观测行为，没有第二种的证据 | 删除 |

`max_send_queue_bytes` 是本仓库**唯一**能让一个 WS 对端直接把宿主进程 OOM 的路径
（`net/websockets/websocket_channel.cc:941-948` 无界追加）。

**实现后的验收（C 探针，直接调用 ABI，不经过任何绑定）**：

| `max_send_queue_bytes` | `sent_ok` | `BACKPRESSURE` | RSS 增量 |
| --- | --- | --- | --- |
| 0（v17 行为） | 4000 | 0 | **254,752 KiB** |
| 1 MiB | 73 | 3927 | **2,412 KiB** |

降 **99.1%**。恢复性也验证了：停滞时拒绝 10 次，对端开始读取后 8 次全部接受——
计数正确归零，socket 不会永久卡死。

`close_timeout_ms` 的注入点是 `SetClosingHandshakeTimeoutForTesting`
（`websocket_channel.h:158`，名字带 ForTesting 但是 public）。**必须在头文件里写明
依赖这个非测试用途的 public 方法**，并加一条 Chromium revision 变化时的编译期检查。

验收：`close_timeout_ms=0` 时 TCP 在 60 s 窗口内不关闭（v17 行为保持）；
`=1000` 时 **1.00 s** 关闭；`=3000` 时 **3.00 s** 关闭。

### 5.3 新增结构体（0 个）

两项都不需要新结构体：两个 `uint32_t` 直接落在 `mn_websocket_config_t` 尾部。

### 5.4 尺寸与填充（实测）

    mn_websocket_config_t  v17 = 136（64 位）  timeout_ms 在 128，尾部 8 字节填充
    v18 = 144（+8）：两个 u32 落在 136 与 140

32 位：80 → 88（*待用 i686 工具链复核*，命令见 AGENTS 第 5 节）。

旧的 `max_message_bytes`（u64）会把它撑到 160；删掉之后不需要 8 字节对齐，
**这是"删掉没收益的字段"顺带换来的 16 字节**。

### 5.5 导出门禁

MN_ABI_VERSION 17 → 18；crates/minicronet-sys/src/lib.rs:6,1079 同步；
core/exports/minicronet.{def,exports,lds} 三份从 35 行增到 42 行，audit-abi.sh 绿。

### 5.6 能力位

mn_capability_t 不加位：本批没有「某些 args.gn 下做不到」的项。
位 1 继续保留（proxy_chain 存不出多跳链，minicronet.h:304-313 已写明原因）。

---

## 6. 开发排期

六个阶段，每阶段**独立可回滚**，每阶段结束后九平台重建一次并更新 manifest。

### P0 - 基线校准（无 ABI，先做）

| 项 | 落点 |
| --- | --- |
| kCurrentChromiumMajor 改为构建期从 chrome/VERSION 生成或与 CHROMIUM_REVISION 一起校验 | core/source/minicronet.cc:105,117；参照 tools/sync-core.sh 生成版本头的既有做法 |
| 两档基线都要测 | bench-core-baseline.py 默认（不同 URL）与 --single-url-concurrency |

**为什么先做这个**：docs/SYNC_CONCURRENCY.md 实测同一 cache key 与不同 URL 差一个量级
（173 vs 1296 req/s），而 P1 的判据全部依赖这个区分。测错形状 = 判据全废。

    LD_LIBRARY_PATH=core/binaries/linux-x86_64 PYTHONPATH=bindings/python \
      python3 tools/bench-core-baseline.py --out /tmp/p0a.json
    LD_LIBRARY_PATH=core/binaries/linux-x86_64 PYTHONPATH=bindings/python \
      python3 tools/bench-core-baseline.py --single-url-concurrency --out /tmp/p0b.json
    python3 tools/leak-probe.py --out /tmp/p0leak.json

**判据**：与 docs/review-0.2.23/ 逐项对齐（979 / 480.9 / 316.6 / 2.02 ms / 六形态 flat）。

### P1 - WebSocket 纯缺陷修复（无 ABI）

| 项 | 落点 |
| --- | --- |
| final 贯通三层 | bindings/python/src/lib.rs:42,382-397；websockets.py:410-440 |
| recv() 重组 + 累计期 max_size 检查（Python 侧先行） | websockets.py |
| Rust 队列错误拆分：单条 vs 总量 | crates/minicronet/src/websocket.rs:142-166 |
| 新增门禁 tools/audit-websocket-handshake.py | 钉住 WS 握手请求头（现有 audit-frozen-headers.py 只覆盖 HTTP） |

**Rust 错误拆分的具体内容**：

    push() 的两个分支给不同错误
      单条超限 → Error::Protocol + "message exceeds max_message_bytes"
                  （socket 可继续；若选 FAIL，Core 已经关了，Rust 只是转述）
      总量超限 → Error::BufferLimit + "consumer too slow"（这才是背压）
    现在两者都是 BufferLimit，调用方无法区分「服务器发了怪物」和「我自己读得慢」

**判据**：

- 服务端发一条 8 MiB 消息分 4096 帧、max_message_bytes=None：recv() 一次拿到
  完整 8 MiB（**现在只能拿到第一帧**）；
- 同条件 max_message_bytes=1<<20：抛 WebSocketMessageTooLarge，且**进程 RSS
  增量 < 2 MiB**；
- 1024 条 1 KiB 正常消息 + 1 条超大：正常消息**全部**收完，只有超大的报错；
- test_compat.py 的 4 条 WS 用例 + test_stability.test_websocket_sync_and_async 全绿。

### P2 - ABI 18 结构体与符号落地（Core）

拆成两个可并行的子批：

**P2a / 线路 A**

1. mn_engine_config_t 追加 2 个 uint32_t
2. mn_request_config_t 追加 body_delivery_bytes
3. mn_request_start_batch、mn_engine_set_callback_lane、mn_engine_get_stats
4. Engine：准入队列 + DeadlineScheduler
5. Request：车道选择 + body 累积

**P2b / 线路 B**

1. mn_websocket_config_t 追加 4 个字段
2. mn_websocket_set_wakeup_token、mn_websocket_handshake_info、mn_websocket_queue_stats
3. WebSocket：OnMessage 里累计判定（在 websocket.cc:390 复制**之前**）
4. WebSocket：SendOnNetworkThread 加发送队列上限

**共同判据**：

- audit-abi-layout.py 三结构体尺寸按 5.2 更新，crates/minicronet-sys 布局断言同步
  （64 位 256 / 160 / 160）；
- 导出符号 42（或 41），三份导出表一致，audit-abi.sh 绿；
- 默认值必须**字节级等价 v17**：lane=PER_REQUEST、body_delivery_bytes=0、
  max_message_bytes=0、max_inflight_*=0；
- **握手字节零差异**：Sec-WebSocket-Extensions 仍为
  permessage-deflate; client_max_window_bits，由 P1 的新门禁钉住。

### P3 - 资源收敛

| 项 | 依赖 |
| --- | --- |
| 定时器合并（A3） | P2a |
| 读缓冲池化（A4） | P2a（需要 max_inflight 作为池上限） |
| ~~WS 批唤醒接线（B3）~~ | 撤回 |

**判据**：

- 200 条 WS 连接 1 kHz 消息：loop 唤醒次数 / 帧数 ≤ 0.05（现在 1.0）；
- 10k pending timeout：网络线程 voluntary_ctxt_switches 增量 ≤ P0 的 30%
  （读法用 tools/thread-ladder.py 的 /proc/PID/status）；
- buffer_pool_peak ≤ max_inflight，稳定态 pool_allocs / pool_reuses < 0.1；
- leak-probe.py 六形态仍 pass。

### P4 - 绑定层接线

| 语言 | 内容 |
| --- | --- |
| Rust crates/minicronet | 新 setter/stat 封装；WS 事件加 final；WebSocketLimits |
| Python _python_impl | session.websocket(..., max_message_bytes=, overflow=, close_timeout=)；WebSocketMessageTooLarge；同步/异步重组；.pyi 三处同步 |
| Go / Node | 只做类型映射，不做协议判断（AGENTS.md 第 1 节） |
| 文档 | README.md / README.en.md 能力表（audit-readme-tables.py 会比对行数列数）、docs/ABI.md 尺寸表、docs/COMPATIBILITY_BOUNDARY.md 的已知限制 |

**注意 audit-binding-surface.py**：它比对两个 wheel 的 PyEngine 方法与 pyclass
属性集。本轮给 PyWebSocket 加方法/字段会让它红——这是它存在的意义，逐条补齐。

### P5 - 九平台重建与归档

    tools/build-core-linux-x86.sh / arm64 / armv7 / x86_64
    tools/build-core-macos-x86_64.sh / arm64
    tools/build-core-windows-x86.sh / x86_64 / arm64
    python3 tools/audit-core-source-fingerprint.py
    python3 tools/record-core-build-args.py --check

然后 review-before-tag.py 的 concurrency 与 leaks 两组重新归档到
docs/review-<version>/——这两组源码里读不出来，只能测，且只在跑绑定的那台机器上有意义。

---

## 7. 门禁清单

### 7.1 每阶段必跑（现有）

    python3 tools/audit-frozen-headers.py        # 默认头块字节级 + 字段顺序
    python3 tools/audit-padding-rule.py
    python3 tools/audit-tls-version-range.py
    python3 tools/audit-h1-alps-absence.py
    python3 tools/audit-h2-framing.py
    python3 tools/audit-h3-profile-support.py
    python3 tools/audit-client-hints.py
    tools/audit-abi.sh && python3 tools/audit-abi-layout.py
    python3 tools/audit-binding-surface.py
    python3 tools/audit-session-parity.py
    python3 tools/audit-compat-surface.py
    cargo fmt --all -- --check
    cargo clippy --workspace --all-targets -- -D warnings
    LD_LIBRARY_PATH=core/binaries/linux-x86_64 cargo test --workspace --all-targets

audit-frozen-headers.py --record **只允许在确实要改基线时用**，且必须与抓包 diff
一起提交。

### 7.2 新增

| 门禁 | 检查什么 | 为什么必须有 |
| --- | --- | --- |
| tools/audit-websocket-handshake.py | WS 握手请求头逐字节 + 字段顺序 + Sec-WebSocket-Extensions 值 | audit-frozen-headers.py 只覆盖 HTTP；WS 有自己的握手路径 |
| tools/audit-abi-v18-defaults.py | 所有 v18 新字段为 0 时，wire 行为与 v17 逐字节相同 | 「只增不改」必须可验证，不能靠注释 |
| tools/audit-ws-queue-contract.py | 单条超限 vs 队列超限给不同错误码 | 两者现在都是 BufferLimit，是最容易被顺手写回一处的地方 |

按 AGENTS.md 第 6 节：**每个新门禁必须做变异测试**（故意破坏被检查对象，确认非零退出，
然后恢复）。没做变异测试的检查不算检查。

### 7.3 泄漏形态扩展

tools/leak-probe.py 的 SHAPES 增加一条 ws-churn：一条 WS 连接反复收发 2000 帧
后关闭，重复三个采样批次。理由与 discard-path 相同——现有六形态没有一条覆盖
mn_websocket_create / ~WebSocket 这条生命周期，而这个生命周期里有两处
ReleasePublicOwnership 的引用计数交接（websocket.cc:511-513），泄漏与否只能测。

---

## 8. 风险与回滚

| 风险 | 表现 | 回滚点 |
| --- | --- | --- |
| 车道共享重新引入 v7 | stalled_consumer_isolation 失败 | 默认值就是 PER_REQUEST，出问题改回默认即可；lane_degraded 是自动降级 |
| 定时器合并误差 | p99 超时偏差 > 5 ms | DeadlineScheduler 是独立类，退回 base::OneShotTimer 只改一处 |
| 缓冲池变成泄漏源 | pool_reuses 不收敛，或 buffer_pool_peak > max_inflight | 池上限绑定 max_inflight；上限为 0 时不启用池 |
| WS 累计判定漏 final | 一条长消息被误判超限 | P1 先修 final 贯通，P2 才依赖它 |
| 32 位尺寸算错 | linux-x86 / windows-x86 加载后崩溃 | 布局断言 + audit-abi-layout.py 先补数字再落地 |
| SetClosingHandshakeTimeoutForTesting 在升级后消失 | 编译期报错（好）；或链接期报错 | 加一条 Chromium revision 变化时的编译期检查 |

---

## 9. 待测量清单（本文不写结论的地方）

| 项 | 缺什么 | 怎么补 |
| --- | --- | --- |
| v18 三个结构体的 32 位尺寸 | i686 工具链 | 第 5.2 节的 clang -cc1 -triple i686 命令 |
| ~~B2 body 累积的真实收益~~ | 已实测证伪，项撤回 | 读块分布见 THREAD_A_DELIVERY_COST.md 2.5 |
| ~~A2 准入队列的 RSS 收敛比~~ | 已实测证伪，项撤回 | 排队深度涨 32 倍 RSS 只变 6.1% |
| ~~A3 定时器合并的超时误差~~ | 前提未证实 | 默认 armed=0；先造 1 万在飞再谈 |
| mn_websocket_queue_stats 的字段集 | 需要先定「可观测」的最小集 | 建议先只报 pending_send_bytes / queued_messages / queued_bytes 三项 |
| A1 批启动的唤醒下降比 | 实现后的实测 | 512 并发不同 URL 的 IO 线程唤醒计数 |

---

## 10. 一页摘要

    线 A（并发）落点：投递次数、投递目标、投递资源
      A1 批启动         唤醒次数 N → N/批
      （A2 撤回：排队不占内存，192 MiB 主要是线程栈）
      （A3 降级：默认 armed=0，收益未证实）
      A4 缓冲池化       每请求 2 次分配 → 池化复用
      （B1 撤回：0.14 µs/请求 = p50 的 0.007%）
      （B2 撤回：128 KiB 缓冲自适应已覆盖）
      （B3 撤回：唤醒共 3.03 ms = wall 0.3%）
      B4 引擎统计       泄漏与降级从推断变成数字

    线 B（WebSocket）落点：把「API 面窄」与「没有 per-message 上限」一起关掉
      分片 final 贯通三层（纯缺陷，先做）
      max_message_bytes 由 Core 在复制之前执行（归属主判据 + 时序都指向 Core）
      单条超限 / 队列超限 给不同错误
      握手信息可查（含 negotiated_protocol —— 这是一条指纹事实）
      发送队列上限（现在是 0）
      关闭握手超时可声明（现在硬编码 60 s）

    ABI v18：0 个新符号、0 处结构体追加（全部七项均被实测否定或降级）
    默认值全部等价 v17，由 audit-abi-v18-defaults.py 逐字节验证

    P0 基线校准 → P1 WS 缺陷修复 → P2 ABI 落地（a/b 并行）
      → P3 资源收敛 → P4 绑定接线 → P5 九平台重建与归档

---

## 11. 落地之后的 review（2026-12-09）：五个真缺陷、一个撤回的修复

这一节记录 ABI 18 提交（`7c60af0`）之后对已提交代码的一次通读结果。它不属于提案，
但属于这份提案的验收：字段落地了，不等于调用方拿得到。

### 11.1 五个缺陷

| # | 位置 | 现象 | 为什么不报错 |
| --- | --- | --- | --- |
| 1 | `_python_impl/websockets.py` `WebSocket.__init__` | `WebSocket(url=..., max_send_queue_bytes=...)` 抛 `TypeError` | 构造函数的选项字典只 pop 旧字段名，新字段落进「unexpected options」分支 |
| 2 | 同上 `AsyncWebSocket.connect` | 同样的 `TypeError` | 类方法的形参表没有这两个名字，`_connector` 的 lambda 也没有 |
| 3 | `bindings/python36/src/lib.rs` `PyWebSocketEvent` | cp36 wheel 上每个 WS 事件都抛 `ValueError: not enough values to unpack` | 元组只改了现代 crate（4 → 5），facade 按 5 个解包；`audit-binding-surface.py` 比的是**名字** |
| 4 | 同上 `PyEngine.websocket` | cp36 wheel 上**每次** WS 调用都抛 `TypeError` | facade 无条件传两个新关键字；门禁同样只比名字，不比参数表 |
| 5 | `core/source/websocket.cc` + 两个 crate | continuation 帧的类型靠枚举猜：现代标 `text`、cp36 标 `binary` | 两条注释都引了 `websocket_channel.cc`，但漏掉「只对首帧改写 opcode」那个条件；测试的绿是由另一层的猜测提供的 |

缺陷 3 和 4 是**已发布**的那一版（`7c60af0` 在 `origin/main` 上）就有的：cp36 wheel
上的 WebSocket 完全不能用，而当时 284 个 Python 用例、35 符号 ABI 检查、九平台产物
门禁全绿。

### 11.2 修复落在哪一层

- 1、2 属于绑定层（参数名的表达方式，Go 也要重写一遍）。
- 3、4 属于绑定层与 Core 之间的**接线**：Core 侧早已正确，缺的是另一方跟上。
- 5 属于 **Core**：按 §1.1 的主判据问一遍，「continuation 属于哪条消息」换成任何
  语言都要重写，且答案需要回 Chromium 源码才能确定。所以 `OnMessage` 记住当前消息
  类型，continuation 直接用它；ABI 头文件写明 `MN_WEBSOCKET_MESSAGE_CONTINUATION`
  不会出现在回调的 `type` 上，两个 crate 的映射随之对齐。

### 11.3 被撤回的一个"修复"

审查中一度加了 `WebSocket::ReturnSendBytes()`，用来把「`Send()` 已记账但
`SendOnNetworkThread` 早退没写出去」的字节退回去，注释写的理由是「否则队列欠账越积
越多，socket 会永远报 BACKPRESSURE」。这句话不成立：早退的四个条件与 `Send()` 自己的
第一道门是同一组且都单调，一旦早退条件成立，调用方下一次 `Send()` 拿到的是
`INVALID_STATE`，永远走不到深度比较那一行。计数偏高只存在于一个已经死掉的 socket 上。

结论：这 20 行 CAS 逻辑修的是一个**不可观察**的偏差，按「修改收益低则不改动」撤回。
同一次审查里还发现 `websocket.h` 的成员注释把 `OnSendDataFrameDone` 说成「每次写完
都触发」，而它在 `OnWriteDone` 里只在队列排空时触发
（`net/websockets/websocket_channel.cc:589-598`）——注释已按事实改正。

### 11.4 门禁的补强（都做了变异测试）

| 门禁 | 新增比较 | 变异测试 |
| --- | --- | --- |
| `tools/audit-binding-surface.py` | 两个 crate 里同名 `type X = (..)` 别名的 **arity**（6 个共享别名）；同名 `PyEngine` 方法的**参数名序列** | 元组改回 4 元素 → 红；删掉 cp36 `websocket()` 的两个新参数 → 红 |
| `tools/audit-python36-artifact.py` | HTTP 之外再加一条**真实分帧 WebSocket**（握手 + FIN=0/1 两帧） | 用 `HEAD` 版本的 crate 构建 → 报 `PyEngine.websocket() got an unexpected keyword argument`；把 FIN 恒置 true → 报「返回了 'Hel'」 |
| `tools/audit-readme-abi-version.py`（新） | 两个 README 里"当前 ABI"的写法必须等于 header 的 `MN_ABI_VERSION`；历史陈述不受约束；每个文件必须至少命中一次 | README 改回 v16 → 非零退出并打印行号 |
| `tools/audit-python-stubs.py` | 跟随 `Public = _Private` 类别名（`AsyncWebSocketConnector` 是 `_AsyncWebSocketConnector` 的别名，三个 dunder 因此被误报为「无运行时对应物」） | 把别名类的 `__aexit__` 改名 → 红；给 stub 加一个不存在的方法 → 红 |

补强前 `audit-python-stubs.py` 在 HEAD 上是 7 错（其中 3 个是别名误报），现在 0 错。

### 11.5 交付数字

- 九平台产物全量重建并安装，`targets.json abi_version=18`，
  `audit-core-source-fingerprint.py` 9/9 源于同一份 22 文件的源码
  （`af5e2054808a33af8ba42f29e216051e76089ef222f1974c9d8078c1099607db`）；
  linux-x86_64 8,666,672 字节、sha256 `6a6b71869cad59ea`，与重建前逐字节相同（可复现构建）。
- `bindings/python/tests` 760 通过 / 1 skip；`cargo test --workspace` 全绿；
  `cargo clippy` 两个 crate 均 `-D warnings` 干净。
- cp36 wheel 重建后通过 artifact 门禁（abi 18、abi3、sync/redirect/async/websocket 四条路径）。
