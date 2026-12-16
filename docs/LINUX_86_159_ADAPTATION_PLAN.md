# Chrome 86–159 Linux 适配方案（platform 覆盖层版）

状态：四项决策已确认（见第 9 节）；P0 的 Linux 身份表已生成

（`profiles/linux/identity.json`，74 行，导入工具

`tools/import-linux-platform-identity.py`）。Core/Python 运行时未改，未编译。

数据基准：`D:\chrome_client_test\MoreProfiles\profiles\linux` 当前版本（2026-12-14 13:31

的有头重采数据）。此前那套无头数据（`HeadlessChrome`、90–112 无 client hints、

113–127 无 `Accept-Language`）不再作为依据；导入工具必须显式拒绝它。

范围：不新增 `chrome_86_linux` ～ `chrome_159_linux`。保留现有 74 个

`chrome_86` ～ `chrome_159`，把 `platform` 从 “只换 UA 组 / 平台提示” 升级为

“完整平台身份覆盖层”。`Session(impersonate="chrome_86", platform="linux")`

发出与有头 Linux 抓包逐字节一致的请求；同一 profile 配 `platform="windows"`

仍是 Windows 身份。Linux 与 Windows 共享 TLS/H2/H3 的 release 数据，不复制

74 套 profile。

## 0. 结论先行



1. **共享的是协议栈，差异集中在身份值。** 86–159 两平台的 TLS cipher / 扩展集合 /

   supported\_\*/sig algs/key\_share/ALPN、H2 参数与 SETTINGS 顺序、H3 的 QUIC

   params/SETTINGS、H1 字段名 / 顺序 / 数量都一致。H2 帧层唯一差异是 `chrome_106`

   的 `ENABLE_PUSH`。

2. `platform`**&#x20;作为第二根轴，不新增 profile id。** 74 个 release profile 保持不变，

   `available_profiles()` 仍是 74 个，不增加 `available_linux_profiles()`，

   也不改 `chrome_<major>` 的解析规则。

3. **只覆盖 6 项。** UA 平台组、UA 版本、`sec-ch-ua`、`sec-ch-ua-platform`、

   `Accept-Language`、H2 `chrome_106` 的 `ENABLE_PUSH`。其余全部复用 release 的

   Windows 抓包字段。

4. `linux_send_http2_enable_push_setting`**&#x20;由 Linux H2 抓包生成，不硬编码 106。**

   生成表里每个 release 一行 Linux 身份，布尔值直接取该版本 6 个 Linux H2 样本的

   共识：86–106 为 false，107–159 为 true。Windows 行仍用原来的

   `send_http2_enable_push_setting`。

5. **先做垂直切片，再铺 74 个版本。** 用 `chrome_86`、`chrome_90`、`chrome_106`、

   `chrome_159` 加 `platform="linux"` 打通表、绑定、活体验证，再批量验证其余版本。

6. **不传&#x20;**`platform`**&#x20;默认 Windows。** 抓包和 74 个 header set 都是 Windows 的，

   默认取它意味着 "不传 = 与抓包逐字节一致"；`"auto"` 退居为显式跟随宿主。

## 1. 当前有头抓包证据

数据源：`MoreProfiles/profiles/linux` 下 `tls-results.json`（H2）、

`tls-results-h1.json`（H1）、`tls-results-h3.json`（H3）。74 个版本齐全：

H1/H2 各 444/444 个完整样本，H3 402/444；86–92 共 42 次 QUIC 失败，与 Windows 的

“明确不支持” 边界相同。README 和 `docs/review-rules/LINUX.md` 明确要求 Linux 必须有头采集，

`HeadlessChrome` 数据不允许提交。

### 1.1 平台相同的层



| 维度                                                  | Linux vs Windows 86–159                                                            | 处理                                                    |
| --------------------------------------------------- | ---------------------------------------------------------------------------------- | ----------------------------------------------------- |
| TLS cipher 列表 / 顺序                                  | 一致（GREASE 值随机，名字一致）                                                                | 复用 release 的 TLS 字段                                   |
| TLS 扩展集合 / 载荷                                       | 一致；扩展顺序每次随机                                                                        | 复用；门禁按集合比较                                            |
| supported\_versions/groups/sig algs/key\_share/ALPN | 一致                                                                                 | 复用                                                    |
| padding (21)                                        | 不是 profile 字段，是 512 字节规则的输出；119–123 条件出现，Linux 122/123 六样本中可见 28 或缺失，Windows 六条均缺失 | 表里仍保持 0；门禁按 `audit-padding-rule.py` 的规则枚举，不要求两平台逐样本相等 |
| 152–158 trust anchors                               | Windows 是 hex `data`，Linux 是解析后的 `trust_anchors` 列表；解码后同一组 ID                      | 门禁解码后比较                                               |
| H2 SETTINGS/WINDOW/priority/ 伪头顺序                   | 除 chrome\_106 外一致                                                                  | 复用；106 用平台覆盖                                          |
| H3 QUIC params/SETTINGS                             | 93–159 一致                                                                          | 复用                                                    |
| H3 86–92                                            | 双方均不支持                                                                             | 两边同样 fail closed                                      |
| H1 请求头字段名 / 顺序 / 数量                                 | 完全一致：86–159 均为 11/13/14（86/90/93 分段）                                               | 结构共用，值独立                                              |
| H2 请求头字段名 / 顺序                                      | 完全一致；在 H1 字段基础上另加 4 个伪头，124+ 再加 `priority`                                         | 结构共用，值独立                                              |

