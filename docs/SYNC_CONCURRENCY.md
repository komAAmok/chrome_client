# 同步（阻塞）客户端的并发模型：瓶颈假设、压测、诊断与优化

本文只针对 `Session`/`Client` 的**同步阻塞**模型。异步侧（`AsyncSession`）的并发边界见
`docs/COMPATIBILITY_BOUNDARY.md` 与 `bindings/python/tests/test_max_clients_gate.py`；
默认配置下两者共用一个 Chromium 网络线程。`MINICRONET_CORE_SHARDS` 可将多个 Engine
分配到不同线程，同一个 Engine 仍然只使用其中一个。

2026-11-27 的 facade 层审计（`prepare_request` 从 118.5 us 降到 82.1 us 等四项）见
[PERF_AUDIT_0.2.20.md](PERF_AUDIT_0.2.20.md)。

工具：`tools/thread-ladder.py`（线程阶梯 + 拐点）、`tools/sync-diag.py`（线程 dump /
锁等待 / 连接池曲线）、`tools/prof-attr.py`（wchan、strace、gdb 栈、cProfile）、
`tools/perf_harness.py`（线路级 fixture，服务端并发计数）。

---

## 0. 这个「同步」到底阻塞在哪里

同步 HTTP 在调用线程进入 `_RequestExecution` 后，按请求形态选择等待方式。

- 普通自动跳转请求由 `start_and_read()` 一次等到响应头并读完整个 body。
- 流式或限制响应大小时，`start_stream()` 先返回响应头，随后按需读取。分块上传走
  `start()`、`upload_write()` 和 `upload_finish()`。两套扩展均在阻塞等待时释放 GIL。
- 关闭自动跳转时，`wait_manual()` 返回单跳或完整响应头。Rust 在进入条件变量等待前
  检查已有响应和终态，避免在通知已到时额外等待一个超时周期。

客户端没有内部 HTTP 工作线程池。调用方可以让多个线程共享一个 Session，阻塞等待期间
其他线程能继续执行 Python。准备参数和创建 Python 响应对象仍会占用 GIL。

请求头缓存命中后，每个请求持有独立的字段列表和查询索引。未修改的请求可以复用
不可变的字段对，`wire_headers()` 仍返回独立列表。追加、替换或删除字段都会清除复用标记。

### WebSocket 限时接收

随包的两个原生扩展都提供 `recv_timeout`。握手等待会从同一截止时间计算每次读取的剩余时间，
超时后取消连接。握手成功后，`recv(timeout=...)` 按每次等待限时。已有事件直接取出，
需要阻塞时释放 GIL，在 Rust 事件队列上等待。只有缺少原生限时方法的兼容对象才使用 Python 后台读取线程。
超时后连接保持可用，已经取出的分片按原顺序放回。下一次 `recv_fragment()` 仍能逐片读取。

[2026-12-25 六轮本地对照](PERF_TEST_AND_LEAK.md)中，64 条同步 WS 连接共减少 64 个额外读取线程，
每次回显 CPU 降低 29.3%。下文阶梯测试记录各自测试时的配置和结果。

---

## 1. 瓶颈假设清单与实测结论

每条都给出验证手段与本次实测值。**被证伪的同样列出来**——它们把优化预算从错误的
方向上拿回来。

### H1 线程数与 CPU 核数不匹配导致上下文切换开销 —— **不成立**

- 验证：`tools/thread-ladder.py` 每格读 `/proc/PID/status` 的
  `voluntary_ctxt_switches` / `nonvoluntary_ctxt_switches`，以及
  `/proc/PID/schedstat` 的 waiting 纳秒。
- 实测（8 核，1 KiB 响应，每格 64 请求）：

  | 线程 | QPS | 用了几个核 | 主动切换 | 被动切换 | sched 等待 |
  | --- | --- | --- | --- | --- | --- |
  | 1 | 363 | 0.91 | 15 | 3 | 0.7 ms |
  | 4 | 309 | 0.82 | 22 | 0 | 2.2 ms |
  | 8 | 489 | 1.53 | 50 | 6 | 6.2 ms |
  | 16 | 457 | 1.57 | 93 | 12 | 11.7 ms |
  | 32 | 482 | 1.81 | 115 | 17 | 8.3 ms |

