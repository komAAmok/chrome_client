#include "minicronet/profile_context.h"

#include <algorithm>
#include <string_view>

namespace minicronet {

bool ProfileContext::Create(std::string profile_id,
                            std::string profile_namespace,
                            ProfileContext* out, int platform) {
  if (!out) {
    return false;
  }
  if (profile_id.empty()) {
    profile_id = "chromium_current";
  }
  const std::string expected = "minicronet/" + profile_id;
  if (profile_namespace.empty()) {
    profile_namespace = expected;
  }
  if (profile_namespace != expected) {
    return false;
  }
  const RuntimeProfileData* data = nullptr;
  const FamilyProfile* family = nullptr;
  if (profile_id != "chromium_current") {
    for (const RuntimeProfileData& candidate : kRuntimeProfiles) {
      if (profile_id == candidate.id) {
        data = &candidate;
        break;
      }
    }
    if (!data) {
      const auto key = std::pair(std::string_view(profile_id), platform);
      const auto* found = std::lower_bound(std::begin(kFamilyProfiles),
          std::end(kFamilyProfiles), key, [](const FamilyProfile& row, const auto& value) {
            return std::pair(std::string_view(row.runtime.id), row.platform) < value;
          });
      if (found == std::end(kFamilyProfiles) ||
          profile_id != found->runtime.id || platform != found->platform ||
          !found->runtime_supported) {
        return false;
      }
      family = found;
      data = &found->runtime;
    }
  }
  const NetworkFeatureFlags flags =
      data ? data->network_feature_flags : kCurrentNetworkFeatureFlags;
  *out = ProfileContext(std::move(profile_id), std::move(profile_namespace),
                        data, flags);
  out->family_ = family;
  return true;
}

#if defined(MINICRONET_PROFILE_VERIFICATION)
bool ProfileContext::CreateWithFeatureFlags(
    std::string profile_id, std::string profile_namespace,
    NetworkFeatureFlags requested_flags, ProfileContext* out) {
  ProfileContext candidate;
  if (!Create(std::move(profile_id), std::move(profile_namespace),
              &candidate)) {
    return false;
  }
  if (candidate.feature_flags() != requested_flags) {
    return false;
  }
  *out = std::move(candidate);
  return true;
}
#endif

}  // namespace minicronet
