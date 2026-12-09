// Placeholder for the generated Chromium-major header.
//
// tools/sync-core.sh overwrites this file in the Chromium checkout with the
// MAJOR field of that checkout's chrome/VERSION. It is committed so the header
// always exists and a build cannot silently pick up a stale or missing value.
//
// Why this is generated rather than written by hand: the previous constant was
// hand-written as 157 and the artifacts shipped were built from M156, so every
// chromium_current engine announced Chrome/157.0.0.0 while its TLS, HTTP/2 and
// QUIC parameters came from 156 (docs/NEXT_STEPS.md registered this as a
// fingerprint defect, not a copy problem). A literal cannot be kept in step
// with the checkout it describes, so it is derived from the checkout instead.
//
// Never edit the value here: the build overwrites it from chrome/VERSION.
#ifndef MINICRONET_CHROMIUM_VERSION_GENERATED_H_
#define MINICRONET_CHROMIUM_VERSION_GENERATED_H_
#define MINICRONET_CHROMIUM_MAJOR 0
#endif  // MINICRONET_CHROMIUM_VERSION_GENERATED_H_
