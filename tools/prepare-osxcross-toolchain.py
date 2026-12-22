#!/usr/bin/env python3
"""Expose an osxcross SDK as Chromium's hermetic Xcode layout."""

import plistlib
import json
import subprocess
import sys
from pathlib import Path

LOCK_PATH = Path(__file__).resolve().parents[1] / "toolchains" / "cross-toolchain-lock.json"


def fail(message: str) -> None:
    raise SystemExit(message)


def replace_symlink(path: Path, target: Path) -> None:
    if path.is_symlink():
        if path.resolve() == target.resolve():
            return
        path.unlink()
    elif path.exists():
        fail(f"refusing to replace non-symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target, target_is_directory=True)


def main() -> None:
    if len(sys.argv) != 3:
        fail(f"usage: {Path(sys.argv[0]).name} OSXCROSS_TARGET CHROMIUM_SRC")

    target = Path(sys.argv[1]).resolve()
    chromium = Path(sys.argv[2]).resolve()
    lock = json.loads(LOCK_PATH.read_text())
    macos = lock["macos"]
    sdk_version = macos["sdk_version"]
    sdk_build = macos["sdk_build"]
    xcode_version = macos["xcode_version"]
    xcode_build = macos["xcode_build"]
    sdk = target / "SDK" / f"MacOSX{sdk_version}.sdk"
    clang_runtime = (
        chromium
        / "third_party"
        / "llvm-build"
        / "Release+Asserts"
        / "lib"
        / "clang"
        / "24"
        / "lib"
        / "darwin"
        / "libclang_rt.osx.a"
    )
    readobj = (
        chromium
        / "third_party"
        / "llvm-build"
        / "Release+Asserts"
        / "bin"
        / "llvm-readobj"
    )
    required = (
        target / "bin" / "osxcross-conf",
        target / "bin" / "x86_64-apple-darwin25.5-clang",
        target / "bin" / "arm64-apple-darwin25.5-clang",
        sdk / "SDKSettings.plist",
        sdk / "usr" / "lib" / "libSystem.tbd",
        chromium / "third_party" / "llvm-build" / "Release+Asserts" / "bin" / "ld64.lld",
        readobj,
        clang_runtime,
    )
    missing = [str(path) for path in required if not path.exists()]
    if missing:
        fail("osxcross toolchain is incomplete:\n" + "\n".join(missing))

    with (sdk / "SDKSettings.plist").open("rb") as stream:
        sdk_settings = plistlib.load(stream)
    system_version_path = sdk / "System" / "Library" / "CoreServices" / "SystemVersion.plist"
    if not system_version_path.exists():
        fail(f"missing SDK system version metadata: {system_version_path}")
    with system_version_path.open("rb") as stream:
        system_version = plistlib.load(stream)
    if (
        sdk_settings.get("Version") != sdk_version
        or system_version.get("ProductBuildVersion") != sdk_build
    ):
        fail(f"expected macOS SDK {sdk_version} ({sdk_build})")

    result = subprocess.run(
        (readobj, "--file-headers", clang_runtime),
        check=False,
        capture_output=True,
        text=True,
    )
    arches = {
        line.removeprefix("Arch: ")
        for line in result.stdout.splitlines()
        if line.startswith("Arch: ")
    }
    if result.returncode or not {"x86_64", "aarch64"}.issubset(arches):
        fail("libclang_rt.osx.a must contain x86_64 and arm64 slices")

    xcode = chromium / "build" / "mac_files" / "xcode_binaries"
    contents = xcode / "Contents"
    contents.mkdir(parents=True, exist_ok=True)
    version = {
        "CFBundleShortVersionString": xcode_version,
        "ProductBuildVersion": xcode_build,
    }
    version_path = contents / "version.plist"
    encoded = plistlib.dumps(version, fmt=plistlib.FMT_XML, sort_keys=True)
    if not version_path.exists() or version_path.read_bytes() != encoded:
        version_path.write_bytes(encoded)

    developer = contents / "Developer"
    replace_symlink(
        developer / "Platforms" / "MacOSX.platform" / "Developer" / "SDKs" / sdk.name,
        sdk,
    )
    replace_symlink(
        developer / "Toolchains" / "XcodeDefault.xctoolchain" / "usr" / "bin",
        target / "bin",
    )

    print(f"Prepared Chromium macOS SDK {sdk_version} from {target}")


if __name__ == "__main__":
    main()