- 判读：32 线程时 CPU 只用了 1.81 核（8 核的 23%），**被动切换只有 17 次**。
  真正的上下文切换风暴表现为「CPU 打满 + 被动切换暴涨 + QPS 下跌」，三者一个都没出现。
- 结论：**不成立**。线程数不是瓶颈，因为线程大部分时间在 `futex` 上睡着，不参与调度竞争。

### H2 同步 IO 阻塞线程池、队列积压 —— **结构上不成立**

- 这个库没有内部线程池，调用线程自己阻塞。要测的是另一件事：**一个卡住的流式消费者
  会不会拖住同一个 Engine 上的其它请求**（这正是 v7 的线上故障，见
  `docs/PROJECT_STATUS.md` 阶段 1）。
- 验证：一个线程开 `stream=True` 读一块后停住，8 个线程同时打小请求，对照组不停。
- 实测：

  | 场景 | QPS | p50 | p99 |
  | --- | --- | --- | --- |
  | 有卡住的流 | 688 | 9.7 ms | 21.5 ms |
  | 无卡住的流（对照） | 656 | 10.2 ms | 21.6 ms |

- 结论：**不成立**（ABI v8 的每请求独立 callback runner 已经修掉了这个故障）。
  积压如果出现，只会出现在调用方自己的线程池里。

### H3 锁竞争（`_cookie_lock` / `EngineCache._lock`） —— **锁本身不是，但锁里做的事是**

- 验证：`tools/sync-diag.py locks` 把 facade 的两把 RLock 换成计时包装，统计每次获取的
  等待时间与「占线程时间比」。
- 实测（16 线程 × 200 请求）：

  | 锁 | 调用次数 | 累计等待 | p99 | 占线程时间比 |
  | --- | --- | --- | --- | --- |
  | `_cookie_lock` | 403 | 4.7 ms | 0.049 ms | 0.001 |
  | `EngineCache._lock` | 203 | 2.8 ms | 0.069 ms | 0.001 |

- 结论：**锁获取本身不成立**（占比 0.1%）。但顺着这把锁往下挖，发现了一个真实的
  性能缺陷——**锁里的工作量**随会话 cookie 数线性增长：见 H3b。

### H3b（本次发现并修复）每请求重复把整个会话 jar 写回 cookie store

`prepare_request` 无条件把会话 jar 合并成一个新 jar（`merge_cookies`），
`_resolve_cookies` 再把这个合并结果里的**每一个** cookie 写回引擎 store。store 本来
就持有它们（ABI v9 起 jar 是 store 的视图），所以这些写入全是空转，但每次都要拿锁、
每次都要一次 store 调用。

实测（一次请求，warm）：

| 会话 cookie 数 | 修复前 write_through | 修复前耗时 | 修复后 write_through | 修复后耗时 |
| --- | --- | --- | --- | --- |
| 0 | 0 | 17.3 ms | 0 | 12.9 ms |
| 20 | 60 | 20.8 ms | 20 | 11.3 ms |
| 200 | 600 | 172.5 ms | 200 | 82.2 ms |

8 线程并发（warm，96 请求）：

| 场景 | 修复前 QPS | 修复后 QPS |
| --- | --- | --- |
| 空 jar | 537 | 581 |
| 200 cookie | **17** | **352** |
| 200 cookie + 每请求换配置 | 9 | 399 |

普通请求复用已初始化的 store，访问 `prepared._cookies` 时才按需创建空 jar。
传入非空 `cookies=` 时才构造合并视图。当前实现为此类请求单独创建 Engine，依次写入
会话和请求的 Cookie，避免并发请求覆盖同名值。`discard_cookies=True` 则使用空的一次性
Engine。两种请求都无法复用会话的连接，详见[兼容性说明](COMPATIBILITY_BOUNDARY.md)。

同一会话的 `_cookie_lock` 就是 jar 的可重入锁。调用方执行单次替换、删除或清空时，
锁覆盖 jar 修改、写回 store 和可能的回滚。响应吸收和首次填充 store 也使用这把锁。
[回归测试](../bindings/python/tests/test_cookie_request_cost.py)暂停第一次写回，再让另一
线程编辑同名 Cookie，最后同时核对 jar 和服务器读到的请求头。

