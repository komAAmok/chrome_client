# Cross-build toolchains

The cross-build inputs are recorded in toolchains/cross-toolchain-lock.json. The supported build host is Ubuntu 24.04 x86_64. Chromium's GN, Ninja, clang, lld, LLVM runtimes, and Linux sysroots come from the checkout pinned by CHROMIUM_REVISION; Rust is pinned by rust-toolchain.toml.

On a new host, first install the normal Chromium checkout prerequisites and depot_tools, sync the pinned Chromium revision, then run:

    export CHROMIUM_SRC=/path/to/chromium/src
    export CHROMIUM_TOOLCHAIN=/path/to/chromium
    tools/prepare-cross-build.sh

The script installs the locked Rust components and all nine Rust target standard libraries. It downloads the exact Ubuntu pkgconf and ripgrep packages named in the lock, checks each .deb SHA-256, and unpacks them under $CHROMIUM_TOOLCHAIN/host-tools/ubuntu-24.04-x86_64. Build scripts find those tools automatically. The .deb files and SDKs stay outside Git because they are platform toolchain payloads, not project source.

The bootstrap script installs the i386 and ARM hard-float sysroots, which Chromium does not fetch during its default x64 checkout hooks. The ARM hard-float sysroot is used by ARMv7; the i386 sysroot is used by the Linux x86 target. The ARM64 sysroot is fetched by the normal Chromium hooks.

    python3 "$CHROMIUM_SRC/build/linux/sysroot_scripts/install-sysroot.py" --arch=arm

The Windows and macOS payloads are large and are not distributed by this repository. Copy the validated snapshots from a trusted external archive to these paths. The repository does not currently define an automatic download URL for them:

    $CHROMIUM_TOOLCHAIN/xwin-winsysroot
    $CHROMIUM_TOOLCHAIN/toolchains/osxcross-target

The Windows snapshot contains Windows SDK 10.0.28000 and MSVC 14.51. Its full tree SHA-256 is locked. A matching upstream installer manifest was not recovered, so the snapshot is the current reproducibility boundary. The macOS snapshot contains the osxcross target and macOS SDK 26.5 (build 25F70), also locked by a full tree SHA-256. The SDK archive SHA-256 and osxcross source commit are recorded for provenance, but the generated target includes locally modified build inputs; this lock does not claim that a clean source rebuild reproduces it.

Once Chromium and both snapshots are in place, verify the complete environment:

    python3 tools/check-cross-toolchains.py

The checker verifies host OS/architecture/Python, Rust and target libraries, Chromium revision and sysroot stamps, package hashes and versions, and both SDK tree fingerprints. It exits non-zero when an input differs. To review the lock file without having those external trees present, use python3 tools/check-cross-toolchains.py --lock-only.

To intentionally update a snapshot, compute its new fingerprint with:

    python3 tools/check-cross-toolchains.py --fingerprint "$CHROMIUM_TOOLCHAIN/xwin-winsysroot"
    python3 tools/check-cross-toolchains.py --fingerprint "$CHROMIUM_TOOLCHAIN/toolchains/osxcross-target"

Update the corresponding lock value only after checking the SDK/MSVC versions, running the relevant prepare toolchain script, and rebuilding the affected targets. A tree hash identifies the complete snapshot, including generated aliases and metadata files.