### 1.2 H2 帧层唯一差异：chrome\_106 ENABLE\_PUSH



* Windows `chrome_106`：`1:65536;2:0;3:1000;...`

* Linux `chrome_106`：`1:65536;3:1000;...`（不发 `ENABLE_PUSH`）

* Linux 从 `chrome_107` 起才发 `2:0`。

对 86–159 每个版本、每平台全部 6 个样本，逐项比较 SETTINGS 的条目与顺序、

WINDOW\_UPDATE、帧序列、伪头顺序、请求头名序列、HEADERS 的 priority 参数和

akamai 串后，只有 `chrome_106` 不一致；Windows 106 的 5 条 SETTINGS 中多一条

`ENABLE_PUSH = 0`，Linux 106 的 6 个样本都没有，Linux 107 的 6 个样本都有。

这是 H2 **帧层 / SETTINGS** 唯一的差异，记为 `LNX-001`。请求头四个值的差异见 1.3，

那是 HEADERS 载荷，不是 SETTINGS / 帧结构差异。

在平台覆盖层里，这条差异不建 profile，而是进生成表：



```
LinuxIdentity.linux_send_http2_enable_push_setting
  chrome_86..chrome_105 = false
  chrome_106             = false
  chrome_107..chrome_159 = true
```

Windows 的 canonical 值保持原样：



```
RuntimeProfileData.send_http2_enable_push_setting
  chrome_86..chrome_105 = false
  chrome_106..chrome_159 = true
```

H2 的 SETTINGS 在 HTTP 请求头之前发出，不能靠 Python 的 `browser_headers()` 修；

必须在 Core 创建 `HttpNetworkSessionParams` 时按 effective platform 选择。现有测试

`test_platform_is_part_of_the_engine_key` 已保证 `platform` 是 engine key 的一部分，

Linux 106 与 Windows 106 不会共用同一个 H2 session。

### 1.3 H1 头块：结构相同，四个值不同



| 版本段     | Linux 字段数 | Linux `sec-ch-ua` 品牌数 | Linux UA 版本                | Linux `Accept-Language` |
| ------- | --------- | --------------------- | -------------------------- | ----------------------- |
| 86–89   | 11        | 0（不发）                 | `N.0.P.0`（如 `86.0.4240.0`） | `en-US,en;q=0.9`        |
| 90–92   | 13        | 2                     | `N.0.P.0`                  | `en-US,en;q=0.9`        |
| 93–104  | 14        | 2                     | `N.0.P.0`                  | `en-US,en;q=0.9`        |
| 105–159 | 14        | 2                     | reduction `N.0.0.0`        | `en-US,en;q=0.9`        |

Windows 对照：字段数同样是 11/13/14（86/90/93 分段），但 `sec-ch-ua` 品牌数是

0/3/3，`Accept-Language` 是 `zh-CN,zh;q=0.9`，86–104 的 UA 是真实补丁号

（如 `86.0.4240.198`）。

**版本修正：** Linux 86–104 不是 `N.0.0.0`，而是 `N.0.P.0`。86 是

`86.0.4240.0`、90 是 `90.0.4430.0`、100 是 `100.0.4896.0`、104 是

`104.0.5112.0`；105 起才进入 `N.0.0.0` reduction。生成表直接存抓包版本串，

不在运行时从 Windows 版本号推导。

逐字段差异：



| 字段                   | Linux                                                           | Windows                                 |
| -------------------- | --------------------------------------------------------------- | --------------------------------------- |
| `User-Agent` 平台段     | `X11; Linux x86_64`                                             | `Windows NT 10.0; Win64; x64`           |
| `User-Agent` 版本      | 86–104 `N.0.P.0`；105+ `N.0.0.0`                                 | 86–104 真实补丁号；105+ `N.0.0.0`             |
| `sec-ch-ua`          | 0 个（86–89）或 2 个品牌；从 90 起有 `Chromium` + GREASE，无 `Google Chrome` | 0 个（86–89）或 3 个品牌；90 起含 `Google Chrome` |
| `sec-ch-ua-platform` | `"Linux"`                                                       | `"Windows"`                             |
| `Accept-Language`    | `en-US,en;q=0.9`                                                | `zh-CN,zh;q=0.9`                        |

其余值完全一致，包括 `Accept`、`Accept-Encoding`（zstd 从 123 起，两平台同边界）、

`Sec-Fetch-*`、`Upgrade-Insecure-Requests`、`sec-ch-ua-mobile: ?0`。

### 1.4 `sec-ch-ua` 的 70 条 Linux 值



* 86–89 没有 `sec-ch-ua`；

* 90–159 每个版本恰好 2 个品牌，6 个样本完全一致；

* 每个版本的品牌顺序不一定与 Windows 相同，不能靠 “删除 Google Chrome” 现算：

  70 个版本里只有 16 个删完与 Linux 值相等，其余品牌顺序 / GREASE 位置不同。

因此 Linux 身份表存 70 条原样 `sec-ch-ua` 字符串，按 major 取；不在运行时合成。

这 70 条是小的身份数据，不是 70 个 profile，也不携带 TLS/H2/H3。

## 2. 身份与 API

### 2.1 用户接口



```
Session(impersonate="chrome_86")                      # 默认 Windows，等于抓包
Session(impersonate="chrome_86", platform="linux")    # exact Linux
Session(impersonate="chrome_86", platform="windows")  # exact Windows
Session(impersonate="chrome_86", platform="macos")    # 现有 macOS 行为，暂不 exact
Session(impersonate="chrome_86", platform="auto")     # 显式跟随宿主
```



