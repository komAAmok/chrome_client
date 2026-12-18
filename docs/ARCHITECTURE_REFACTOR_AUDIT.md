# 架构重构审计记录（2026-12-16）

本记录基于 `main` 的 `b5c9e3a`、两个仓库的源码和本机两轮 loopback 测量。它区分源码事实、
本轮测量与尚未验证的判断；它不把当前架构描述成已经完成本任务要求的重构。

## 审计范围与结论

目标仓库已有同步/异步共用的请求准备、传输上下文租约、cookie 生命周期和请求收尾路径；
同步阻塞等待与 asyncio 通知分别实现。Core 仍是唯一协议实现。源码没有显示 Python
同步请求会转入内部线程池，也没有显示普通异步请求使用 Rust 执行器。

因此本轮没有替换执行模型或修改协议行为。loopback 测量只覆盖 HTTP/1.1、1 KiB body，
还没有解释并发吞吐的平台期来自哪个层；cyCronet 的本机构建产物也无法导入，不能做
同机 A/B。没有足够证据声称某个执行架构更快，也没有据此改动请求热路径。

本轮唯一代码改动是修正 `engine.py` 两条注释：Engine 的 `URLRequestContext` 有独立连接
与缓存状态，但 Core 的所有 Engine 共用 `MiniCronetNet` 网络线程。这个结论可在
`core/source/engine.cc` 的 `Engine::task_runner()` 与 Runtime 实现中直接核对。

本机 Chromium checkout 的 `HEAD` 与仓库 `CHROMIUM_REVISION` 相同，版本文件为
156.0.8078.31；但 checkout 当时有多个 `net/`、`base/`、构建文件的本地修改和未跟踪
产物。它只作为当前机器的实现线索读取，没有被本轮修改，也没有被当作干净的 upstream
源码副本。cyCronet 仓库里没有其 bundled Cronet 144 对应的完整 Chromium checkout。

## 两个项目的执行架构

| 维度 | cyCronet（源码观察） | chrome_client（源码观察） | 对本项目的含义 |
| --- | --- | --- | --- |
| 同步请求 | Python 调用 `request_sync` / `request_stream_sync`；Rust 启动 Cronet 请求后，在 Tokio runtime 上阻塞等待 oneshot，并释放 GIL。 | Python `Session.request` 进入 `_send_once`，租用 Engine slot 后走 `_RequestExecution`；原生 `start_and_read` 在一次 `py.detach` 中等待并排空 body。 | 保持同步直接阻塞调用线程的路径；不要为了“统一”把请求改成 async 转同步。 |
| 异步请求 | `future_into_py` 把 Rust future 暴露给 Python；结果通过 oneshot 返回。 | Core 回调通知 asyncio loop；绑定侧按批注册 token，并通过 `call_soon_threadsafe` 通知；普通请求不创建执行器线程。 | 当前异步路径已使用事件通知与批量唤醒；它共享 Core 请求行为而保留 asyncio 等待方式。 |
| 任务调度 | 每个 `PyCronetClient` 创建一个 Tokio 多线程 Runtime。检查到的 Cronet Executor 回调直接调用 `Cronet_Runnable_Run`。 | Chromium ThreadPool 承担 Core 分配的并行任务；所有 Engine 的网络请求任务进入 Runtime 的同一 `MiniCronetNet` task runner。 | 不能把 Tokio 引入目标仓库：`AGENTS.md` 明确禁止其它执行器；cyCronet 的 executor 也不能只凭注释推断出吞吐优势。 |
| 连接与上下文 | 每个 Session 持有 Cronet Engine；保留 Session 才复用该 Engine。便捷模块函数每次创建并关闭 Session。 | 每个 Session 的有界 EngineCache 按传输绑定复用 URLRequestContext；相同绑定复用连接池、TLS session cache、DNS 与 HTTP cache。不同会话隔离。 | 保留按传输身份隔离的上下文和连接复用；不得为提高并发而无条件增建 Engine。 |
| body 与背压 | stream 使用 Tokio `mpsc::unbounded_channel`，回调复制每个 chunk 后发送；已读源码没有通道容量背压。 | Rust 每请求 body 队列有 1 MiB 暂停水位；async facade 另有流体水位、`max_clients` 与可选 `max_active_streams`。 | 目标已有明确背压契约；不要移除或改弱。 |
| 关闭与生命周期 | Session Drop 最多轮询等待活跃请求 30 秒，超时会泄漏 Engine 以避免 use-after-free。 | Rust Request 持有 Engine；Python lease 把 Engine slot 保留到请求结束，流式响应把生命周期延伸到 body reader 关闭。 | cyCronet 的实现是可比较的生命周期案例，但当前目标代码有更细的租约与流式资源边界。 |

