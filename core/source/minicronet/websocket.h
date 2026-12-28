#ifndef MINICRONET_CORE_WEBSOCKET_H_
#define MINICRONET_CORE_WEBSOCKET_H_

#include <atomic>
#include <memory>
#include <string>
#include <utility>
#include <vector>

#include "base/containers/span.h"
#include "base/memory/ref_counted.h"
#include "base/memory/scoped_refptr.h"
#include "base/synchronization/lock.h"
#include "base/task/sequenced_task_runner.h"
#include "base/timer/timer.h"
#include "minicronet.h"
#include "minicronet/websocket_send_queue.h"

namespace net {
class WebSocketChannel;
}

namespace minicronet {

class Engine;

class WebSocket final : public base::RefCountedThreadSafe<WebSocket> {
 public:
  WebSocket(scoped_refptr<Engine> engine,
            std::string url,
            std::string origin,
            std::vector<std::string> protocols,
            std::vector<std::pair<std::string, std::string>> headers,
            mn_websocket_callbacks_t callbacks,
            uint64_t timeout_ms,
            // ABI 18. 0 disables each bound, which is the v17 behaviour.
            uint32_t max_send_queue_bytes,
            uint32_t close_timeout_ms,
            mn_websocket_t* public_handle);

  mn_result_t Start();
  mn_result_t Send(mn_websocket_message_type_t type,
                   base::span<const uint8_t> data);
  mn_result_t Close(uint16_t code, std::string reason);
  mn_result_t Cancel();

 private:
  friend class base::RefCountedThreadSafe<WebSocket>;
  class EventHandler;
  struct Message {
    mn_websocket_message_type_t type;
    bool final;
    std::vector<uint8_t> data;
  };
  using SendBatch = base::RefCountedData<std::vector<Message>>;

  ~WebSocket();

  void StartOnNetworkThread();
  void SendOnNetworkThread(scoped_refptr<SendBatch> batch);
  void CloseOnNetworkThread(uint16_t code, std::string reason);
  void CancelOnNetworkThread();
  void TimeoutOnNetworkThread();
  void OnOpen(const std::string& protocol, const std::string& extensions);
  void StartReading();
  void OnMessage(bool final, int type, base::span<const char> payload);
  void FlushMessages();
  void ResumeReading();
  void OnClosing();
  void OnClosed(bool was_clean, uint16_t code, const std::string& reason);
  void OnFailure(const std::string& message,
                 int net_error,
                 int response_code);
  void CompleteFailure(mn_result_t result,
                       int net_error,
                       int response_code,
                       std::string message);
  void ReleasePublicOwnership();
  // ABI 18. Chromium calls EventHandler::OnSendDataFrameDone when the last
  // queued frame has been handed to the OS, so this is where the queue
  // accounting is released. It runs on the network thread.
  void OnSendQueueDrained();
  void DiscardPendingSendReservations();
  void DiscardSubmittedSendReservations();
  void DiscardBatchReservations(const SendBatch& batch, size_t first);

  scoped_refptr<Engine> engine_;
  scoped_refptr<base::SequencedTaskRunner> callback_runner_;
  std::string url_;
  std::string origin_;
  std::vector<std::string> protocols_;
  std::vector<std::pair<std::string, std::string>> headers_;
  mn_websocket_callbacks_t callbacks_{};
  uint64_t timeout_ms_ = 0;
  mn_websocket_t* public_handle_ = nullptr;
  std::unique_ptr<net::WebSocketChannel> channel_;
  scoped_refptr<WebSocket> keep_alive_;
  std::atomic_bool started_{false};
  std::atomic_bool opened_{false};
  std::atomic_bool closing_{false};
  std::atomic_bool terminal_{false};
  // One queued task per bounded batch, in the same order as local Close().
  base::Lock send_lock_;
  scoped_refptr<SendBatch> pending_sends_ GUARDED_BY(send_lock_);
  // Only the network sequence accesses these. Chromium stops reading until
  // all callbacks from the previous read have returned.
  std::vector<Message> messages_;
  size_t pending_batches_ = 0;
  // Which kind of message the frame stream is currently inside. Chromium only
  // rewrites a continuation onto TEXT/BINARY for the FIRST frame of a
  // fragmented message (net/websockets/websocket_channel.cc:834-841); every
  // later frame reaches the ABI as CONTINUATION. Resolving it here is what
  // keeps each binding from having to remember, which is where the two
  // shipped extensions disagreed: the modern one called a tail "text" and the
  // 3.6 one called it "binary". Network thread only.
  mn_websocket_message_type_t current_message_type_ =
      MN_WEBSOCKET_MESSAGE_BINARY;
  // Zero keeps the unbounded path free of reservation accounting.
  const uint32_t max_send_queue_bytes_;
  const uint32_t close_timeout_ms_;
  WebSocketSendQueue send_queue_;
  base::OneShotTimer timeout_timer_;
};

}  // namespace minicronet

#endif  // MINICRONET_CORE_WEBSOCKET_H_