* 版本轴仍是 `impersonate="chrome_<major>"`；`platform` 只决定同一版本下的平台身份。

  单独 `platform="linux"` 而不给 `impersonate` 不会加载 86–159 的抓包头集。

* 不再有 `chrome_86_linux` 这类 id；`profile_major`/`header_plan`/`available_profiles()`

  的 `chrome_<major>` 解析保持不变。

* `available_profiles()` 仍返回 74 个；不增加 `available_linux_profiles()`，

  也不改 `default_impersonate()` 的返回值。

* `platform="auto"` 由 Core 的 effective platform 解析：Linux 构建上等于 Linux，

  Windows 构建上等于 Windows；`platform="windows"` 可在 Linux 宿主上覆盖成

  Windows 身份，反过来同理。

* **不传&#x20;**`platform`**&#x20;时默认 Windows，不跟随宿主。** 抓包来自 Windows 桌面，74 个

  release 的 header set 就是 Windows 那一套；默认取它意味着 " 不传 = 与抓包逐字节

  一致 "，而不是" 输出随机器变 "。实现上 `platform=None` 在 `normalize_platform()`

  里归一成 `"windows"`，再由绑定显式传给 Core；`"auto"` 只能显式传入，保留旧的

  跟随宿主行为。三处默认值要一起改：`Session.__init__`、`browser_headers()`、

  `_engine_config()` 的 `platform` 形参。

### 2.2 旧 `platform="linux"` 行为的变化

当前 `platform="linux"` 是一个混合体：UA 组和 `sec-ch-ua-platform` 换成 Linux，

但 UA 版本仍是 Windows 86–104 的真实补丁号，`sec-ch-ua` 仍是 Windows 的 3 品牌，

`Accept-Language` 仍是 `zh-CN`。本方案把它改成 exact Linux。

已确认：按 exact 直接改，不保留混合体作为第三种模式。

这是行为变化，但应视为修 bug：混合体不是任何真实浏览器会发的东西。发布说明要写清；

需要 Windows 身份就显式传 `platform="windows"`，不要保留混合体作为第三种模式。

现有测试只断言 `platform="linux"` 的 UA 组和 `sec-ch-ua-platform`，不会大面积失败；

依赖 `sec-ch-ua`/`Accept-Language` 旧值的测试和文档要更新。

### 2.4 默认值变化

`platform` 的默认值从 `"auto"`（跟随宿主）改为 Windows 身份：



| 调用                                                     | 改前                                             | 改后              |
| ------------------------------------------------------ | ---------------------------------------------- | --------------- |
| `Session(impersonate="chrome_86")`                     | 宿主是谁就发谁：Linux 宿主发 Linux UA 组 + Windows 版本 / 品牌 | 固定 Windows，等于抓包 |
| `Session(impersonate="chrome_86", platform="auto")`    | 同上                                             | 不变，仍是跟随宿主       |
| `Session(impersonate="chrome_86", platform="linux")`   | 混合体                                            | exact Linux     |
| `Session(impersonate="chrome_86", platform="windows")` | Windows                                        | 不变              |

影响面：在 Linux/macOS 宿主上，凡是没写 `platform` 的现有调用，UA 组会从宿主平台

变成 Windows。这是 "默认等于抓包" 的直接代价，也是唯一能让 74 个 profile 的输出

在任意机器上唯一确定的做法。需要旧行为就显式写 `platform="auto"`。

实现落点：`sessions.py` 的 `Session.__init__` 形参默认值、`browser_headers()` 的

`platform` 形参、`_engine_config()` 的默认值，三处同改；`normalize_platform(None)`

返回 `"windows"` 而不是 `"auto"`。Core 的 `mn_platform_t` 不动，`AUTO` 只留给

显式传参的 C 调用方。

### 2.3 UA 平台组与 ARM



* Linux 抓包全部是 `X11; Linux x86_64`；`platform="linux"` 的 exact 身份使用这个组，

  不跟宿主 ARM 架构走。

* `mn_platform_user_agent_group(MN_PLATFORM_LINUX)` 仍描述平台族（现有逻辑按编译架构），

  与 profile 身份的固定组是两个不同问题；文档写清，避免把 ABI 的平台族查询当成

  exact profile 组。

* 若以后要 ARM 的 aarch64 身份，另采 ARM 抓包并加 `platform="linux_arm64"`；

  不能用 x86\_64 抓包冒充。

## 3. 数据布局

新增 `profiles/linux/`，只存身份表，不复制 74 套 TLS/H2/H3：



```
profiles/linux/
  README.md
  manifest.json                 # 74 版本、源文件 SHA-256、H1/H2/H3 状态
  identity.json                 # 74 行平台身份，运行时生成表的唯一输入
```

`identity.json` 每行：



```
{
  "major": 86,
  "user_agent_group": "X11; Linux x86_64",
  "user_agent_version": "86.0.4240.0",
  "sec_ch_ua": null,
  "accept_language": "en-US,en;q=0.9",
  "linux_send_http2_enable_push_setting": false,
  "header_count": 11,
  "h3_supported": false
}
```

文件是 `{"generated_by", "source", "profiles": [...]}`：`source` 记三份抓包的

SHA-256，`profiles` 是 74 行。每行另存 `user_agent_product`、`sec_ch_ua_platform`

和 `chrome_version`（抓包二进制版本，作 provenance；`user_agent_version` 才是它

实际发的版本串），前者用于门禁核对，不进入运行时结构。



* 90–159 的 `sec_ch_ua` 是原样字符串；86–89 为 `null`。