cyCronet 的源码位置：`cycronet-build/python/cycronet/_session.py:308-319`、
`_async_session.py:300-309`、`cycronet-build/src/python.rs:61-77, 123-213, 215-302`、
`src/cronet.rs:511-516, 680-706, 1005-1045, 1208-1243, 1258-1308`。cyCronet 仓库
含绑定源码与 Cronet 二进制，没有完整 Chromium 检出；因此无法从该仓库审计 Cronet 内部
连接池实现。

chrome_client 的对应路径：`bindings/python/chrome_client/_python_impl/sessions.py:5500-5653`
（sync）、`:6054-6357`（async）、`:2140-2350`（async state 与事件分发）、
`bindings/python/src/lib.rs:763-809, 859-963, 1098-1167`（阻塞与批量通知）、
`crates/minicronet/src/request.rs:407-410, 846-900, 1135-1188`（请求状态与 body 队列）、
`core/source/engine.cc:223-281, 477-478`（共享 Runtime / 网络线程）、
`core/source/request.cc:133-165`（callback runner 与请求投递）。

## 参考项目运行验证

在 cyCronet 仓库以临时 `CARGO_TARGET_DIR` 运行
`cargo build --release --lib`，Rust 扩展编译完成。导入临时 Python 包时失败：

```text
ImportError: .../cronet_cloak.so: undefined symbol: Cronet_WebSocket_Destroy
```

绑定声明与调用该符号分别位于 `src/cronet_bindings_linux.rs:1912`、
`src/cronet.rs:1689`；`nm -D` 检查本机两份 bundled Cronet `.so` 都没有导出该符号。
构建脚本曾在 cyCronet 包目录生成临时 `.so.pkg`，该文件已删除，随后
`git status --porcelain` 为空。故本轮没有 cyCronet 的真实请求或性能数据。

即使修复导入，两边当前随包的 Chromium/Cronet 版本也不同：chrome_client 状态记录为
Chromium 156 revision `58bcc148f76b8975bbe59f1a6012d4ae409d62a9`；cyCronet 本机
共享库文件名为 `libcronet.144.0.7506.0.so`。未建立逐项匹配的协议配置前，不把两边的
网络行为称为同指纹 A/B。

## chrome_client 当前性能基线

环境：本机 Linux x86_64、CPython 3.12.3、8 个逻辑 CPU；HEAD `b5c9e3a`；Core 为
`core/binaries/linux-x86_64`。命令：

```bash
LD_LIBRARY_PATH=core/binaries/linux-x86_64 PYTHONPATH=bindings/python \
  python3 tools/load-matrix.py --ladder 1,8,32,64,128 --requests 1200 \
  --mode both --shapes small-1k --skip-faults --out <new-json-path>
```

同一命令连续跑两轮。下表给出两轮观测到的最小值至最大值；每格每轮 1,200 个请求，
所有请求都是 HTTP 200，`errors` 为空。吞吐和延迟只适用于这个本机 loopback 形状。
原始输出：[`run1`](perf/architecture-audit-20261216-run1.json)、
[`run2`](perf/architecture-audit-20261216-run2.json)。

