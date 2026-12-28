#include "minicronet/websocket.h"

#include <optional>
#include <utility>

#include "base/compiler_specific.h"
#include "base/functional/bind.h"
#include "base/location.h"
#include "base/task/thread_pool.h"
#include "base/strings/utf_string_conversions.h"
#include "minicronet/engine.h"
#include "minicronet/error_mapping.h"
#include "net/base/auth.h"
#include "net/base/io_buffer.h"
#include "net/base/isolation_info.h"
#include "net/base/net_errors.h"
#include "net/http/http_request_headers.h"
#include "net/http/http_response_headers.h"
#include "net/ssl/ssl_info.h"
#include "net/storage_access_api/status.h"
#include "net/traffic_annotation/network_traffic_annotation.h"
#include "net/url_request/url_request_context.h"
#include "net/websockets/websocket_channel.h"
#include "net/websockets/websocket_event_interface.h"
#include "net/websockets/websocket_frame.h"
#include "net/websockets/websocket_handshake_request_info.h"
#include "net/websockets/websocket_handshake_response_info.h"
#include "net/websockets/websocket_stream.h"
#include "url/gurl.h"
#include "url/origin.h"

namespace minicronet {
namespace {

constexpr size_t kMaxFramesPerTask = 64;

DISABLE_CFI_ICALL void InvokeOpenCallback(mn_websocket_open_fn callback,
                                          void* user_data,
                                          mn_websocket_t* websocket,
                                          const std::string& protocol,
                                          const std::string& extensions) {
  callback(user_data, websocket, protocol.data(), protocol.size(),
           extensions.data(), extensions.size());
}

DISABLE_CFI_ICALL void InvokeMessageCallback(
    mn_websocket_message_fn callback,
    void* user_data,
    mn_websocket_t* websocket,
    mn_websocket_message_type_t type,
    bool final,
    const std::vector<uint8_t>& data) {
  callback(user_data, websocket, type, final, data.data(), data.size());
}

DISABLE_CFI_ICALL void InvokeClosingCallback(
    mn_websocket_closing_fn callback,
    void* user_data,
    mn_websocket_t* websocket) {
  callback(user_data, websocket);
}

DISABLE_CFI_ICALL void InvokeClosedCallback(mn_websocket_closed_fn callback,
                                            void* user_data,
                                            mn_websocket_t* websocket,
                                            bool was_clean,
                                            uint16_t code,
                                            const std::string& reason) {
  callback(user_data, websocket, was_clean, code, reason.data(), reason.size());
}

DISABLE_CFI_ICALL void InvokeFailureCallback(
    mn_websocket_failure_fn callback,
    void* user_data,
    mn_websocket_t* websocket,
    mn_result_t result,
    int net_error,
    int response_code,
    const std::string& message) {
  callback(user_data, websocket, result, net_error, response_code,
           message.data(), message.size());
}

constexpr net::NetworkTrafficAnnotationTag kTrafficAnnotation =
    net::DefineNetworkTrafficAnnotation("minicronet_websocket", R"(
      semantics {
        sender: "MiniCronet"
        description: "WebSocket selected explicitly by the embedding app."
        trigger: "The embedding app starts a MiniCronet WebSocket."
        data: "App-provided headers and WebSocket payloads."
        destination: WEBSITE
      }
      policy {
        cookies_allowed: YES
        cookies_store: "MiniCronet in-memory CookieStore"
        setting: "Controlled by the embedding application."
        policy_exception_justification: "Not a Chrome feature."
      })");

}  // namespace

class WebSocket::EventHandler final : public net::WebSocketEventInterface {
 public:
  explicit EventHandler(WebSocket* owner) : owner_(owner) {}

  void OnCreateURLRequest(net::URLRequest* request) override {}

  int OnURLRequestConnected(net::URLRequest* request,
                            const net::TransportInfo& info,
                            net::CompletionOnceCallback callback) override {
    return net::OK;
  }