- 剩余开销：store 里 cookie 数从 0 涨到 177 时，单请求 p50 从 2.16 ms 涨到 3.88 ms。
  这是 Chromium `CookieMonster` 对每个请求做域名/路径匹配的固有成本，不是绑定层能消掉的；
  用同样大小的填充头（2 KiB `X-Pad`）对照，p50 仍是 2.00 ms，说明差距来自 cookie 匹配
  而不是请求头变长。

### H4 连接池耗尽（maxTotal / maxPerRoute） —— **成立，而且是首要瓶颈**

- 本库没有 `maxTotal`/`maxPerRoute`；对应物是 **Chromium 的每 host 组 6 条 HTTP/1.1 连接**
  上限，以及「一个 Engine 一整个 `URLRequestContext`」的 socket 池。
- 验证：`tools/sync-diag.py pool-curve`，服务端观测**同时在飞**的请求数（不是客户端
  自己数的连接数——客户端无法见证自己的天花板）。
- 实测（50 ms 延迟端点，每格 2×线程数请求）：

  | 线程 | 服务端峰值 | QPS |
  | --- | --- | --- |
  | 1 | 1 | 23.1 |
  | 3 | 3 | 61.1 |
  | 6 | **6** | 124.0 |
  | 8 | 6 | 120.1 |
  | 12 | 6 | 130.9 |
  | 16 | 6 | 84.5 |

- 结论：**成立**。峰值在 6 处封顶，线程从 6 加到 16 吞吐不再上升，p99 反而恶化。

  > **归因更正（2026-11）**：上面这一格用的是**同一个 URL** + 延迟主导端点，所以它同时
  > 具备两个天花板，而这个实验分不开它们。异步侧用同一条路径做对照才看清：512 在飞、
  > 1 KiB 响应、同一 URL 时 229 req/s，把 ``cache_mode="no_store"`` 一开就是 1238 req/s，
  > 网络线程 CPU 从 3.98 ms/请求掉到 0.59 ms/请求——**HttpCache 对同一 cache key 只允许
  > 一个 transaction 处在 headers 阶段**（`net/http/http_cache.cc:371-383`），排队在
  > 那里发生，与连接池无关。按不同 URL 数扫描（512 总数）：
  >
  > | 不同 URL 数 | 每 key 深度 | qps |
  > | --- | --- | --- |
  > | 1 | 512 | 173 |
  > | 2 | 256 | 304 |
  > | 4 | 128 | 642 |
  > | 16 | 32 | 1296 |
  > | 64 | 8 | 1261 |
  >
  > 所以「再加线程/再加连接也不会更快」有两种原因，判据不同：**连接池**看服务端同时在飞
  > 的连接数，**HttpCache** 看同一 URL 的并发深度。要测前者，必须让每个 cache key 的
  > 并发深度 ≤6，或者把缓存关掉。
- **怎么突破**（两条都要实测过）：

  | 手段 | 服务端峰值 | 说明 |
  | --- | --- | --- |
  | 单 Engine，12 线程 | 6 | 基线 |
  | 两个 host（两个端口），12 线程 | **24** | 每 host 组各 6 条 |
  | 4 个不同 per-request 配置（4 个 Engine），24 线程 | **24** | 每个 Engine 一个池 |

  注意第二行是 24 而不是 12：两个 host 组各 6 条 = 12 条连接，但服务端看到的是同时在飞
  的**请求**数，`max_engines` 与连接复用叠加后可以更高。这里只陈述实测值。

### H5 DNS 同步解析阻塞 —— **不成立**

- 验证：同一台 fixture，分别用 `127.0.0.1` 与 `localhost`（走 resolver），单线程与
  8 线程各 64 请求。
- 实测：

  | 目标 | 线程 | QPS | p50 | p99 |
  | --- | --- | --- | --- | --- |
  | 127.0.0.1 | 1 | 423.8 | 2.06 ms | 3.49 ms |
  | 127.0.0.1 | 8 | 559.1 | 10.41 ms | 27.66 ms |
  | localhost | 1 | 408.7 | 2.10 ms | 3.92 ms |
  | localhost | 8 | 622.4 | 9.61 ms | 18.61 ms |