| API | 并发 | req/s | p50 延迟 (ms) | p99 延迟 (ms) | CPU 核使用量 | RSS 峰值 (KiB) | 进程线程峰值 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| sync | 1 | 1,446–1,535 | 0.595–0.632 | 1.130–1.181 | 1.00 | 45,328–45,508 | 15 |
| sync | 8 | 2,523–2,684 | 2.662–2.879 | 6.616–7.200 | 1.71–1.73 | 47,112–47,140 | 27–28 |
| sync | 32 | 2,462–2,867 | 10.133–11.565 | 15.965–20.980 | 1.74–1.79 | 49,280–49,312 | 52–53 |
| sync | 64 | 2,335–2,594 | 21.352–24.180 | 28.264–32.771 | 1.65–1.67 | 51,232–51,356 | 84–85 |
| sync | 128 | 2,171–2,379 | 18.760–21.689 | 52.243–52.333 | 1.66–1.69 | 55,044–55,288 | 148–149 |
| async | 1 | 1,212–1,266 | 0.728–0.752 | 1.248–1.461 | 1.12–1.15 | 45,868–45,928 | 14 |
| async | 8 | 2,438–2,611 | 2.306–2.478 | 5.119–5.855 | 1.61–1.62 | 47,112–47,240 | 20–21 |
| async | 32 | 2,525–2,825 | 10.103–11.001 | 15.177–18.023 | 1.54–1.63 | 48,712–48,956 | 20–21 |
| async | 64 | 2,303–2,708 | 21.525–25.971 | 29.425–32.398 | 1.56–1.60 | 49,952–50,564 | 20–21 |
| async | 128 | 2,326–2,636 | 44.969–51.235 | 57.369–60.247 | 1.56–1.57 | 52,460–52,628 | 20–21 |

同步进程的线程峰值包含基准工具的 `ThreadPoolExecutor` 工作线程，不能解释成库为每个请求
创建线程。异步总线程数在本轮 8 到 128 并发间保持 20–21。两轮样本只适合当作当前构建
的粗基线；不能据此断言稳定的性能提升或回归。

线程状态诊断另跑了一格 sync c=32 / 1,200 请求：该次结果为 2,138.6 req/s、p50
12.823 ms；`MiniCronetNet` 采样时在 `ep_poll`，增加 26 个 CPU tick，调用方 Python
线程多数在 `futex_do_wait` 或 `wait_woken`。5 秒 GDB 快照中可见 Python 队列等待、
`epoll_wait` 和大量来自 stripped native library 的 `??` 帧；它没有定位到 CPU 热点。
`strace -f` 汇总 41,983 次 `futex`、8,463 次 `recvfrom` 与 9,622 次 `epoll_wait`，
统计覆盖被跟踪的多个进程，不能归到单一库层。插桩本身也改变执行时序，所以这些是
诊断线索，不与上表的基准值混用。
本机 `perf_event_paranoid=4` 且当前用户没有 root 权限，`perf` 与 eBPF CPU 采样工具
明确返回 unavailable。

因此并发延迟的平台期根因仍未定位。“单网络线程限制吞吐”“Python GIL 限制吞吐”
都仍是待测假设。测量没有覆盖 TLS、H2/H3、代理、长 body、取消压力、跨平台与真实目标端。

## 指纹与功能验证状态

本轮没有改请求序列化、TLS、HTTP、profile、ABI 或连接策略，也没有运行指纹矩阵/完整功能
回归。因此没有新的“重构前后指纹一致”或“全功能通过”结论。当前可复现的状态仍由
`AGENTS.md` 门禁、`docs/PROJECT_STATUS.md` 与已有 review 记录分别承载；历史报告不是本轮
执行证据。

## 后续实施依据

在有可导入的 cyCronet 参考构建前，无法完成用户要求的同机参考对照。下一轮若要改变执行
架构，应先在这台机器定位并取得与绑定 ABI 匹配的 Cronet WebSocket 二进制，再用相同 Python
版本与独立进程 fixture 重跑对照；随后对 chrome_client 的请求路径做 CPU 栈与锁等待归因。
任何后续改动需保持 Chromium 单一网络栈、ABI 契约与现有流背压，并重新跑相应功能、指纹、
性能门禁。
