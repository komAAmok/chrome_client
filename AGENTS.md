# AGENTS.md — 在这个仓库里工作的约束

本文件是**强制规则**，不是建议。任何自动化代理（coding agent）与人类贡献者都适用。
开始改动前先读本文件与 [docs/LESSONS.md](docs/LESSONS.md)；后者解释了每条规则
是被哪个真实缺陷换来的。

---

## 0. 先确认自己在改什么

1. `git status --porcelain` 必须是干净的，或有你明确知道的改动。
2. 读 `docs/PROJECT_STATUS.md`（当前状态与门禁表）与 `docs/NEXT_STEPS.md`（未完成项）。
   文档与代码冲突时，**以代码和门禁为准**，并把文档改对。
3. 涉及版本、ABI、profile 的改动，先读 `docs/LESSONS.md` 对应条目。

---

## 1. 架构边界（不得跨越）

```
Python (PyO3) ─┐
Rust ──────────┼─> minicronet ─> minicronet-sys ─> libminicronet (Chromium C++)
Go (cgo) ──────┤
Node (N-API) ──┘
```

- `libminicronet` 是**唯一**的 TLS / HTTP/1.1 / HTTP/2 / HTTP/3 / QUIC / WebSocket /
  HTTP·SOCKS 代理实现。不得引入第二套网络栈。
- 绑定层（Python / Go / Node）**只做**类型、参数、错误、生命周期转换。
  禁止在绑定里实现协议、重试语义、TLS 行为。
- Rust 层只负责 C ABI 声明、所有权、回调、取消、超时、错误映射。
- 禁止引入 Tokio / async-std / 其他执行器。

### 1.1 归属判定：能在 Core 或 Rust 做的，禁止在绑定层做

**主判据（先回答这一句，再看后面的解释）**：

> **换一个语言重写这个绑定，这段代码要不要再写一遍？**
> **要 → 属于绑定层。不要 → 属于 Core。**

这个问题是设计出来的，不是修辞：它不要求你判断"这段代码像不像协议逻辑"，
只要求你做一次假想实验——想象一个 Go 或 Node 的绑定，问自己会不会照着写一遍。
答案通常立刻就有，而且不同的人给同一个答案，因为它问的是**重写的成本归属**，
不是代码的观感。

配套的两个追问，用来处理"要重写但重写的不是语义"的情形：

- **重写这一遍，会不会和 Python 版的结论不一致？** 会 → 属于 Core（这是规范）。
  不会，因为两边的差异只来自语言本身（异常类型、迭代器形状）→ 留在绑定层。
- **两个实现出现分歧时，谁是错的？** 如果这个问题的答案需要再看一遍 RFC 或者再看一遍
  Chromium 源码才能回答，那它就不该有第二份实现。

一句话概括：**只要"正确答案"独立于绑定语言，它就该在 Core；只有"表达方式"属于
绑定语言。**

架构图不是建议，是**归属表**。任何一段逻辑，先问上面那一句；只有确认下层
做不到，才允许写在上层。

#### 五条判据（解释，不是主判据）

下面五条是主判据的**展开**，用来说明"为什么这样判"，而不是逐条打勾：

| 序 | 判定 | 归属 |
| --- | --- | --- |
| 1 | Chromium 已经知道、只是没经 ABI 送出来 | 扩 **ABI + Core**，不是绑定层猜 |
| 2 | 需要解析/校验 HTTP、TLS、帧、cookie、字符集等规范 | **Core**（由 Chromium 或其既有工具类承担） |
| 3 | 需要知道协商结果、连接状态、缓存命中、重定向链 | **Core** 经 ABI 报告 |
| 4 | 跨语言都要一致的规则（规范表、拒绝条件、错误分类） | **Core**，一处实现 |
| 5 | 只与语言运行时有关：类型、异常映射、GC、迭代器、`with`/`await` 语法 | **绑定层** |

它们的共同理由是同一个：这五条里前四条描述的都是"重写一遍会重写同一份规范"，
只有第 5 条描述的是"重写一遍只是换语言表达"。**五条如果能推出主判据，用主判据；
推不出来的时候，是判据不够用，不是主判据错了。**

#### 反面清单（看到就应当下沉）

- 绑定层从原始字节重新解析出 Core 已经解析过的语义。
- 绑定层维护一份 RFC 规则表、禁止头清单、状态码映射表。
- 绑定层为了「知道下层状态」而保留一份镜像并做对账。
- 同一个规范判断在 Python / Go / Node 各写一遍。

#### 允许留在绑定层的

requests/curl_cffi 的 API 形状（`session.cookies` 是可变的 jar、`stream=True`
返回可迭代对象）、Python 异常类型选择、冻结的配置对象、参数名与默认值。

**这些之所以留下，不是因为"它们是 API 不是协议"，而是因为按主判据问一遍会得到
"要重写"：** Go 的绑定也要有自己的 cookie jar 类型和迭代器形状。判据和解释在这里
是一致的，不是两套规则。

#### 下沉时的强制要求

- Core 新增的拒绝/解析行为，必须在 ABI 头文件写明契约（哪些值合法、失败返回
  哪个 `mn_result_t`），并同步 `crates/minicronet-sys` 的布局测试与导出表。
- 绑定层保留的**唯一**理由是「下层当前做不到」，必须在代码注释里写出**具体的**
  下层缺口与复核位置（文件:行）；缺口消失后该注释与代码一起删除。
- 不得以「为了不动 ABI」为由把规范逻辑留在绑定层——ABI 的版本号就是为此存在的。
- 下沉必须由 `tools/audit-layer-ownership.py` 复核（见第 5 节），该门禁列出所有
  待迁移项，新增一个就红。