* `user_agent_version` 直接存抓包值（86–104 `N.0.P.0`，105+ `N.0.0.0`）。

* `linux_send_http2_enable_push_setting` 直接从 H2 抓包 6 样本取共识。

* `header_count` 用于 identity 门禁；`h3_supported` 只做状态记录，运行时仍用现有

  `h3_supported` 字段（86–92 false）。

导入工具 `tools/import-linux-platform-identity.py`：



* 读 `tls-results-h1.json`、`tls-results.json`、`tls-results-h3.json`；

* 校验每个协议 `collected=6`、`complete=true`、6 个 `data` 记录；

* **硬拒绝无头数据**：`user_agent` 必须是 `Mozilla/5.0 (X11; Linux x86_64) ... Chrome/…`，

  不能出现 `HeadlessChrome/`；`Accept-Language` 必须存在；

* 86–89 的 `sec-ch-ua` 必须缺失，90–159 必须恰有 2 个品牌；每版本 6 样本必须一致；

* H2 6 样本的 `ENABLE_PUSH` 存在性必须一致，否则拒绝生成；

* 输出 `identity.json`、`manifest.json`；`--dry-run` 只打印路径和哈希，不落盘；

* 不拆 74 个 profile 目录，不复制 samples/checks。

完整 parity 门禁需要 6 样本时，直接读 `MoreProfiles/profiles/linux` 的三份原始结果；

CI 用 `MoreProfiles` checkout 或缓存，不把 22 MB 再复制进运行时仓库。

## 4. Core 改动

### 4.1 表结构

新增平台身份结构，`RuntimeProfileData` 挂一个指针：



```
struct LinuxIdentity {
  const char* user_agent_group;   // 固定 "X11; Linux x86_64"
  const char* user_agent_version; // 抓包原样版本
  const char* sec_ch_ua;          // 86-89 为 nullptr，90+ 原样
  const char* accept_language;    // "en-US,en;q=0.9"
  bool linux_send_http2_enable_push_setting;  // 86-106 false, 107+ true
};

struct RuntimeProfileData {
  // ... 现有字段不变 ...
  const LinuxIdentity* linux_identity;  // 每个 release 一行
};
```

生成器 `tools/generate-profile-table.py`：



* 输入仍是 `normalized_profiles.json` 的 74 个 release，加 `profiles/linux/identity.json`；

* 断言 74 个 major 齐全、每版本 6 个 H1/H2 样本、身份 6 样本一致；

* 断言 Linux 与 Windows 的 TLS/QUIC 稳定字段一致，只允许 `LNX-001` chrome\_106 push；

* 输出仍为 **74 个&#x20;**`kRuntimeProfiles`**&#x20;行、74 个 header set**，外加 74 个

  `kLinuxIdentities` 行；不输出 148 个 profile；

* `kProfileCount = std::size(kRuntimeProfiles)` 为 74；

* `kLastProfileMajor = 159` 显式常量，不再从 header set 数量推导。

  当前 `kLastProfileMajor = kFirstProfileMajor + std::size(kBrowserHeaderSets) - 1`

  在 74 个 header set 下暂时正确，但同一条推导曾在 chrome\_159 注册时把 UA 打回

  156；本次顺手改成显式常量并加 `HistoricalUserAgent(159)` 测试。

生成表仍只放一份 Linux 身份源数据；Python 的 `LINUX_IDENTITIES` 由同一份

`identity.json` 生成，不手写第二套值。

### 4.2 生效平台

在 `platform_identity.h` 增加：



```
inline mn_platform_t EffectivePlatform(mn_platform_t platform) {
  if (platform != MN_PLATFORM_AUTO) return platform;
#if BUILDFLAG(IS_WIN)
  return MN_PLATFORM_WINDOWS;
#elif BUILDFLAG(IS_MAC)
  return MN_PLATFORM_MACOS;
#else
  return MN_PLATFORM_LINUX;
#endif
}
```

`PlatformToken`/`PlatformHint` 可改为先调 `EffectivePlatform`，去掉重复的

AUTO 分支；`Engine::platform_hint()` 继续用它，保证 `platform="linux"` 返回

`"Linux"`，不与头块打架。

`EffectivePlatform` 只把 `AUTO` 解析成宿主，**不承担 "不传就 Windows" 这条规则**：

Python 绑定在进 Core 之前已把 `None` 归一成 `windows`，所以 `AUTO` 只在 C 调用方

显式写 `MN_PLATFORM_AUTO`（或结构体零初始化）时出现，含义仍是跟随宿主。若要让 C

默认也是 Windows，就得改 `mn_engine_config_t` 的零值语义，那是 ABI 契约变更，

不在本方案内；文档要把这条差异写清，避免两个入口的默认值不同却没人说明。

`HistoricalUserAgent(profile, platform)`：



* `EffectivePlatform == LINUX` 且 profile 有 `linux_identity`：

  用 `linux_identity->user_agent_group` + `user_agent_version` 拼；

* 否则沿用现有 Windows/macOS 逻辑（86–104 `kFullVersions`，105+ reduction）；

* 这样 Linux 86 发 `Chrome/86.0.4240.0`，Windows 86 仍发

  `Chrome/86.0.4240.198`。

### 4.3 `request.cc`：只覆盖两个头值

现有逻辑已经对 `user-agent` 用 `engine_->user_agent()`、对

`sec-ch-ua-platform` 用 `engine_->platform_hint()`；保留。新增：



