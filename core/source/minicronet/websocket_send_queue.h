#ifndef MINICRONET_CORE_WEBSOCKET_SEND_QUEUE_H_
#define MINICRONET_CORE_WEBSOCKET_SEND_QUEUE_H_

#include <atomic>
#include <cstddef>
#include <cstdint>

namespace minicronet {

// Reservations include tasks that have not reached the network sequence yet.
// Submitted/OnDrained run only on that sequence; TryReserve is thread-safe.
class WebSocketSendQueue final {
 public:
  bool TryReserve(size_t bytes, uint32_t limit) {
    if (bytes > limit) {
      return false;
    }
    uint64_t queued = queued_.load(std::memory_order_acquire);
    do {
      if (queued > limit - bytes) {
        return false;
      }
    } while (!queued_.compare_exchange_weak(
        queued, queued + bytes, std::memory_order_acq_rel,
        std::memory_order_acquire));
    return true;
  }

  void Submitted(size_t bytes) { submitted_ += bytes; }

  void OnDrained() {
    // Only bytes passed to Chromium can have drained. Reservations for
    // Send tasks still waiting on the network sequence must remain charged.
    queued_.fetch_sub(submitted_, std::memory_order_acq_rel);
    submitted_ = 0;
  }

 private:
  std::atomic<uint64_t> queued_{0};
  uint64_t submitted_ = 0;
};

}  // namespace minicronet

#endif  // MINICRONET_CORE_WEBSOCKET_SEND_QUEUE_H_
