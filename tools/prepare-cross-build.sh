#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
LOCK_FILE=$ROOT_DIR/toolchains/cross-toolchain-lock.json
source "$ROOT_DIR/tools/core-paths.sh"
CHROMIUM_SRC=$(resolve_chromium_src)
if [[ ! -d $CHROMIUM_SRC/build/linux/sysroot_scripts ]]; then
  printf 'Pinned Chromium sysroot installer not found under %s; set CHROMIUM_SRC\n' "$CHROMIUM_SRC" >&2
  exit 1
fi
EXPECTED_CHROMIUM_REVISION=$(<"$ROOT_DIR/CHROMIUM_REVISION")
ACTUAL_CHROMIUM_REVISION=$(git -C "$CHROMIUM_SRC" rev-parse HEAD)
if [[ $ACTUAL_CHROMIUM_REVISION != "$EXPECTED_CHROMIUM_REVISION" ]]; then
  printf 'Chromium checkout is %s, expected %s\n' \
    "$ACTUAL_CHROMIUM_REVISION" "$EXPECTED_CHROMIUM_REVISION" >&2
  exit 1
fi
RUST_TOOLCHAIN=$(python3 -c 'import pathlib, sys, tomllib; print(tomllib.loads(pathlib.Path(sys.argv[1]).read_text())["toolchain"]["channel"])' "$ROOT_DIR/rust-toolchain.toml")
RUST_TARGETS=$(python3 -c 'import json, pathlib, sys; print(" ".join(json.loads(pathlib.Path(sys.argv[1]).read_text())["rust"]["targets"]))' "$LOCK_FILE")

rustup toolchain install "$RUST_TOOLCHAIN" --profile minimal --component rustfmt --component clippy
for target in $RUST_TARGETS; do
  rustup target add --toolchain "$RUST_TOOLCHAIN" "$target"
done
python3 "$CHROMIUM_SRC/build/linux/sysroot_scripts/install-sysroot.py" --arch=x86
python3 "$CHROMIUM_SRC/build/linux/sysroot_scripts/install-sysroot.py" --arch=arm
python3 "$ROOT_DIR/tools/prepare-cross-host-tools.py"
python3 "$ROOT_DIR/tools/check-cross-toolchains.py" --lock-only

printf '%s
' 'Prepared pinned Rust targets and Ubuntu host tools.'
printf '%s
' 'Restore the locked Windows/macOS SDK snapshots, then run:'
printf '  %s
' "$ROOT_DIR/tools/check-cross-toolchains.py"