## 2. ABI 规则

- `core/abi/minicronet.h` 是**唯一** ABI 来源。当前 ABI v20，**36** 个导出符号
  （v11 只追加了 `mn_engine_config_t.max_sockets_per_group`，没有增删符号；
  v12 追加了 `mn_request_negotiated_protocol` 与 `mn_request_ech_status` 两个 getter，28 → 29；
  v13 追加了 `mn_engine_capabilities` 与 `mn_capability_t`，29 → 30；
  v14 追加了 `mn_platform_user_agent_group` 与 `mn_platform_hint`，30 → 32；
  v15 追加了 `mn_header_disposition`，32 → 33，并在 `mn_request_config_t`
  末尾追加 `header_policy`（`mn_header_policy_t`，默认 REJECT）。
  结构体大小不变：该字段落进 `strip_authorization_on_cross_origin_redirect`
  之后的既有 padding，x86_64 仍为 152 字节、i686 仍为 100 字节，
  由 `audit-abi-layout.py` 逐字段核对）。
  v16 追加了 `mn_engine_set_wakeup_batch` 与 `mn_request_set_wakeup_token`，32 → 35 中的
  最后两个；结构体布局不变，两处都是新增符号。契约写在头文件里：回调在 Core 线程上运行、
  携带调用方 token、一次批里同一 token 至多出现一次、没有 token 的请求行为与 v15 完全一致。
  v17 不增删符号，只把 `mn_header_disposition` 对 `transfer-encoding` 的答复从
  `SETTABLE|DROPPED` 收紧为 `DROPPED`：固定 body 加调用方 TE 会同时写出 `Content-Length`
  与 `Transfer-Encoding`，那是 RFC 9112 §6.1 要求拒绝、真 Chrome 产生不出的组合。
  能力位只报告 ABI **能兑现**的能力：位 1 是保留的，因为 `proxy_chain` 存不出多跳链。
  v18 不增删符号，在 `mn_websocket_config_t` 末尾追加 `max_send_queue_bytes` 与
  `close_timeout_ms`（两个 u32，x86_64 上 136 → 144 字节，距偏移 136/140），并新增
  `MN_ERROR_BACKPRESSURE = 16`。两者默认 0，等于 v17 的行为。契约也写进头文件：
  `MN_WEBSOCKET_MESSAGE_CONTINUATION` **不会**出现在 `mn_websocket_message_fn` 的
  `type` 上——Core 把 continuation 解析成它所延续的那条消息的类型，因为 Chromium 只对
  分帧消息的**首帧**改写 opcode（`net/websockets/websocket_channel.cc:834-841`），
  绑定层按枚举猜过一次，两个扩展猜出了相反答案。
  32 位下该结构体为 88 字节（由 x86_64 布局去掉 4 个指针宽度推得），**没有**用 i686
  工具链实测过，改动它之前先实测。
  v19 不增删导出符号；在 `mn_request_config_t` 末尾追加 `request_context`、
  `suppressed_headers` 与 `suppressed_header_count`，把请求上下文推断和默认头抑制意图
  交给 Core 统一处理。结构布局由 `audit-abi-layout.py` 对 `minicronet.h` 与 Rust FFI
  逐字段核对。
  v20 追加 `mn_family_profiles`，返回 Core 所有的 capture-derived 非 Chrome
  family/platform JSON catalog；指针在库生命周期内有效，绑定不得修改或复制为第二份协议
  表。Edge 及未来 family 的 Engine 创建按 catalog 选择精确 platform，缺失平台或 Core
  无法表达的组合返回 `MN_ERROR_PROFILE_UNSUPPORTED`。
- 结构体变更必须同时更新：头文件、`crates/minicronet-sys/src/lib.rs` 的 `#[repr(C)]`
  声明与布局测试、`core/exports/minicronet.{def,exports,lds}`。
- 每个 config 结构体以 `size` + `version` 开头，两者都要校验。
- 任何 create 函数的 out-param 必须在**所有**返回路径上先置空。
- 回调指针只在调用期间有效，不得保留。
- **Engine 生命周期**：request 与 WebSocket 各自持有创建它们的 `Engine` 的
  `scoped_refptr`（`core/source/minicronet/request.h`、`websocket.h`），所以释放
  最后一个 engine 句柄**不会**拆除仍有请求注册的 `URLRequestContext`——实测：
  `start()` 后立刻 `close()` 会话并 `gc.collect()`，请求照常返回 200。Chromium 那条
  「仍有 URLRequest 注册就 abort」的断言因此不可达。
  规则仍在，但它是**调用方的责任**而不是运行期约束：完成或取消在飞的请求再释放
  engine，否则该上下文只为这一个请求活着，既不在任何缓存里，也复用不到它的 socket
  池与 TLS session cache。
- ABI 不携带的信息（例如协商到的协议版本）**不得由绑定层编造**。

## 3. 版本与常量

- 发布版本只存在于根 `Cargo.toml` 的 `workspace.package.version`。
  需要版本号时调用 `tools/version.py`，**禁止**写第二份字面量。
- Core 的版本串由 `tools/sync-core.sh` 生成
  （`core/source/minicronet/minicronet_version_generated.h`）；提交的是
  `0.0.0-generated` 占位符，构建时覆盖。不要手改那个文件。
- 平台相关分支用 `BUILDFLAG(IS_WIN/IS_MAC)` 与 `ARCH_CPU_*`，禁止硬编码平台令牌。
- 随机数只能来自 Chromium/BoringSSL/QUICHE 的 CSPRNG。禁止固定种子；
  profile 只能固定**概率分布常数**，不能固定种子。

## 4. 绝对路径

