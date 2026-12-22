#!/usr/bin/env python3
"""Install the locked Ubuntu host utilities outside the repository."""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import platform
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
LOCK_PATH = ROOT / "toolchains" / "cross-toolchain-lock.json"


def run(command: list[str], cwd: pathlib.Path | None = None) -> str:
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, check=False)
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise SystemExit(f"{' '.join(command)} failed: {detail}")
    return result.stdout.strip()


def sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def chromium_toolchain_root() -> pathlib.Path:
    override = os.environ.get("CHROMIUM_TOOLCHAIN")
    if override:
        return pathlib.Path(override).resolve()
    repo = ROOT.resolve()
    sibling = repo.parent / "chromium"
    if sibling.is_dir():
        return sibling.resolve()
    return (pathlib.Path.home() / "chromium").resolve()


def main() -> int:
    lock = json.loads(LOCK_PATH.read_text())
    host = lock["host"]
    if platform.system().lower() != "linux" or platform.machine() != host["architecture"]:
        raise SystemExit(f"locked host must be Linux {host['architecture']}")
    release = dict(
        line.split("=", 1)
        for line in pathlib.Path("/etc/os-release").read_text().splitlines()
        if "=" in line
    )
    if release.get("ID", "").strip('\"') != host["os"]:
        raise SystemExit(f"locked distribution must be {host['os']}")
    if release.get("VERSION_ID", "").strip('\"') != host["release"]:
        raise SystemExit(f"locked distribution release must be {host['release']}")

    destination = chromium_toolchain_root() / "host-tools" / "ubuntu-24.04-x86_64"
    debs = destination / "debs"
    destination.mkdir(parents=True, exist_ok=True)
    debs.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="chrome-client-cross-debs-") as temporary:
        temporary_path = pathlib.Path(temporary)
        verified: list[tuple[dict[str, str], pathlib.Path]] = []
        for package in host["packages"]:
            filename = f"{package['name']}_{package['version']}_amd64.deb"
            cached = debs / filename
            if not cached.is_file() or sha256(cached) != package["sha256"]:
                if cached.exists():
                    cached.unlink()
                run(["apt-get", "download", f"{package['name']}={package['version']}"], cwd=temporary_path)
                candidates = list(temporary_path.glob(f"{package['name']}_*.deb"))
                if len(candidates) != 1:
                    raise SystemExit(f"apt did not return exactly one {package['name']} package")
                downloaded = candidates[0]
                if sha256(downloaded) != package["sha256"]:
                    raise SystemExit(f"{downloaded.name} SHA-256 differs from the project lock")
                shutil.copy2(downloaded, cached)
            fields = dict(
                line.split(": ", 1)
                for line in run(["dpkg-deb", "-f", str(cached), "Package", "Version", "Architecture"]).splitlines()
            )
            if fields != {"Package": package["name"], "Version": package["version"], "Architecture": "amd64"}:
                raise SystemExit(f"{cached.name} metadata differs from the project lock")
            verified.append((package, cached))

    for group in ("pkgconf", "rg"):
        target = destination / group / "root"
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True)
        for package, deb in verified:
            if package["group"] == group:
                run(["dpkg-deb", "-x", str(deb), str(target)])

    pkgconf_root = destination / "pkgconf" / "root"
    rg_root = destination / "rg" / "root"
    env = os.environ.copy()
    env["PATH"] = f"{rg_root}/usr/bin:{pkgconf_root}/usr/bin:{env.get('PATH', '')}"
    env["LD_LIBRARY_PATH"] = f"{pkgconf_root}/usr/lib/x86_64-linux-gnu"
    pkgconf_version = subprocess.run(
        [str(pkgconf_root / "usr/bin/pkg-config"), "--version"],
        env=env, capture_output=True, text=True, check=True,
    ).stdout.strip()
    rg_version = subprocess.run(
        [str(rg_root / "usr/bin/rg"), "--version"],
        env=env, capture_output=True, text=True, check=True,
    ).stdout.splitlines()[0]
    if pkgconf_version != "1.8.1" or rg_version != "ripgrep 14.1.0":
        raise SystemExit(f"unpacked host tools differ: pkgconf={pkgconf_version}, {rg_version}")
    print(f"Prepared locked Ubuntu host tools under {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