- 结论：**不成立**。解析由 Core 自己的 `HostResolver` 完成
  （`net::HostResolver::CreateStandaloneResolver`，`core/source/engine.cc:847`），
  跑在 Chromium 的线程池上，不占用调用线程；有 DNS 缓存，重复请求不重新解析。

---

## 2. 压测方法：线程阶梯与两个拐点

`tools/thread-ladder.py` 每格记录：QPS、p50/p90/p99、p99/mean、服务端峰值、
上下文切换、sched 等待、CPU 核数、fd 峰值。**拐点由数据算，不由人眼看**：

- **吞吐拐点**：线程翻倍但 QPS 增幅 < 20% 的第一个台阶；
- **延迟拐点**：p99/mean 比值超过基线 1.5 倍的第一个台阶。

用比值而不是绝对 p99，是因为延迟主导的形态在每一格都有很大的 p99，绝对值无法跨形态比较。

实测（8 核，`tools/thread-ladder.py`，1 KiB 响应，64 请求/格）：

| 形态 | 线程 | QPS | p50 | p99 | 服务端峰值 | 主动切换 | sched 等待 | CPU 核 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| delay | 1 | 41 | 22.9 | 31.3 | 1 | 21 | 3.7 ms | 0.15 |
| delay | 2 | 82 | 23.2 | 26.2 | 2 | 23 | 3.1 ms | 0.23 |
| delay | 4 | 147 | 24.3 | 30.1 | 4 | 24 | 1.8 ms | 0.41 |
| delay | 6 | 215 | 23.3 | 30.3 | **6** | 38 | 8.2 ms | 0.60 |
| delay | 8 | 221 | 29.3 | 40.0 | 6 | 42 | 3.6 ms | 0.69 |
| delay | 12 | 215 | 46.7 | 52.9 | 6 | 55 | 5.7 ms | 0.64 |
| fast | 1 | 274 | 3.3 | 6.5 | 1 | 17 | 1.3 ms | 0.77 |
| fast | 2 | 433 | 3.8 | 7.3 | 1 | 24 | 1.7 ms | 1.01 |
| fast | 4 | 358 | 8.8 | 22.4 | 2 | 24 | 9.9 ms | 1.01 |
| fast | 6 | 399 | 9.1 | 22.5 | 3 | 47 | 15.5 ms | 1.18 |
| fast | 8 | 645 | 9.5 | 23.9 | 3 | 45 | 3.2 ms | 1.92 |
| fast | 12 | 633 | 14.4 | 29.3 | 4 | 59 | 5.1 ms | 1.98 |

**延迟主导形态**：QPS 在 6 线程处封顶（6→8 只涨 3%），服务端峰值同时锁在 6，之后 p50
从 23 ms 涨到 47 ms。这是连接池限制的典型形状：**吞吐封顶 + 延迟线性恶化 + 服务端峰值
不变**。拐点算法给出 `6 → 8, gain 1.03`。

**快响应形态**：数据不单调（4 线程比 2 线程低），拐点算法报 `2 → 4, gain 0.83`。这个数字
**不能当成结论**：快响应的单格样本量小、噪声大，服务端峰值只有 1–4（请求来不及重叠）。
它说明的是「这个形态测不出稳定的拐点」，而不是「2 线程最优」。要判断连接池必须用延迟
主导的形态。

两个形态共同说明的一点：**CPU 全程没有超过 2 核**（8 核机器），sched 等待始终在 10 ms
以内。真正的上下文切换风暴不会是这个样子。

**阶梯的两个陷阱**（都在代码注释里）：

1. 每格之前必须把 fixture 的计数器 reset 并等它排空，否则上一格的峰值会漏进来。
2. 快响应形态看不出连接池天花板——必须换延迟主导的端点，否则会把「请求来不及重叠」
   误读成「连接池只有 2 条」。

---

## 3. 诊断手段（jstack / visualvm 的对应物）

| Java 生态 | 本库 | 命令 |
| --- | --- | --- |
| `jstack` | 全线程 Python 栈采样 | `tools/sync-diag.py dump --threads 8` |
| VisualVM 锁视图 | facade 锁等待统计 | `tools/sync-diag.py locks --threads 16` |
| 连接池活跃/等待曲线 | 服务端并发峰值曲线 | `tools/sync-diag.py pool-curve --ladder …` |
| JFR / async-profiler | `perf`（需权限）/ gdb 栈 | `tools/prof-attr.py perf` / `stacks` |
| 线程状态 | wchan + CPU ticks | `tools/prof-attr.py threads` |
| 系统调用 | `strace -c` | `tools/prof-attr.py syscalls` |
| 锁内热点 | cProfile | `tools/prof-attr.py pyhot` |