- 禁止把开发者本机绝对路径写进任何提交的文件。
- Chromium 检出位置通过 `CHROMIUM_SRC` 覆盖；默认值由 `tools/core-paths.sh` 解析
  （`source` 它，不要执行）。
- 工具链位置用 `CHROMIUM_TOOLCHAIN` / `OSXCROSS_TARGET` / `XWIN_ROOT`。

## 5. 门禁（提交前必须全绿）

```bash
tools/audit-abi.sh
python3 tools/audit-abi-layout.py
# Section 1.1 is an ownership table, so it needs a check rather than trust: this
# gate finds bindings that re-parse what the Core already parsed, or keep a spec
# table the Core could enforce once. Every such site must be listed in the gate's
# KNOWN map with the specific Core gap that blocks the migration and where to
# re-check it; a new one fails, and so does an entry that no longer matches.
python3 tools/audit-layer-ownership.py
tools/audit-readme.sh
# It also runs tools/audit-readme-tables.py, which compares the capability
# tables between README.md and README.en.md: row and column counts plus the
# architecture names, not the prose. A row added to one language only is how
# ARMv7 ended up documented as having a wheel in Chinese and not existing in
# English.
tools/audit-pypi-metadata.sh
# 版本号门禁曾扫 README 却不扫 docs/PROJECT_STATUS.md，那里漂移了两版；同一条缝隙在
# ABI 版本上又开了一次：audit-abi.sh 把 header、ABI_VERSION、FFI crate 与三份导出表
# 钉在一起，却没人读 README 里那句"ABI 当前 v16"，于是两个 README 落后两版而全部门禁
# 是绿的。它只认"当前"的说法（"ABI 当前 v<N>"、"稳定 C ABI v<N>"、"ABI is v<N>"），
# 历史陈述如"ABI v11 只有一个期限"必须留在它讲述的那个版本上。
python3 tools/audit-python-stubs.py
# The facade's docstrings contain executable examples, and nothing ran them: the
# abi_version() example documented "8" for two releases after the header said 10,
# and the same text was published in the stub and in the generator's template.
# An example that cannot run honestly carries "# doctest: +SKIP" and says why.
LD_LIBRARY_PATH=core/binaries/linux-x86_64 \
  PYTHONPATH=bindings/python python3 tools/audit-doctests.py
python3 tools/audit-extra-fp.py
# The keyword surface itself is pinned: every parameter of BaseSession.__init__,
# AsyncSession.__init__ and both request() methods must carry a verdict, and the
# sixteen keywords removed in 0.3.0 (ja3/akamai/perk, interface, doh_url,
# curl_options, max_recv_speed, max_redirects, dns_over_tls, dns_padding, quote,
# thread, debug, referer, multipart, accept_encoding) must stay absent. A new keyword without a
# verdict fails, and so does a removed one that comes back.
# It also pins HTTPAdapter: the four constructor arguments (INERT here, and
# deleting them would TypeError a caller while no test notices) and the six
# hooks a subclass overrides.
python3 tools/audit-compat-surface.py
# Two constructors that accept the same option NAME are not accepting the same
# option: a differing default is a different behaviour, and for platform= that is
# a different User-Agent group and a different sec-ch-ua-platform. Neither
# constructor is keyword-only either, so the ORDER is part of the contract --
# inserting a parameter before an existing one silently changes what an existing
# positional call means (measured: AsyncSession(*([None]*37+[8])) started
# binding 8 to host_mapping).
python3 tools/audit-session-parity.py
# The request header block had no byte-level baseline: the profile gates compare
# captures and sources, but nothing compared the default block itself, and a
# baseline captured in the same run cannot see a header disappearing from every
# arm at once. Pinned in profiles/<profile>/h1/request_head.txt; --record
# rewrites it deliberately. Field ORDER is compared too, because a set diff
# cannot see a swap.
python3 tools/audit-frozen-headers.py
# discard_cookies runs the request on its own engine, which is the only way to
# honour it on M156 (docs/TBD_VERIFICATION.md, T-1). Two wire properties follow
# from that and belong to this implementation, not to Chromium: no TLS
# resumption, and an empty HTTP cache. This gate pins both, because losing them
# would look like a performance win in every other number.
python3 tools/audit-discard-fingerprint.py
# The three gates above are only worth their run time if they fail when the thing
# they pin moves. This breaks each of them on purpose -- a changed default header,
# a reversed header order, a diverging AsyncSession default, a missing option, and
# a discard request back on a shared engine -- and requires all five to go red.
tools/mutation-fingerprint-gates.sh
# The per-profile request header set is generated from the h1 captures, so a
# stale table or a capture that stopped agreeing with its five siblings has to
# fail here rather than show up as a fingerprint mismatch on the wire.
python3 tools/audit-client-hints.py
# That gate pins the Python copy against the captures. The Core keeps a second
# copy of the same 73 header blocks (kBrowserHeaderSet_0..72), generated from
# profiles/normalized_profiles.json by a different script, and nothing compared
# the two: one generator dropping a field and the other not agreed with itself on
# both sides. Names, values and ORDER are compared here, because order is part of
# the fingerprint.
python3 tools/audit-header-table-parity.py
# Every curl_cffi extra_fp knob must carry an explicit verdict: curl_cffi
# simulates Firefox and Safari too, so some knobs have no counterpart in a
# Chrome-only, Chromium-backed client. A new knob without a verdict fails.
python3 tools/audit-python-typing.py
# The two wheels ship one Python package, so every name the facade reads has to
# exist in both extensions. Two shipped defects came from this: ABI v14 added
# PyEngine.platform_identity to the modern crate only (a session with
# impersonate= then died on the cp36 extension with an AttributeError the facade
# reported as a Core failure), and PyResponse carried reason_phrase /
# header_fields / http_version as pyo3(get) fields on the modern side only
# (Response.http_version was None for every response on the cp36 wheel). This
# compares both: the PyEngine methods the facade calls, and the attribute set of
# every pyclass present in both crates. It also compares the module-level
# surface -- every registered `wrap_pyfunction!` and `module.add` -- because
# ABI v15 moved the header table into the Core and the facade reaches it
# through one module function the method scan would never see.
python3 tools/audit-binding-surface.py
tools/audit-core-binaries.sh
tools/audit-core-inputs.sh
python3 tools/check-cross-toolchains.py --lock-only
# Whether each artifact was built from the sources this tree holds now. The
# manifests carry core_sources_sha256 for exactly this comparison; without it
# an edited core/source/*.cc and its stale .so look identical to every other
# gate (measured: a +11 diff stayed invisible for a full round).
python3 tools/audit-core-source-fingerprint.py
python3 tools/audit-core-size-ceilings.py
# The Core had ceilings; the Rust side had neither ceilings nor a profile.
# maturin and cargo both build with --release, and cargo's default release
# profile keeps the symbol table, uses 16 codegen units and inlines only inside
# a crate -- measured on linux-x86_64, dropping the [profile.release] section
# takes the cp39 extension from 536,448 to 1,036,760 bytes and an example binary
# from 360,248 to 589,024, with no other gate noticing. Every workspace root is
# discovered by walking the tree (not listed), so a new crate cannot ship with
# the default profile by not being named here; each recorded artifact is then
# held to the same 2% rule the Core ceilings use.
python3 tools/audit-binding-size.py
python3 tools/audit-core-payloads.py
# Stage 0 (docs/NEXT_STEPS.md) records that the committed args.gn cannot pass
# gn gen, so an artifact cannot be rebuilt from the repository. This gate keeps
# the per-target configuration snapshot in step with the build output that
# actually produced the artifact: a rebuild that changes a flag without
# re-recording it fails here.
python3 tools/record-core-build-args.py --check
# The line above is the only cross-platform behavioural claim this
# repository can make without running anything: every artifact must
# embed the profile payloads from the generated header byte for byte.
# Seven of the eight targets cannot be loaded on a build host, so a
# stale or divergent build is otherwise invisible.
python3 tools/audit-padding-rule.py
python3 tools/audit-tls-version-range.py
python3 tools/audit-h1-alps-absence.py
python3 tools/audit-h3-profile-support.py
# The Core writes the three HTTP/2 framing knobs from profile data instead of
# inheriting Chromium's C++ default, because a browser build's default and the
# captures are different claims. This gate checks both directions: no captured
# connection may carry a greased SETTINGS id or a reserved frame type, and the
# compiled table must say so for every profile.
python3 tools/audit-h2-framing.py
# Every profile gate above compares the compiled table with the captures this
# repository imported, so an importer that dropped a field would leave both
# agreeing and both wrong. This cross-checks the nine v9 profile fields against
# a second, independently collected run of the same protocol: the boundaries it
# can witness are ECH (119), the ALPS codepoint (135), H3 datagram (120) and the
# absence of HTTP/2 grease everywhere. The second set is 19 MiB of raw captures
# and stays outside the repository, so the gate reports 'unavailable' and exits 0
# without --evidence-dir rather than passing silently.
python3 tools/audit-v9-profile-fields.py --evidence-dir $PROFILE_EVIDENCE_DIR
# A new profile is only accepted when all three evidence levels pass: the
# release's own source at its latest tag, six captured connections per
# protocol, and the built artifact reproducing them. See section 9.
# Level 3 needs the network and a built Core, so CI runs 1,2 and a
# developer runs the whole chain before claiming support.
python3 tools/audit-profile-addition.py --levels 1,2 --profile chrome_158
# Non-Chrome Chromium families use the independent capture-only matrix in §9.1.
# It must not change the Chrome profile set or make an unavailable platform pass.
python3 tools/audit-family-profiles.py --json
python3 tools/mutation-family-profile-gates.py
# The four profile gates above read profiles/chrome_<major>/<proto>/captures.json,
# so profiles/ must stay tracked. Without it they fail on a clean clone instead
# of skipping: evidence that is absent must not read as evidence that agreed.
tools/audit-profile-probes.sh # needs a Chromium checkout + gn/ninja
# tools/audit-profile-evidence.py 不在这里：它要拉 876 个 upstream 文件，而
# googlesource 对 GitHub runner 的并发是限流的——实测 run 45586893710 第一遍
# 656/876、第二遍 564/876 在重试耗尽后仍是传输失败。它现在由
# .github/workflows/profile-evidence.yml 每天跑一次（也可手动触发）；本地要跑就
# python3 tools/audit-profile-evidence.py，加 --offline 只校验本地检出。退出码
# 0/1/2 分别表示全匹配 / 记录错 / 网络问不出，后者永远不算通过。
python3 tools/audit-net-error-names.py   # needs a Chromium checkout (CHROMIUM_SRC)
cargo fmt --all -- --check
cargo check --workspace --all-targets
cargo clippy --workspace --all-targets -- -D warnings
# The variable above is not optional: the test binaries link the Core, and
# without it on the loader path cargo reports exit 127 from the minicronet test
# binary before any test runs. Measured on run 45588270947 -- the step had never
# been reached before, so a gate that could not pass looked like a gate that did.
LD_LIBRARY_PATH=core/binaries/linux-x86_64 cargo test --workspace --all-targets
# bindings/python36 contains no #[test] function, so a cargo test on it compiles
# and passes unconditionally. The artifact is what needs checking: it must still
# load, still report the ABI version the header declares, still be a real abi3
# build, and still drive the shared facade for one live request -- including one
# that names a profile, which is the only caller of PyEngine.platform_identity.
python3 tools/audit-python36-artifact.py
# That crate is its own workspace, so the cargo fmt --all above never sees it:
# measured, rustfmt --check on the file at HEAD already reports diffs. Formatting
# is therefore not a gate there, but the lints are: clippy passes clean today and
# a warning that appears only in the 3.6 crate is one nothing else would catch.
# --locked is not decoration: this crate keeps its own Cargo.lock, and a version
# bump that skips it (0.2.16 -> 0.2.17 -> back) left the lock at 0.2.17 while the
# manifest said 0.2.16, which fails every --locked wheel build on the matrix.
# Measured: four python36 jobs red on Windows and macOS for exactly that.
cargo clippy --manifest-path bindings/python36/Cargo.toml --offline --locked -- -D warnings
python3 -m unittest discover -s bindings/python/tests -p "test_*.py"
```

