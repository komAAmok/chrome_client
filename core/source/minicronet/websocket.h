#ifndef MINICRONET_CORE_WEBSOCKET_H_
#define MINICRONET_CORE_WEBSOCKET_H_

#include <atomic>
#include <memory>
#include <string>
#include <utility>
#include <vector>

#include "base/memory/ref_counted.h"
#include "base/memory/scoped_refptr.h"
#include "base/task/sequenced_task_runner.h"
#include "base/timer/timer.h"
#include "minicronet.h"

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
                   std::vector<uint8_t> data);
  mn_result_t Close(uint16_t code, std::string reason);
  mn_result_t Cancel();

 private:
  friend class base::RefCountedThreadSafe<WebSocket>;
  class EventHandler;

  ~WebSocket();

  void StartOnNetworkThread();
  void SendOnNetworkThread(mn_websocket_message_type_t type,
                           std::vector<uint8_t> data);
  void CloseOnNetworkThread(uint16_t code, std::string reason);
  void CancelOnNetworkThread();
  void TimeoutOnNetworkThread();
  void OnOpen(const std::string& protocol, const std::string& extensions);
  void StartReading();
  void OnMessage(bool final, int type, base::span<const char> payload);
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
  void OnSendQueueBytesWritten(uint64_t bytes);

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
  std::atomic_uint32_t pending_data_{0};
  // Which kind of message the frame stream is currently inside. Chromium only
  // rewrites a continuation onto TEXT/BINARY for the FIRST frame of a
  // fragmented message (net/websockets/websocket_channel.cc:834-841); every
  // later frame reaches the ABI as CONTINUATION. Resolving it here is what
  // keeps each binding from having to remember, which is where the two
  // shipped extensions disagreed: the modern one called a tail "text" and the
  // 3.6 one called it "binary". Network thread only.
  mn_websocket_message_type_t current_message_type_ =
      MN_WEBSOCKET_MESSAGE_BINARY;
  // ABI 18 send queue accounting. bytes_sent_to_core_ counts every byte
  // accepted by Send(); bytes_written_ counts what Chromium reports as written.
  // The queue depth is the difference, and it is derived rather than tracked so
  // no callback has to know whether it fired "for the last batch" or "for a
  // batch": OnSendDataFrameDone fires on the write that completes with nothing
  // queued behind it, not once per completed write
  // (net/websockets/websocket_channel.cc:589-598), so a counter that reset
  // there lost the frames accepted after that point.
  //
  // Both are atomic: accepted is touched on the calling thread, written on the
  // network thread. max_send_queue_bytes_ is 0 when unbounded, which keeps the
  // v17 path free of the check.
  const uint32_t max_send_queue_bytes_;
  const uint32_t close_timeout_ms_;
  std::atomic<uint64_t> bytes_sent_to_core_{0};
  std::atomic<uint64_t> bytes_written_{0};
  base::OneShotTimer timeout_timer_;
};

}  // namespace minicronet

#endif  // MINICRONET_CORE_WEBSOCKET_H_
