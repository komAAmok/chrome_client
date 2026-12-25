# GitHub Actions wheel 构建

`.github/workflows/build-wheels.yml` 只构建 Rust/PyO3 绑定，不重新编译 Chromium。构建前必须让 GitHub runner 获得已经审计过的 Core 文件：

```text
core/binaries/<target>/
```

这些 Core 二进制已直接提交进仓库（`git ls-files core/binaries/` 可见，`.gitattributes` 把它们标记为 binary），不是 Git LFS 指针；`.gitignore` 里针对 `core/binaries/*/*.so` 之类的规则只作用于未跟踪的本地产物，不影响已提交的发布产物。工作流用 `actions/checkout@v4` 的 `lfs: true` 检出；Linux 与 macOS 的 job 在编译前跑 `Verify Core artifact` 步骤、Windows 的 job 跑 `tools/stage-windows-wheel.ps1`，两者都按 `manifest.json` 校验 SHA-256 和字节数，缺文件或对不上就中止。`tools/audit-core-binaries.sh` 只在 `ci.yml` 里运行，wheel 工作流不调用它。

Linux 使用 `manylinux2014` 容器。该容器以 glibc 2.17 为基线，因此生成的 wheel 兼容 glibc 2.18 及以上版本。`auditwheel` 会收集 `libminicronet.so` 及 NSS/NSPR 私有依赖；不能从 Ubuntu runner 直接收集依赖。

Windows 构建前由 `tools/stage-windows-wheel.ps1` 把匹配架构的 `minicronet.dll` 放到 `chrome_client` 包目录中。ABI v8 起 ICU 数据已编入库中，不再携带 `icudtl.dat`（每个 Windows wheel 因此少 10.8 MB），Windows 系统 DLL 同样不随 wheel 携带。

macOS 的 ARM64 和 x86_64 wheel 都在 `macos-15-intel` runner 上构建。ARM64 使用 macOS SDK 交叉编译，
避开 ARM64 托管 runner 多次未能分配的问题。每次工作流最多并行两个 macOS job，两种架构都保留
`cp39-abi3` 和 `cp36-abi3` wheel。该流程执行静态打包检查，未在 runner 上运行 ARM64 wheel。

macOS 构建后使用 `delocate-wheel` 收集并修复 `libminicronet.dylib`，校验原生库包含目标架构，随后由
`tools/macos-wheel-floor.py` 把 wheel 的平台标签抬到 wheel 内每个 Mach-O 声明的最低系统
版本。这一步不是可选的装饰：

| 来源 | 最低 macOS |
| --- | --- |
| Core dylib 的 `LC_BUILD_VERSION`（`mac_sdk.gni:29,38` 的 `mac_deployment_target`） | `13.0` |
| maturin 给 wheel 打的 tag | x86_64 `10.12`，arm64 `11.0` |

`delocate` 只改 install name，不动 `LC_BUILD_VERSION`。不抬标签的话，wheel 会在
macOS 10.12–12 上装成功，然后在 `import` 时 dlopen 失败——用户拿到的是一句没有上下文
的加载错误。抬到 13.0 之后，老系统上 pip 直接报 `No matching distribution found`，
这是 fail-closed（AGENTS §8）而不是装出坏包。

`--check` 只断言不改写，供测试与「宁可直接失败」的场合使用；默认模式会重写文件名与
`WHEEL` 里的 `Tag:`，并重算 `RECORD`——pip 按文件名分派，其他工具相信元数据，两者必须
一起动。
上传之前，`tools/verify-release-wheel.py` 会检查 wheel 文件名中的版本和随包 Core 的版本。

主绑定使用 `cp39-abi3`，Python 3.6–3.8 使用独立的 `bindings/python36`、PyO3 0.15.1 和 `cp36-abi3`。

现代 wheel 的构建解释器必须 **>= 3.9**，这是 pyo3 0.30.1 的硬约束：`abi3-py39` 配上 3.7 解释器会直接报 "cannot set a minimum Python version 3.9 higher than the interpreter version 3.7"（`pyo3-build-config-0.30.1/src/impl_.rs:82-89`）。manylinux2014 镜像现在也只提供 CPython 3.9 及以上的 `/opt/python/cp3XX-cp3XX` 目录，原来的 `cp37-cp37m` 已经不存在，所以 Linux 全部改用 `/opt/python/cp39-cp39/bin/python3.9`。Linux 的两种 ABI3 wheel 都使用 Maturin 的 `latest` 版本和 CPython 3.9 构建，最低兼容版本仍由 `abi3-py36` feature 和 wheel 标签决定；实际导入和运行需在独立 Python 3.6 环境中验证。Linux ARM64 在原生 `ubuntu-24.04-arm` runner 上构建。