## 6. 修改门禁时的硬性要求

- **变异测试**：新增或修改 `tools/audit-*.sh` / `audit-*.py` 后，必须故意破坏被检查
  的对象，确认脚本**非零退出**，然后恢复。没做变异测试的检查不算检查。
- **扩展扫描范围**：改门禁前先问「还有哪些同类载体没被扫到」。
  例：版本号门禁曾扫 README 却不扫 `docs/PROJECT_STATUS.md`，于是那里漂移了两版。
- 审计脚本不得使用永远为真的判断；不得用 `|| true` 吞掉失败。

## 7. 文档与断言的纪律

- 文档里的可验证事实必须与代码一致。改代码时同步改文档。
- 不得写「看起来在验证」的注释。注释描述的是**现在**的行为。
- 不得把缺陷写成断言：如果某个值目前是错的（例如 `http_version` 曾恒为
  `HTTP/1.1`），测试应当断言**正确**行为或明确标记为已知缺陷，
  而不是把错误值冻结成期望。
- 不可得的数据要如实声明不可得，并说明推导方式——参见 `reason` 与 `http_version`。

## 8. fail-closed 承诺（对外契约）

无法用 Chromium 忠实实现的选项必须让调用方**看得出来**，不能无声无息。允许两种形式：

1. **抛错**（`UnsupportedFeature`）——除请求头字段之外的所有选项都用这一种；
2. **移除并记录**——只用于请求头字段，且按「能不能写」分档：
   - 根本写不进去的六个 hop-by-hop 字段（`Connection`、`Proxy-Connection`、
     `Keep-Alive`、`TE`、`Trailer`、`Upgrade`）：**默认**（`header_policy="compat"`）
     移除，并按名字计入 `session.dropped_headers`；
   - 写得进去、但值由 Chromium 决定的四个字段（`Host`、`Cookie`、`Content-Length`、
     `Accept-Encoding`）：默认**照旧发送**，只有显式 `header_policy="drop"` 才移除
     （那是另一个承诺：profile 抓到的值上线）。
   - `Transfer-Encoding` **不在这个档里**（ABI 17 起）：Chromium 对 chunked 上传自己写
     它，而调用方在固定 body 上塞一个会同时出现 `Content-Length` 与 `Transfer-Encoding`——
     RFC 9112 §6.1 要求接收方拒绝、真 Chrome 产生不出的组合。所以它按第一档处理：默认
     移除并计数，`strict` 抛错。
   - 调用方随时可以用 `header_policy="strict"`（或进程级
     `CHROME_CLIENT_HEADER_POLICY=strict`）要求这六个字段抛错。