`dump` 的实测输出（8 线程 × 4 次采样，每线程取栈顶）：

```
count  top frame
28     sessions.py:2614 in _send_on_slot     <- 阻塞在 Core 调用里，正常
17     perf_harness.py:248 in _respond       <- fixture 线程，不是被测对象
6      perf_harness.py:88 in _read_request
4      selectors.py:415 in select            <- fixture 的 accept 循环
```

判读规则：栈顶在 `_send_on_slot` / `await_response` / `start_stream` 是**正常的同步
阻塞**；栈顶在 `_cookie_lock` / `_lock` 上面才是**facade 锁等待**，那种等待加线程只会更糟。

---

## 4. 优化方向（按实测收益排序）

| 方向 | 实测结论 | 建议 |
| --- | --- | --- |
| **连接池 / 并行度** | 每 host 6 条是硬顶；多 host 或多 Engine 能线性放大（6 → 24） | 需要更高单 host 并发：上 HTTP/2；多目标：多 host 天然并行；需要更多独立池：不同 per-request 配置命中不同 Engine（`max_engines` 要 ≥ 用到的配置数） |
| **cookie 开销** | 已修：200 cookie 场景 17 → 352 req/s | 长会话里避免累积无用 Cookie。`discard_cookies=True` 只隔离本次请求，会话 store 保留原值 |
| **每请求换配置** | 每次重建一个 `URLRequestContext`（实测 40 请求 41 次 build） | 别把「按请求切换的配置」当免费参数（`docs/LESSONS.md` 29） |
| **线程池参数化** | 本库无内部线程池；拐点由连接池与 Engine 数决定 | 调用方线程数配到「每 host 6 × host 数 × Engine 数」附近即可，再高只增 p99 |
| **超时与重试退避** | 6 类故障全部按 deadline 终止，无挂起、无 fd 泄漏 | 一定要设 timeout；`RetryStrategy` 有 backoff/jitter，别用固定间隔 |
| **批量合并请求** | 未测（本库没有批量 API） | 需要批量的场景应在服务端做，或上 HTTP/2 多路复用 |
| **局部异步化（同步→异步边界）** | 同步/异步共用同一网络线程，异步不增加并行度，只减少线程 | I/O 密集且线程数远超连接数时换 `AsyncSession`；CPU 密集时同步线程池更合适 |

### 同步→异步的边界怎么划

判据不是「哪个更快」，而是**线程在等什么**：

- 线程 90% 时间阻塞在 `await_response`（实测 `stacks` 子命令可见）：等待占主导 → 换
  `AsyncSession`，用协程替代线程，省下的是**线程栈与调度**，不是网络时间；
- 线程大量时间在 Python 侧（`pyhot` 里 facade 占比高）：换异步没有收益，那是 CPU 工作；
- 线程数已经接近「每 host 6 × host 数」：再多的线程只是在连接池前排队，换异步同样无效，
  该做的是加 host 或上 HTTP/2。

---

## 5. 复现命令

```bash
export LD_LIBRARY_PATH=core/binaries/linux-x86_64
export PYTHONPATH=bindings/python

# 线程阶梯 + 两个拐点（含上下文切换 / sched 等待 / 服务端峰值）
python3 tools/thread-ladder.py --ladder 1,2,4,6,8,12,16 --requests 96 \
    --shapes fast delay --out docs/perf/thread-ladder.json

# 连接池天花板曲线（延迟主导形态，否则看不出重叠）
python3 tools/sync-diag.py pool-curve --ladder 1,3,6,8,12,16

# facade 锁等待
python3 tools/sync-diag.py locks --threads 16 --requests 200

# 线程栈采样（jstack 对应物）
python3 tools/sync-diag.py dump --threads 8 --samples 6

# 分层归因
python3 tools/prof-attr.py threads --concurrency 8 --requests 120
python3 tools/prof-attr.py pyhot   --concurrency 8 --requests 160
python3 tools/prof-attr.py syscalls --shape small-1k --concurrency 16
python3 tools/prof-attr.py stacks  --concurrency 8 --seconds 20

# cookie 开销回归
python3 -m unittest bindings.python.tests.test_cookie_request_cost -v
```