  void OnAddChannelResponse(
      std::unique_ptr<net::WebSocketHandshakeResponseInfo> response,
      const std::string& selected_subprotocol,
      const std::string& extensions) override {
    owner_->OnOpen(selected_subprotocol, extensions);
  }

  void OnDataFrame(bool final,
                   WebSocketMessageType type,
                   base::span<const char> payload) override {
    owner_->OnMessage(final, type, payload);
  }

  bool HasPendingDataFrames() override {
    // WebSocketChannel asks after each read and before replying to a peer
    // close. Flush even a single frame here, without waiting for more data.
    owner_->FlushMessages();
    return owner_->pending_batches_ != 0;
  }

  void OnSendDataFrameDone() override {
    // Chromium reports a fully drained write queue, without a byte count.
    // See net/websockets/websocket_channel.cc:583-598.
    owner_->OnSendQueueDrained();
  }
  void OnClosingHandshake() override { owner_->OnClosing(); }

  void OnDropChannel(bool was_clean,
                     uint16_t code,
                     const std::string& reason) override {
    owner_->OnClosed(was_clean, code, reason);
  }

  void OnFailChannel(const std::string& message,
                     int net_error,
                     std::optional<int> response_code) override {
    owner_->OnFailure(message, net_error, response_code.value_or(-1));
  }

  void OnStartOpeningHandshake(
      std::unique_ptr<net::WebSocketHandshakeRequestInfo> request) override {}

  void OnSSLCertificateError(
      std::unique_ptr<SSLErrorCallbacks> ssl_error_callbacks,
      const GURL& url,
      int net_error,
      const net::SSLInfo& ssl_info,
      bool fatal) override {
    ssl_error_callbacks->CancelSSLRequest(net_error, &ssl_info);
  }

  int OnAuthRequired(
      const net::AuthChallengeInfo& auth_info,
      scoped_refptr<net::HttpResponseHeaders> response_headers,
      const net::IPEndPoint& socket_address,
      base::OnceCallback<void(const net::AuthCredentials*)> callback,
      std::optional<net::AuthCredentials>* credentials) override {
    if (auth_info.is_proxy && !owner_->engine_->proxy_username().empty()) {
      *credentials = net::AuthCredentials(
          base::UTF8ToUTF16(owner_->engine_->proxy_username()),
          base::UTF8ToUTF16(owner_->engine_->proxy_password()));
    } else {
      *credentials = std::nullopt;
    }
    return net::OK;
  }