判据是「调用方能不能知道它没生效」：异常能知道，计数器能知道，静默丢弃不能。这条承诺
覆盖两层实现：Python facade 与 Core 存储。hop-by-hop 之所以默认移除：`Connection` 这类
字段既进不了 HTTP/1.1 的连接层，也在 HTTP/2/3 上被协议禁止，浏览器同样不接受调用方
指定；从 devtools 复制头块的旧脚本遍地都是，逐个报错换不到任何安全性，只换来改代码。
默认**不**扩大移除范围，正是因为 `Cookie` 这类字段「发出去」与「被丢掉」是两种不同的
结果，而调用方常常依赖前者。

**ABI 的零值仍然是拒绝。** `MN_HEADER_POLICY_REJECT = 0` 约束的是直接调用
`mn_request_create` 的绑定（C / Go / Node）；Python facade 的默认是它自己的一层
策略选择（默认先把那六个字段滤掉，再按 REJECT 调用 ABI），每个请求都显式把值传下去，
所以两边的默认不必相同，也不共用一份代码。

（历史：`discard_cookies` 曾只作用于 Python 侧，导致 Core 仍然发出 cookie；
`dns_over_tls` 与 `dns_padding` 曾被接受后什么都不做；
`headers={"User-Agent": None}` 曾无效果也不报错；`Connection: close` 曾被发出但三个请求
仍共用一个 socket。这四条是这条规则存在的原因。）

## 9. 新增 Chrome profile 的三级证据链（最高优先级约束）

**一个 Chrome 大版本只有走完下面三级才算「新增通过」。任何一级没有证据，这个版本就
不存在——不能写进 profile 表、不能出现在 README 的支持列表、不能对外声称支持。**

### 优先级顺序是强制的，不是建议

1. **官方源码是最终裁判。** 行为必须能在该大版本自己的 tag 源码里找到，而不是从相邻
   版本继承或推断。源码与抓包冲突时，以源码为准并解释抓包为何不同。
2. **抓包必须做到字节级对齐。** 六个独立连接的 h1、h2、h3 各一份，稳定字段逐字段
   相等，随机字段必须互不相同。
