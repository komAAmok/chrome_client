#include "minicronet/request.h"

#include <algorithm>
#include <map>
#include <optional>
#include <utility>

#include "base/compiler_specific.h"
#include "base/functional/bind.h"
#include "base/location.h"
#include "base/strings/string_util.h"
#include "base/time/time.h"
#include "base/task/thread_pool.h"
#include "base/strings/utf_string_conversions.h"
#include "minicronet/error_mapping.h"
#include "net/base/auth.h"
#include "minicronet/engine.h"
#include "net/base/elements_upload_data_stream.h"
#include "net/base/io_buffer.h"
#include "net/base/isolation_info.h"
#include "net/base/load_flags.h"
#include "net/base/net_errors.h"
#include "net/base/request_priority.h"
#include "net/base/upload_bytes_element_reader.h"
#include "net/http/http_connection_info.h"
#include "net/http/http_request_headers.h"
#include "net/http/http_response_info.h"
#include "net/http/http_response_headers.h"
#include "net/ssl/ssl_info.h"
#include "net/traffic_annotation/network_traffic_annotation.h"
#include "net/url_request/redirect_info.h"
#include "minicronet/profile_table_generated.h"
#include "net/url_request/url_request_context.h"
#include "url/gurl.h"
#include "url/origin.h"