---

## 5.5 优化实施记录：缓存 .netrc 路径展开

H1/H3 的实测把 `prepare_request` 拆开之后，最贵的一项不是锁、不是 cookie，而是
**每请求一次的 `.netrc` 路径解析**。

### 问题

`get_netrc_auth` 每请求都跑一遍：

```python
for candidate in candidates:            # ~/.netrc, ~/_netrc
    path = os.path.expanduser(candidate)
    if os.path.exists(path):
        break
```

`expanduser` 在 `HOME` 未设置时会退到 `pwd.getpwuid`——**容器和 CI 里这是常态**，
本会话也是（`HOME=None`）。实测：

| 场景 | `expanduser` 单次 | `get_netrc_auth` 单次 |
| --- | --- | --- |
| `HOME` 未设置 | 0.047 ms | **0.15 ms** |
| `HOME` 已设置 | 0.0009 ms | 0.0014 ms |

每请求 0.15 ms，占 2.08 ms 请求的 7%；在异步侧，它占每个协程同步前缀的 0.92 ms
（前缀总共 1.15 ms）。

### 修改

只缓存**展开结果**，不缓存存在性检查：

```python
_netrc_candidates_cache = {"key": _UNSET, "paths": None}

def _netrc_candidates():
    key = (os.environ.get("NETRC"), os.environ.get("HOME"))
    cached = _netrc_candidates_cache
    if cached["key"] == key:
        return cached["paths"]
    ...展开并缓存...
```

两个设计决定，都有测试守着：

1. **只缓存展开，不缓存 `stat`。** 一次 `stat` 约 0.005 ms，而它是进程运行期间
   **会变**的部分。把存在性也缓存掉，等于让运行中新建或删除的 `.netrc` 永远不被发现。
   （第二轮在 §5.6 里把「未命中」单独缓存了一秒：普通文件系统上仍然不值得，
   但慢文件系统上两次 ENOENT stat 会变成 3.09 ms/请求。）
2. **`_UNSET` 哨兵而不是 `None`。** 第一版把「查过了，没有文件」记成 `path=None`，
   于是这个状态和「还没查过」无法区分——**最常见的无 `.netrc` 场景反而每请求重查**。
   实测那一版 `_netrc_path` 仍是 0.15 ms/次，等于没优化。这是本次唯一一次
   「改了但没生效」，靠直接测量 `_netrc_path` 单次耗时才发现。

### 效果（交错 A/B，各 6 轮）

| 指标 | 缓存前 | 缓存后 | 变化 |
| --- | --- | --- | --- |
| 单请求 p50（16 B body） | 2140 us | **1739 us** | **-18.7%** |
| 8 线程吞吐 | 661 req/s | **878 req/s** | **+32.9%** |
| `prepare_request` 本身 | 156 us | **38 us** | -75.5% |
| 异步同步前缀 / 协程 | 1.15 ms | **0.23 ms** | -80%（256 协程省 236 ms 循环时间） |

### 剩余开销的归属（优化后重新分解）

| 步骤 | p50 | 占请求 |
| --- | --- | --- |
| `start_stream`（原生，等响应头） | 1.12 ms | 51% |
| `read_body`（原生，等 body） | 0.56 ms | 26% |
| `prepare_request` | 0.067 ms | 3.1% |
| `_lease` | 0.054 ms | 2.5% |
| `_finalize` | 0.054 ms | 2.5% |
| 其余 | — | 15% |

**结论：Python 侧已经不再是瓶颈**，87.7% 是两次原生等待。继续压 Python 层的收益上限
是每请求 0.2 ms 左右。把两次等待合成一次需要 Core 提供「连 body 一起返回」的入口，
已作为 ABI 提案登记在 `docs/NEXT_STEPS.md`「提案：两项性能 ABI 改动」§二，
预期收益约 0.5 ms/请求（-24%）。

### 对照组：与 `http.client` 的差距

| 客户端 | p50（16 B） |
| --- | --- |
| `http.client` | 318 us |
| 本库（优化后） | 1739 us |

