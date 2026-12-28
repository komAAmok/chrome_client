# Node.js binding

The Node.js binding is planned. This directory currently contains only the
design. A minimal napi-rs adapter will call the Rust facade over `minicronet`.

The platform loader selects the matching Core artifact: `libminicronet.so`,
`minicronet.dll`, or `libminicronet.dylib`. The binding translates JavaScript
strings, byte arrays, promises, and errors to the Rust request API; protocol
behavior remains in `libminicronet`.

The workspace has no napi-rs dependency or Node.js build target. The adapter
and platform loader remain to be implemented once the Rust API surface is frozen.
