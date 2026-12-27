# Chromium 系浏览器多家族、多平台 profile 规划

记录日期：2026-12-27。状态：**保留 Edge Windows 95–159 的 65 个采集证据单元，其中 95–104、114–159 共 56 个可运行；Brave Windows 97–159、Opera Windows 76–142 可运行。其它平台仍未登记**。

运行准入复核：Edge 105–113 的每条 H1/H2 捕获均重复列出 cipher ID 4866，Core 实际会去重，因此这九个单元仅保留证据，`runtime_supported=false`，由 Core 拒绝所有协议的 Engine 创建。Edge 可运行范围为 95–104、114–159；catalog 保留 65 个 Edge 证据单元，`available_profiles()` 仅列 56 个可运行 Edge ID。Opera 76 的 H2 没有 ALPS，生成的 feature flag 也必须为零；不能从其它 family 的默认值继承。

## Brave 输入与语言权重

Brave 输入按 Chromium major 97–159 编号，产品版本单独保存，不要求两者相等。
三协议各 378 条，共 1,134 条，已登记 63 个 Windows 单元。121 的 H1/H2 保留原始输入，
H3 使用补充文件的六条完整样本，均包含 SETTINGS 与 reproduction；其它版本的 H3 不变。

| 输入 | SHA-256 |
| --- | --- |
| h1 | 9358bf2a4af69c303d58f2aa674f28e452d9fa2162892e64a9f383ffc0798d6d |
| h2 | fe9cccedd33a0ad637ea3335cdeee4ccc1b800ea139432d0be9a2433bacf2d35 |
| h3（除 121） | 55d35f862650ea5f708ed2ad1b4f40b0e40c40ea091e9459c22c998d41c6041b |
| h3（121 补充文件） | 551dc494f489db1408a764c0cd4e123009369287b059c442915c02064396fee2 |

Schema 1 保留 Edge 的产品 major / UA token 契约；schema 2 显式声明 `major_source=chromium`，
允许产品版本只来自采集标签、UA 没有产品 token，并在报告列为未观察。
Brave 102 和 106–159 的语言 q 变化有[对应历史源码](BRAVE_ACCEPT_LANGUAGE.md)；
63 个通过单元中的 55 个带有显式随机化策略。reader 只允许该策略的有限后缀变化，
继续逐条检查稳定语言、头顺序和全部其它稳定字段。有限域 q 可以重复，TLS random 等高熵字段仍不得重复。

Core 为这些单元生成一个随机 Engine 种子，以 HMAC-SHA256 对目标 URL 的 eTLD+1 派生后缀索引。
单槽 memo 缓存最近主机/站点和值；同主机热路径不重新散列或抽随机数，也不引入锁或无界站点表。
这与浏览器的原始种子/PRNG 不是逐位复现，作用域限于捕获导航的目标站点；子资源顶层站点、
Shields 设置和站点例外未建模，不得声称已复现。显式语言头与会话语言设置优先；默认头关闭与其它可删除字段的抑制继续生效。Accept-Language 删除仍按 ABI 的不可移除契约明确抛错。

## 目标与承诺

为 Edge 及之后的 Chromium 系浏览器建立通用 capture-derived profile 路径，同时支持按 Windows、Linux、macOS 客户端身份分别采集。HTTP/TLS/QUIC 仍由现有 libminicronet Core 实现，不新增网络栈。

Chrome 是独立、受保护的轨道：Chrome profile 数据、现有严格门禁、生成输出和禁止变动保持原样。新家族不把同 major Chrome 当成别名，也不降低 Chrome 的证据要求。

新家族每个“浏览器家族 × 浏览器 major × 客户端平台”组合，要求 H1、H2、H3 各 6 条抓包作为该组合唯一的 profile 行为证据。不要求官方源码/DEPS 来源审计，也不要求 Core 对真实目标浏览器做第三级网络对照。通过后只能称为“由指定平台上的六条抓包派生”，不能宣称已验证官方浏览器二进制、源码或全部 wire 行为。字段没有被抓包记录时标为未观察，不能推算。

仍须运行项目通用的 ABI、构建、产物 payload、绑定 API、Core 行为和回归门禁。这些证明实现与声明的数据兼容、产物含有生成数据，不会升级成真实浏览器指纹一致性证明。

## 输入数据核验

当前 Edge 输入有 65 个 major（95–159），每版每协议六条，共 1,170 条记录。三份原始文件 SHA-256：