namespace minicronet {
namespace {

// Read buffer sizing. Every chunk costs two cross-thread task posts (to the
// callback runner, then back to the network thread), so the buffer size sets how
// many times a large body pays that round trip. Measured on loopback, 4
// alternating rounds, medians: at a flat 128 KiB, 16 MiB streamed 97.0 -> 204.4
// MiB/s and network-thread CPU per MiB halves (6.17 -> 3.28 ms) -- but 1 KiB
// responses lost 4 cells out of 4 (sync-8 -4.2%), because every request then
// allocated and page-faulted 128 KiB for a body that fits in one chunk.
//
// So the size follows the body: a response whose declared length is under
// kLargeBodyBytes (and a chunked one until its first full read proves
// otherwise) keeps the 32 KiB that Request::read_buffer_size_ starts at, and only a body that has actually shown
// it is large gets the 128 KiB buffer. Same large-body win, no small-response
// tax (docs/PERF_AUDIT_0.2.20.md 3.3.5 measures both sides).
constexpr int kLargeReadBufferSize = 128 * 1024;
// Between the two sizes: a body at least this long amortises the larger
// allocation, one shorter does not.
constexpr int64_t kLargeBodyBytes = 96 * 1024;

DISABLE_CFI_ICALL void
InvokeResponseCallback(mn_request_response_fn callback, void *user_data,
                       mn_request_t *request, int status_code,
                       const char *reason_phrase, size_t reason_phrase_length,
                       const mn_header_t *header_fields,
                       size_t header_field_count, const char *headers,
                       size_t headers_length) {
  callback(user_data, request, status_code, reason_phrase, reason_phrase_length,
           header_fields, header_field_count, headers, headers_length);
}

DISABLE_CFI_ICALL mn_read_disposition_t
InvokeBodyCallback(mn_request_body_fn callback, void *user_data,
                   mn_request_t *request, const uint8_t *data,
                   size_t data_length) {
  return callback(user_data, request, data, data_length);
}

DISABLE_CFI_ICALL void InvokeCompleteCallback(mn_request_complete_fn callback,
                                              void *user_data,
                                              mn_request_t *request,
                                              mn_result_t result,
                                              int net_error) {
  callback(user_data, request, result, net_error);
}

DISABLE_CFI_ICALL void
InvokeRedirectCallback(mn_request_redirect_fn callback, void *user_data,
                       mn_request_t *request, int status_code,
                       const mn_header_t *header_fields,
                       size_t header_field_count, const char *headers,
                       size_t headers_length, const char *new_url,
                       size_t new_url_length, const char *new_method,
                       size_t new_method_length) {
  callback(user_data, request, status_code, header_fields, header_field_count,
           headers, headers_length, new_url, new_url_length, new_method,
           new_method_length);
}

int CacheLoadFlags(mn_cache_mode_t mode) {
  switch (mode) {
  case MN_CACHE_DEFAULT:
    return net::LOAD_NORMAL;
  case MN_CACHE_VALIDATE:
    return net::LOAD_VALIDATE_CACHE;
  case MN_CACHE_BYPASS:
    return net::LOAD_BYPASS_CACHE;
  case MN_CACHE_NO_STORE:
    return net::LOAD_DISABLE_CACHE;
  case MN_CACHE_FORCE:
    return net::LOAD_SKIP_CACHE_VALIDATION;
  case MN_CACHE_ONLY_IF_CACHED:
    return net::LOAD_ONLY_FROM_CACHE | net::LOAD_SKIP_CACHE_VALIDATION;
  }
  return net::LOAD_NORMAL;
}

constexpr net::NetworkTrafficAnnotationTag kTrafficAnnotation =
    net::DefineNetworkTrafficAnnotation("minicronet_request", R"(
      semantics {
        sender: "MiniCronet"
        description: "Network request explicitly created by the embedding app."
        trigger: "The embedding app starts a request."
        data: "App-provided URL, headers, and request data."
        destination: WEBSITE
      }
      policy {
        cookies_allowed: YES
        cookies_store: "MiniCronet in-memory CookieStore"
        setting: "Controlled by the embedding application."
        policy_exception_justification: "Not a Chrome feature."
      })");

} // namespace

Request::Request(scoped_refptr<Engine> engine, std::string url,
                 std::string method,
                 std::vector<std::pair<std::string, std::string>> headers,
                 std::vector<uint8_t> body, mn_upload_mode_t upload_mode,
                 mn_cache_mode_t cache_mode, mn_redirect_mode_t redirect_mode,
                 mn_request_priority_t priority,
                 mn_request_callbacks_t callbacks, uint64_t timeout_ms,
                 mn_request_t *public_handle)
    : engine_(std::move(engine)),
      callback_runner_(base::ThreadPool::CreateSequencedTaskRunner({})),
      url_(std::move(url)),
      method_(std::move(method)), headers_(std::move(headers)),
      body_(std::move(body)), upload_mode_(upload_mode),
      cache_mode_(cache_mode), redirect_mode_(redirect_mode),
      priority_(priority), callbacks_(callbacks), public_handle_(public_handle),
      timeout_ms_(timeout_ms) {}

Request::~Request() = default;

mn_result_t Request::Start() {
#if !defined(MINICRONET_PROFILE_VERIFICATION)
  if (!engine_->profile().wire_verified()) {
    return MN_ERROR_PROFILE_UNSUPPORTED;
  }
#endif
  bool expected = false;
  if (!started_.compare_exchange_strong(expected, true)) {
    return MN_ERROR_INVALID_STATE;
  }
  keep_alive_ = this;
  engine_->task_runner()->PostTask(
      FROM_HERE,
      base::BindOnce(&Request::StartOnNetworkThread, base::RetainedRef(this)));
  return MN_OK;
}

mn_result_t Request::SetWakeupToken(void *token) {
  wakeup_token_.store(token, std::memory_order_release);
  return MN_OK;
}

void Request::NoteBatchWakeup() {
  // Two cheap reads on the event path: an engine without a batch consumer and a
  // request without a token both fall straight through to the ABI 15 behaviour.
  if (!engine_->has_wakeup_batch()) {
    return;
  }
  void *token = wakeup_token_.load(std::memory_order_acquire);
  if (!token) {
    return;
  }
  engine_->NoteWakeup(token);
}

mn_result_t Request::Cancel() {
  if (!started_.load() || completed_.load()) {
    return MN_ERROR_INVALID_STATE;
  }
  engine_->task_runner()->PostTask(
      FROM_HERE,
      base::BindOnce(&Request::CancelOnNetworkThread, base::RetainedRef(this)));
  return MN_OK;
}

mn_result_t Request::UploadWrite(std::vector<uint8_t> data, bool final_chunk) {
  if (upload_mode_ != MN_UPLOAD_CHUNKED || !started_.load() ||
      completed_.load() || (data.empty() && !final_chunk)) {
    return MN_ERROR_INVALID_STATE;
  }
  base::AutoLock lock(upload_lock_);
  if (completed_.load() || upload_finished_) {
    return MN_ERROR_INVALID_STATE;
  }
  upload_finished_ = final_chunk;
  engine_->task_runner()->PostTask(
      FROM_HERE,
      base::BindOnce(&Request::UploadWriteOnNetworkThread,
                     base::RetainedRef(this), std::move(data), final_chunk));
  return MN_OK;
}

mn_result_t Request::FollowRedirect() {
  if (redirect_mode_ != MN_REDIRECT_MANUAL ||
      !redirect_deferred_.exchange(false) || completed_.load()) {
    return MN_ERROR_INVALID_STATE;
  }
  engine_->task_runner()->PostTask(
      FROM_HERE, base::BindOnce(&Request::FollowRedirectOnNetworkThread,
                                base::RetainedRef(this)));
  return MN_OK;
}

void Request::StartOnNetworkThread() {
  if (completed_.load()) {
    return;
  }
  GURL url(url_);
  if (!url.is_valid() || !url.SchemeIsHTTPOrHTTPS()) {
    Complete(MN_ERROR_INVALID_ARGUMENT, net::ERR_INVALID_URL);
    return;
  }
  if ((engine_->protocol_mode() == MN_PROTOCOL_FORCE_H2 ||
       engine_->protocol_mode() == MN_PROTOCOL_FORCE_H3) &&
      !url.SchemeIs("https")) {
    Complete(MN_ERROR_PROTOCOL, net::ERR_ALPN_NEGOTIATION_FAILED);
    return;
  }

  net::RequestPriority priority = net::DEFAULT_PRIORITY;
  switch (priority_) {
  case MN_REQUEST_PRIORITY_DEFAULT:
  case MN_REQUEST_PRIORITY_LOWEST:
    priority = net::LOWEST;
    break;
  case MN_REQUEST_PRIORITY_HIGHEST:
    priority = net::HIGHEST;
    break;
  case MN_REQUEST_PRIORITY_MEDIUM:
    priority = net::MEDIUM;
    break;
  case MN_REQUEST_PRIORITY_LOW:
    priority = net::LOW;
    break;
  case MN_REQUEST_PRIORITY_IDLE:
    priority = net::IDLE;
    break;
  }
  request_ =
      engine_->context()->CreateRequest(url, priority, this, kTrafficAnnotation,
                                        net::handles::kInvalidNetworkHandle);
  request_->set_isolation_info(
      net::IsolationInfo::CreateForInternalRequest(url::Origin::Create(url)));
  request_->set_site_for_cookies(
      net::SiteForCookies::FromOrigin(url::Origin::Create(url)));
  request_->set_method(method_);
  request_->SetLoadFlags(CacheLoadFlags(cache_mode_));
  // A caller-supplied Referer never survives SetExtraRequestHeaders:
  // URLRequestHttpJob strips it and serializes the referrer() field instead.
  // Route it there so the value the caller asked for is what the wire carries.
  // The default referrer policy clears an https referrer on an http target
  // (CLEAR_ON_TRANSITION_FROM_SECURE_TO_INSECURE), which would drop an
  // explicitly provided header; never clear it. The caller owns the header,
  // exactly as with requests/curl.
  // One block, built in place, lowest precedence first: the captured profile
  // set, then the caller's fields. There used to be two objects and a MergeFrom
  // between them, which copied every caller header a second time.
  //
  // MergeFrom only ever added the fields that were missing, so its result was
  // "captured order first with the caller's value winning, then the caller's
  // extra fields in caller order". Seeding this one block and then
  // SetHeader-ing the caller's fields gives the same order and the same values,
  // because SetHeader replaces in place: the field keeps the captured position
  // and takes the caller's value. Same bytes on the wire, one pass fewer --
  // N SetHeader calls saved per request, N = 12 for the Python facade
  // (docs/PERF_AUDIT_0.2.20.md 3.3.5).
  net::HttpRequestHeaders block;
  const RuntimeProfileData *profile = engine_->profile().data();
  if (profile && engine_->inject_client_hints()) {
    const BrowserHeaderSet &set = GetBrowserHeaderSet(profile->browser_header_set);
    // The captured set is the Windows build's. When this engine presents Linux
    // the same release sends a different sec-ch-ua (two brands, not three) and
    // a different Accept-Language, both taken from that release's Linux
    // capture; every other header is shared verbatim.
    const LinuxIdentity *linux =
        LinuxIdentityFor(*profile, engine_->platform() == MN_PLATFORM_LINUX);
    for (const BrowserHeader &entry : set.headers) {
      const std::string_view name(entry.name);
      // Two fields describe the host, not the release, so they are rewritten
      // from the same mn_platform_t that decides the User-Agent group. Sending
      // the captured value would announce the Windows machine the capture ran
      // on from a Linux build -- a louder contradiction than a missing hint.
      if (base::EqualsCaseInsensitiveASCII(name, "user-agent")) {
        block.SetHeader(name, engine_->user_agent());
        continue;
      }
      if (base::EqualsCaseInsensitiveASCII(name, "sec-ch-ua-platform")) {
        block.SetHeader(name, engine_->platform_hint());
        continue;
      }
      // sec-ch-ua names the product set, and the two builds of one release
      // disagree about it: Windows advertises three brands, Linux two. The
      // value cannot be derived by deleting an entry (the order and the GREASE
      // position differ per release), so the Linux string is stored per
      // profile. Before 90 neither build sends the header at all.
      if (linux && linux->sec_ch_ua &&
          base::EqualsCaseInsensitiveASCII(name, "sec-ch-ua")) {
        block.SetHeader(name, linux->sec_ch_ua);
        continue;
      }
      // Accept-Language follows the UI locale of the build, and the Linux
      // build's is not the Windows one. As on Windows, the profile's value is
      // what goes out and a per-request header still overrides it (caller
      // headers are applied after this block).
      if (linux && base::EqualsCaseInsensitiveASCII(name, "accept-language")) {
        block.SetHeader(name, linux->accept_language);
        continue;
      }
      block.SetHeader(name, entry.value);
    }
  }
  for (const auto &[name, value] : headers_) {
    if (base::EqualsCaseInsensitiveASCII(name, net::HttpRequestHeaders::kReferer)) {
      request_->SetReferrer(value);
      request_->set_referrer_policy(net::ReferrerPolicy::NEVER_CLEAR);
      continue;
    }
    block.SetHeader(name, value);
  }
  request_->SetExtraRequestHeaders(block);
  if (upload_mode_ == MN_UPLOAD_FIXED) {
    auto reader = std::make_unique<net::UploadBytesElementReader>(
        base::span<const uint8_t>(body_));
    request_->set_upload(
        net::ElementsUploadDataStream::CreateWithReader(std::move(reader)));
  } else if (upload_mode_ == MN_UPLOAD_CHUNKED) {
    auto upload = std::make_unique<net::ChunkedUploadDataStream>(0);
    upload_writer_ = upload->CreateWriter();
    request_->set_upload(std::move(upload));
  }
  if (timeout_ms_ > 0) {
    timeout_timer_.Start(
        FROM_HERE, base::Milliseconds(timeout_ms_),
        base::BindOnce(
            [](Request *self) {
              if (self->request_) {
                self->request_->CancelWithError(net::ERR_TIMED_OUT);
              }
              self->Complete(MN_ERROR_TIMEOUT, net::ERR_TIMED_OUT);
            },
            base::Unretained(this)));
  }
  request_->Start();
}

void Request::OnAuthRequired(net::URLRequest *request,
                             const net::AuthChallengeInfo &auth_info) {
  if (!auth_info.is_proxy || engine_->proxy_username().empty()) {
    request->CancelAuth();
    return;
  }
  request->SetAuth(net::AuthCredentials(
      base::UTF8ToUTF16(engine_->proxy_username()),
      base::UTF8ToUTF16(engine_->proxy_password())));
}

void Request::OnSSLCertificateError(net::URLRequest *request, int net_error,
                                    const net::SSLInfo &ssl_info, bool fatal) {
  // Cancel with the certificate error, not with ERR_ABORTED.
  //
  // URLRequest::NotifySSLCertificateError hands the real code (for example
  // ERR_CERT_DATE_INVALID) to this delegate method and then relies on the
  // delegate to end the request. The base implementation calls
  // URLRequest::Cancel(), which is DoCancel(ERR_ABORTED, SSLInfo()): it discards
  // both the certificate error and the SSLInfo, so a caller cannot tell a
  // rejected certificate from a cancellation it asked for itself.
  //
  // CancelWithSSLError is what services/network/url_loader.cc calls when it
  // decides not to proceed, so this keeps the Core on Chromium's own path.
  // `fatal` (an HSTS or policy pin that forbids bypassing) is not forwarded: ABI
  // v8 has no field for it, and the Core never offers to proceed regardless --
  // relaxing verification is an Engine-level decision made before a request
  // starts, so no per-request bypass exists to gate.
  request->CancelWithSSLError(net_error, ssl_info);
}

void Request::UploadWriteOnNetworkThread(std::vector<uint8_t> data,
                                         bool final_chunk) {
  if (!completed_.load() && upload_writer_) {
    upload_writer_->AppendData(data, final_chunk);
  }
}

void Request::FollowRedirectOnNetworkThread() {
  if (!completed_.load() && request_) {
    request_->FollowDeferredRedirect(std::nullopt, std::nullopt);
  }
}

void Request::CancelOnNetworkThread() {
  if (request_) {
    request_->CancelWithError(net::ERR_ABORTED);
  }
  Complete(MN_ERROR_CANCELED, net::ERR_ABORTED);
}

void Request::OnReceivedRedirect(net::URLRequest *request,
                                 const net::RedirectInfo &redirect_info,
                                 bool *defer_redirect) {
  std::string headers;
  if (net::HttpResponseHeaders *response_headers =
          request->response_headers()) {
    headers = response_headers->raw_headers();
    std::replace(headers.begin(), headers.end(), '\0', '\n');
  }

  if (redirect_mode_ != MN_REDIRECT_FOLLOW) {
    *defer_redirect = true;
    redirect_deferred_.store(true);
  }

  // A cross-origin hop must not carry the caller's credentials to the new
  // host. Upstream this lives one layer above //net, in
  // services/network/url_loader.cc:1025, which passes the header name to
  // FollowDeferredRedirect(); //net itself never strips it. The Core drives
  // URLRequest directly, so it has to do the same removal here, while
  // is_redirecting_ is set -- the only window URLRequest allows
  // (net/url_request/url_request.cc:259).
  if (strip_auth_on_cross_origin_redirect &&
      redirect_info.new_url.DeprecatedGetOriginAsURL() !=
          request->original_url().DeprecatedGetOriginAsURL()) {
    request->RemoveRequestHeaderByName(net::HttpRequestHeaders::kAuthorization);
  }

  // The parsed form travels with the raw block for the same reason on_response
  // carries both: every binding re-split the raw bytes otherwise, which is one
  // implementation of the header grammar per language.
  std::deque<std::string> header_storage;
  if (net::HttpResponseHeaders *response_headers =
          request->response_headers()) {
    size_t iterator = 0;
    std::string name;
    std::string value;
    while (response_headers->EnumerateHeaderLines(&iterator, &name, &value)) {
      header_storage.push_back(std::move(name));
      header_storage.push_back(std::move(value));
    }
  }

  if (callbacks_.on_redirect) {
    auto callback = callbacks_.on_redirect;
    void *user_data = callbacks_.user_data;
    callback_runner_->PostTask(
        FROM_HERE, base::BindOnce(
                       [](mn_request_redirect_fn callback, void *user_data,
                          Request *self, int status_code,
                          std::deque<std::string> header_storage,
                          std::string headers, std::string new_url,
                          std::string new_method,
                          mn_request_t *public_handle) {
                         // Built here, not earlier: header_storage has its
                         // final address by now, so moving it into this task
                         // cannot leave the pointers dangling.
                         std::vector<mn_header_t> header_fields;
                         header_fields.reserve(header_storage.size() / 2);
                         for (size_t i = 0; i + 1 < header_storage.size();
                              i += 2) {
                           header_fields.push_back(mn_header_t{
                               header_storage[i].data(),
                               header_storage[i].size(),
                               header_storage[i + 1].data(),
                               header_storage[i + 1].size()});
                         }
                         InvokeRedirectCallback(
                             callback, user_data, public_handle,
                             status_code, header_fields.data(),
                             header_fields.size(), headers.data(),
                             headers.size(), new_url.data(), new_url.size(),
                             new_method.data(), new_method.size());
                         self->NoteBatchWakeup();
                       },
                       callback, user_data, base::RetainedRef(this),
                       redirect_info.status_code, std::move(header_storage),
                       std::move(headers), redirect_info.new_url.spec(),
                       redirect_info.new_method, public_handle_));
  }

  if (redirect_mode_ == MN_REDIRECT_ERROR) {
    engine_->task_runner()->PostTask(
        FROM_HERE, base::BindOnce(&Request::Complete, base::RetainedRef(this),
                                  MN_ERROR_REDIRECT, net::ERR_ABORTED));
  }
}

void Request::OnResponseStarted(net::URLRequest *request, int net_error) {
  if (net_error != net::OK) {
    Complete(net_error == net::ERR_ABORTED ? MN_ERROR_CANCELED
                                           : MapNetError(net_error),
             net_error);
    return;
  }

  // Capture what the v9 getters report, before anything can reset request_.
  // connection_info's default is kUNKNOWN, which is a real answer: Chromium
  // reports it when it genuinely does not know (a cache hit, for example), and
  // calling that HTTP/1.1 would be the misreport these getters exist to end.
  //
  // 0.9/1.0/1.1 keep their own values because coarsening folds them into one;
  // everything above HTTP/1.1 goes through HttpConnectionInfoToCoarse so draft
  // HTTP/2 and every QUIC version are classified without a switch here.
  const net::HttpConnectionInfo connection_info =
      request->response_info().connection_info;
  switch (connection_info) {
  case net::HttpConnectionInfo::kHTTP0_9:
    negotiated_protocol_.store(MN_HTTP_VERSION_0_9);
    break;
  case net::HttpConnectionInfo::kHTTP1_0:
    negotiated_protocol_.store(MN_HTTP_VERSION_1_0);
    break;
  case net::HttpConnectionInfo::kHTTP1_1:
    negotiated_protocol_.store(MN_HTTP_VERSION_1_1);
    break;
  default:
    switch (net::HttpConnectionInfoToCoarse(connection_info)) {
    case net::HttpConnectionInfoCoarse::kHTTP1:
      negotiated_protocol_.store(MN_HTTP_VERSION_1_1);
      break;
    case net::HttpConnectionInfoCoarse::kHTTP2:
      negotiated_protocol_.store(MN_HTTP_VERSION_2);
      break;
    case net::HttpConnectionInfoCoarse::kQUIC:
      negotiated_protocol_.store(MN_HTTP_VERSION_3);
      break;
    case net::HttpConnectionInfoCoarse::kOTHER:
      negotiated_protocol_.store(MN_HTTP_VERSION_UNKNOWN);
      break;
    }
    break;
  }
  // MN_ECH_FAILED is unreachable by construction: SSLInfo carries one boolean,
  // false both for "tried and rejected" and for "never tried". The two values
  // here are the whole reachable range.
  ech_status_.store(request->response_info().ssl_info.encrypted_client_hello
                        ? MN_ECH_SUCCESS
                        : MN_ECH_NOT_ATTEMPTED);
  response_started_.store(true);

  // Pre-size from the declared length so a large body starts with the large
  // buffer instead of paying one 32 KiB allocation first. Unknown length
  // (chunked) is decided later, by the first full read in OnReadCompleted.
  if (net::HttpResponseHeaders *for_size = request->response_headers()) {
    const std::optional<base::ByteSize> length = for_size->GetContentLength();
    if (length.has_value() && length->InBytes() >= kLargeBodyBytes) {
      read_buffer_size_ = kLargeReadBufferSize;
    }
  }
  int status_code = request->GetResponseCode();
  std::string headers;
  std::string reason_phrase;
  // The names and values the mn_header_t array points at. They cannot live in
  // the loop's `name`/`value`: EnumerateHeaderLines overwrites those on every
  // iteration, so the array would point at one recycled buffer. Each string is
  // owned here and the pointers are filled in after the loop, when the deque
  // can no longer reallocate them out from under the array.
  std::deque<std::string> header_storage;
  if (net::HttpResponseHeaders *response_headers =
          request->response_headers()) {
    headers = response_headers->raw_headers();
    std::replace(headers.begin(), headers.end(), '\0', '\n');

    // Split here, once, for every binding. The fields keep arrival order and
    // duplicates, because Set-Cookie depends on both.
    size_t iter = 0;
    std::string name;
    std::string value;
    while (response_headers->EnumerateHeaderLines(&iter, &name, &value)) {
      // Move, do not copy: EnumerateHeaderLines assigns into both strings on the
      // next iteration, so the moved-from ones are immediately reusable. The
      // redirect path below (OnReceivedRedirect) has always done this; this loop
      // copied each field a second time for no reason.
      header_storage.push_back(std::move(name));
      header_storage.push_back(std::move(value));
    }
    // The array itself is built inside the callback task, from storage that has
    // already reached its final address. Filling it here would mean carrying
    // pointers across a std::move, and a moved-from deque gives no guarantee
    // that its elements stayed put -- measured: the array pointed at freed
    // strings and the binding read a length of 3 PB.

    // The reason phrase is part of the status line and not otherwise on the
    // ABI. Extract it here so no binding has to re-derive it from the line.
    const std::string status_line = response_headers->GetStatusLine();
    const size_t first_space = status_line.find(' ');
    if (first_space != std::string::npos) {
      const size_t second_space = status_line.find(' ', first_space + 1);
      if (second_space != std::string::npos &&
          second_space > first_space + 1) {
        reason_phrase = status_line.substr(second_space + 1);
      }
    }
  }
  if (callbacks_.on_response) {
    auto callback = callbacks_.on_response;
    void *user_data = callbacks_.user_data;
    // Copied into the task because the callback runs later on the callback
    // runner; the vector's storage must outlive the borrow the callback takes.
    callback_runner_->PostTask(
        FROM_HERE,
        base::BindOnce(
            [](mn_request_response_fn callback, void *user_data, Request *self,
               int status_code, std::string reason_phrase,
               std::deque<std::string> header_storage, std::string headers) {
              // Built here, not earlier: header_storage has reached its final
              // address by the time this task runs, so the pointers cannot be
              // invalidated by the move that brought it here.
              std::vector<mn_header_t> header_fields;
              header_fields.reserve(header_storage.size() / 2);
              for (size_t i = 0; i + 1 < header_storage.size(); i += 2) {
                header_fields.push_back(
                    mn_header_t{header_storage[i].data(),
                                header_storage[i].size(),
                                header_storage[i + 1].data(),
                                header_storage[i + 1].size()});
              }
              InvokeResponseCallback(callback, user_data, self->public_handle_,
                                     status_code, reason_phrase.data(),
                                     reason_phrase.size(), header_fields.data(),
                                     header_fields.size(), headers.data(),
                                     headers.size());
              self->NoteBatchWakeup();
              self->PostReadMore();
            },
            callback, user_data, base::RetainedRef(this), status_code,
            std::move(reason_phrase), std::move(header_storage),
            std::move(headers)));
  } else {
    ReadMore();
  }
}

void Request::ReadMore() {
  if (completed_.load() || !request_) {
    return;
  }
  if (buffer_held_paused_) {
    // A pause is in effect: starting a read now would deliver a chunk the
    // consumer has not asked for. resume_read clears the flag and posts this
    // function again.
    return;
  }
  // The allocation must match the length passed to Read exactly. It did not
  // have to be stated before this change, because both were the same constant;
  // once the size can grow mid-response, a buffer left over from the small size
  // would turn a 128 KiB Read into a 96 KiB heap overflow. Measured: the
  // multi-chunk streaming test hung instead of failing, because the corrupted
  // heap was the request's own queue. Replacing the buffer here is safe even
  // though the paused path holds one: this early return above runs before the
  // allocation, so a paused request keeps whatever it holds until resume.
  if (!read_buffer_ || read_buffer_->size() != read_buffer_size_) {
    read_buffer_ =
        base::MakeRefCounted<net::IOBufferWithSize>(read_buffer_size_);
  }
  int result = request_->Read(read_buffer_.get(), read_buffer_->size());
  if (result != net::ERR_IO_PENDING) {
    OnReadCompleted(request_.get(), result);
  }
}

void Request::OnReadCompleted(net::URLRequest *request, int bytes_read) {
  if (bytes_read < 0) {
    Complete(bytes_read == net::ERR_ABORTED ? MN_ERROR_CANCELED
                                            : MapNetError(bytes_read),
             bytes_read);
    return;
  }
  if (bytes_read == 0) {
    Complete(MN_OK, net::OK);
    return;
  }

  // A read that filled the buffer exactly means the body is at least that
  // long, so the next allocation asks for the large size. A response that fits
  // in one chunk never reaches this, which is what keeps the common case at
  // its old allocation size.
  if (read_buffer_size_ < kLargeReadBufferSize &&
      bytes_read == read_buffer_size_) {
    read_buffer_size_ = kLargeReadBufferSize;
  }
  if (callbacks_.on_body) {
    auto callback = callbacks_.on_body;
    void *user_data = callbacks_.user_data;
    // The buffer is lent to the callback and returned afterwards, not moved
    // out. Moving it out forced ReadMore to allocate a fresh 32 KiB
    // IOBufferWithSize for every chunk; measured on a 64 MiB stream, 1642 exact
    // 32 KiB allocations where 512 would do, at one allocation and one 32 KiB
    // zero-fill every ~43 KiB. Lending costs nothing because the pointer is
    // only valid for the duration of the call (the ABI says so), and every
    // binding copies inside the callback anyway.
    //
    // The buffer cannot simply stay in read_buffer_: the callback runs on
    // callback_runner_ while ReadMore runs on the network thread, so reusing it
    // there would let the next Read overwrite memory the callback is still
    // reading. It is handed back on the network thread instead, by the same
    // post that used to be a bare PostReadMore -- so this costs no extra task,
    // and it is the post that makes the reuse safe.
    scoped_refptr<net::IOBufferWithSize> buffer = read_buffer_;
    callback_runner_->PostTask(
        FROM_HERE,
        base::BindOnce(
            [](mn_request_body_fn callback, void *user_data, Request *self,
               scoped_refptr<net::IOBufferWithSize> buffer, int bytes_read) {
              const uint8_t *data =
                  reinterpret_cast<const uint8_t *>(buffer->data());
              const mn_read_disposition_t disposition = InvokeBodyCallback(
                  callback, user_data, self->public_handle_, data,
                  static_cast<size_t>(bytes_read));
              self->NoteBatchWakeup();
              if (disposition == MN_READ_TAKE_BUFFER) {
                // The caller keeps this buffer until it releases it. Handing
                // the same allocation to the next Read would let a later read
                // overwrite bytes the caller still owns, so the request drops
                // its reference here and ReadMore allocates a fresh one.
                self->engine_->task_runner()->PostTask(
                    FROM_HERE,
                    base::BindOnce(
                        [](Request *self,
                           scoped_refptr<net::IOBufferWithSize> held,
                           const uint8_t *data) {
                          {
                            base::AutoLock guard(self->taken_buffers_lock_);
                            self->taken_buffers_[data] = std::move(held);
                          }
                          self->read_buffer_ = nullptr;
                          self->ReadMore();
                        },
                        base::RetainedRef(self), std::move(buffer), data));
                return;
              }
              self->PostReturnBuffer(std::move(buffer), disposition);
            },
            callback, user_data, base::RetainedRef(this), std::move(buffer),
            bytes_read));
  } else {
    ReadMore();
  }
}

void Request::PostReturnBuffer(scoped_refptr<net::IOBufferWithSize> buffer,
                              mn_read_disposition_t disposition) {
  engine_->task_runner()->PostTask(
      FROM_HERE, base::BindOnce(&Request::ReturnBufferAndContinue,
                                base::RetainedRef(this), std::move(buffer),
                                disposition));
}

void Request::ReturnBufferAndContinue(
    scoped_refptr<net::IOBufferWithSize> buffer,
    mn_read_disposition_t disposition) {
  // On the network thread: the callback that was reading this memory has
  // returned, so refilling it cannot race with anything.
  if (!read_buffer_ && buffer->size() == read_buffer_size_) {
    read_buffer_ = std::move(buffer);
  }
  // Otherwise this buffer is the old size: drop it (it is refcounted, so the
  // allocation goes away here) and let ReadMore allocate the size the body has
  // now earned. Dropping it while paused is harmless, the read is not running.
  if (disposition == MN_READ_PAUSE) {
    PauseRead();
    return;
  }
  ReadMore();
}

void Request::PostReadMore() {
  engine_->task_runner()->PostTask(
      FROM_HERE, base::BindOnce(&Request::ReadMore, base::RetainedRef(this)));
}

void Request::PauseRead() {
  int expected = kReadReading;
  if (read_state_.compare_exchange_strong(expected, kReadPaused)) {
    // The buffer that was just consumed came back with the pause, so it is
    // still owned here; keep it for the read that resume will start.
    buffer_held_paused_ = true;
    return;
  }
  // ResumeRead already ran, so the pause would strand the request. Take the
  // pending resume and keep reading.
  read_state_.store(kReadReading);
  PostReadMore();
}

mn_result_t Request::NegotiatedProtocol(
    mn_http_version_t *out_version) const {
  if (!response_started_.load()) {
    return MN_ERROR_INVALID_STATE;
  }
  *out_version =
      static_cast<mn_http_version_t>(negotiated_protocol_.load());
  return MN_OK;
}

mn_result_t Request::EchStatus(mn_ech_status_t *out_status) const {
  if (!response_started_.load()) {
    return MN_ERROR_INVALID_STATE;
  }
  *out_status = static_cast<mn_ech_status_t>(ech_status_.load());
  return MN_OK;
}

mn_result_t Request::ReleaseBuffer(const uint8_t *data) {
  if (!data) {
    return MN_ERROR_INVALID_ARGUMENT;
  }
  scoped_refptr<net::IOBufferWithSize> released;
  {
    base::AutoLock guard(taken_buffers_lock_);
    auto found = taken_buffers_.find(data);
    if (found == taken_buffers_.end()) {
      // Either a double release or a pointer this request never handed out.
      // Both are caller bugs, and returning OK would hide the second.
      return MN_ERROR_INVALID_STATE;
    }
    released = std::move(found->second);
    taken_buffers_.erase(found);
  }
  return MN_OK;
}

mn_result_t Request::ResumeRead() {
  int expected = kReadPaused;
  if (read_state_.compare_exchange_strong(expected, kReadReading)) {
    buffer_held_paused_ = false;
    PostReadMore();
    return MN_OK;
  }
  // The pause has not landed yet. Record the resume so PauseRead consumes it;
  // one extra read is harmless, a lost resume is not. ReadMore is a no-op once
  // the request has completed, so a late resume is safe.
  //
  // This has to be a compare-exchange, not a plain store. A store can overwrite
  // the kReadPaused that PauseRead just published, and PauseRead's own CAS
  // (from kReadReading) then fails, takes its fallback branch and consumes a
  // resume that was meant for a read which never happened.
  int observed = kReadReading;
  while (!read_state_.compare_exchange_weak(observed, kReadResumeRequested)) {
    if (observed == kReadResumeRequested) {
      break;  // Already recorded; the pause will consume it.
    }
    if (observed == kReadPaused) {
      // The pause landed between the CAS above and this load, so retry the
      // primary transition rather than recording a resume for it.
      int retry = kReadPaused;
      if (read_state_.compare_exchange_weak(retry, kReadReading)) {
        PostReadMore();
        return MN_OK;
      }
    }
    observed = kReadReading;
  }
  return MN_OK;
}

void Request::Complete(mn_result_t result, int net_error) {
  bool expected = false;
  if (!completed_.compare_exchange_strong(expected, true)) {
    return;
  }
  timeout_timer_.Stop();
  upload_writer_.reset();
  request_.reset();

  auto callback = callbacks_.on_complete;
  void *user_data = callbacks_.user_data;
  scoped_refptr<Request> keep_alive = std::move(keep_alive_);
  callback_runner_->PostTask(
      FROM_HERE, base::BindOnce(
                     [](mn_request_complete_fn callback, void *user_data,
                        Request *self, mn_result_t result, int net_error,
                        scoped_refptr<Request> keep_alive) {
                       if (callback) {
                         InvokeCompleteCallback(callback, user_data,
                                                self->public_handle_, result,
                                                net_error);
                       }
                       self->NoteBatchWakeup();
                       mn_request_release(self->public_handle_);
                     },
                     callback, user_data, base::RetainedRef(this), result,
                     net_error, std::move(keep_alive)));
}

} // namespace minicronet