3. **编译产物必须复现抓包。** 用真实构建的 Core 发真实请求，与第 2 级的抓包比对。

第 1 级不是「参考资料」，它是判定标准：只做到第 2 级的 profile 是拟合了一次抓包；
只做到第 3 级的 profile 是碰巧对上了。

### 每一级的硬性要求

| 级别 | 要求 | 判定工具 |
| --- | --- | --- |
| 1 源码 | 该大版本**最新的**官方 tag（`refs/tags/<major>.*` 里版本号最大的那个）；该 tag 的 `DEPS` 所指的 BoringSSL 与 QUICHE revision；`net/http/http_network_session.cc`、`net/base/features.cc`、`net/spdy/spdy_session.cc`、`net/quic/quic_chromium_client_session.cc`、`net/socket/ssl_client_socket_impl.cc`、`net/websockets/websocket_basic_handshake_stream.cc`、`ssl/extensions.cc`、`ssl/handshake_client.cc`、`quiche/quic/core/quic_config.cc` 九个文件逐个取回并记录 sha256 | `tools/audit-profile-addition.py --levels 1` |
| 2 抓包 | h1、h2、h3 **各 6 条**独立连接，存成 `profiles/chrome_<major>/<proto>/captures.json`；稳定字段（cipher 去掉 GREASE、扩展集合、supported_versions、HTTP/2 SETTINGS、UA 版本串）六条全等；随机字段（client_random、session_id、扩展顺序；h3 另加 dcid/scid）六条互不相同 | `tools/audit-profile-addition.py --levels 2` |
| 3 产物 | 用 `core/binaries/<target>/` 里的真实产物发 6 次真实请求，逐字段与第 2 级抓包比对 | `tools/audit-profile-addition.py --levels 3` |

### 不可协商的细则

- **第 1 级必须走网络取官方源码**，不得用本地 Chromium 检出代替：检出只有一个 commit，
  而每个大版本要各自 tag 的源码。取不到就是没通过，不是「跳过」。
- **该大版本最新的 tag 是默认基准。** 若选择更早的 patch tag，必须在 profile 的
  `chromium_tag` 里写明，并在该 profile 的 `README.md` 说明为什么不取最新——工具会把
  `recorded_tag_is_latest: false` 和新 tag 列表打出来，这是要签字的事实，不是错误。
- **BoringSSL / QUICHE 的 revision 必须来自该 tag 自己的 `DEPS`**，不得抄相邻版本。
  工具会比对 profile 记录的 revision 与 `DEPS` 的差异并失败。
- **抓包不足 6 条即为未通过。** 3 条、5 条都不算；缺一条就是 `N connections, 6 required`。
- **随机字段重复即视为固定种子**，直接失败——这是本项目的红线（见 §3）。
- **h3 在某个大版本上确实不可用时**，写 `unsupported.json` 记录当时的失败原因，并在
  第 3 级断言引擎**拒绝**该组合（`MN_ERROR_PROFILE_UNSUPPORTED`）。缺抓包且无
  `unsupported.json` 是失败，不是跳过。
- **三级全绿才允许**把 id 加进 `profiles/normalized_profiles.json`、重新生成表、重建 8 个
  平台产物。顺序不能颠倒：先加进表再补证据，等于先把结论写下来再去找支撑。

### 提交时的证据要求

新增 profile 的提交必须附上三级的原始输出（`--json` 的完整报告），并在提交信息里写明
该大版本最新 tag 与所选 tag 的关系。没有这份输出的提交按未验证处理。

### 为什么这条规则存在

这批 86–157 里有 7 个版本（86–92）的 h3 根本跑不通，而当时的表把它们标成「支持 H3」；
强制 H3 会真的发出 QUIC 并拿到 HTTP 200，等于报告了一个那些版本从未有过的指纹。
只做第 2 级（抓包）发现不了这件事，因为缺的那一级正是源码。

## 9.1 新 Chromium family 的 capture-only 证据轨道

Chrome 的 §9 三级证据链保持不变，不得用本节降低或绕过 Chrome 门禁。Edge 及未来的
非 Chrome Chromium family 使用独立的 `family × major × identity platform` 矩阵；同号
Chrome 不能作为别名或缺失平台的回退。

每个矩阵单元只有在 H1、H2、H3 各有六条独立抓包、稳定字段逐条一致、随机字段互不重复、
并通过 `python3 tools/audit-family-profiles.py` 后才能登记。该轨道不宣称官方源码/DEPS
来源，也不宣称 Core 对真实浏览器的 L3 对照；支持声明必须写成 capture-derived，并列出
未观察字段。未采集的 Windows/Linux/macOS 单元保持不可用，不能复制另一平台的数据。

Schema 2 显式区分 Chromium major 与采集标签中的产品版本；没有产品 UA token 时记录 null
和未观察状态，不能伪造 token。Brave Accept-Language 的有限域 q 变化按
`docs/BRAVE_ACCEPT_LANGUAGE.md` 中的历史源码范围单独校验；语言字段、头顺序和其它稳定字段仍须一致。
有限域 q 与 GREASE 一样允许重复，不能把高熵 TLS random/session ID/DCID 的不重复规则套到它们身上。
不得只冻结第一条 q 值；运行行为与作用域必须留在 Core，并如实注明没有复现的浏览器上下文。

family registry 由 Core 生成并通过 ABI 提供给绑定；绑定只能做名称、类型和错误转换，不能
维护第二份家族表或协议判断。profile 与 platform 在 Engine 创建时解析一次，request 热路径
不得读取 JSON、计算哈希或线性扫描家族表。Core 无法表达的字段/组合必须返回
`MN_ERROR_PROFILE_UNSUPPORTED`，不能静默使用同号 Chrome 参数。

