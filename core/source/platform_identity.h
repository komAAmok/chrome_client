// Copyright 2026 The chrome_client Authors.
// One table for the two strings that state a browser build identity.
//
// The User-Agent group and sec-ch-ua-platform are both derived from
// mn_platform_t, and both are published through the ABI
// (mn_platform_user_agent_group / mn_platform_hint) and used internally
// (DefaultUserAgent, Engine::platform_hint). Keeping the switch in one place is
// the only way the two spellings of "this build is Linux" cannot drift apart:
// AGENTS section 1.1 asks whether a second implementation would have to be
// written again in another language, and a second copy in the same language is
// worse.

#ifndef MINICRONET_PLATFORM_IDENTITY_H_
#define MINICRONET_PLATFORM_IDENTITY_H_

#include "build/build_config.h"
#include "build/buildflag.h"
#include "minicronet.h"

namespace minicronet {

// What this build actually runs on. Defined once: EffectivePlatform, the
// User-Agent group and the client hint all resolve MN_PLATFORM_AUTO through it,
// so an AUTO engine cannot put a Linux token in the User-Agent and a Windows
// hint in sec-ch-ua-platform.
inline constexpr mn_platform_t kHostPlatform =
#if BUILDFLAG(IS_WIN)
    MN_PLATFORM_WINDOWS;
#elif BUILDFLAG(IS_MAC)
    MN_PLATFORM_MACOS;
#else
    MN_PLATFORM_LINUX;
#endif

// The platform this engine presents, with MN_PLATFORM_AUTO resolved.
//
// AUTO still means "whatever this build is", but the Python facade no longer
// sends it: the frozen per-release header table is a Windows capture, and an
// AUTO engine on a Linux host would combine a Linux User-Agent group with the
// Windows release strings stored next to it -- a pair no real browser sends.
// The facade therefore passes Windows unless the caller named a platform, and
// AUTO stays available for embedders that do want the host.
inline mn_platform_t EffectivePlatform(mn_platform_t platform) {
  return platform == MN_PLATFORM_AUTO ? kHostPlatform : platform;
}

// The User-Agent parenthesised group, without the parentheses.
inline const char *PlatformToken(mn_platform_t platform) {
  const mn_platform_t resolved = EffectivePlatform(platform);
  if (resolved == MN_PLATFORM_WINDOWS) {
    return "Windows NT 10.0; Win64; x64";
  }
  if (resolved == MN_PLATFORM_MACOS) {
    return "Macintosh; Intel Mac OS X 10_15_7";
  }
  // Linux: which token is decided by the architecture this Core was built for,
  // exactly as a real Chrome build decides it. The override selects the family,
  // not a fabricated machine type.
#if defined(ARCH_CPU_ARM64)
  return "X11; Linux aarch64";
#elif defined(ARCH_CPU_X86)
  return "X11; Linux i686";
#else
  return "X11; Linux x86_64";
#endif
}

// The sec-ch-ua-platform value, quotes included, e.g. "Linux".
inline const char *PlatformHint(mn_platform_t platform) {
  const mn_platform_t resolved = EffectivePlatform(platform);
  if (resolved == MN_PLATFORM_WINDOWS) {
    return "\"Windows\"";
  }
  if (resolved == MN_PLATFORM_MACOS) {
    return "\"macOS\"";
  }
  return "\"Linux\"";
}

}  // namespace minicronet

#endif  // MINICRONET_PLATFORM_IDENTITY_H_