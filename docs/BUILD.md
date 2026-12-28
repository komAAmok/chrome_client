# Build layout

Chromium is built outside this repository. This repository stores Core sources
and patches, the ABI header, binaries, manifests, bindings and profile evidence.

For local Core selection:

```sh
MINICRONET_CORE_DIR=/path/to/core/binaries/linux-x86_64 \
MINICRONET_REQUIRE_NATIVE=1 \
cargo check -p minicronet
```

The nine platform directories are intentionally explicit; no script silently
switches architecture.

After migrating a Core build, verify all targets and manifests:

```sh
tools/audit-core-binaries.sh
```

The ABI header, Rust declarations, Core definitions, and all three platform
export tables can be checked without a Chromium checkout:

```sh
tools/audit-abi.sh
```

Rust type checks do not load the native Core. Linux x86_64 tests need the staged
Core on the loader path. The WebSocket hook tests also start a local Python 3
peer. The Python H2 readback test requires OpenSSL, ALPN and either Python
`hpack` or system `libnghttp2`.

```sh
cargo check --workspace --all-targets
LD_LIBRARY_PATH="$PWD/core/binaries/linux-x86_64" \
  MINICRONET_REQUIRE_NATIVE=1 cargo test --workspace --all-targets
```

## Building the Core

All nine platform scripts need a pinned Chromium checkout; `tools/core-paths.sh`
resolves it from `CHROMIUM_SRC`, a sibling `../chromium/src`, or
`$HOME/chromium/src`.

Run the scripts sequentially because they sync into the same checkout. To
rebuild all nine targets, run the following from the repository root in Bash.

```bash
set -e
source tools/core-paths.sh
export CHROMIUM_SRC="$(resolve_chromium_src)"
for script in tools/build-core-*.sh; do
  "$script"
done
```

`tools/build-core-linux-armv7.sh` is the one script whose sysroot is not
fetched by `gclient runhooks`: `debian_bullseye_armhf-sysroot` is only
downloaded for `--arch=arm`. The script names the command when it is missing:

```sh
(cd "$CHROMIUM_SRC" && python3 build/linux/sysroot_scripts/install-sysroot.py --arch=arm)
MINICRONET_PKGCONF_DIR=/tmp/pkgconf/root tools/build-core-linux-armv7.sh
```

It sets `arm_float_abi = "hard"` explicitly. `build/config/arm.gni` defaults to
`softfp` whenever `target_cpu` differs from `v8_target_cpu`, which is this
build, and the armhf sysroot is hard-float; leaving the default would mix two
ABIs in one link.

Each script syncs the Core sources, builds, strips, audits, and leaves the
artifact under `$CHROMIUM_SRC/out/`. Windows directories use `MiniCronet-win-*`
with the target architecture as the suffix. Install the outputs in the same shell.

```sh
python3 tools/install-core-binaries.py \
  --abi-version "$(cat core/abi/ABI_VERSION)" --chromium-src "$CHROMIUM_SRC"
tools/audit-core-binaries.sh
python3 tools/audit-core-source-fingerprint.py
python3 tools/audit-core-payloads.py
python3 tools/record-core-build-args.py --check
```

A version bump requires a rebuild of every platform: `audit-core-binaries.sh`
reads the `minicronet/<version>` marker out of each artifact's bytes and fails
when it disagrees with the workspace version.

## Version and Python artifacts

After changing the root workspace version, use `python3 tools/version.py` to
synchronize `bindings/python36/Cargo.toml` and the facade's `__version__`.
Refresh both Cargo lockfiles. Both Python projects use Cargo's version for
their dynamic version metadata. Run `tools/audit-pypi-metadata.sh` before packaging.

On Linux x86_64, use a fresh Cargo target directory for wheel repair to keep
the native modules used for source-tree tests separate from the packaged ones.

```bash
set -e
version=$(python3 tools/version.py)
export LD_LIBRARY_PATH="$PWD/core/binaries/linux-x86_64${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
export MINICRONET_REQUIRE_NATIVE=1
wheel_dir="$PWD/dist/$version/linux-x86_64"
work=$(mktemp -d)
for binding in python python36; do
  CARGO_TARGET_DIR="$work/$binding" maturin build --release --locked \
    --manifest-path "bindings/$binding/Cargo.toml" --out "$wheel_dir"
done
python3 tools/verify-release-wheel.py --dist "$wheel_dir" --tag "v$version" --core-target linux-x86_64
mkdir -p bindings/python36/dist
cp "$wheel_dir"/*-cp36-*.whl bindings/python36/dist/
cargo build --release --locked --workspace --examples --lib
cargo build --release --locked --manifest-path bindings/python36/Cargo.toml
PYTHONPATH=bindings/python python3 tools/audit-python36-artifact.py
```