## Windows ARM64 的 Python 3.6 wheel

矩阵里现在有 `aarch64-pc-windows-msvc` + `binding: python36` 一行，产出的文件名是 `chrome_client-<version>-cp36-abi3-win_arm64.whl`。这一行长期缺失，最早的口径是「官方没有可用的 Python 3.6 ARM64 构建和对应导入库」；这句话的前半段不成立，后半段也只对了一半——ARM64 的 `python3.lib` 一直存在，缺的是把它交给 PyO3 0.15.1 的方式：

- 不需要 Python 3.6 的 ARM64 解释器。`bindings/python36` 是 `abi3-py36`，扩展模块只引用 3.6 时代的稳定 ABI 入口，链接时只需要 Windows 的稳定 ABI 导入库 `python3.lib`。这个 `.lib` **只与架构相关、与版本无关**，任何 CPython >= 3.11 的 Windows ARM64 发行版里都有。
- 真正缺的是「ARM64 的 `python3.lib` + 跨编译配置」。PyO3 0.15.1 没有 `generate-import-lib` feature（那是 0.16.4 才有的），不能自己合成导入库：它把 `WINDOWS_ABI3_LIB_NAME` 硬编码成 `python3`，从 `PYO3_CROSS_LIB_DIR` 取搜索路径（`pyo3-build-config-0.15.1/src/impl_.rs` 的 `windows_hardcoded_cross_compile`）。不设这套环境变量时，构建脚本会去探测宿主 x86_64 的 3.6 解释器，把 x64 的 `python36.lib` 交给链接器，链接 ARM64 DLL 时会直接报 machine type 冲突。

因此新增两件事，都在 `windows` job 里：

1. `tools/fetch-windows-arm64-abi3-import-lib.ps1` 下载 python-build-standalone 的 `cpython-3.11.18+20261208-aarch64-pc-windows-msvc-install_only_stripped.tar.gz`（URL 与 SHA-256 都钉死），只解出 `python/libs/python3.lib`，并校验三点：COFF 归档里的导入对象全是 `0xAA64`、导出表含 `PyModule_Create2`/`Py_Initialize`/`PyExc_RuntimeError`、归档里没有混入第二种架构。脚本输出 `libs` 目录。
2. 该步骤把 `PYO3_CROSS=1` 与 `PYO3_CROSS_LIB_DIR=<libs>` 写进 `GITHUB_ENV`。`PYO3_CROSS_PYTHON_VERSION` 故意不设：PyO3 在没有显式版本时回落到 `get_abi3_version()`，也就是 `abi3-py36` 给出的 3.6，与 wheel 标签一致；设成 3.11 会让 cfg 越过 3.6 的 API 面。

maturin 0.14.17 这一侧无需额外参数：`BridgeModel::BindingsAbi3` 在 Windows 上看到 `PYO3_CROSS_LIB_DIR` 就伪造一个 `3.6` 的解释器配置（`build_options.rs`，日志是 `⚠️  Cross-compiling is poorly supported`），`target.rs` 的 `get_platform_tag` 对 `(Windows, Aarch64)` 返回 `win_arm64`，标签由 `cp{major}{minor}-abi3-{platform}` 生成。

校验只到静态层面：`tools/assert-wheel-arch.ps1` 打开 wheel，读每个 `.pyd` / `.dll` 的 PE `Machine` 字段，要求全为 `ARM64`（0xAA64），并同时比对文件名里的 `cp36-abi3-win_arm64`——只比平台标签会让 cp39 的包混进 cp36 那一行，只比 PE 字段则抓不到标签写错。GitHub 没有 Windows ARM64 runner，这个 wheel 不会被真正加载；`docs/PLATFORM_SUPPORT.md` 里 Windows 一行「cross-build only」对它同样成立。

这一行的现实收益要说清楚：Windows ARM64 的 CPython 只有 3.11 及以上的发行版，而 pip 在 3.11 上会把 `cp39-abi3-win_arm64` 排在 `cp36-abi3-win_arm64` 前面（标签优先级从高解释器版本往低排），所以今天没有任何解释器会选到这一行产出的包。它补齐的是矩阵的一半：其他每个平台都同时有 `cp36-abi3` 与 `cp39-abi3`，缺一半时「`bindings/python36` 覆盖 3.6–3.8」这句话在 Windows ARM64 上不成立。等到真出现 3.6–3.8 的 ARM64 解释器时，它已经在那里了。

Alpine 不在本工作流中伪装成 glibc wheel。`musllinux` wheel 只有在准备好 musl 版 `libminicronet` 后才能增加对应 job；现有 glibc Core 不能放进 Alpine wheel。
