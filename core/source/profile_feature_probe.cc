#include "minicronet/profile_context.h"
#include "minicronet/websocket_send_queue.h"

#include <atomic>
#include <thread>
#include <vector>

#include <cstdio>
#include <string>

namespace {

bool Create(const char* id, minicronet::ProfileContext* out) {
  return minicronet::ProfileContext::Create(
      id, std::string("minicronet/") + id, out);
}

}  // namespace

int main() {
  // One write draining must not release bytes reserved by later Send tasks.
  {
    minicronet::WebSocketSendQueue queue;
    if (!queue.TryReserve(32, 64)) return 20;
    queue.Submitted(32);
    if (!queue.TryReserve(32, 64)) return 21;
    queue.OnDrained();
    if (queue.TryReserve(33, 64)) {
      std::puts("draining released a pending Send reservation");
      return 22;
    }
    if (!queue.TryReserve(32, 64) || queue.TryReserve(1, 64)) return 23;
    queue.Submitted(64);
    queue.OnDrained();
    if (!queue.TryReserve(64, 64) || queue.TryReserve(1, 64)) return 24;
  }
  // Terminal paths return accepted frames that never reached Chromium.
  {
    minicronet::WebSocketSendQueue queue;
    if (!queue.TryReserve(32, 64) || !queue.TryReserve(32, 64)) return 26;
    queue.DiscardReserved(32);
    if (!queue.TryReserve(32, 64)) return 27;
    queue.Submitted(32);
    queue.DiscardSubmitted();
    queue.DiscardReserved(32);
    if (!queue.TryReserve(64, 64)) return 29;
  }
  // Concurrent callers must share one admission decision at the byte limit.
  for (int round = 0; round < 32; ++round) {
    minicronet::WebSocketSendQueue queue;
    std::atomic<bool> start{false};
    std::atomic<unsigned> admitted{0};
    std::vector<std::thread> threads;
    for (int i = 0; i < 8; ++i) {
      threads.emplace_back([&] {
        while (!start.load(std::memory_order_acquire)) std::this_thread::yield();
        for (int n = 0; n < 32; ++n) {
          if (queue.TryReserve(1, 32)) admitted.fetch_add(1);
        }
      });
    }
    start.store(true, std::memory_order_release);
    for (auto& thread : threads) thread.join();
    if (admitted.load() != 32) return 25;
  }
  std::puts("WebSocket send queue reservations passed");
  minicronet::ProfileContext chrome122;
  minicronet::ProfileContext chrome123;
  if (!Create("chrome_122", &chrome122) ||
      !Create("chrome_123", &chrome123)) {
    return 1;
  }
  // kMaintainConnectionsOnIpv6TempAddrChange: upstream added the feature in
  // 142 (DISABLED) and flipped it to ENABLED at 148. Assert on the profiles
  // either side of that boundary so the table cannot drift silently.
  {
    minicronet::ProfileContext c147;
    minicronet::ProfileContext c148;
    minicronet::ProfileContext c157;
    if (!Create("chrome_147", &c147) || !Create("chrome_148", &c148) ||
        !Create("chrome_157", &c157)) {
      return 5;
    }
    if (c147.data()->maintain_ipv6_temp_addr ||
        !c148.data()->maintain_ipv6_temp_addr ||
        !c157.data()->maintain_ipv6_temp_addr) {
      return 6;
    }
  }
  // HTTP/3 support is a per-release fact, not a capability of this build:
  // chrome_92 has no reference H3 capture and chrome_93 does. Asserting the
  // boundary here is what keeps a future table edit from quietly advertising
  // QUIC for a release that never sent it.
  {
    minicronet::ProfileContext c92;
    minicronet::ProfileContext c93;
    if (!Create("chrome_92", &c92) || !Create("chrome_93", &c93)) {
      return 7;
    }
    if (c92.data()->h3_supported || !c93.data()->h3_supported) {
      return 8;
    }
  }
  if (!chrome122.has_feature(minicronet::NetworkFeature::kAlpsForHttp2) ||
      chrome122.has_feature(minicronet::NetworkFeature::kTryQuicByDefault) ||
      !chrome123.has_feature(minicronet::NetworkFeature::kTryQuicByDefault) ||
      !chrome122.data() || !chrome122.data()->enable_quic ||
      chrome122.data()->try_quic_by_default ||
      !chrome123.data() || !chrome123.data()->enable_quic ||
      !chrome123.data()->try_quic_by_default ||
      chrome122.feature_flags() == chrome123.feature_flags()) {
    return 2;
  }

  minicronet::ProfileContext rejected;
  if (minicronet::ProfileContext::CreateWithFeatureFlags(
          "chrome_122", "minicronet/chrome_122",
          chrome122.feature_flags() |
              static_cast<minicronet::NetworkFeatureFlags>(
                  minicronet::NetworkFeature::kTryQuicByDefault),
          &rejected)) {
    return 3;
  }
  if (!minicronet::ProfileContext::CreateWithFeatureFlags(
          "chrome_122", "minicronet/chrome_122", chrome122.feature_flags(),
          &rejected)) {
    return 4;
  }
  std::puts("network feature snapshot isolation passed");
  return 0;
}