| 输入 | SHA-256 |
| --- | --- |
| h1 | 4cfc41c4b45af939290ea583c2375b09f3cc57d1690c6cc31c9351472485f162 |
| h2 | aeb539cb72695b750dac67e4ff780f21123e396e4f8e295f5380c265de1313d2 |
| h3 | 31bdc25f0d41e39b1c8a2d9c62ea4525f759311241b49589addae77977443971 |

现有路径、版本标签和 UA 暗示 Windows Edge，但不等同于已验证实际运行环境。本批只作为 Windows 候选输入；Linux 与 macOS profile 必须由对应平台另行采集。若三平台都采齐，数据量是每版本 3 平台 × 3 协议 × 6 条，即 54 条；不要求每个家族都一次采齐所有平台。仅完成的矩阵单元可以登记，缺的平台明确显示不可用。

当前 Edge 159 的六条 h1/h2 都没有 trust_anchors 扩展 0xca34，而仓库 Chrome 159 对应六条都有。记录按 Edge 自己的捕获结果保存，不借用 Chrome 行；这不能证明差异来自版本本身。当前 H3 输入也没有 SCID，报告中应标为未观察。H1/H2 requestHeaders 是 map，且有大小写重复键，不能单独证明线上顺序。未观察到的字段允许保留为空，但 API/文档不得声称 Core 精确复现了它们。

六条抓包能够定义一组观测基线，却不能消除采集环境差异。语言、系统配置、代理和实验状态都可能影响样本。来源/签名不是新 gate，但可用的采集上下文应随数据保存，便于用户理解 profile 的适用范围。

## 核心数据模型：正交的三条轴

把注册身份定义为 family × browser major；把客户端平台作为该身份下的独立 variant；每个 variant 含 H1/H2/H3 三份 capture。平台指 profile 要呈现的客户端 OS 身份，和 Core 的编译 target、运行宿主机分开。

| 轴 | 示例 | 作用 |
| --- | --- | --- |
| family | chrome、edge、将来其它 Chromium 浏览器的稳定 slug | UA 品牌、家族专属默认头和捕获族身份 |
| browser major | 159 | 该产品自己的浏览器版本；不假设它永远等于 UA 中 Chrome/ 的 Chromium 版本 |
| identity platform | windows、linux、macos | 选择在对应 OS 上捕获的头、TLS/H2/H3 差异和 UA 平台 token |

建议 API 形态是 impersonate=edge_159, platform=linux。profile id 指 family+major，现有 platform 轴选择已采集的平台 variant。若某组合只采了 Windows，指定 Linux/macOS 就由 Core 返回 profile unsupported；不得回退到 Windows 数据、同号 Chrome 或宿主机偶然默认值。platform=auto 先按现有 API 解析宿主平台，再查该 family 的精确 variant；没有对应捕获仍然拒绝。省略 platform 的既有默认语义维持不变。

一个完整矩阵单元的准入条件是三协议各六条。支持状态按平台单元记录：edge_159/windows 可用不代表 edge_159/linux 或 edge_159/macos 可用。若 H3 的行为事实被样本观测到，它仍是 gate 的一部分；某字段在采集端点不可见则记 unobserved，不能据此推断目标浏览器是否发送。

## 分层实现方案

| 层 / 当前入口 | 设计 |
| --- | --- |
| Core profile registry | ProfileContext 已按字符串 id 查表。扩为 family-major row，行内包含三个有序 platform variants 的指针/索引和 capture availability。Core 在 Engine 创建时解析完整 profile id 与 platform，之后只用不可变数据。 |
| Core capture data | 每个平台独立持有 UA 版本、品牌/hints、headers、TLS、H2、H3/QUIC 与可观察性 flags。只有六条抓包证明跨平台完全一致时，生成器才可将相同只读数组去重；输出审计仍展开成 family-major-platform 三维投影。不能用“基线 + 猜测 delta”填空。 |
| Core lookup 性能 | 多家族 × 多 major × 三平台可能远多于当前 74 行。生成器按规范 id 排序并生成索引；id 只在 Engine 创建时查一次，平台 variant 用固定槽位选择。避免每次创建都线性扫展平后的全部协议行，更不能把查表/JSON/hash 放到每请求路径。 |
| C ABI / Rust | 现有 profile_id 和 mn_platform_t 可表达 family-major + 平台选择，不需要为 Windows/Linux/macOS 再造第二个枚举。建议追加 profile capability/query ABI，查询 id 的可用平台集合；支持情况由 Core 一处判断。ABI 增项按规则同步 Rust FFI、布局测试和三份导出表。 |
| 绑定 | Python/Rust/Go/Node 只规范化 id、转换类型与错误。不得在各语言复制家族表、平台表或协议判断。Python modern/cp36、stubs、compat-surface 与其它语言保持一致；available_profiles() 或对应 API 应能暴露每个 id 的可用平台。 |
| Engine/cache | cache key、namespace、header cache 同时包含规范 profile id 和解析后的 identity platform。chrome_159/windows、edge_159/windows、edge_159/linux 三者不混用 Engine/TLS session/HTTP cache/Alt-Svc/头模板。会话 Cookie API 继续遵守已有语义。 |
| 文档与支持范围 | 按家族列出 capture-derived profile，并逐个平台列可用版本；单个平台缺行不影响其它已通过单元，也不能在总标题中写成三平台全支持。明确这是采样范围，不是官方源码保证。 |

