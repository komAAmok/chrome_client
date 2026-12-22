#!/usr/bin/env python3
"""Check the pinned cross-build inputs and fingerprint copied SDK trees."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import platform
import stat
import subprocess
import sys
import tomllib

ROOT = pathlib.Path(__file__).resolve().parents[1]
LOCK_PATH = ROOT / "toolchains" / "cross-toolchain-lock.json"


def _put(digest: "hashlib._Hash", payload: bytes) -> None:
    digest.update(len(payload).to_bytes(8, "big"))
    digest.update(payload)


def tree_sha256(root: pathlib.Path) -> str:
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"not a directory: {root}")
    digest = hashlib.sha256()

    def visit(directory: pathlib.Path) -> None:
        entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        for entry in entries:
            path = pathlib.Path(entry.path)
            relative = path.relative_to(root).as_posix().encode("utf-8", "surrogateescape")
            metadata = entry.stat(follow_symlinks=False)
            _put(digest, relative)
            _put(digest, stat.S_IMODE(metadata.st_mode).to_bytes(4, "big"))
            if stat.S_ISLNK(metadata.st_mode):
                _put(digest, b"symlink")
                _put(digest, os.readlink(path).encode("utf-8", "surrogateescape"))
            elif stat.S_ISDIR(metadata.st_mode):
                _put(digest, b"directory")
                visit(path)
            elif stat.S_ISREG(metadata.st_mode):
                _put(digest, b"file")
                file_digest = hashlib.sha256()
                with path.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        file_digest.update(chunk)
                _put(digest, file_digest.digest())
            else:
                raise ValueError(f"unsupported filesystem entry: {path}")

    visit(root)
    return digest.hexdigest()


def run(command: list[str], cwd: pathlib.Path | None = None) -> str:
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, check=False)
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"{' '.join(command)} failed: {detail}")
    return result.stdout.strip()


def check_lock() -> list[str]:
    lock = json.loads(LOCK_PATH.read_text())
    errors: list[str] = []
    rust = tomllib.loads((ROOT / "rust-toolchain.toml").read_text())["toolchain"]
    if rust.get("channel") != "1.99.1":
        errors.append("rust-toolchain.toml must pin Rust 1.99.1")
    if rust.get("components") != ["rustfmt", "clippy"]:
        errors.append("rust-toolchain.toml must include rustfmt and clippy")
    if lock.get("schema_version") != 1:
        errors.append("unsupported cross-toolchain lock schema")
    targets = lock.get("rust", {}).get("targets", [])
    if len(targets) != 9 or len(set(targets)) != len(targets):
        errors.append("Rust target lock must contain nine unique project targets")
    for package in lock["host"].get("packages", []):
        digest = package.get("sha256", "")
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            errors.append(f"{package.get('name', 'host package')} has no complete SHA-256")
    for name in ("windows", "macos"):
        digest = lock[name].get("tree_sha256")
        if not isinstance(digest, str) or len(digest) != 64:
            errors.append(f"{name} toolchain has no complete tree SHA-256")
    sdk_digest = lock["macos"]["sdk_archive"].get("sha256", "")
    if len(sdk_digest) != 64:
        errors.append("macOS SDK archive has no complete SHA-256")
    for script in ("prepare-xwin-toolchain.py", "prepare-osxcross-toolchain.py"):
        source = (ROOT / "tools" / script).read_text()
        if "cross-toolchain-lock.json" not in source:
            errors.append(f"{script} does not read the project toolchain lock")
    for script in ("build-core-macos-arm64.sh", "build-core-macos-x86_64.sh"):
        source = (ROOT / "tools" / script).read_text()
        if (
            "cross-toolchain-lock.json" not in source
            or "MacOSX${MACOS_SDK_VERSION}.sdk" not in source
            or "mac_sdk_official_build_version = \"$MACOS_SDK_BUILD\"" not in source
        ):
            errors.append(f"{script} does not derive the SDK path from the project lock")
    for script in (
        "prepare-cross-build.sh",
        "prepare-cross-host-tools.py",
        "prepare-xwin-toolchain.py",
        "prepare-osxcross-toolchain.py",
    ):
        source = (ROOT / "tools" / script).read_text()
        if "cross-toolchain-lock.json" not in source:
            errors.append(f"{script} does not read the project toolchain lock")
    return errors


def chromium_src() -> pathlib.Path:
    override = os.environ.get("CHROMIUM_SRC")
    if override:
        return pathlib.Path(override).resolve()
    sibling = ROOT.parent / "chromium" / "src"
    if sibling.is_dir():
        return sibling.resolve()
    home = pathlib.Path(os.environ.get("HOME", "")) / "chromium" / "src"
    return home.resolve() if home.is_dir() else sibling


def toolchain_root() -> pathlib.Path:
    override = os.environ.get("CHROMIUM_TOOLCHAIN")
    if override:
        return pathlib.Path(override).resolve()
    sibling = ROOT.parent / "chromium"
    if sibling.is_dir():
        return sibling.resolve()
    return (pathlib.Path(os.environ.get("HOME", "")) / "chromium").resolve()


def check_environment() -> list[str]:
    lock = json.loads(LOCK_PATH.read_text())
    errors = check_lock()
    host = lock["host"]
    if platform.system().lower() != "linux" or platform.machine() != host["architecture"]:
        errors.append(f"host must be Linux {host['architecture']}")
    os_release = pathlib.Path("/etc/os-release")
    if os_release.exists():
        values = dict(
            line.split("=", 1)
            for line in os_release.read_text().splitlines()
            if "=" in line
        )
        if values.get("ID", "").strip('\"') != host["os"]:
            errors.append(f"host distribution must be {host['os']}")
        if values.get("VERSION_ID", "").strip('\"') != host["release"]:
            errors.append(f"host release must be {host['release']}")

    rust_lock = tomllib.loads((ROOT / "rust-toolchain.toml").read_text())
    expected_rust = rust_lock["toolchain"]["channel"]
    try:
        actual_rust = run(["rustc", "--version"]).split()[1]
        if actual_rust != expected_rust:
            errors.append(f"rustc is {actual_rust}, expected {expected_rust}")
    except (OSError, RuntimeError) as exc:
        errors.append(str(exc))
    try:
        actual_python = run([sys.executable, "--version"]).split()[1]
        if actual_python != host["python_version"]:
            errors.append(f"Python is {actual_python}, expected {host['python_version']}")
    except (OSError, RuntimeError) as exc:
        errors.append(str(exc))
    try:
        installed_targets = set(run(["rustup", "target", "list", "--installed", "--toolchain", expected_rust]).splitlines())
        missing_targets = sorted(set(lock["rust"]["targets"]) - installed_targets)
        if missing_targets:
            errors.append("Rust targets not installed: " + ", ".join(missing_targets))
    except (OSError, RuntimeError) as exc:
        errors.append(str(exc))

    chromium = chromium_src()
    revision_file = ROOT / lock["chromium"]["revision_file"]
    expected_revision = revision_file.read_text().strip()
    if not (chromium / ".git").exists():
        errors.append(f"Chromium checkout not found at {chromium}; set CHROMIUM_SRC")
    else:
        try:
            actual_revision = run(["git", "rev-parse", "HEAD"], cwd=chromium)
            if actual_revision != expected_revision:
                errors.append(
                    f"Chromium HEAD is {actual_revision}, expected {expected_revision}"
                )
        except (OSError, RuntimeError) as exc:
            errors.append(str(exc))

    sysroots_path = chromium / "build/linux/sysroot_scripts/sysroots.json"
    if sysroots_path.is_file():
        sysroots = json.loads(sysroots_path.read_text())
        sysroot_root = chromium / "build/linux"
        for arch in lock["chromium"]["linux_sysroots"]:
            entry = sysroots[f"bullseye_{arch}"]
            sysroot = sysroot_root / entry["SysrootDir"]
            stamp = sysroot / ".stamp"
            expected_stamp = f"{entry['URL']}/{entry['Sha256Sum']}"
            if not stamp.is_file() or stamp.read_text() != expected_stamp:
                errors.append(f"Chromium {arch} sysroot is missing or has the wrong stamp: {sysroot}")
    else:
        errors.append(f"missing pinned Chromium sysroot manifest: {sysroots_path}")
    macos_config = chromium / "build/config/mac/mac_sdk.gni"
    if macos_config.is_file():
        expected_deployment = lock["macos"]["minimum_deployment_target"]
        if f'mac_deployment_target = "{expected_deployment}"' not in macos_config.read_text():
            errors.append(
                f"Chromium macOS deployment default differs from locked {expected_deployment}"
            )

    root = toolchain_root()
    host_tools = root / "host-tools/ubuntu-24.04-x86_64"
    for package in host["packages"]:
        deb = host_tools / "debs" / f"{package['name']}_{package['version']}_amd64.deb"
        if not deb.is_file():
            errors.append(f"locked host package missing: {deb}")
        else:
            digest = hashlib.sha256(deb.read_bytes()).hexdigest()
            if digest != package["sha256"]:
                errors.append(f"locked host package SHA-256 mismatch: {deb}")
    pkgconf = host_tools / "pkgconf/root/usr/bin/pkg-config"
    rg = host_tools / "rg/root/usr/bin/rg"
    if not pkgconf.is_file() or not rg.is_file():
        errors.append(f"locked host tools are not prepared; run tools/prepare-cross-host-tools.py")
    else:
        env = os.environ.copy()
        env["PATH"] = f"{rg.parent}:{pkgconf.parent}:{env.get('PATH', '')}"
        env["LD_LIBRARY_PATH"] = str(pkgconf.parents[1] / "lib/x86_64-linux-gnu")
        try:
            pkgconf_version = subprocess.run([str(pkgconf), "--version"], env=env, capture_output=True, text=True, check=True).stdout.strip()
            rg_version = subprocess.run([str(rg), "--version"], env=env, capture_output=True, text=True, check=True).stdout.splitlines()[0]
            if pkgconf_version != "1.8.1":
                errors.append(f"locked pkg-config reports {pkgconf_version}, expected 1.8.1")
            if rg_version != "ripgrep 14.1.0":
                errors.append(f"locked ripgrep reports {rg_version}, expected ripgrep 14.1.0")
        except (OSError, subprocess.CalledProcessError) as exc:
            errors.append(f"locked host tool check failed: {exc}")
    windows = lock["windows"]
    win_root = pathlib.Path(os.environ.get("XWIN_ROOT", str(root / windows["winsysroot_dir"])))
    if not (win_root / "VC/Tools/MSVC" / windows["msvc_version"] / "include/vcruntime.h").is_file():
        errors.append(f"Windows MSVC {windows['msvc_version']} headers missing under {win_root}")
    if windows["tree_sha256"] is None:
        errors.append("Windows toolchain tree hash has not been recorded")
    else:
        try:
            actual_hash = tree_sha256(win_root)
            if actual_hash != windows["tree_sha256"]:
                errors.append(f"Windows toolchain tree hash is {actual_hash}, expected {windows['tree_sha256']}")
        except (OSError, ValueError) as exc:
            errors.append(str(exc))

    macos = lock["macos"]
    mac_root = pathlib.Path(os.environ.get("OSXCROSS_TARGET", str(root / macos["target_dir"])))
    sdk = mac_root / "SDK" / f"MacOSX{macos['sdk_version']}.sdk"
    if not (sdk / "SDKSettings.plist").is_file():
        errors.append(f"macOS SDK {macos['sdk_version']} missing under {mac_root}")
    if macos["tree_sha256"] is None:
        errors.append("macOS toolchain tree hash has not been recorded")
    else:
        try:
            actual_hash = tree_sha256(mac_root)
            if actual_hash != macos["tree_sha256"]:
                errors.append(f"macOS toolchain tree hash is {actual_hash}, expected {macos['tree_sha256']}")
        except (OSError, ValueError) as exc:
            errors.append(str(exc))

    osxcross_source = root / "toolchains/osxcross"
    if (osxcross_source / ".git").exists():
        expected_commit = macos["osxcross_source"]["commit"]
        try:
            actual_commit = run(["git", "rev-parse", "HEAD"], cwd=osxcross_source)
            if actual_commit != expected_commit:
                errors.append(f"osxcross source is {actual_commit}, expected {expected_commit}")
        except (OSError, RuntimeError) as exc:
            errors.append(str(exc))

    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fingerprint", type=pathlib.Path, help="print a stable tree SHA-256 and exit")
    parser.add_argument("--lock-only", action="store_true", help="validate repository lock consistency without local SDKs")
    args = parser.parse_args()
    if args.fingerprint is not None:
        print(tree_sha256(args.fingerprint))
        return 0
    if args.lock_only:
        errors = check_lock()
        if errors:
            for error in errors:
                print(f"FAIL: {error}", file=sys.stderr)
            return 1
        print("cross-toolchain lock is internally consistent")
        return 0

    errors = check_environment()
    if errors:
        for error in errors:
            print(f"FAIL: {error}", file=sys.stderr)
        return 1
    print("cross-toolchain inputs match the project lock")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