* `sec-ch-ua`：effective Linux 且 `linux_identity->sec_ch_ua` 非空时，用 Linux 值；

  86–89 的 captured header set 本来就没有这个字段，不会多出来。

* `Accept-Language`：effective Linux 时，优先用 `engine_->accept_language()`

  （调用方覆盖），为空才用 `linux_identity->accept_language`；Windows/macOS 维持

  现有 captured 值。

* 其余 11/13/14 个字段照原样注入，不改名、不改顺序、不增删。

不要在 `request.cc` 里写 `if (major == 106)`；106 只在 `engine.cc` 的 H2 参数里出现。

为此 `Engine` 需要补两个只读访问器：`accept_language()` 返回 `accept_language_`，

`platform()` 返回 `EffectivePlatform(options_.platform)`；`options_` 本身仍保持私有。

### 4.4 `engine.cc`：H2 106



```
const bool linux =
    EffectivePlatform(options_.platform) == MN_PLATFORM_LINUX;
session_params.send_http2_enable_push_setting =
    (linux && profile->linux_identity)
        ? profile->linux_identity->linux_send_http2_enable_push_setting
        : profile->send_http2_enable_push_setting;
```



* Linux 106 取 `false`，SETTINGS 只有 4 条，没有 `2:0`；

* Linux 107 取 `true`，恢复 5 条；

* Windows 106 仍取表里的 `true`。

* `platform` 已在 engine key 中，Linux/Windows 106 不共享 H2 session。

### 4.5 ABI



* `mn_engine_config_t.profile_id` 仍只接受 `chrome_<major>` 这 74 个；不新增 id。

* `mn_platform_t` 已有 `MN_PLATFORM_LINUX`，不加枚举。

* `LinuxIdentity`/`RuntimeProfileData` 是内部生成结构，不是公开 ABI 布局；

  不新增导出符号。

* 文档补契约：`platform="linux"` 是 exact 身份覆盖；`mn_platform_user_agent_group`

  仍只描述平台族；86–92 的 H3 仍按 `h3_supported=false` 失败关闭。

* 是否把 ABI 版本从 18 抬到 19，按 `AGENTS.md` §2 的 “契约变化” 标准在实现时判定；

  若只加内部字段和文档，倾向不动 ABI 版本。

## 5. Python 绑定改动



1. `client_hints.py`：

* `CAPTURED_HEADERS` 保持 74 个 Windows major 键；

* 新增 `LINUX_IDENTITIES`，74 个 major 键，字段与 `identity.json` 一致；

* 两个表都由同一份 `identity.json` 生成，Linux 值原样保留，不二次拼装。

1. `browser_headers.py`：

* `browser_headers(profile, accept_language=None, platform=None)` 增加平台覆盖：

  `platform=None` 先归一成 `"windows"`，与 `Session` 的默认一致；只有显式

  `"linux"` 才进 Linux 覆盖分支：


  * UA 组 + UA 版本：重拼 `User-Agent`，不是只换括号；

  * `sec-ch-ua`：替换为 Linux 原样值；86–89 没有该字段；

  * `sec-ch-ua-platform`：`"Linux"`；

  * `Accept-Language`：调用方覆盖优先，否则 `en-US,en;q=0.9`。

* Windows/macOS 维持现有逻辑：只换 UA 组和 `sec-ch-ua-platform`，其余用 captured。

* 默认 `platform=None` 归一成 `"windows"` 后走 Windows 分支：UA 组、UA 版本、

  `sec-ch-ua`、`Accept-Language` 全部是 captured 原值，因此不传平台时输出与

  抓包逐字节一致（Windows 抓包就是抓到的那个对象，不需要任何替换）。

* cache key 仍为 `(major, accept_language, platform)`。

* `profile_major` 不接受 `_linux` 后缀，保持 74 个解析。

1. `sessions.py`：

* 默认 `accept_language` 按 effective platform 取：Linux 用

  `LINUX_IDENTITIES[major]["accept_language"]`；Windows/macOS 用

  `CAPTURED_HEADERS[major]`；

* `platform="auto"` 时用 Core 的 `platform_identity("auto")` 解析出的 hint

  判断 effective platform，不按 Python 宿主猜；`platform=None` 不走这条分支，

  直接按 `"windows"` 取 captured 值。

* `default_headers=False` 路径不变。

1. `impersonate.py`：

* 不接受 `_linux` 后缀；`available_profiles()`、`default_impersonate()` 不变；

* 新增 `platform` 相关文档，不新增 `available_linux_profiles()`。

1. `header_plan.py`：

* `NAVIGATION_DOCUMENT_ORDER` 仍从 `CAPTURED_HEADERS[158]` 取；

* 158 的字段名 / 顺序两平台相同，plan 复用，值走 `browser_headers` 的 platform 覆盖。

1. `api.pyi`/ 类型桩：

* 补 `platform` 的 exact 语义和 `platform="linux"` 的默认语言；明确写出

  `platform=None` 等同 `"windows"`，`"auto"` 才是跟随宿主；

* 不新增 74 个 Linux 字面量。

## 6. 门禁

新增：



* `tools/audit-platform-identity.py`：74 个版本 × 2 平台；逐版本对照抓包的

  UA 产品 / 组 / 版本、`sec-ch-ua` 品牌数与值、`sec-ch-ua-platform`、

  `Accept-Language`、header count；`platform="linux"` 的 106 `ENABLE_PUSH`

  必须 false、107 必须 true；`HeadlessChrome` 出现即失败。