差距不是 Python 开销（38 us），而是**每请求两次跨线程唤醒**（网络线程 → 等待线程），
以及 Chromium 自己的请求生命周期。这是这个架构的固有成本，不是缺陷。

---

## 5.6 优化实施记录：缓存 `.netrc` 的「未命中」

§5.5 之后剩下的每请求文件系统成本，是**两次 ENOENT `stat`**（`~/.netrc`、
`~/_netrc`）。普通盘上只有几微秒；但在 `stat` 单次 1.58 ms 的挂载点（本项目实测的
`hpvs_fs`，`/home/user` 就在这里）上，`prepare_request` 变成 **3.09 ms/请求**，
超出 80 us 预算 39 倍——报告里的 R4，没有任何代码回归，纯粹是文件系统特性。

### 修改

只缓存**未命中**，命中路径完全不动：

```python
_NETRC_MISS_RECHECK_SECONDS = 1.0
_netrc_miss_cache = {"entry": _UNSET}          # (paths, expires)

def _netrc_path():
    paths = _netrc_candidates()
    entry = _netrc_miss_cache["entry"]
    if entry is not _UNSET and entry[0] == paths and _netrc_now() < entry[1]:
        return None                            # 窗口内不再 stat
    for path in paths:
        if os.path.exists(path):
            _netrc_miss_cache["entry"] = _UNSET
            return path                        # 命中仍每次 stat
    _netrc_miss_cache["entry"] = (paths, _netrc_now() + _NETRC_MISS_RECHECK_SECONDS)
    return None
```

三个约束：

1. **只缓存未命中。** 无 `.netrc` 是常态，也是最贵的那条路；文件存在时本来就要
   解析（`netrc()` 内部自己还会 stat），多一次 stat 是噪声。
2. **删除和修改立即生效。** 命中不缓存，且每次都重新解析文件，所以吊销或改密码
   不受这一秒影响。只有「运行中新建 `.netrc`」最多晚一秒被发现（requests 是下一次
   请求就发现）——这是缓存唯一的行为代价，写在常量的注释里。
3. **槽里放一个 tuple。** `(paths, expires)` 一次赋值，线程不会把一组候选路径和
   另一组的截止时间配在一起。

### 效果（同一台机器，60 次 `prepare_request`，`HOME` 下无 `.netrc`）

| 场景 | 修改前 | 修改后 |
| --- | --- | --- |
| 普通 `stat` | p50 19.2–29.0 us，120 次 stat / 60 请求（3 轮） | p50 19.8–20.2 us，2 次 stat / 60 请求（3 轮） |
| `os.path.exists` 注入 1.5 ms 延迟 | p50 **3234–3265 us**（3 轮） | p50 **19.8–20.2 us**（首个请求 3.40–3.58 ms 付一次） |

普通盘上差别落在噪声里（两次 stat 只有几微秒，p50 的 19 us 与 20 us 不可区分）；
慢盘上是约 160 倍。回归测试 `test_netrc_cache.test_a_slow_stat_does_not_reach_every_request`
用 `os.path.exists` 里的 1.5 ms sleep 复现慢盘，断言 30 次 `prepare_request` 只 stat
一次且 p50 < 500 us，这样这条性质不再依赖某台机器的文件系统。

---


## 7. 线程池并发会不会死锁

结论：**在 32 种压测形状下都没有死锁**。但这不等于"随便用"，有三条真实边界，
其中一条是本项目历史上真实发生过的死锁。

### 7.1 为什么能共享一个 Session

同步路径阻塞时走 `py.detach` 释放 GIL，所以多个线程能真正并行等待；
`EngineCache` 用 `RLock` 包住查表；Engine 本身是 `Arc<EngineInner>` 且
`unsafe impl Send + Sync`（依据是 Core ABI 的线程安全契约）。

### 7.2 实测（`faulthandler` + 硬看门狗，挂住就 dump 而不是干等）

