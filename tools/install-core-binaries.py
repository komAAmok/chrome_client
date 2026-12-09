#!/usr/bin/env python3
"""Installs freshly built Cores into core/binaries and refreshes their manifests.

Copies each platform artifact out of the Chromium build directory, then rewrites
`manifest.json` with the new SHA-256, size and ABI version. Refuses to touch a
target whose build directory is missing so a partial rebuild cannot leave the
repository holding a mix of ABI versions.

    tools/install-core-binaries.py --abi-version 8
    tools/install-core-binaries.py --abi-version 8 --targets linux-x86_64
"""

import argparse
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
# The Chromium checkout defaults to a sibling of this repository, so the script
# works from any directory on any machine. Pass --chromium-src or set
# CHROMIUM_SRC when the checkout lives elsewhere.
DEFAULT_CHROMIUM = ROOT.parent / "chromium" / "src"

# target -> (build dir suffix, primary library, extra files)
TARGETS = {
    "linux-x86": ("MiniCronet-linux-x86", "libminicronet.so", ()),
    "linux-x86_64": ("MiniCronet-linux-x86_64", "libminicronet.so", ()),
    "linux-armv7": ("MiniCronet-linux-armv7", "libminicronet.so", ()),
    "linux-arm64": ("MiniCronet-linux-arm64", "libminicronet.so", ()),
    # The MSVC link step emits minicronet.dll.lib; the repository stores it as
    # minicronet.lib, so the import library is renamed on the way in.
    "windows-x86": ("MiniCronet-win-x86", "minicronet.dll",
                    (("minicronet.dll.lib", "minicronet.lib"),)),
    "windows-x86_64": ("MiniCronet-win-x86_64", "minicronet.dll",
                       (("minicronet.dll.lib", "minicronet.lib"),)),
    "windows-arm64": ("MiniCronet-win-arm64", "minicronet.dll",
                      (("minicronet.dll.lib", "minicronet.lib"),)),
    "macos-x86_64": ("MiniCronet-macos-x86_64", "libminicronet.dylib", ()),
    "macos-arm64": ("MiniCronet-macos-arm64", "libminicronet.dylib", ()),
}


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def core_sources_fingerprint():
    """Hashes every Core build input, the same way the gate does.

    Returns:
        The SHA-256 over core/source/, or ``None`` when the directory is absent.
    """
    source = ROOT / "core" / "source"
    files = list(source.glob("*.cc")) + list(source.glob("*.c"))
    files += list((source / "minicronet").glob("*.h"))
    files.append(source / "BUILD.gn")
    # sync-core.sh rewrites this from workspace.package.version, so the
    # committed placeholder never matches a build and cannot be hashed.
    files = [path for path in files
             if path.name not in ("minicronet_version_generated.h",
                                  "minicronet_chromium_version_generated.h")]
    if not files:
        return None
    digest = hashlib.sha256()
    for path in sorted(files):
        digest.update(path.name.encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def elf_needed(path):
    """Reads DT_NEEDED so the manifest records what the loader actually wants."""
    try:
        output = subprocess.run(
            ["readelf", "-d", str(path)], capture_output=True, text=True, check=True
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    needed = []
    for line in output.splitlines():
        if "(NEEDED)" in line and "[" in line:
            needed.append(line.split("[", 1)[1].split("]", 1)[0])
    return needed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--abi-version", type=int, required=True)
    parser.add_argument("--chromium-src", type=pathlib.Path,
                        default=pathlib.Path(os.environ.get("CHROMIUM_SRC", DEFAULT_CHROMIUM)))
    parser.add_argument("--targets", nargs="*", default=sorted(TARGETS))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not (args.chromium_src / "net").is_dir():
        print("no Chromium checkout at %s; pass --chromium-src or set CHROMIUM_SRC"
              % args.chromium_src, file=sys.stderr)
        return 1

    revision = (ROOT / "CHROMIUM_REVISION").read_text().strip()
    unknown = [name for name in args.targets if name not in TARGETS]
    if unknown:
        parser.error("unknown targets: %s" % ", ".join(unknown))

    missing = []
    for name in args.targets:
        out_dir, library, _ = TARGETS[name]
        if not (args.chromium_src / "out" / out_dir / library).is_file():
            missing.append("%s (%s)" % (name, out_dir))
    if missing:
        print("refusing to install a partial set; not built: %s" % ", ".join(missing),
              file=sys.stderr)
        return 1

    for name in args.targets:
        out_dir, library, extras = TARGETS[name]
        source_dir = args.chromium_src / "out" / out_dir
        dest_dir = ROOT / "core/binaries" / name
        manifest_path = dest_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text())

        for source_name, dest_name in ((library, library),) + extras:
            source = source_dir / source_name
            if not source.is_file():
                print("%s: missing %s" % (name, source_name), file=sys.stderr)
                return 1
            if not args.dry_run:
                shutil.copy2(source, dest_dir / dest_name)

        # Hash the source under --dry-run: the destination still holds the old
        # artifact, and reporting that would look like a no-op rebuild.
        installed = source_dir / library if args.dry_run else dest_dir / library
        manifest["abi_version"] = args.abi_version
        manifest["chromium_revision"] = revision
        manifest["sha256"] = sha256(installed)
        manifest["size_bytes"] = installed.stat().st_size
        # Which sources produced this artifact. Without it nothing can tell an
        # artifact built from the current tree from one that predates a source
        # edit: measured, a +11 diff sat in core/source/engine.cc for a full
        # round while every gate stayed green. tools/audit-core-source-
        # fingerprint.py compares this against the tree.
        manifest["core_sources_sha256"] = core_sources_fingerprint()
        for source_name, dest_name in extras:
            if dest_name.endswith(".lib"):
                manifest["import_library_sha256"] = sha256(
                    source_dir / source_name if args.dry_run else dest_dir / dest_name)
        needed = elf_needed(installed) if library.endswith(".so") else None
        if needed:
            loader = [entry for entry in needed if entry.startswith("ld-")]
            manifest["runtime_dependencies"] = sorted(
                set(needed) - set(loader)) + sorted(loader)

        if not args.dry_run:
            manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
        print("%-16s %s  %d bytes  abi=%d" % (
            name, manifest["sha256"][:16], manifest["size_bytes"], args.abi_version))

    targets_path = ROOT / "core/binaries/targets.json"
    targets = json.loads(targets_path.read_text())
    targets["abi_version"] = args.abi_version
    if not args.dry_run:
        targets_path.write_text(json.dumps(targets, indent=2) + "\n")
    print("targets.json abi_version=%d" % args.abi_version)
    return 0


if __name__ == "__main__":
    sys.exit(main())