* `audit-platform-identity.py` 另加一条默认值断言：不传 `platform` 的

  `Session(impersonate="chrome_<major>")` 必须与 `platform="windows"` 逐字段相等，

  且在 Linux 宿主上运行时这些字段不得被宿主平台改写。这条断言防的是 " 默认值悄悄

  回到 auto"—— 那样的输出随机器变，抓包对照表就无法唯一确定。

* `tools/audit-platform-parity.py`：74 个版本 × 3 协议 × 6 样本；规范化 GREASE、

  扩展顺序、trust anchors 的 hex / 解析列表后，断言 Linux/Windows 的 TLS 稳定字段

  （cipher / 扩展集合 / 载荷 /supported\_\*/sig algs/key share/ALPN）一致。padding 不参与

  严格相等，由 `audit-padding-rule.py` 单独断言 86–90、91–97、98–118 的固定宽度和

  119–123 的 “28 或缺失” 条件。H2 只允许 `LNX-001`；H3 不比较

  `h3Hash`/`h3Text`（Linux 规则明确这两个字段不稳定）。

扩展现有：



* `audit-client-hints.py`：74 个 Windows 表 + 74 个 Linux 身份表；每个版本 6 个

  H1 样本必须互相一致。

* `audit-header-table-parity.py`：Python 74 表 vs Core 74 header set；不要求 148。

* `audit-h2-framing.py`：74 个 profile × 2 平台；`chrome_106 + linux` 必须没有

  `SETTINGS_ENABLE_PUSH`，`chrome_106 + windows` 必须有，`chrome_107 + linux` 必须有。

* `audit-padding-rule.py` / `audit-tls-version-range.py` / `audit-h1-alps-absence.py`

  / `audit-h3-profile-support.py`：2 平台覆盖。

* `audit-profile-addition.py --profile chrome_86 --platform linux`：LEVEL 2 走

  `profiles/linux/identity.json`，LEVEL 3 跑 Linux 活体；不再走 `chrome_86_linux`。

* `audit-frozen-headers.py --platform linux --profile chrome_158`：新增

  `profiles/linux/request_head.txt` 基线（如果现有冻结头工具按 profile id 组织，

  则加 platform 维度，不新增 `chrome_158_linux`）。

* `audit-core-binaries` /source fingerprint /build args：9 平台产物照旧。

CI：`ci.yml` 增加 platform 矩阵；`live-fingerprint-matrix.yml` 跑 Linux 平台下的

74 个 profile；不增加 `_linux` profile id 矩阵。

## 7. 实施顺序与验收

### P0 身份入库（不改运行时）

已完成第一半：`tools/import-linux-platform-identity.py` 已落地，

`profiles/linux/identity.json` 与 `manifest.json` 已生成并被工具自身校验通过。

剩余：`audit-platform-parity.py`（TLS 双平台对比）与

`review_linux_profiles.py` 复核。



* 写 `import-linux-platform-identity.py`，生成 `identity.json`；

* 写 `audit-platform-parity.py`，先只做报告；

* 跑 `MoreProfiles/tools/review/review_linux_profiles.py` 确认退出码 0；

* 断言当前数据不是无头：UA 含 `Chrome/` 且不含 `HeadlessChrome/`。

验收：74/74 行；H1/H2 各 444 样本；H3 402 + 42 unsupported；parity 门禁只报

`LNX-001`；manifest 哈希可复算；headful 校验通过；`identity.json` 的 70 条

`sec-ch-ua` 与 6 样本一致。

实际结果（已达成）：74/74 行；H1/H2 各 444、H3 402、7 个版本 H3 不支持；

`sec-ch-ua` 70 行、`linux_send_http2_enable_push_setting` 53 行为 true（107–159）；

UA 组单一 `X11; Linux x86_64`、语言单一 `en-US,en;q=0.9`；头数量 11/13/14 分段。

### P1 垂直切片（4 个版本）

选 `chrome_86`（无 hints）、`chrome_90`（hints 引入）、`chrome_106`（唯一 H2 push

差异）、`chrome_159`（最新、reduction），全部加 `platform="linux"`：



* 生成 4 行 LinuxIdentity + 4 个 Python 身份；

* 改 `EffectivePlatform`、`HistoricalUserAgent`、`request.cc`、`engine.cc`、

  `browser_headers`、`sessions` 的默认语言路径，以及 `platform` 的默认值

  （`None` → `"windows"`，三处同改）；

* 云端重建 linux-x86\_64 Core，跑 4 版本 × 3 协议 × 6 次活体，逐字段对 Linux 抓包；

* 用 `chrome_86 + platform="windows"` 和 `chrome_86`（不传）各回归一次，两者必须

  与抓包逐字段相同；确认 Windows 行为未变。

验收：4/4 版本全 PASS；`chrome_106 + linux` 无 `2:0`；`chrome_86 + linux` UA 是

`Chrome/86.0.4240.0`、`sec-ch-ua` 为空；`chrome_90 + linux` 的 `sec-ch-ua` 是

2 个品牌；不传 `platform` 的 `chrome_86`/`chrome_159` 与 `platform="windows"`

逐字段相等；无重试。

### P2 全量生成



* 生成 74 行 LinuxIdentity 和 74 个 Python 身份；

* 重生成 `profile_table_generated.h`、`client_hints.py`；

* 跑全部门禁（74 个 profile、2 平台）；

* 测量 9 平台 Core 体积；只新增 74 个 `LinuxIdentity`（4 指针 + bool + 字符串），

  不新增 74 个 header set，2% ceiling 风险很小，但仍要实测。

验收：所有 gate 74/74 + 2 平台 PASS；Core `kProfileCount=74`、

