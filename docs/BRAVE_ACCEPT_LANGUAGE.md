# Brave Accept-Language 权重源码核对

核对日期：2026-12-25。本文记录官方源码与用户提供的抓包之间的对应关系，
Core 已接入 capture-derived profile，未进行真实浏览器二进制对照。

## 编号与抓包

三份 `brave-tls-results-{h1,h2,h3}.json` 各含 Chromium major 97–159，
每版每协议 6 条，共 1,134 条。profile 编号沿用这些 Chromium major；
Brave 产品版本单独保存，例如 Chromium 102 对应输入中的 Brave `1.39.111`，
106 对应 `1.44.112`，159 对应 `1.101.68`。产品版本不能从 UA 的 `Chrome/` 推导。

## Chromium 102 / Brave 1.39.111

官方文件：
[reduce_language_navigation_throttle.cc](https://github.com/brave/brave-core/blob/v1.39.111/browser/brave_shields/reduce_language_navigation_throttle.cc)。

`ReduceLanguageNavigationThrottle::UpdateHeaders()` 先取语言列表的第一项，
再从六个后缀中选择一个：`;q=0.5`、`;q=0.6`、`;q=0.7`、`;q=0.8`、`;q=0.9` 和空串。
因此输入中的 `zh-CN;q=0.5` 到 `zh-CN;q=0.9`，以及不带 q 的 `zh-CN`，都有源码解释。
不能把空串后缀误判成缺少 Accept-Language。

同 tag 的
[FarbleHTTPAcceptLanguage 浏览器测试](https://github.com/brave/brave-core/blob/v1.39.111/browser/farbling/brave_navigator_languages_farbling_browsertest.cc)
分别验证关闭、标准和严格指纹防护时的行为；标准模式验证两个域名使用不同权重。

## Chromium 106 / Brave 1.44.112

官方文件：
[brave_reduce_language_network_delegate_helper.cc](https://github.com/brave/brave-core/blob/v1.44.112/browser/net/brave_reduce_language_network_delegate_helper.cc)。

`FarbleAcceptLanguageHeader()` 先截取首选语言，并在存在地区子标签时补充基础语言。
`zh-CN` 因而生成 `zh-CN,zh`。从 `kFakeQValues[prng() % kFakeQValues.size()]` 选择后缀，
结果限定为 0.5、0.6、0.7、0.8、0.9。

抓包中的 Brave `1.101.68` 使用同一路径的
[该 tag 源码](https://github.com/brave/brave-core/blob/v1.101.68/browser/net/brave_reduce_language_network_delegate_helper.cc)，
仍保留上述五档权重；该版本还区分标准与严格模式对基础语言的处理。
不能用当前 master 的规则覆盖所有历史 tag。

## 随机化的作用域

[Brave 1.44.112 的 BraveFarblingService](https://github.com/brave/brave-core/blob/v1.44.112/components/brave_shields/browser/brave_farbling_service.cc)
在 `MakePseudoRandomGeneratorForURL()` / `GetFarblingToken()` 中按站点 eTLD+1 和会话种子
派生确定性的伪随机生成器。会话种子由 `base::RandBytes` 初始化。

这表示同一会话、同一站点的结果应保持稳定；不能把它简化成每个请求重新随机选择权重。
六次输入的权重不同本身不能证明六次处于同一个 Brave 会话，原始采集上下文不足以验证这一点。

## 对接入门禁的影响

- Accept-Language 的有限域权重应与稳定语言字段、稳定头顺序分开验证；
  不能冻结第一条样本，也不能要求六个有限域取值互不重复。
- 只有明确匹配对应规则的权重变化才能通过；语言改变、头顺序改变和其它稳定字段漂移仍应失败。
- Core 回归覆盖同一站点的稳定性、Engine 隔离、显式调用方覆盖和默认头抑制。
  随机化不应放进 Python 等绑定层。
- Chromium 121 原始第 4 条 H3 缺少 SETTINGS；现使用补充文件中的六条完整 H3，
  与原始 H1/H2 一起通过门禁。Accept-Language 源码不能代替缺失的网络观测。

本调查证明权重变化有官方实现依据，不能据此把尚未实现或验证的随机化登记为已支持。