| 形状 | 结果 |
| --- | --- |
| `ThreadPoolExecutor(8/32/64)` 共享一个 Session | OK |
| 每线程一个 Session，32 worker × 64 task | OK |
| 卡住的流式消费者 + 8 worker 打同 Session（v7 那个 P0 的形状） | OK |
| 嵌套线程池（池内任务再开池） | OK |
| 16 worker 在飞时 `close()` | OK，无线程残留 |
| 16 worker × 64 个 stream/abandon 任务 | OK |
| 5 轮 × 32 worker × 128 task | OK，fds 5 → 17 后稳定 |
| 16 worker × 32 个全部超时的请求 | OK |
| `max_engines=1` + 每请求换配置，16 worker | OK |
| 4 worker × 200 排队任务 | OK |
| 同步线程池 + asyncio 循环同时跑 | OK |
| 阻塞的 `response` hook / 慢 `content_callback` | OK |
| hook 抛异常 | OK，会话事后仍可用 |
| 64 个 Session 分散在 16 worker | OK，fds +0 |

### 7.3 三条真实边界

**1. fork 会死锁——但已经变成快速失败。** 这是本项目历史上唯一的真死锁：
`Runtime` 是进程级单例，fork 后子进程继承了**已死**的 `ThreadPoolInstance` 与
`network_thread_`，而 `ThreadPoolInstance::Get()` 仍返回非空，于是不会重建；
任何网络调用永久阻塞。现在 C++ 侧有 `pthread_atfork` 守卫（
`docs/FORK_SAFETY_PATCH.md`），实测：

| 场景 | 结果 |
| --- | --- |
| fork **之前**没有 engine | 子进程正常，`ok 200` |
| fork **之后**子进程新建 Session | `RequestException: InitializationFailed`（快速失败） |
| fork **之后**子进程复用父 Session | `RequestException: InitializationFailed` |

所以进程池必须用 `spawn` 或 `forkserver`，这是 `test_process_pool` 断言的东西。

**2. GIL 与 Rust Mutex 的加锁顺序。** 也曾真实死锁过：`schedule_event` 在
edition 2021 下跨调用持有 `MutexGuard` 再抢 GIL，约 1/3 概率挂死（
`docs/PROJECT_STATUS.md`「其它已修复」）。当前实现是**先放锁再抢 GIL**——
`install_event_bridge` 里 `Python::attach` 之前不持有任何锁。

**3. 在事件循环里调用同步 API。** 这不会死锁，但会把整个循环卡住：实测三个连续
`Session.get()` 在协程里耗时 0.69 s，期间循环一次都没 tick。库会发一次
`RuntimeWarning`（`_warn_if_blocking_the_loop`），但拦不住——同步 API 必须阻塞。

### 7.4 怎么用才对

| 做法 | 判断 |
| --- | --- |
| 一个 Session 共享给线程池 | ✅ 支持，也是文档推荐的用法 |
| 每线程一个 Session | ✅ 也可，但会各自建 Chromium 上下文（更贵） |
| `ProcessPoolExecutor(mp_context=spawn)` | ✅ 必须显式 `spawn`/`forkserver` |
| 默认 `fork` 的进程池 | ❌ 子进程必然 `InitializationFailed` |
| 在协程里调 `Session.get()` | ❌ 卡住整个循环，改用 `AsyncSession` |
| 在 hook 里做长耗时同步工作 | ⚠️ 占住该 worker（不阻塞其它 worker），但拖慢该请求 |

线程数本身不需要超过「每 host 6 × host 数 × Engine 数」，再高只是排队（§4 H4）。

---

## 6. 结论


1. **首要瓶颈是每 host 组 6 条 HTTP/1.1 连接**，不是线程、不是锁、不是 DNS、不是 GIL。
   线程加到 6 之后 QPS 封顶、p99 继续恶化，是线程在连接池前排队。
2. **上下文切换不是问题**：32 线程时 CPU 只用 1.81 核，被动切换 17 次。
3. **锁获取不是问题**（占线程时间 0.1%），但**锁里做的事**曾经是：每请求把整个会话 jar
   写回 store，200 cookie 场景把 8 线程吞吐从 581 打到 17 req/s。已修复（352 req/s），
   并有 8 条回归测试 + 变异验证。
4. **DNS 不阻塞调用线程**：Core 自己的 `HostResolver` 跑在 Chromium 线程池上。
5. **同步模型没有内部线程池**，所以「线程池队列积压」在本库里没有对应结构；积压只会在
   调用方自己的池里。
6. **同步→异步的价值是省线程，不是提吞吐**：两者共用同一条网络线程，并行度上限由连接池
   与 Engine 数决定。