Check that the artifact audit names the new wheel. It selects the newest file
in `bindings/python36/dist/` by modification time. The local glibc floor depends
on the host libraries. The [GitHub workflow](GITHUB_WHEELS.md) builds the
distribution matrix separately.

## Runtime scheduler tuning

Set `MINICRONET_CORE_SHARDS` before creating the first Engine to choose the number
of Chromium IO runners (1–16, default 1). Engines are assigned to runners in
round-robin order, and one Engine remains on one runner. This setting can reduce
contention across independent Engines; it does not remove Chromium connection-pool
limits. `max_sockets_per_group` is a separate control. Use
`tools/bench-core-baseline.py --core-shards ... --max-sockets-per-group ...
--engines ...` to compare workload-specific settings.

### Regenerating the build files: use `--root-target`, and install pkgconf first

`gn gen` works. If it fails, the cause is almost never the `args.gn` — it is a
missing host tool or the wrong command line.

**Run it the way ninja runs it.** A bare `gn gen out/...` parses the whole tree,
including the `gn_all` test targets, and those assert on window-system flags this
build deliberately turns off (`//ui/gtk:16 assert(use_gio)`). The regeneration
command recorded in `build.ninja` scopes it to the Core:

```bash
cd "$CHROMIUM_SRC/out/MiniCronet-<target>"
../../buildtools/linux64/gn --root=../.. -q --fail-on-unused-args --regeneration \
  --root-pattern="//minicronet:*" --root-target=//minicronet gen .
```

**Linux and macOS targets need pkg-config.** `//net` reaches it through
`//build/config/linux/nss/BUILD.gn:11`. Without it, gn stops with
`FileNotFoundError: ... 'pkg-config'`. The unpack recipe is in the next section.

**Windows targets need ripgrep and xwin.** `tools/build-core-windows-*.sh` runs an
Android/Java/JNI leak check with `rg`, and resolves the MSVC headers from
`$XWIN_ROOT`.

This was misdiagnosed once as an irreconcilable conflict between
`is_minicronet_build` and the `//ui` layer; `docs/LESSONS.md` #48 records the
whole thing, including why the four-assertion chain was an artefact of running the
wrong command.

**A manifest `sha256` is a reproducibility claim**, given the toolchain above:
`0.2.11` was rebuilt from scratch on all nine platforms from this commit.
`core/build-args/<target>.snapshot.txt` and
`python3 tools/record-core-build-args.py --check` guard against a rebuild that
silently changes the configuration.

### Pinned cross-build tools

pkg-config is required when GN resolves NSS for Linux and macOS targets. The exact host packages, Rust version and targets, Chromium revision, sysroots, and Windows/macOS SDK snapshots are recorded in [`CROSS_TOOLCHAINS.md`](CROSS_TOOLCHAINS.md). On a new Ubuntu 24.04 x86_64 build host, bootstrap the locked Rust targets and host tools with:

    tools/prepare-cross-build.sh

The script downloads the exact Debian package versions and verifies their hashes. Build scripts add the unpacked pkg-config and rg binaries to PATH automatically; an explicit MINICRONET_PKGCONF_DIR still overrides the default. Restore the Windows and macOS payloads to the paths in CROSS_TOOLCHAINS.md, then verify the complete environment with `python3 tools/check-cross-toolchains.py`.

For a manual package override, unpack the locked pkgconf, pkgconf-bin and libpkgconf3 packages outside the repository and point MINICRONET_PKGCONF_DIR at the resulting root:

    MINICRONET_PKGCONF_DIR=/tmp/pkgconf/root tools/build-core-linux-x86.sh
    MINICRONET_PKGCONF_DIR=/tmp/pkgconf/root tools/build-core-linux-arm64.sh

The scripts put the pkgconf root's usr/bin on PATH and usr/lib/x86_64-linux-gnu on LD_LIBRARY_PATH, which is what libpkgconf.so.3 needs; running the unpacked pkg-config directly without that fails with a missing shared library error.

Do not set PKG_CONFIG_SYSROOT_DIR. Chromium's build/config/linux/pkg-config.py already passes --sysroot and computes PKG_CONFIG_LIBDIR from it, so a second prefix yields a doubled sysroot path and the build fails to find NSS headers. PKG_CONFIG_LIBDIR does not need to be set either: Chromium's wrapper overwrites it from the supplied sysroot.
This was verified by setting PKG_CONFIG_LIBDIR to a nonexistent path and rebuilding linux-x86; the output remained byte-identical (artifact prefix 069276f884924c4f).