 private:
  WebSocket* const owner_;
};

WebSocket::WebSocket(
    scoped_refptr<Engine> engine,
    std::string url,
    std::string origin,
    std::vector<std::string> protocols,
    std::vector<std::pair<std::string, std::string>> headers,
    mn_websocket_callbacks_t callbacks,
    uint64_t timeout_ms,
    uint32_t max_send_queue_bytes,
    uint32_t close_timeout_ms,
    mn_websocket_t* public_handle)
    : engine_(std::move(engine)),
      callback_runner_(base::ThreadPool::CreateSequencedTaskRunner({})),
      url_(std::move(url)),
      origin_(std::move(origin)),
      protocols_(std::move(protocols)),
      headers_(std::move(headers)),
      callbacks_(callbacks),
      timeout_ms_(timeout_ms),
      public_handle_(public_handle),
      max_send_queue_bytes_(max_send_queue_bytes),
      close_timeout_ms_(close_timeout_ms) {}

WebSocket::~WebSocket() = default;

mn_result_t WebSocket::Start() {
  if (!engine_->profile().runtime_supported()) {
    return MN_ERROR_PROFILE_UNSUPPORTED;
  }
  bool expected = false;
  if (!started_.compare_exchange_strong(expected, true)) {
    return MN_ERROR_INVALID_STATE;
  }
  keep_alive_ = this;
  engine_->task_runner()->PostTask(
      FROM_HERE, base::BindOnce(&WebSocket::StartOnNetworkThread,
                                base::RetainedRef(this)));
  return MN_OK;
}

mn_result_t WebSocket::Send(mn_websocket_message_type_t type,
                            base::span<const uint8_t> data) {
  base::AutoLock guard(send_lock_);
  if (!opened_.load() || closing_.load() || terminal_.load()) {
    return MN_ERROR_INVALID_STATE;
  }
  // Reserve before posting so simultaneous callers cannot oversubscribe
  // the byte limit. Unbounded sockets do not touch the counters.
  if (max_send_queue_bytes_ != 0 &&
      !send_queue_.TryReserve(data.size(), max_send_queue_bytes_)) {
    return MN_ERROR_BACKPRESSURE;
  }
  // Reject before copying. Only the tail batch can still accept frames.
  // Its task owns a second reference and takes the same lock to seal it.
  if (!pending_sends_) {
    pending_sends_ = base::MakeRefCounted<SendBatch>();
    engine_->task_runner()->PostTask(
        FROM_HERE, base::BindOnce(&WebSocket::SendOnNetworkThread,
                                  base::RetainedRef(this), pending_sends_));
  }
  pending_sends_->data.push_back(
      {type, true, std::vector<uint8_t>(data.begin(), data.end())});
  if (pending_sends_->data.size() == kMaxFramesPerTask) {
    pending_sends_.reset();
  }
  return MN_OK;
}

mn_result_t WebSocket::Close(uint16_t code, std::string reason) {
  base::AutoLock guard(send_lock_);
  if (!started_.load() || !opened_.load() || terminal_.load() ||
      closing_.exchange(true)) {
    return MN_ERROR_INVALID_STATE;
  }
  engine_->task_runner()->PostTask(
      FROM_HERE, base::BindOnce(&WebSocket::CloseOnNetworkThread,
                                base::RetainedRef(this), code,
                                std::move(reason)));
  return MN_OK;
}

mn_result_t WebSocket::Cancel() {
  if (!started_.load() || terminal_.load()) {
    return MN_ERROR_INVALID_STATE;
  }
  engine_->task_runner()->PostTask(
      FROM_HERE, base::BindOnce(&WebSocket::CancelOnNetworkThread,
                                base::RetainedRef(this)));
  return MN_OK;
}

void WebSocket::StartOnNetworkThread() {
  if (terminal_.load()) {
    return;
  }
  GURL url(url_);
  GURL origin_url(origin_);
  if (!url.is_valid() || !url.SchemeIsWSOrWSS() || !origin_url.is_valid()) {
    CompleteFailure(MN_ERROR_INVALID_ARGUMENT, net::ERR_INVALID_URL, -1,
                    "Invalid WebSocket URL or origin");
    return;
  }

  net::HttpRequestHeaders headers;
  for (const auto& [name, value] : headers_) {
    headers.SetHeader(name, value);
  }
  // Chrome supplies its User-Agent as a WebSocket additional header, before
  // Chromium appends Upgrade/Origin/Sec-WebSocket-*.
  headers.SetHeader(net::HttpRequestHeaders::kUserAgent,
                    engine_->user_agent());
  channel_ = std::make_unique<net::WebSocketChannel>(
      std::make_unique<EventHandler>(this), engine_->context());
  // ABI 18. SetClosingHandshakeTimeoutForTesting is the only injection point the
  // current Chromium API offers for this value; it is public despite the name
  // (net/websockets/websocket_channel.h:156). If a Chromium revision removes it,
  // this line stops compiling -- which is the behaviour change worth failing on,
  // rather than a socket that silently keeps waiting 60 seconds.
  if (close_timeout_ms_ != 0) {
    channel_->SetClosingHandshakeTimeoutForTesting(
        base::Milliseconds(close_timeout_ms_));
  }
  url::Origin origin = url::Origin::Create(origin_url);
  // `target_network` binds the request to a specific Android network. The Core
  // exposes no such concept, so the neutral value is used: it is what Chromium
  // itself passes on every platform without multi-network support.
  channel_->SendAddChannelRequest(
      url, protocols_, origin, net::StorageAccessApiStatus::kNone,
      net::IsolationInfo::CreateForInternalRequest(origin), headers,
      net::WebSocketPriorityHint::kDefault, kTrafficAnnotation,
      net::handles::kInvalidNetworkHandle);
  if (timeout_ms_ > 0) {
    timeout_timer_.Start(
        FROM_HERE, base::Milliseconds(timeout_ms_),
        base::BindOnce(&WebSocket::TimeoutOnNetworkThread,
                       base::RetainedRef(this)));
  }
}

void WebSocket::TimeoutOnNetworkThread() {
  if (terminal_.load()) {
    return;
  }
  CompleteFailure(MN_ERROR_TIMEOUT, net::ERR_TIMED_OUT, -1, "Timed out");
}

void WebSocket::SendOnNetworkThread(scoped_refptr<SendBatch> batch) {
  {
    base::AutoLock guard(send_lock_);
    if (batch == pending_sends_) {
      pending_sends_.reset();
    }
  }
  // closing_ prevents new admissions. Checking it here would discard sends
  // already accepted before CloseOnNetworkThread was queued.
  for (size_t index = 0; index < batch->data.size(); ++index) {
    auto& message = batch->data[index];
    if (terminal_.load() || !channel_) {
      DiscardBatchReservations(*batch, index);
      return;
    }
    const size_t size = message.data.size();
    if (max_send_queue_bytes_ != 0) {
      send_queue_.Submitted(size);
    }
    auto buffer = base::MakeRefCounted<net::VectorIOBuffer>(
        std::move(message.data));
    const auto state = channel_->SendFrame(
        true,
        message.type == MN_WEBSOCKET_MESSAGE_TEXT
            ? net::WebSocketFrameHeader::kOpCodeText
            : net::WebSocketFrameHeader::kOpCodeBinary,
        std::move(buffer), size);
    // WebSocketChannel may delete itself synchronously while sending. Do not
    // inspect or call it again after CHANNEL_DELETED, but return accounting
    // for this batch's unsent suffix so those accepted reservations do not
    // remain charged forever.
    if (state == net::WebSocketChannel::CHANNEL_DELETED) {
      if (max_send_queue_bytes_ != 0) {
        send_queue_.DiscardSubmitted();
      }
      DiscardBatchReservations(*batch, index + 1);
      return;
    }
  }
}

void WebSocket::DiscardBatchReservations(const SendBatch& batch, size_t first) {
  if (max_send_queue_bytes_ == 0) {
    return;
  }
  for (size_t index = first; index < batch.data.size(); ++index) {
    send_queue_.DiscardReserved(batch.data[index].data.size());
  }
}

void WebSocket::DiscardPendingSendReservations() {
  scoped_refptr<SendBatch> pending;
  {
    base::AutoLock guard(send_lock_);
    pending = std::move(pending_sends_);
  }
  if (pending) {
    DiscardBatchReservations(*pending, 0);
    // The already-posted task still owns this batch. Clearing its data makes
    // that task a harmless no-op and prevents a second subtraction.
    pending->data.clear();
  }
}

void WebSocket::DiscardSubmittedSendReservations() {
  if (max_send_queue_bytes_ != 0) {
    send_queue_.DiscardSubmitted();
  }
}

void WebSocket::CloseOnNetworkThread(uint16_t code, std::string reason) {
  if (terminal_.load() || !channel_) {
    return;
  }
  [[maybe_unused]] auto state = channel_->StartClosingHandshake(code, reason);
}

void WebSocket::CancelOnNetworkThread() {
  if (terminal_.exchange(true)) {
    return;
  }
  timeout_timer_.Stop();
  opened_.store(false);
  closing_.store(true);
  DiscardPendingSendReservations();
  DiscardSubmittedSendReservations();
  messages_.clear();
  channel_.reset();
  auto callback = callbacks_.on_failure;
  void* user_data = callbacks_.user_data;
  scoped_refptr<WebSocket> keep_alive = std::move(keep_alive_);
  callback_runner_->PostTask(
      FROM_HERE,
      base::BindOnce(
          [](mn_websocket_failure_fn callback, void* user_data,
             WebSocket* self, scoped_refptr<WebSocket> keep_alive) {
            if (callback) {
              InvokeFailureCallback(callback, user_data, self->public_handle_,
                                    MN_ERROR_CANCELED, net::ERR_ABORTED, -1,
                                    "Canceled");
            }
            self->ReleasePublicOwnership();
          },
          callback, user_data, base::RetainedRef(this), std::move(keep_alive)));
}

void WebSocket::OnOpen(const std::string& protocol,
                       const std::string& extensions) {
  if (terminal_.load()) {
    return;
  }
  // The deadline covers the opening handshake only. Leaving it armed after the
  // socket was open tore down a healthy connection: a caller that passed
  // timeout=1 and then idled past one second got ERR_TIMED_OUT on the next
  // recv() and InvalidState on the next send(). This runs on the same network
  // sequence the timer was started on, which Stop() requires.
  timeout_timer_.Stop();
  opened_.store(true);
  if (!callbacks_.on_open) {
    StartReading();
    return;
  }
  auto callback = callbacks_.on_open;
  void* user_data = callbacks_.user_data;
  callback_runner_->PostTask(
      FROM_HERE,
      base::BindOnce(
          [](mn_websocket_open_fn callback, void* user_data, WebSocket* self,
             std::string protocol, std::string extensions) {
            if (self->terminal_.load()) {
              return;
            }
            InvokeOpenCallback(callback, user_data, self->public_handle_,
                               protocol, extensions);
            self->engine_->task_runner()->PostTask(
                FROM_HERE, base::BindOnce(&WebSocket::StartReading,
                                          base::RetainedRef(self)));
          },
          callback, user_data, base::RetainedRef(this), protocol, extensions));
}

void WebSocket::StartReading() {
  if (!terminal_.load() && channel_) {
    [[maybe_unused]] auto state = channel_->ReadFrames();
  }
}

void WebSocket::OnMessage(bool final,
                          int type,
                          base::span<const char> payload) {
  if (terminal_.load()) {
    return;
  }
  // Chromium only rewrites a continuation onto TEXT or BINARY for the first
  // frame of a fragmented message; every later frame arrives as CONTINUATION
  // (net/websockets/websocket_channel.cc:834-841). The type of the message
  // being continued is therefore remembered here rather than guessed in each
  // binding -- the two shipped Python extensions made opposite guesses, so the
  // tail of a binary message was labelled "text" on one wheel and the tail of
  // a text message "binary" on the other. A leading continuation never
  // reaches this point: Chromium fails the channel first ("Unexpected
  // continuation"), which is why the initial value is unobservable.
  if (type != MN_WEBSOCKET_MESSAGE_CONTINUATION) {
    current_message_type_ = static_cast<mn_websocket_message_type_t>(type);
  }
  messages_.push_back({current_message_type_, final,
                       std::vector<uint8_t>(payload.begin(), payload.end())});
  if (messages_.size() == kMaxFramesPerTask) {
    FlushMessages();
  }
}

void WebSocket::FlushMessages() {
  if (messages_.empty()) {
    return;
  }
  ++pending_batches_;
  callback_runner_->PostTask(
      FROM_HERE,
      base::BindOnce(
          [](WebSocket* self, std::vector<Message> messages) {
            if (auto callback = self->callbacks_.on_message) {
              for (const auto& message : messages) {
                if (self->terminal_.load()) {
                  return;
                }
                InvokeMessageCallback(callback, self->callbacks_.user_data,
                                      self->public_handle_, message.type,
                                      message.final, message.data);
              }
            }
            self->engine_->task_runner()->PostTask(
                FROM_HERE, base::BindOnce(&WebSocket::ResumeReading,
                                          base::RetainedRef(self)));
          },
          base::RetainedRef(this), std::exchange(messages_, {})));
}

void WebSocket::ResumeReading() {
  if (!terminal_.load() && --pending_batches_ == 0 && channel_) {
    [[maybe_unused]] auto state = channel_->ReadFrames();
  }
}

void WebSocket::OnSendQueueDrained() {
  if (max_send_queue_bytes_ != 0) {
    send_queue_.OnDrained();
  }
}

void WebSocket::OnClosing() {
  closing_.store(true);
  if (!callbacks_.on_closing) {
    return;
  }
  auto callback = callbacks_.on_closing;
  void* user_data = callbacks_.user_data;
  callback_runner_->PostTask(
      FROM_HERE,
      base::BindOnce(
          [](mn_websocket_closing_fn callback, void* user_data,
             WebSocket* self) {
            if (!self->terminal_.load()) {
              InvokeClosingCallback(callback, user_data, self->public_handle_);
            }
          },
          callback, user_data, base::RetainedRef(this)));
}

void WebSocket::OnClosed(bool was_clean,
                         uint16_t code,
                         const std::string& reason) {
  if (terminal_.exchange(true)) {
    return;
  }
  timeout_timer_.Stop();
  opened_.store(false);
  closing_.store(true);
  DiscardPendingSendReservations();
  DiscardSubmittedSendReservations();
  messages_.clear();
  channel_.reset();
  auto callback = callbacks_.on_closed;
  void* user_data = callbacks_.user_data;
  scoped_refptr<WebSocket> keep_alive = std::move(keep_alive_);
  callback_runner_->PostTask(
      FROM_HERE,
      base::BindOnce(
          [](mn_websocket_closed_fn callback, void* user_data,
             WebSocket* self, bool was_clean, uint16_t code,
             std::string reason, scoped_refptr<WebSocket> keep_alive) {
            if (callback) {
              InvokeClosedCallback(callback, user_data, self->public_handle_,
                                   was_clean, code, reason);
            }
            self->ReleasePublicOwnership();
          },
          callback, user_data, base::RetainedRef(this), was_clean, code, reason,
          std::move(keep_alive)));
}

void WebSocket::OnFailure(const std::string& message,
                          int net_error,
                          int response_code) {
  CompleteFailure(net_error == net::ERR_ABORTED ? MN_ERROR_CANCELED
                                                 : MapNetError(net_error),
                  net_error, response_code, message);
}

void WebSocket::CompleteFailure(mn_result_t result,
                                int net_error,
                                int response_code,
                                std::string message) {
  if (terminal_.exchange(true)) {
    return;
  }
  timeout_timer_.Stop();
  opened_.store(false);
  closing_.store(true);
  DiscardPendingSendReservations();
  DiscardSubmittedSendReservations();
  messages_.clear();
  channel_.reset();
  auto callback = callbacks_.on_failure;
  void* user_data = callbacks_.user_data;
  scoped_refptr<WebSocket> keep_alive = std::move(keep_alive_);
  callback_runner_->PostTask(
      FROM_HERE,
      base::BindOnce(
          [](mn_websocket_failure_fn callback, void* user_data,
             WebSocket* self, mn_result_t result, int net_error,
             int response_code, std::string message,
             scoped_refptr<WebSocket> keep_alive) {
            if (callback) {
              InvokeFailureCallback(callback, user_data, self->public_handle_,
                                    result, net_error, response_code, message);
            }
            self->ReleasePublicOwnership();
          },
          callback, user_data, base::RetainedRef(this), result, net_error,
          response_code, std::move(message), std::move(keep_alive)));
}

void WebSocket::ReleasePublicOwnership() {
  mn_websocket_release(public_handle_);
}

}  // namespace minicronet
