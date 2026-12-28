# MiniCronet ABI

`minicronet.h` defines the public C ABI. `tools/sync-core.sh` copies this header
into the Chromium checkout before compilation. Keep the Rust FFI declarations,
layout tests and all three platform export lists in sync with it.

`ABI_VERSION` is a bare integer that must equal the header's `MN_ABI_VERSION`.
`tools/audit-abi.sh` compares the two (and the Rust FFI's copy of the number) on
every run: the file sat at 8 for two releases after the header moved to 10,
because nothing read it. Edit it in the same commit as the header.

Do not add Chromium or Cronet public headers here.
