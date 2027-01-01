# MoreProfiles 与当前 Core 的抓包对照（2027-01-01）

**结论：可运行范围内，实测的 TCP ClientHello、H1 导航头、H2 初始帧和导航头都与同平台抓包匹配。H3 的全量验证只确认了协议协商与请求结果，尚不能判定逐字段保真。**

本次对照使用 [MoreProfiles 的固定提交](https://github.com/komAAmok/MoreProfiles/tree/f87d44544bd6039025dd66e4d8b15955f205b32480e3a3d97424d44844a1de77) 以及本项目提交 `cfd61c2` 的 Linux x86_64 Core。表中的 Windows/Linux 是浏览器身份；运行测试均在 Linux x86_64，不代表 Windows 或其他目标产物也已执行。完整提交、产物 SHA-256、15 个输入文件哈希与逐版本结果均在 [JSON 矩阵](moreprofiles-audit-20270101.json)。

| 系列与身份 | MoreProfiles 版本数 | TLS / H1 / H2 本地匹配的版本数 | 本地 H3 请求返回 200 | 缺口 |
| --- | ---: | ---: | ---: | --- |
| Chrome Windows 86–159 | 74 | 74 | 67 | 86–92 强制 H3 明确拒绝 |
| Chrome Linux 86–159 | 74 | 74 | 67 | 86–92 强制 H3 明确拒绝 |
| Edge Windows 95–159 | 65 | 56 | 51 | 105–113 三协议不运行；95–99 另不支持 H3 |
| Brave Windows 97–159 | 63 | 63 | 63 | 现有抓包不涵盖其他身份平台 |
| Opera Windows 42–142，缺 59、61 | 99 | 67 | 50 | 42–75 的 32 个采集版本未登记；76–85、136–142 不支持 H3 |
| 合计 | **375** | **334** | **298** | H3 另有 45 个明确拒绝、32 个未登记 |

Edge 105–113 的 TCP TLS 捕获含 Core 当前无法原样发出的重复密码套件 ID，因此三协议均拒绝。Edge 95–99 和 Opera 76–85 的 H3 捕获使用 Core 尚未实现的历史 QUIC 参数；Opera 136–142 的 H3 捕获未暴露信任锚 ID 的载荷。Opera 42–75 有 32 个版本的 H1/H2 采集，但其 H3 样本槽位均为不支持，未进入当前家族目录。Opera 59 和 61 不在上游采集范围内。

## 数据与实测口径

- MoreProfiles 的五个官方数据检查器均通过。6,750 个样本槽位中有 6,474 条成功抓包；本仓库已导入的 4,800 条成功样本内容逐条相等。Chrome Linux 的 74 行派生身份可以用当前上游重算，表内容相等；仓库没有保存这批 Linux 原始抓包的副本，整个上游文件的哈希也不等于历史导入元数据中的哈希。
- **TCP TLS：668 次 ClientHello。** 每个可运行身份在 H1 和 H2 模式各建一次连接，以本地 OpenSSL 服务端读回。比较密码套件、扩展集合及可判定的稳定顺序、支持组、EC 点格式、TLS 版本、签名算法和 ALPN；排除 GREASE 与 padding。随机扩展顺序不按单一排列判定。没有核验全部扩展载荷、会话恢复或随机性分布。
- **H1：导航上下文对照 668/668 匹配。** 每个身份用同步和异步各测一次，与六条上游样本比较有序头块；Host 换成本地地址，Brave 语言权重按已登记规则判断。首轮默认上下文是 664/668 匹配，余下四次来自 Chrome 158 的两个身份：客户端按现有规则把仅凭 URL 发起的 `/api/all` 请求推断为 API 请求，抓包记录的上下文是浏览器导航。按相同导航上下文复测后四次均匹配。JSON 分列保存默认请求与导航对照。
- **H2：668 次真实导航请求。** 用本地 ALPN/H2 服务端读取有序 SETTINGS、连接级 WINDOW_UPDATE、HEADERS priority 和 HPACK 解码后的有序请求头。Windows 身份使用与上游逐条相等的仓库样本，Chrome Linux 直接使用上游 Linux 样本。不比较压缩字节及跨请求的 HPACK 表演化。
- **H3：343 个已登记组合实际尝试。** 329 个组合有成功的上游抓包，其中 298 个本地请求完成协商并返回预期状态及正文，31 个返回 `ProfileUnsupported`。另外 14 个 Chrome 组合没有成功抓包且实测拒绝，32 个 Opera 组合未登记、未发请求。本轮 H3 实测未比较 QUIC 传输参数、有序 H3 SETTINGS 或控制帧；部分参考也没有 SCID 和有序请求头。

Windows 身份的 H2 复测使用 `bindings.python.tests.test_h2_profile_priority.H2ProfilePriorityTests.test_ordered_hpack_headers_match_each_available_profile`。项目现有的 `tools/audit-family-profiles.py`（195 个单元、3,510 条连接）与 `tools/audit-h3-profile-support.py`（74 个 Chrome 版本）也均通过；这两个门禁检查数据和生成表，不能代替运行时读回。

此结果适用于表内身份、当前 Linux Core 和以上观测范围。抓包数据自检、运行时拒绝、协议互通和实际字段匹配是四种不同结论。