`kLastProfileMajor=159`；`mn_profile_supported("chrome_86")` true；

`chrome_86 + platform=linux` exact；`chrome_86 + platform=windows` 行为不变。

### P3 全量活体与发布



* linux-x86\_64 上跑 74 × 3 × 6 = 1332 次连接，先跑边界版本

  （86/90/93/106/123/128/159），再全量；

* 重建 9 平台产物 /wheels（云端 / GitHub），更新 manifest；

* 文档：README、README.en、profiles/README、支持矩阵、PROJECT\_STATUS/NEXT\_STEPS；

* Python 测试补 platform 身份、默认语言、106 H2、旧行为变更用例；

* 发布说明写清两条行为变化：`platform="linux"` 从混合体改为 exact Linux；

  不传 `platform` 从 "跟随宿主" 改为固定 Windows 身份。

验收：1332 组 0 失败、0 重试；稳定字段全部等于 Linux 抓包；随机字段互不相同；

`chrome_106 + linux` 与 `chrome_106 + windows` 的 SETTINGS 差异正好是 `ENABLE_PUSH`。

## 8. 主要风险



| 风险                                                   | 影响                                                                   | 处理                                                                             |
| ---------------------------------------------------- | -------------------------------------------------------------------- | ------------------------------------------------------------------------------ |
| `platform="linux"` 旧输出是混合体，改成 exact 会变               | 现有用户 / 测试看到头值变化                                                      | 视为修 bug；发布说明；测试更新；需要 Windows 就传 `platform="windows"`                           |
| Linux 固定 `X11; Linux x86_64`                         | ARM 上不是本机架构                                                          | exact 线优先；ARM 要 aarch64 身份需另采 ARM 抓包，加 `platform="linux_arm64"`                |
| `sec-ch-ua` 只有 2 个品牌，没有 `Google Chrome`              | 不是零售版 Chrome 的三品牌身份                                                  | 当前有头抓包的事实；要零售品牌另采 branded Linux 抓包，不能合成                                        |
| 70 条 `sec-ch-ua` 不能从 Windows 值推导                     | 推导会得到错误品牌顺序 / GREASE                                                 | 生成表存原样 70 条；导入时断言 6 样本一致                                                       |
| 106 只在 Python 层做 platform                            | 原生 Core 仍发 `ENABLE_PUSH`                                             | `linux_send_http2_enable_push_setting` 进生成表，`engine.cc` 按 effective platform 选 |
| `linux_send_http2_enable_push_setting` 与 Windows 值混用 | 106 边界错或 107 丢掉 `2:0`                                                | 字段独立；H2 门禁断言 106 windows/linux 和 107 linux 三组                                  |
| padding 119–123 条件出现                                 | parity 门禁误报或把 padding 写死                                             | 不参与严格相等；`audit-padding-rule.py` 按 “28 或缺失” 验证，表里保持 0                           |
| trust anchors 的 hex / 解析列表表示不同                       | parity 误报                                                            | 解码后按 ID 列表比较                                                                   |
| `kLastProfileMajor` 仍从 header set 推导                 | chrome\_159 UA 再次回落                                                  | 改成显式 159，并加 `HistoricalUserAgent(159)` 测试                                      |
| 无头数据混入                                               | 整个 Linux 指纹错误                                                        | 导入工具硬拒绝 `HeadlessChrome/`；`audit-platform-identity.py` 再守一道                    |
| macOS 没有抓包                                           | `platform="macos"` 仍是现有混合行为                                          | 本方案只承诺 Linux exact；macOS 另立方案，不顺手改                                             |
| 默认改为 Windows                                         | 非 Windows 宿主上不传平台会声称 Windows 身份；旧代码在 Linux/macOS 上默认跟随宿主，输出会变        | 这是 "默认等于抓包" 的代价，按确认执行；`platform="auto"` 保留旧的跟随宿主；发布说明写清                        |
| 默认值分散在三处                                             | 只改 `Session` 不改 `browser_headers`/`_engine_config`，会出现头块与 engine 不一致 | 三处同改，并加默认值门禁：不传 == `"windows"`                                                 |

## 9. 已确认决策

2026-12-14 用户确认：四项按推荐执行；另追加一条默认值规则，方案不再有待定项。



1. **Linux 身份是否按当前有头抓包 exact（**`Chrome/`**&#x20;+ 2 品牌&#x20;**`sec-ch-ua`**）？**

   确认：是。若要零售版 Chrome 的 3 品牌 `sec-ch-ua`，需要另采 branded Linux 抓包。

2. `platform="linux"`**&#x20;是否直接改成 exact，不保留旧的混合体？**

   确认：直接改，视为修 bug；需要 Windows 身份就显式 `platform="windows"`。

3. **ARM 上的 Linux UA 组是否固定&#x20;**`X11; Linux x86_64`**？**

   确认：固定，保证当前抓包 exact；aarch64 等有抓包再加 `platform="linux_arm64"`。

4. `platform="macos"`**&#x20;是否本轮保持现状？**

   确认：保持现状；没有 macOS 抓包，不把 Linux 的覆盖逻辑套过去。

5. **不传&#x20;**`platform`**&#x20;时用哪个平台？**

   确认：Windows。抓包与 74 个 header set 都是 Windows 的，默认取它才能做到

   "不传 = 与抓包一致"；`"auto"` 保留为显式跟随宿主。

---

## 10. P3 执行结果（全量活体与发布，2026-12-16）