新增或修改 `tools/audit-family-profiles.py`、reader 或生成器时，必须按 §6 做变异测试：
`python3 tools/mutation-family-profile-gates.py` 覆盖 family/major/platform 归属、协议缺失、
少样本、重复样本、随机字段重复、稳定字段漂移、header 顺序漂移、伪造 H3 SCID 观察、
产品 UA 标记错误及生成表陈旧；每个破坏必须让门禁非零。Family rows 的 `wire_verified`
固定为 false，因为只有 capture-only 证据；Request/WebSocket 通过独立的 runtime admission
判断允许这些行运行，不能把它们汇报成 Chrome §9 的 L3 wire-verified。

## 10. 只推 `origin`

本仓库**只向一个远端提交**，也只允许一个发布身份：

| 远端 | 账号 | 角色 |
| --- | --- | --- |
| `origin` | komAAmok | 唯一的发布远端 |

```bash
git push origin main
git push origin v<version>
```

`backup`（`dafatyu`）这个 remote 已从 `.git/config` 移除，`tools/sync-remotes.sh`
一并删除——它是唯一会往 `dafatyu` 推送的执行路径（凭据在仓库外的
`$HOME/.config/chrome_client/backup.token`，不在任何被提交的文件里）。留着一条
「规则说不推、脚本还在推」的路径，等于把「只有一个发布者」变成一句注释。需要那段脚本时
从历史里取回，但不要把远端加回来：多一个能推的远端，就是多一处能绕过 §10.1 的地方。

## 10.1 GitHub 与 PyPI 的关系

PyPI 上的 wheel **由 GitHub Actions 发布**，不在本机 `twine upload`。链路是：

1. 本机提交并推 `origin main`；
2. 打 tag 并推 tag（`git push origin v<version>`）；
3. `.github/workflows/build-wheels.yml` 在 tag 上构建各平台 wheel；
4. 手动触发该 workflow 时把 `publish_to_pypi` 置为 true，它用
   `pypa/gh-action-pypi-publish` 上传。

**这是唯一的发布路径。** `build-historical-releases.yml` 里那条带 `pypi_gate` 的
上传路径已删除：它跑在 `dafatyu/chrome_client` 上，是两个发布身份，而不是一个身份
的两次发布（见下）。

必须先确认 PyPI 上**没有**同版本同名文件：PyPI 不允许覆盖已发布文件，重复上传会让整个
job 失败而不是跳过。`tools/audit-pypi-metadata.sh` 检查的是本仓库元数据与 README，
不检查远端已有文件。

### 发布身份是一个集合，不是一次配置

PyPI 的「Change of provenance」判定是一次**集合差**，不是「配置有没有改过」：

| 事实 | 复核位置 |
| --- | --- |
| 参与比较的只有两份集合：`PublisherSource(kind, repository)` 与 `PublisherWorkflow(kind, repository, workflow path)`。`url` 被排除在比较与哈希之外（它每个 release 都变，含 commit sha） | `warehouse/attestations/models.py`：`PublisherSource` / `PublisherWorkflow` 的 dataclass 字段；`ProvenanceStatus.states()` 中 `added_sources / removed_sources / added_workflows / removed_workflows` 任一非空即 `CHANGED_PROVENANCE` |
| 比较对象是**前 14 天内**最近的、有 provenance 的那个 release；窗口内没有可比对象就不告警 | `warehouse/packaging/models.py`：`PROVENANCE_COMPARISON_WINDOW_DAYS = 14`、`_provenance_comparison()`、`Release.comparison_provenance_release()` |
| 窗口锚在**被比较 release 自己的创建时间**上（`cutoff = created - window`），所以一条已经产生的告警不会随时间消失 | 同上，`Project.provenance_statuses()` 传的是 `created - window` |
| 一个 release 内部出现两套 workflow 是另一种告警（`INCONSISTENT_PROVENANCE`），与「和上一个 release 不同」不是一回事 | 同 `states()`：`len(workflow_counts) > 1` |

由此三条硬约束：

1. 发布身份只有 `komAAmok/chrome_client` + `.github/workflows/build-wheels.yml`。
   换仓库、换 workflow 文件、换 CI 平台，都是**新增一个发布者**，不是「同一个发布者换了个
   地方」。
2. 同一个版本的全部文件必须来自同一个 workflow：一次 release 里混两个 workflow 会单独
   触发 inconsistent 告警。
3. 14 天窗口内混用第二条发布路径，那条 release 会直接带上 change 告警。历史补发也走同一
   条路径，或者不走。

### tag 一旦推送就不再移动

0.2.16 的 tag 被移动过两次（发布时的 `a21ea0ad`，最后停在 `6cb7ebb`）。后果不是
"多跑了一次 CI"：PyPI 上 0.2.16 的 provenance permalink 指向
`blob/a21ea0ad/.../build-wheels.yml`，而 `v0.2.16` 现在解引用到 `6cb7ebb`——用户
拿 tag 去核对时看到的是另一个 commit，正是那条告警想让人发现的不一致。而且最后那次重跑
死在 `400 File already exists`：`6cb7ebb` 的 workflow 还没有 `skip-existing`
（`5bd3fe2` 才加）。

所以：**tag 推上去之后就是历史。** 版本发布错了就加一个版本号，不要重指 tag、不要删了
重建同名 tag——attestation 记的是构建时的那个 commit，改了 tag 只会让两者对不上。

PyPI 侧的 trusted publisher 同理：项目上只保留 `komAAmok/chrome_client` +
`build-wheels.yml` 这一条。`dafatyu/chrome_client` 那条（workflow
`build-historical-releases.yml`、environment `pypi`）必须删掉——只要它还
注册着，它就是这个项目的合法发布身份，仓库里删几条命令并不能让它失效。

