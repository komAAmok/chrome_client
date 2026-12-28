# Platform support

| Platform | Target |
| --- | --- |
| Windows | x86, x86_64, ARM64 |
| Linux | x86, x86_64, ARMv7 (hard-float), ARM64 |
| macOS | x86_64, ARM64 |

Android, Java, public JNI, UI, and unrelated Chromium targets are outside this
project.

## Linux ARMv7 is hard-float only

The ARMv7 artifact is built for `armv7-unknown-linux-gnueabihf`: EABI5, hard
float, `arm_float_abi = "hard"`. `tools/build-core-linux-armv7.sh` sets that
explicitly because `build/config/arm.gni` falls back to `softfp` whenever
`target_cpu` differs from `v8_target_cpu`, which is this build. A soft-float
userland cannot load it, and mixing the two in one process is undefined.

`build/config/arm.gni` also sets `arm_use_neon = true` with no per-target
override, so the artifact requires NEON. Every ARMv7 core Chromium supports for
its own builds has it; a pre-NEON core (ARMv7-A without the Advanced SIMD
extension) will raise SIGILL rather than report a missing feature.

## Runtime evidence per platform

The [wheel workflow](../.github/workflows/build-wheels.yml) defines 17 builds
across nine Core targets. The table describes its configured checks. Confirm
publication for a particular release from the workflow run and the PyPI file list.

| Core target | Wheel ABI | Wheel check |
| --- | --- | --- |
| linux-x86_64 | cp39-abi3, cp36-abi3 | `auditwheel show` on both. `python39-smoke` installs the modern wheel on CPython 3.9, imports it and makes an HTTPS request. |
| linux-x86, linux-arm64 | cp39-abi3, cp36-abi3 | Static inspection with `auditwheel show` |
| linux-armv7 | cp39-abi3 | Static inspection of the platform tag and bundled ARM library |
| windows-x86, windows-x86_64, windows-arm64 | cp39-abi3, cp36-abi3 | Check the bundled DLL, PE architecture and wheel tag |
| macos-x86_64, macos-arm64 | cp39-abi3, cp36-abi3 | Check the bundled dylib, architecture, minimum OS and release version |

The Linux x86_64 host can also run [HTTP smoke tests](../tools/run-http-smoke.py)
against its local Core. The other eight targets still need a recorded request
on the corresponding system. A matching library and wheel tag alone cannot
establish that the package loads there.

### ARMv7 runtime verification

The ARMv7 job builds in a Bullseye armhf container under QEMU. It checks for
an `armv7l` tag and an embedded `libminicronet*.so` identified as 32-bit ARM.
The job does not load the resulting wheel. An earlier execution attempt ended
with `qemu: uncaught target signal 11`. The [follow-up](NEXT_STEPS.md)
tracks the unresolved cause and the need for an ARMv7 runtime test.
