#!/usr/bin/env bash
set -Eeuo pipefail

# Cross-build only. Runtime tests require Apple Silicon macOS.
ROOT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
# The Chromium checkout defaults to a sibling of this repository, so this
# script works from any directory on any machine. Point CHROMIUM_SRC at your
# checkout if it lives elsewhere.
source "$(dirname "${BASH_SOURCE[0]}")/core-paths.sh"
# Installs the rg() wrapper used by the Android/Java/JNI leak check below. Without
# it a missing rg made that check evaluate false and the build continued as if
# the graph were clean.
require_rg
export CHROMIUM_SRC=$(resolve_chromium_src)
OUT_DIR=${OUT_DIR:-$CHROMIUM_SRC/out/MiniCronet-macos-arm64}
OSXCROSS_TARGET=${OSXCROSS_TARGET:-$(resolve_chromium_toolchain)/toolchains/osxcross-target}
MACOS_SDK_VERSION=$(python3 -c 'import json, pathlib, sys; print(json.loads(pathlib.Path(sys.argv[1]).read_text())["macos"]["sdk_version"])' "$ROOT_DIR/toolchains/cross-toolchain-lock.json")
MACOS_SDK_BUILD=$(python3 -c 'import json, pathlib, sys; print(json.loads(pathlib.Path(sys.argv[1]).read_text())["macos"]["sdk_build"])' "$ROOT_DIR/toolchains/cross-toolchain-lock.json")
JOBS=${JOBS:-4}
GN=$CHROMIUM_SRC/buildtools/linux64/gn
NINJA=$CHROMIUM_SRC/third_party/ninja/ninja

test -x "$GN"
test -x "$NINJA"

test -d "$CHROMIUM_SRC/net" || { printf 'build-core: no Chromium checkout at %s; set CHROMIUM_SRC to your Chromium checkout\n' "$CHROMIUM_SRC" >&2; exit 1; }
python3 "$ROOT_DIR/tools/prepare-osxcross-toolchain.py" "$OSXCROSS_TARGET" "$CHROMIUM_SRC"
# The profile table is a committed generated header. Regeneration needs the
# profile evidence, which this repository does not own yet, so it is opt-in.
if [[ ${REGENERATE_PROFILE_TABLE:-0} == 1 ]]; then
  if [[ -z ${PROFILE_EVIDENCE_DIR:-} ]]; then
    printf 'REGENERATE_PROFILE_TABLE=1 needs PROFILE_EVIDENCE_DIR
' >&2
    exit 1
  fi
  python3 "$ROOT_DIR/tools/generate-profile-table.py"
fi
"$ROOT_DIR/tools/sync-core.sh"

mkdir -p "$OUT_DIR"
cat >"$OUT_DIR/args.gn" <<EOF
is_component_build = false
is_debug = false
is_official_build = true
is_minicronet_build = true
optimize_for_size = true
symbol_level = 0
enable_dsyms = false
chrome_pgo_phase = 0
target_cpu = "arm64"
target_os = "mac"
use_system_xcode = false
mac_sdk_path = "$OSXCROSS_TARGET/SDK/MacOSX${MACOS_SDK_VERSION}.sdk"
mac_sdk_official_version = "$MACOS_SDK_VERSION"
mac_sdk_official_build_version = "$MACOS_SDK_BUILD"
use_remoteexec = false
use_reclient = false
use_siso = false
use_aura = false
use_gio = false
use_glib = false
use_ozone = false
use_udev = false
# Embed the IDNA-only ICU dataset instead of shipping icudtl.dat beside the
# library. Stub data must go with it or the linker sees two data symbols.
icu_use_data_file = false
icu_use_stub_data = false
# Control-flow integrity costs jump tables and metadata in a library whose
# only entry points are 20 audited C functions; the size is worth more here.
# Upstream only turns is_cfi on for official linux-x64, so this line changes
# nothing here; it is kept so all nine targets carry identical arguments.
is_cfi = false
# ---- Deliberate deviation from Chromium's default: quic:// proxies. ----
# net/features.gni:74 sets enable_quic_proxy_support = is_debug, so an official
# (is_debug = false) build cannot speak to a QUIC proxy at all: ProxyChain
# rejects the scheme, ProxyUriToProxyServer refuses to parse it, and
# ProxyRules::ParseFromString CHECKs that nobody asked (proxy_config.cc:110).
# A QUIC proxy is not a debugging feature, so the capability is turned on here
# instead of by flipping is_debug, which would also bring DCHECKs, the debug
# CRT and an unoptimised library. enable_bracketed_proxy_uris gates the same
# CHECK from the other side (proxy_config.cc:105), so the two move together:
# turning QUIC on without it would make "[quic://a:443]" crash rather than fail.
enable_quic_proxy_support = true
enable_bracketed_proxy_uris = true
EOF

cd "$CHROMIUM_SRC"
"$GN" gen "$OUT_DIR" --fail-on-unused-args \
  --root-target=//minicronet '--root-pattern=//minicronet:*'
if rg -q '(components/cronet/android|obj/base/android/|\.java( |$)|\.jar( |$)|jni_headers|/jni/)' \
  "$OUT_DIR" -g '*.ninja' -g '*.rsp'; then
  printf '%s\n' 'Android/Java/JNI dependency leaked into the macOS Core.' >&2
  exit 1
fi

"$NINJA" -C "$OUT_DIR" -j"$JOBS" \
  minicronet:minicronet \
  minicronet:minicronet_smoke \
  minicronet:minicronet_websocket_smoke \
  minicronet:minicronet_abi_cpp_smoke \
  minicronet:profile_probe

"$ROOT_DIR/tools/audit-core-macos.sh" "$OUT_DIR" arm64
printf 'macOS ARM64 cross build and audit passed: %s\n' "$OUT_DIR"
