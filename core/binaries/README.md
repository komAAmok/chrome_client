# MiniCronet Core binaries

Store each Core library and its `manifest.json` in the target directory named
by `core/binaries/targets.json`. Windows targets also include the matching
`minicronet.lib` import library.

Supported directories:

```text
linux-x86       linux-x86_64       linux-armv7       linux-arm64
windows-x86     windows-x86_64     windows-arm64
macos-x86_64    macos-arm64
```

Each directory must contain a `manifest.json` with the Chromium revision, ABI
version, target triple, library filename, SHA-256, runtime dependencies, and
`core_sources_sha256`. The latter covers the Core source files, headers and
`BUILD.gn` selected by `tools/audit-core-source-fingerprint.py`. It excludes the
two generated version headers.

### Checking the build

`sha256` identifies the precise library bytes for that target. The binary audit
checks the digest, size, pinned Chromium revision, ABI and embedded release
version. Run the source and payload checks separately to compare each manifest
with the current sources and each library with the generated profile data.

`0.2.15` was rebuilt on all nine
platforms from the same commit; `docs/BUILD.md` records the host tools that rebuild
needs (pkgconf, ripgrep, xwin) and the exact `gn gen` invocation.

`core/build-args/<target>.snapshot.txt` records the configuration each artifact was
built with, recovered from its generated buildflag headers rather than copied from
`args.gn`, so it reflects what reached the compiler. `python3
tools/record-core-build-args.py --check` fails if a rebuild changes that
configuration without re-recording it.

Run the local integrity and ABI audit with:

```sh
tools/audit-core-binaries.sh
python3 tools/audit-core-source-fingerprint.py
python3 tools/audit-core-payloads.py
python3 tools/record-core-build-args.py --check
```

The audit checks the manifest hashes, target architecture, ABI exports,
platform-specific library pairing, SONAME, and staged runtime dependencies.