## 11. 产物与仓库体积

- `core/binaries/<target>/` 的**二进制与 manifest 都提交**（CI 需要离线可用）。
  不要给它们加回 `.gitignore`：曾经忽略过，结果是重建的 Core 不出现在
  `git status`、`git add` 静默失效。
- `bindings/*/target/`、`target/` 永不提交。
- 不要提交超过 1 MB 的新二进制，除非它是发布产物的一部分；提交前先问
  「旧版本需要留在历史里吗」。

## 12. 结论的验证责任

- 任何外部结论（子代理、审查报告、issue、本文件的某条）在写进代码或文档前，
  **必须回到源码验证**，并在提交信息或注释里给出复核位置（文件:行）或复现命令。
- **否定性结论同样需要证据**：判定「不是缺陷」也要指出是哪几行使其不成立。
- 不要因为某个结论听起来严重就照做，也不要因为听起来轻微就跳过。

## 13. 测试的诚实性

- 构建成功 ≠ 能加载 ≠ 能发请求。平台矩阵的每一格都需要一次真实运行，
  否则不要在 README 打 ✓。
- 需要外部依赖的测试要么在 CI 里满足依赖，要么在文档里明确标注为「长期跳过」——
  不允许悄悄 skip 掉一个曾经有效的门禁。

## 14. 打 tag 前必须全量 review

一个 tag 是「这一刻仓库里每一条断言都成立」的唯一凭据，而这些断言由不同的工具
把守、从来没有在同一份 commit 上一起跑过：静态门禁、真实请求、并发基准、泄漏测量、
四个语言的绑定，各自在某个时刻通过过。

所以打 tag 前执行一次完整 review，产出一份 JSON 记录：

```bash
LD_LIBRARY_PATH=core/binaries/linux-x86_64 \
  PYTHONPATH=bindings/python \
  CHROMIUM_SRC=$CHROMIUM_SRC \
  python3 tools/review-before-tag.py --out docs/review-<version>/summary.json
```

它不重新实现任何检查，每一步都 shell 出去交给拥有它的工具；跑不了的步骤记为
`unavailable` 并写明原因，绝不记成 pass。退出码只在**能跑的步骤全部通过**时为 0。

### 四组必查项，对应四类不能回归的性质

| 组 | 查什么 | 工具 |
| --- | --- | --- |
| `gates` | ABI、README、stub、Core 产物、profile 证据 | `audit-abi.sh` 等 12 项 |
| `fingerprint` | h1/h2/h3 指纹是否漂移 | `audit-padding-rule.py`、`audit-tls-version-range.py`、`audit-h1-alps-absence.py`、`audit-h3-profile-support.py`、`audit-profile-addition.py`、`audit-profile-probes.sh`、`run-http-smoke.py` |
| `concurrency` | 同步/异步吞吐、`stalled_consumer_isolation` | `bench-core-baseline.py` |
| `leaks` | 六种请求形态的 fd / RSS 增长 | `leak-probe.py` |

`fingerprint` 组里前四个是静态的：它们比对 profile 表、抓包与源码，能发现改了表
却没重新抓包。`wire-smoke` 是唯一真的连服务器的指纹检查——静态检查看不到协商结果。

`concurrency` 与 `leaks` 是源码里读不出来的：只能测，且只在跑绑定的那台机器上有意义。
两者都写 JSON，让一次发布有数字可比，而不只是一个退出码。

### 泄漏必须覆盖六种形态

`test_async_requests_do_not_leak` 在测试套件里比较两批等量请求，但它只覆盖异步回调
一条路径。泄漏是分路径的，被测到的那条正好是唯一干净的那条就是最坏情况。所以
`leak-probe.py` 每条形态各起一个子进程（崩溃或 finalizer 挂住不会被误判为干净），
跑「预热 / 第 1 批 / 第 2 批」三个采样点：

| 形态 | 覆盖的路径 |
| --- | --- |
| `sync-get` | `get()`，丢弃 body |
| `sync-stream` | `stream=True` + `iter_content()`，完整消费 |
| `sync-abandon` | `stream=True` 后 `close()` 但不读 |
| `async-gather` | `AsyncSession` + `asyncio.gather` |
| `error-path` | 每个请求都打到拒绝端口，测错误路径的分配 |
| `discard-path` | `discard_cookies=True`，每请求建一个引擎再丢弃 |

`discard-path` 是唯一会走 `mn_engine_create` 与 `~Engine` 的形态：其余五种都复用缓存里的
槽，所以上下文构建/销毁路径上的泄漏在它们身上看不见。加它之前实测该形态 flat
（fd +0、RSS +0 KiB），即它记录的是一个已经成立的性质，而不是一个待修的缺陷。

判据是**第二批相对第一批的增量**（fd ≤ 8 个、RSS ≤ 24 MiB）：泄漏随请求数线性增长，
固定容差吸收 Chromium 的缓存与线程池。

### 报告要能数出来「哪些没跑」

`unavailable` 不是一个可以通过的状态，但也不是失败：本机没有 Chromium 检出、没有网络、
没有目标机时，这些步骤本来就不该跑。区别在于**必须写明原因**，因为沉默正是让 ARMv7
那一行宣称了一个它从未有过的 wheel 的原因。

每次打 tag 后，`docs/review-<version>/` 下的 `summary.json`、`bench.json`、
`leak.json` 与 tag 一起提交，构成该版本的验收证据。

```bash
# 只要某一个子集（调试用）
python3 tools/review-before-tag.py --only padding-rule leak-probe \
  --out /tmp/partial.json
```