Core 不应因 family 数增多而为每个浏览器复制一个网络实现。扩展点是 profile 数据和受控参数；若捕获指出某差异超出现有 Core 能表达的能力，则该字段/组合报告不支持，不能在绑定里模拟协议。后续确需 Core 能力变更时才单独走 ABI 审计。

## 文件与生成流程

Chrome 的既有输入目录和生成脚本保持原状。新数据可统一放在独立树：

    profiles/family_captures/<family>/<major>/<platform>/meta.json
    profiles/family_captures/<family>/<major>/<platform>/h1/captures.json
    profiles/family_captures/<family>/<major>/<platform>/h2/captures.json
    profiles/family_captures/<family>/<major>/<platform>/h3/captures.json

目录按数据而非代码分支扩展；加入新浏览器 family 不应再改写一遍 Edge 专用导入器。meta 只放 profile 选择和来源归属需要的描述（family、major、platform、完整产品版本、产品 UA token、capture input hash、采集环境可选描述），不要把采集机器绝对路径写进提交。缺字段状态放生成报告或每协议 capture schema，不以 fake default 填补。产品 UA token 必须由该 family 的输入元数据显式给出；schema 2 可以显式给出 null，表示 UA 未观察到产品 token，不能伪造 Brave/ 标记。

建议生成链是：

1. family-aware capture reader 检查矩阵单元、协议和六条记录，按可观察字段生成稳定/条件/随机摘要。
2. family registry generator 从已通过的单元生成 Core compact table 和 Python/API profile metadata。
3. generated table audit 将表按完整三维键还原，并与每个 capture 的可观察投影逐字段比对。
4. Core payload audit 验证九个平台产物嵌入同一份生成数据；结果只说明编译内容一致。

运行时表只携带协议与请求热路径所需值。原始 JSON、样本 hash、审计说明留在仓库证据目录，不进发布库。Python/Core 若继续各有头表，必须分别从同一 family/platform capture 基线生成并加 parity gate。

## Capture gate：只对新 Chromium family 放宽

每个 (family, major, platform) 的行为准入只需 H1/H2/H3 各六条。gate 不再要求：官方 Edge/Chromium tag、DEPS 的 BoringSSL/QUICHE revision、源码文件 hash、真实 Edge 向 Core 的六次 L3 对照。可选来源信息可以留档，但不成为准入前提。Chrome 原有规则继续执行且不作改动。

新 gate 对实际输入做下列检查，避免“六个文件名存在”却没有形成可用 profile：

- 三协议各有六条完整解析记录，family/major/platform 与所在单元一致，协议字段能识别；少一条、重复错放或字段矛盾就报错。
- 在每个 cell 内分类可观察字段，并报告六条之间的差异。稳定字段进入 profile；有限域 GREASE 允许重复；高熵字段不得被固定值替代。按字段判定，不以单个聚合 hash 取代检查。
- 线上 header/frame 顺序只从带顺序的捕获字段判定。map 不能当作线序；缺失 SCID、H3 header order 等明确标 unobserved，不产生“已复现”结论。
- Gate 只按用户提供的六条 capture 数据做行为判断，不额外追问浏览器签名、源码来源或外网实跑。采集上下文不完整可警示，但不得偷偷变成第二个 family 准入门槛。
- 输出 JSON 报告，列出每个 cell 的 18 条输入归属、协议字段投影、observed/unobserved 清单、稳定/随机检查和失败原因。

六条样本是项目选定的轻量证据门槛，不足以证明官方浏览器永恒行为。报告与 README 需写出这一边界。这里的稳定性报告是对用户给出的六条内部一致性检查，不是外部源码或真浏览器校准。

## Chrome 不变性与通用门禁