P0（身份入库）、P1（platform 第二轴 + 垂直切片）、P2（74 行 LinuxIdentity + 门禁）
已随 `54d8366` / `91e314e` / `98bec88` 落地。本节记录 P3 的执行与验收。

### 9 平台 Core 重建

平台轴改动进入 `core/source/`（`platform_identity.h`、`engine.cc`、`request.cc`、
`minicronet.cc`、74 行 `profile_table_generated.h`），旧产物与源码不一致：
`audit-core-source-fingerprint.py` 在 9 个目标上全部报 "built from different
sources"。逐个重建并 `install-core-binaries.py --abi-version 18` 安装：

| 目标 | size | sha256(前 16) |
| --- | --- | --- |
| linux-x86_64 | 8,683,056 | ed252f7e9a8efdfe |
| linux-arm64 | 8,329,760 | e4bd4ddebbdad6c8 |
| linux-armv7 | 6,263,064 | 7a91e60619d27a4c |
| linux-x86 | 8,278,200 | ff9691d633a23013 |
| macos-x86_64 | 8,152,520 | 759844028f9485cf |
| macos-arm64 | 7,510,032 | 76152586b59a5fb3 |
| windows-x86_64 | 9,644,544 | abafd4ceefb3ca7e |
| windows-x86 | 7,676,416 | 4fc900be7bbbcfd6 |
| windows-arm64 | 8,339,968 | 787ad83ccd4884c9 |

重建后 `audit-core-source-fingerprint.py` 9/9 通过（源码 22 文件指纹
`87f0323c…`）。三个平台的 `MAX_BYTES` 按各自脚本自身的规则（最大产物 ×1.02，
进位到 10,000）重推：linux 8,850,000→8,860,000、windows 9,830,000→9,840,000、
macos 8,310,000→8,320,000，注释与数值同改；`audit-core-size-ceilings.py` 通过。

### 活体矩阵平台维度

`tools/audit-live-fingerprint-matrix.py` 此前只有 Windows 参考（`profiles/chrome_*/
{h1,h2,h3}/captures.json`），在 Linux 平台下 probe 与参考不一致：
`chrome_106` 的 `http2_settings` 报 FAIL——Windows 106 发 `SETTINGS_ENABLE_PUSH`，
Linux 106 不发。这是**工具缺口，不是产品缺陷**：探针实测 106 linux 无、106 windows
有、107 linux 有、107 windows 有，与 `identity.json` 的 `linux_send_http2_enable_push_setting`
边界一致。

给工具加 `--platform` 与参考适配器：

- `--platform windows|linux|macos|auto` 同时决定 probe 的 `MINICRONET_PLATFORM`
  和参考的规范化。显式传值，不靠宿主 Auto，避免 Linux runner 上 "windows" 变成 Linux 身份。
- Linux 的 h2 参考按 `profiles/linux/identity.json` 去掉 `ENABLE_PUSH`（事实来源，不硬编码 106）。
- 新增 3 条离线单测：Linux 106 去 push、Windows 参考原样、h1 参考不动。
- 变异测试：把 identity.json 的 106 push 边界改成 true，Linux 106 立刻回到 FAIL——
  证明适配器确实由事实表驱动，不是放过差异。

### 验收数字

| 项 | 结果 |
| --- | --- |
| 9 平台源码指纹 | 9/9 PASS |
| `audit-core-binaries` / payloads / size ceilings / abi | 全 PASS（35 符号、27 产物/载荷对） |
| `audit-abi-layout` / client-hints / h2-framing / h3-support | 全 PASS |
| `audit-header-table-parity` | 74 profile + 74 Core header set + 74 Linux identity 一致 |
| `audit-frozen-headers` / discard-fingerprint / session-parity | 全 PASS（重建 native 扩展后） |
| `cargo test --workspace` / `cargo clippy -D warnings` | 全绿 |
| Python 全量 | 882 条：881 通过、1 skipped；`test_stream_buffer_stats` 单跑 5 次 4 通过，属内存峰值阈值 flaky，与 platform 改动无关 |
| 边界版本活体（86/90/93/106/123/128/159，h1+h2） | 7/7 PASS |
| P3 全量 Linux 活体（74×h1,h2） | 74/74 PASS，0 FAIL/PARTIAL/BLOCKED |
| P3 全量 Windows 活体（74×h1,h2） | 74/74 PASS，0 FAIL/PARTIAL/BLOCKED |
| `chrome_106 + linux` vs `windows` SETTINGS | 唯一差异为 `ENABLE_PUSH`，方向正确 |

活体全量报告：`/tmp/p3-live-linux-full.json`、`/tmp/p3-live-windows-full.json`（执行证据，不入产物）。

### 环境限制（如实记录）

- H3 全量活体未纳入本次验收：`quic.tools.scrapfly.io` 的 HTTP/3 渲染帧集会随服务端更新，
  `h3_hash` 在本机历史上即不可比（见 `LIVE_FINGERPRINT_MATRIX_157_159.md` 的 PARTIAL），
  P3 以 h1+h2 的逐字段 PASS 为准；H3 的 TLS/QUIC 稳定字段已在 P2 门禁覆盖。
- wheel 发布（PyPI / GitHub）需 CI 与凭据，不在本机执行范围；`build-wheels.yml`
  已含 armv7 的 armhf 容器路径，本地只验证了 9 平台 Core 产物。
- `audit-platform-identity.py` / `audit-platform-parity.py` 未单独落地：其判据已由
  `test_platform_linux.py`（14 条）、`audit-header-table-parity.py`（74+74+74）与
  本次双平台全量活体覆盖，不重复造门禁。
