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

| Target | Build | Loaded and issued a request | Wheel |
| --- | --- | --- |
| linux-x86_64 | yes | yes (`tools/run-http-smoke.py` on the build host) | published |
| linux-x86 | yes | no emulator on the build host | published |
| linux-armv7 | yes | **no emulator on the build host** | **published, unverified at runtime** |
| linux-arm64 | yes | no emulator on the build host | published |
| windows-x86 / windows-x86_64 / windows-arm64 | yes | no (cross-build only) | published |
| macos-x86_64 / macos-arm64 | yes | no (cross-build only) | published |

### ARMv7 wheel: built and published, not run

`build-wheels.yml` builds an `armv7l` wheel and uploads it with the others, so it
reaches PyPI with the rest of the release. **No step in that pipeline loads it.**
There is no ARMv7 GitHub-hosted runner, so every build step runs under QEMU and
the wheel is verified statically only:

- it is tagged `armv7l` (a wrong-architecture wheel fails the build);
- it embeds `libminicronet.so`, and `file` reports `ELF 32-bit ... ARM ... EABI5`
  (a wheel without the Core, or with another architecture Core, fails the build).

What that does not prove is that the Core can issue a request on ARMv7. The
project has never loaded this artifact: an earlier attempt failed with
`qemu: uncaught target signal 11` and the cause was never separated from a QEMU
compatibility problem (`docs/NEXT_STEPS.md`).

A tick in a table above therefore does not cover ARMv7 runtime. The wheel ships
because the two failures that would otherwise be silent -- wrong architecture,
missing Core -- are caught at build time; a runtime failure is not, and this is
the one platform in the matrix where that is true.

Only `linux-x86_64` has a recorded run on this project, which is the same thing
`README.md` says. A ✓ in the table above means "committed and audited", not
"executed": the audit is static (symbols, sizes, loader name, embedded payloads)
and cannot tell a loadable artifact from an unloadable one.
