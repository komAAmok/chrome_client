# Go binding

The Go binding is planned. This directory currently contains only the design.
The cgo package will call a Rust facade over `minicronet`. Protocol handling
stays in the Core, with ownership and callbacks managed by Rust.

The platform package must load the target's Rust facade/Core artifacts:
`libminicronet.so` on Linux, `minicronet.dll` plus `minicronet.lib` on
Windows, and `libminicronet.dylib` on macOS. It must not call Chromium or
implement a second HTTP/TLS stack.

The planned surface is `Engine`, `Request`, and `Response`, with byte/string
conversion and callback/error translation only.