tools/profile_captures.py 及 Chrome 的 client-hints、header parity、TLS range、padding、H1 ALPS、H2 framing、H3 support、profile addition/probes 等保持原有集合和语义。可以新增 family-aware 工具，或在公共 helper 加 family 参数，但必须证明 Chrome 输入/生成输出逐字节不变；不得通过缩小遍历集、跳过缺失文件或 --record 更新基线来让 Chrome 变绿。

全项目常规门禁照旧运行：ABI layout/export、ownership、Python typing/surface、兼容面、构建、Core source fingerprint、payload、size ceiling、build args、Rust/Python tests 等。新增 capture gate 需要按 AGENTS.md §6 做 mutation；主要变异包括 Chrome 数据冒充 Edge、family/major/platform 交换、缺协议或少样本、重复样本、稳定字段差异、header 重排、缺字段被伪造为观察到、同号 cache key 混淆、候选 registry 与 Chrome 表串线。

Chrome 与新 family 的 gate 分开报告，不合并成一个模糊的“profile all pass”。平台矩阵也分开报告：edge_159/windows PASS 不得变成 edge_159 all platforms PASS。

## 实施顺序

| 阶段 | 工作 | 完成判据 |
| --- | --- | --- |
| P0：定数据契约 | **完成**：定义 family/major/platform key、schema 1 与 unobserved 语义，并写入 AGENTS | Chrome §9 原样保留；缺失平台不继承其它数据 |
| P1：reader/gate | **完成**：保留 Edge Windows 95–159 的 65 个证据单元，并分别报告 capture 与 runtime 准入；105–113 仅保留证据 | 抓包字段与 Core 可表达性分别检查，无外部 L1/L3 声明；Chrome 输入/输出路径独立 |
| P2：平台拓展 | **Brave Windows 已登记 63 个单元；Opera Windows 已登记 67 个单元**；Edge/Brave/Opera Linux/macOS 待各自采集三协议各六条 | 每个有证据 cell 独立通过；无数据平台明确不可用 |
| P3：Core/ABI/绑定 | **Edge/Brave/Opera Windows 已接入**：ABI v20 Core catalog 保留证据与 runtime 状态，Python 只读取元数据；Edge 可运行 56 个 ID | 未登记平台与 `runtime_supported=false` 单元由 Core 拒绝所有协议；请求头/协议数据由 Core 所有 |
| P4：构建与支持声明 | **九个平台已完成**：Linux、macOS、Windows 的全部九个 target 均从当前 Core 源码重建并安装 | ABI、payload、source fingerprint、build args 与尺寸门禁全过；文档只声明已登记矩阵 |

基础 capture gate 不要求 Core→真实浏览器 L3。Core 的普通请求、ABI 错误、构建和回归仍需验证，是项目通用正确性要求，而非新 family 的额外抓包证据级别。

## 性能目标

查询按 (family, major) 命中一次，再从 Windows/Linux/macOS 的固定 variant 槽位选取；cache 以 (family, major, platform) 隔离。相同 capture-derived 数组可在编译期按内容去重，不共享语义元数据或会话状态。family/平台解析发生在 Engine 创建时，request 热路径不读 JSON、不算 hash、不循环扫所有 family。

性能验收若执行，分冷建/缓存命中、sync/async、H1/H2/H3、并发度及独立 URL，记录 CPU/request、吞吐、p95/p99、RSS 和 builds/hits。设计目标是增加浏览器/平台矩阵不增加每请求解析开销；没有实测不声称零开销或吞吐提升。

当前实现保留 Edge Windows 95–159 的 65 个 family/platform 证据单元，每个单元的 H1/H2/H3 各六条，共 1,170 条输入。Edge 105–113 因重复 cipher ID 4866 无法由 Core 原样发送，仅保留证据并拒绝所有协议；95–104、114–159 共 56 个 ID 可运行。Brave Windows 97–159 有 63 个可运行单元；Opera Windows 76–142 有 67 个可运行单元、共 1,206 条输入。Opera id 按 `OPR/` 产品版本 major 编号，不假设与 UA 中的 Chromium `Chrome/` major 相同。Opera 76–85 的 H3 捕获含 Core 尚不能表达的历史 QUIC `user_agent` 参数；Opera 136–142 的 H3 捕获只报告 trust-anchor 扩展 ID、不报告 payload。因此这些 cell 的 H3 运行准入关闭，H3 可用范围为 86–135。Opera 42–75 缺 H3 样本，未登记。三家族只声明 capture-derived 行为，不声明官方源码、官方二进制或真实浏览器到 Core 的 L3 对照。Edge/Brave/Opera Linux/macOS 和其它尚无数据的 family 组合由 Core 拒绝。本规划没有降低 Chrome profile 或任何 Chrome 门禁。
