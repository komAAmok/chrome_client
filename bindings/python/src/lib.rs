//! Native primitives for the requests/curl_cffi-shaped Python facade.
//!
//! The Core owns all network work.  This module owns only handle lifetime,
//! configuration translation, and the asyncio notification bridge.
//!
//! Lifetime rule that matters most here: the asyncio bridge installs a Core
//! event callback that holds strong references to the event loop and to the
//! Python `notify` callable, and `notify` in turn holds this `PyRequest`.  That
//! cycle passes through Rust, so Python's garbage collector cannot break it.
//! Every terminal transition therefore clears the callback (see
//! `PyRequest::finish`), which is what keeps completed async requests from
//! leaking.

use std::collections::HashMap;
use std::sync::{
    atomic::{AtomicBool, AtomicUsize, Ordering},
    Arc, Mutex,
};
use std::time::{Duration, Instant};

use minicronet::{
    CacheMode, CloseInfo, Cookie, CookieSameSite, EchStatus, Engine, EngineConfig, Header,
    HeaderPolicy, HeaderScope, HttpCacheMode, HttpVersion, MessageType, Platform, ProtocolMode,
    Redirect, RedirectMode, RequestConfig, RequestContext, RequestPriority, ResponseFuture,
    ResponseStream, TlsVerifyMode, Upload, WebSocketConfig, WebSocketEvent, WebSocketEvents,
};
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyBytes;

fn native_error(error: impl std::fmt::Display) -> PyErr {
    PyRuntimeError::new_err(error.to_string())
}

type PyEvent = (
    &'static str,
    i32,
    Vec<u8>,
    Py<PyBytes>,
    Option<String>,
    Vec<(String, String)>,
);
// ABI 18-adjacent: the fifth element is the frame FIN bit. The Core has always
// reported it (mn_websocket_message_fn takes `final`) and the Rust layer has
// always stored it (WebSocketEvent::Message::final_fragment), but the mapping
// below dropped it -- so a caller could not tell a complete message from the
// first fragment of one. Measured before this change: a text frame with FIN=0
// followed by a continuation with FIN=1 produced recv() == b"Hel" and
// recv_fragment() returning ("Hel", "text") then ("lo", "binary"): the second
// half was both lost by recv() and mislabelled by recv_fragment().
//
// Appended rather than inserted: every unpack in the facade reads positionally,
// so `kind, data, code, error = event` stays valid where fragmentation does
// not matter.
type PyWebSocketEvent = (&'static str, Vec<u8>, Option<u16>, Option<String>, bool);
// ABI 12 appends the parsed fields so a hop no longer needs the raw block
// split again in Python.
type PyRedirect = (i32, Vec<u8>, String, String, Vec<(String, String)>);
/// `(redirect, head)` with exactly one side set, or both `None` on timeout.
type PyManualWait = (Option<PyRedirect>, Option<PyResponse>);

fn redirect_tuple(redirect: Redirect) -> PyRedirect {
    (
        redirect.status_code,
        redirect.headers,
        redirect.new_url,
        redirect.new_method,
        redirect
            .fields
            .into_iter()
            .map(|header| (header.name, header.value))
            .collect(),
    )
}

fn duration(seconds: Option<f64>) -> PyResult<Option<Duration>> {
    seconds
        .map(|value| {
            if value.is_sign_negative() || !value.is_finite() {
                return Err(native_error("timeout must be a finite non-negative number"));
            }
            // `Duration::from_secs_f64` panics above u64::MAX seconds
            // (~5.8e11 years). A huge-but-finite float therefore aborted the
            // process through a PanicException, which derives from
            // BaseException and so slips past every `except Exception`.
            // Rejecting it here keeps the failure a normal Python error.
            Duration::try_from_secs_f64(value)
                .map_err(|_| native_error("timeout must be a finite non-negative number"))
        })
        .transpose()
}

fn cache_mode(name: Option<&str>) -> PyResult<CacheMode> {
    Ok(match name.unwrap_or("default") {
        "default" => CacheMode::Default,
        "validate" => CacheMode::Validate,
        "bypass" => CacheMode::Bypass,
        "no_store" => CacheMode::NoStore,
        "force" => CacheMode::Force,
        "only_if_cached" => CacheMode::OnlyIfCached,
        other => return Err(native_error(format!("unknown cache mode {other:?}"))),
    })
}

fn header_policy_mode(name: Option<&str>) -> PyResult<HeaderPolicy> {
    match name {
        None | Some("reject") => Ok(HeaderPolicy::Reject),
        Some("drop") => Ok(HeaderPolicy::Drop),
        Some(other) => Err(PyValueError::new_err(format!(
            "header policy must be 'reject' or 'drop', not {other:?}"
        ))),
    }
}

fn request_priority(name: Option<&str>) -> PyResult<RequestPriority> {
    Ok(match name.unwrap_or("default") {
        "default" => RequestPriority::Default,
        "highest" => RequestPriority::Highest,
        "medium" => RequestPriority::Medium,
        "low" => RequestPriority::Low,
        "lowest" => RequestPriority::Lowest,
        "idle" => RequestPriority::Idle,
        other => return Err(native_error(format!("unknown priority {other:?}"))),
    })
}

fn redirect_mode(name: Option<&str>) -> PyResult<RedirectMode> {
    Ok(match name.unwrap_or("follow") {
        "follow" => RedirectMode::Follow,
        "manual" => RedirectMode::Manual,
        "error" => RedirectMode::Error,
        other => return Err(native_error(format!("unknown redirect mode {other:?}"))),
    })
}

/// Parses the platform identity name.
///
/// The three values that are not "auto" exist so a caller can present one
/// consistent platform across User-Agent and client hints; an unknown name is
/// an error rather than a silent fallback to "auto", because a silent fallback
/// is exactly how the UA and the hints end up disagreeing.
/// One cookie, flattened for Python.
///
/// `(name, value, domain, path, expiry_unix_seconds, has_expiry, secure,
/// http_only, same_site)`.
type PyCookie = (
    String,
    String,
    String,
    String,
    i64,
    bool,
    bool,
    bool,
    &'static str,
);

/// Maps the Core's cookie view onto the tuple the facade reads.
///
/// A tuple rather than a dict because the field order is fixed by the ABI and
/// the facade unpacks it once; a dict would let a rename pass silently.
fn cookie_tuple(
    cookie: Cookie,
) -> (
    String,
    String,
    String,
    String,
    i64,
    bool,
    bool,
    bool,
    &'static str,
) {
    (
        cookie.name,
        cookie.value,
        cookie.domain,
        cookie.path,
        cookie.expiry_unix_seconds,
        cookie.has_expiry,
        cookie.secure,
        cookie.http_only,
        cookie_same_site_name(cookie.same_site),
    )
}

/// Maps the negotiated protocol onto the string the facade reports.
///
/// The facade's vocabulary is the one `curl_cffi` uses, so a caller comparing
/// against that library's values needs no translation. `None` for `Unknown`:
/// the ABI documents that value as "Chromium does not know", and inventing
/// HTTP/1.1 there is exactly the misreport v9 removed.
/// Maps the Core's ECH result onto the string the facade reports.
///
/// Same vocabulary as the Core response metadata.
fn ech_status_name(value: EchStatus) -> Option<&'static str> {
    Some(match value {
        EchStatus::Success => "success",
        EchStatus::Rejected => "rejected",
        EchStatus::NotAttempted => "not_attempted",
    })
}

fn http_version_name(value: HttpVersion) -> Option<&'static str> {
    match value {
        HttpVersion::Http09 => Some("HTTP/0.9"),
        HttpVersion::Http10 => Some("HTTP/1.0"),
        HttpVersion::Http11 => Some("HTTP/1.1"),
        HttpVersion::Http2 => Some("HTTP/2"),
        HttpVersion::Http3 => Some("HTTP/3"),
        HttpVersion::Unknown => None,
    }
}

fn cookie_same_site_name(value: CookieSameSite) -> &'static str {
    match value {
        CookieSameSite::NoRestriction => "none",
        CookieSameSite::Lax => "lax",
        CookieSameSite::Strict => "strict",
        CookieSameSite::Unspecified => "",
    }
}

fn cookie_same_site(name: &str) -> PyResult<CookieSameSite> {
    // Matched case-insensitively: the value reaches here from a caller-built
    // jar, and `http.cookiejar` keeps the spelling the server used while
    // browsers emit "None"/"Lax"/"Strict" capitalized. The lowercase-only
    // match rejected every one of those, so a single `Set-Cookie: ...
    // SameSite=None` made the whole response raise ValueError. Measured before
    // the fix: `Session().get(url)` on a server sending SameSite=None failed
    // with 'unknown SameSite value "None"'.
    match name.to_ascii_lowercase().as_str() {
        "" | "unspecified" => Ok(CookieSameSite::Unspecified),
        "none" | "no_restriction" => Ok(CookieSameSite::NoRestriction),
        "lax" => Ok(CookieSameSite::Lax),
        "strict" => Ok(CookieSameSite::Strict),
        other => Err(PyValueError::new_err(format!(
            "unknown SameSite value {other:?}; expected none, lax, strict or empty"
        ))),
    }
}

fn platform_mode(name: &str) -> PyResult<Platform> {
    match name {
        "auto" => Ok(Platform::Auto),
        "windows" => Ok(Platform::Windows),
        "macos" => Ok(Platform::Macos),
        "linux" => Ok(Platform::Linux),
        _ => Err(PyValueError::new_err(
            "unknown platform; expected one of auto, windows, macos, linux",
        )),
    }
}

fn protocol_mode(name: Option<&str>) -> PyResult<ProtocolMode> {
    Ok(match name {
        None | Some("native") | Some("auto") => ProtocolMode::Native,
        Some("v1") | Some("http/1.1") | Some("h1") => ProtocolMode::ForceH1,
        Some("v2") | Some("http/2") | Some("h2") => ProtocolMode::ForceH2,
        Some("v3") | Some("http/3") | Some("h3") => ProtocolMode::ForceH3,
        Some(other) => return Err(native_error(format!("unknown http version {other:?}"))),
    })
}

#[pyclass]
struct PyResponse {
    #[pyo3(get)]
    status_code: i32,
    headers: Vec<u8>,
    /// The reason phrase the Core extracted from the status line.
    #[pyo3(get)]
    reason_phrase: String,
    /// Parsed header fields as (name, value) pairs, duplicates preserved.
    #[pyo3(get)]
    header_fields: Vec<(String, String)>,
    /// The negotiated protocol, as the Core reported it.
    ///
    /// `None` means Chromium itself does not know (a cache hit), which the
    /// facade reports as `None` rather than guessing HTTP/1.1.
    #[pyo3(get)]
    http_version: Option<&'static str>,
    /// Whether Encrypted ClientHello was used, as the Core reported it.
    ///
    /// The synchronous facade reads this from the native Response object; the
    /// async path carries the same value with its response event.
    #[pyo3(get)]
    ech_status: Option<&'static str>,
}

#[pymethods]
impl PyResponse {
    #[getter]
    fn headers<'py>(&self, py: Python<'py>) -> Bound<'py, PyBytes> {
        PyBytes::new(py, &self.headers)
    }
}

/// Splits a completed response into the Python-facing head and the body stream.
///
/// Both entry points need this: `start_stream` keeps the stream for the facade
/// to drain, `start_and_read` drains it inside the same detached section.
/// Three call sites built this mapping by hand before; one helper keeps them
/// identical.
fn response_parts(response: minicronet::Response) -> (PyResponse, ResponseStream) {
    (
        PyResponse {
            status_code: response.status_code,
            headers: response.headers,
            reason_phrase: response.reason_phrase,
            header_fields: response
                .header_fields
                .into_iter()
                .map(|field| (field.name, field.value))
                .collect(),
            http_version: http_version_name(response.http_version),
            ech_status: ech_status_name(response.ech_status),
        },
        response.body,
    )
}

/// ABI 16 batch wakeup state shared by one engine's requests.
///
/// The Core reports the tokens of the requests whose callback output is ready.
/// Entries are added by `install_event_bridge` and removed by `finish`; pending
/// notifications are coalesced behind one loop callback, so a burst of Core
/// reports pays at most one `call_soon_threadsafe` while the loop is draining.
#[derive(Default)]
struct BatchRegistry {
    next_token: AtomicUsize,
    entries: Mutex<HashMap<usize, BatchEntry>>,
    target: Mutex<BatchTarget>,
    pending: Mutex<Vec<Py<PyAny>>>,
    scheduled: AtomicBool,
}

#[derive(Default)]
struct BatchTarget {
    event_loop: Option<Py<PyAny>>,
    wakeup: Option<Py<PyAny>>,
}

struct BatchEntry {
    notify: Py<PyAny>,
    /// Coalesces later Core batches until poll_events begins draining this
    /// request, matching the direct per-request bridge's single-flight gate.
    scheduled: Arc<AtomicBool>,
}

fn claim_wakeup(scheduled: &AtomicBool) -> bool {
    !scheduled.swap(true, Ordering::AcqRel)
}

impl BatchEntry {
    fn claim_notification(&self) -> bool {
        claim_wakeup(&self.scheduled)
    }
}

impl BatchRegistry {
    fn is_active(&self) -> bool {
        self.target
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .wakeup
            .is_some()
    }

    fn take_token(&self) -> usize {
        // Zero is the ABI's "not batched" value, so the counter skips it.
        loop {
            let token = self
                .next_token
                .fetch_add(1, Ordering::Relaxed)
                .wrapping_add(1);
            if token != 0 {
                return token;
            }
        }
    }

    fn remove(&self, token: usize) {
        if token == 0 {
            return;
        }
        self.entries
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .remove(&token);
    }
}

/// One loop callback shared by every batch delivered to an engine.
///
/// Core wakeups can arrive faster than the asyncio loop drains them. Keeping a
/// single pending list and one scheduled flag lets later Core batches append to
/// the callback that is already in the loop's self-pipe instead of paying a
/// second ``call_soon_threadsafe`` for each batch.
#[pyclass]
struct BatchWakeup {
    registry: std::sync::Weak<BatchRegistry>,
}

#[pymethods]
impl BatchWakeup {
    fn __call__(&self, py: Python<'_>) -> PyResult<()> {
        let Some(registry) = self.registry.upgrade() else {
            return Ok(());
        };
        let pending = {
            let mut pending = registry
                .pending
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            std::mem::take(&mut *pending)
        };
        registry.scheduled.store(false, Ordering::Release);
        let mut first_error = None;
        for notify in pending {
            if let Err(error) = notify.call0(py) {
                // Every entry has claimed its notification already. Returning
                // early would drop the remaining callbacks with their flags
                // still set, so unrelated requests could never be woken again.
                first_error.get_or_insert(error);
            }
        }
        first_error.map_or(Ok(()), Err)
    }
}

#[pyclass]
struct PyRequest {
    inner: minicronet::Request,
    response_future: Mutex<Option<ResponseFuture>>,
    body_stream: Mutex<Option<ResponseStream>>,
    response_metadata: std::sync::OnceLock<(Option<&'static str>, Option<&'static str>)>,
    notify_scheduled: Arc<AtomicBool>,
    done: AtomicBool,
    /// ABI 16: the engine's batch table, shared so one report can wake the loop
    /// once for many requests, and this request's key into it.
    batch: Arc<BatchRegistry>,
    batch_token: AtomicUsize,
}

impl PyRequest {
    /// Releases everything a terminal event makes unreachable.  Clearing the
    /// Core event callback drops the captured event loop and `notify` callable,
    /// which is the only way to break the Rust-spanning reference cycle the
    /// asyncio bridge creates.
    fn finish(&self) {
        self.inner.clear_event_callback();
        let token = self.batch_token.swap(0, Ordering::AcqRel);
        if token != 0 {
            let _ = self.inner.set_wakeup_token(std::ptr::null_mut());
            self.batch.remove(token);
        }
        self.response_future
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .take();
    }
}

impl Drop for PyRequest {
    // Releases what a request that never reached a terminal event still holds.
    //
    // finish() used to be the table's only deletion point, and it runs when the
    // loop drains a done or error event. A request dropped before that -- a
    // cancelled task, an abandoned gather, any exception between attach_async
    // and the terminal event -- left its entry in BatchRegistry::entries for the
    // life of the engine, and that entry is a strong reference to the caller's
    // notify callable. Measured: 50 requests created and dropped retained 50
    // notify objects, and nothing could ever free them.
    //
    // finish() is idempotent by construction: it swaps the token to zero before
    // removing anything, so the normal path that already called it removes
    // nothing a second time and clears no callback twice.
    fn drop(&mut self) {
        self.finish();
    }
}

#[pyclass]
struct PyWebSocket {
    inner: minicronet::WebSocket,
    events: Mutex<Option<WebSocketEvents>>,
    notify_scheduled: Arc<AtomicBool>,
}

fn websocket_event(event: WebSocketEvent) -> PyWebSocketEvent {
    match event {
        WebSocketEvent::Open { protocol, .. } => ("open", protocol.into_bytes(), None, None, true),
        WebSocketEvent::Message {
            message_type,
            final_fragment,
            data,
        } => {
            // The Core resolves a continuation onto the message it continues
            // (core/source/websocket.cc, OnMessage): Chromium rewrites the
            // opcode only for the first frame of a fragmented message
            // (net/websockets/websocket_channel.cc:834-841), so every later
            // frame would otherwise arrive as CONTINUATION and each binding
            // would have to guess. Guessing is what shipped: this crate called
            // the tail of a text message "binary" and the cp36 crate called the
            // tail of a binary message "text". The Continuation arm is now
            // unreachable for traffic from this Core and exists only because
            // the ABI enum still holds the value.
            let kind = match message_type {
                MessageType::Binary => "binary",
                MessageType::Text | MessageType::Continuation => "text",
            };
            (kind, data, None, None, final_fragment)
        }
        WebSocketEvent::Closing => ("closing", Vec::new(), None, None, true),
        WebSocketEvent::Closed(CloseInfo { code, reason, .. }) => {
            ("closed", Vec::new(), Some(code), Some(reason), true)
        }
        WebSocketEvent::Failure(failure) => {
            ("error", Vec::new(), None, Some(failure.to_string()), true)
        }
    }
}

#[pymethods]
impl PyWebSocket {
    fn connect(&self) -> PyResult<()> {
        let events = self.inner.start().map_err(native_error)?;
        *self
            .events
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner) = Some(events);
        Ok(())
    }

    fn send_text(&self, text: &str) -> PyResult<()> {
        self.inner.send_text(text).map_err(native_error)
    }

    fn send_bytes(&self, data: &[u8]) -> PyResult<()> {
        self.inner.send_binary(data).map_err(native_error)
    }

    fn recv(&self, py: Python<'_>) -> PyResult<Option<PyWebSocketEvent>> {
        self.recv_timeout(py, None)
    }

    fn recv_timeout(
        &self,
        py: Python<'_>,
        timeout: Option<f64>,
    ) -> PyResult<Option<PyWebSocketEvent>> {
        let timeout = duration(timeout)?;
        let event = py.detach(|| {
            let mut guard = self
                .events
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            let events = guard
                .as_mut()
                .ok_or_else(|| native_error("WebSocket is not connected"))?;
            match timeout {
                None => Ok(events.blocking_next()),
                Some(limit) => events
                    .blocking_next_timeout(limit)
                    .map_err(|err| match err {
                        minicronet::Error::Timeout => {
                            pyo3::exceptions::PyTimeoutError::new_err("WebSocket receive timed out")
                        }
                        other => native_error(other),
                    }),
            }
        })?;
        Ok(event.map(websocket_event))
    }

    fn close(&self, code: u16, reason: &str) -> PyResult<()> {
        self.inner.close(code, reason).map_err(native_error)?;
        self.inner.clear_event_callback();
        Ok(())
    }

    fn cancel(&self) -> PyResult<()> {
        let result = self.inner.cancel().map_err(native_error);
        self.inner.clear_event_callback();
        result
    }

    fn detach_callback(&self) {
        self.inner.clear_event_callback();
    }

    fn is_finished(&self) -> bool {
        self.inner.is_finished()
    }

    fn start_async(&self, py: Python<'_>, loop_: Py<PyAny>, notify: Py<PyAny>) -> PyResult<()> {
        let scheduled = Arc::clone(&self.notify_scheduled);
        let loop_ref = loop_.clone_ref(py);
        let notify_ref = notify.clone_ref(py);
        self.inner.set_event_callback(Arc::new(move || {
            if scheduled.swap(true, Ordering::AcqRel) {
                return;
            }
            Python::attach(|py| {
                if loop_ref
                    .call_method1(py, "call_soon_threadsafe", (notify_ref.clone_ref(py),))
                    .is_err()
                {
                    scheduled.store(false, Ordering::Release);
                }
            });
        }));
        self.connect()
    }

    /// Drains up to `limit` queued events in one call so a busy socket does not
    /// pay an event-loop round trip per frame.
    #[pyo3(signature = (limit=64))]
    fn poll_events(&self, limit: usize) -> PyResult<Vec<PyWebSocketEvent>> {
        self.notify_scheduled.store(false, Ordering::Release);
        let mut events = self
            .events
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let events = events
            .as_mut()
            .ok_or_else(|| native_error("WebSocket is not connected"))?;
        let mut drained = Vec::new();
        let mut terminal = false;
        while drained.len() < limit.max(1) {
            match events.try_next() {
                Some(event) => {
                    let event = websocket_event(event);
                    terminal = matches!(event.0, "closed" | "error");
                    drained.push(event);
                    if terminal {
                        break;
                    }
                }
                None => break,
            }
        }
        if terminal {
            self.inner.clear_event_callback();
        }
        Ok(drained)
    }
}

#[pymethods]
impl PyRequest {
    fn cancel(&self) -> PyResult<()> {
        let result = self.inner.cancel().map_err(native_error);
        // Free the queued body now rather than at collection time: a cancelled
        // request is never drained again, and its queue is up to the 1 MiB
        // ceiling in Core-owned buffers.  The `ResponseStream` stays in place so
        // a wakeup already scheduled on the loop reports end-of-body instead of
        // "request body stream is not started".
        self.inner.discard_body();
        self.finish();
        result
    }

    fn detach_callback(&self) {
        self.finish();
    }

    fn is_finished(&self) -> bool {
        self.inner.is_finished()
    }

    /// Feeds one chunk of a chunked upload.  Only valid when the request was
    /// created with `upload="chunked"`.
    fn upload_write(&self, py: Python<'_>, data: &[u8], final_chunk: bool) -> PyResult<()> {
        py.detach(|| {
            self.inner
                .upload_write(data, final_chunk)
                .map_err(native_error)
        })
    }

    fn upload_finish(&self, py: Python<'_>) -> PyResult<()> {
        py.detach(|| self.inner.upload_finish().map_err(native_error))
    }

    /// Returns the protocol and ECH metadata captured with the response event.
    fn response_metadata(&self) -> (Option<&'static str>, Option<&'static str>) {
        self.response_metadata
            .get()
            .copied()
            .unwrap_or((None, None))
    }
    /// The parsed header fields of the response head, duplicates preserved.
    fn header_fields(&self) -> Option<Vec<(String, String)>> {
        self.inner.response_head().map(|head| {
            head.header_fields
                .into_iter()
                .map(|field| (field.name, field.value))
                .collect()
        })
    }

    /// The reason phrase the Core extracted, if a response has started.
    fn reason_phrase(&self) -> Option<String> {
        self.inner.response_head().map(|head| head.reason_phrase)
    }

    /// Read-side queue measurements: (queued, peak, pauses, paused).
    ///
    /// The values are monotonic for peak/pauses, so a binding can read this
    /// after the body has drained and still report what the queue did.
    fn buffer_stats(&self) -> (usize, usize, u64, bool) {
        let stats = self.inner.buffer_stats();
        (
            stats.queued_bytes,
            stats.peak_bytes,
            stats.pause_count,
            stats.paused,
        )
    }

    fn follow_redirect(&self) -> PyResult<()> {
        self.inner.follow_redirect().map_err(native_error)
    }

    /// Drains redirect hops the Core has already reported.  The Core reports
    /// them in follow mode too, which is what lets the facade rebuild
    /// `Response.history` and the post-redirect URL without deferring hops.
    fn take_redirects(&self) -> Vec<PyRedirect> {
        let mut hops = Vec::new();
        while let Some(redirect) = self.inner.take_redirect() {
            hops.push(redirect_tuple(redirect));
        }
        hops
    }

    /// Blocks until the Core reports a deferred redirect or the response
    /// headers arrive, whichever happens first.
    ///
    /// `manual` redirect mode makes Chromium defer the hop and wait for
    /// `follow_redirect`, so waiting only on the response would hang.  Returns
    /// `(redirect, head)` with exactly one side set, or `(None, None)` on timeout.
    #[pyo3(signature = (timeout=None))]
    fn wait_manual(&self, py: Python<'_>, timeout: Option<f64>) -> PyResult<PyManualWait> {
        let total = duration(timeout)?.unwrap_or(Duration::from_secs(86_400));
        // `Instant + Duration` panics once the sum leaves the range the clock
        // can represent, and a PanicException derives from BaseException, so it
        // slips past every `except Exception` and kills the caller. `checked_add`
        // keeps an unrepresentable deadline an ordinary Python error.
        let deadline = Instant::now()
            .checked_add(total)
            .ok_or_else(|| native_error("timeout is too large for the system clock"))?;
        py.detach(|| {
            loop {
                if let Some(hop) = self.inner.take_redirect() {
                    return Ok((Some(redirect_tuple(hop)), None));
                }
                let taken = {
                    let mut future = self
                        .response_future
                        .lock()
                        .unwrap_or_else(std::sync::PoisonError::into_inner);
                    let response = future.as_mut().and_then(ResponseFuture::try_take);
                    if response.is_some() {
                        future.take();
                    }
                    response
                };
                if let Some(result) = taken {
                    let response = result.map_err(|error| {
                        self.finish();
                        native_error(error)
                    })?;
                    let (head, body) = response_parts(response);
                    *self
                        .body_stream
                        .lock()
                        .unwrap_or_else(std::sync::PoisonError::into_inner) = Some(body);
                    return Ok((None, Some(head)));
                }
                let now = Instant::now();
                if now >= deadline {
                    return Ok((None, None));
                }
                // The Core notifies this condvar for responses too, so the slice
                // is an upper bound on latency, not a poll interval.
                let slice = std::cmp::min(deadline - now, Duration::from_millis(50));
                if let Some(hop) = self.inner.wait_for_redirect(slice).map_err(native_error)? {
                    return Ok((Some(redirect_tuple(hop)), None));
                }
            }
        })
    }

    fn start_stream(&self, py: Python<'_>) -> PyResult<PyResponse> {
        py.detach(|| {
            let response = self
                .inner
                .start()
                .map_err(native_error)?
                .wait()
                .map_err(native_error)?;
            let (head, body) = response_parts(response);
            *self
                .body_stream
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner) = Some(body);
            Ok(head)
        })
    }

    /// Starts the request, waits for the headers and drains the body, all in one
    /// detached section.
    ///
    /// The facade used to call `start_stream` and then `read_body`, and each of
    /// those re-acquired the GIL, built a Python-visible object and parked the
    /// thread again. For a body that arrives with the headers -- the common case
    /// for a small response -- that second park was the entire cost of the
    /// second call. Returning both halves together removes the round trip
    /// without changing what the facade sees.
    ///
    /// Streaming callers still use `start_stream` + `next_body`; this entry
    /// point is only for a response the caller wants in full.
    fn start_and_read(&self, py: Python<'_>) -> PyResult<(PyResponse, Vec<u8>)> {
        py.detach(|| {
            let response = self
                .inner
                .start()
                .map_err(native_error)?
                .wait()
                .map_err(native_error)?;
            let (head, mut stream) = response_parts(response);
            let body = stream.blocking_read_to_end().map_err(native_error)?;
            Ok((head, body))
        })
    }

    /// Starts the request without waiting for headers.  The facade uses this for
    /// chunked uploads, where the body must be fed before headers can arrive.
    fn start(&self) -> PyResult<()> {
        let response_future = self.inner.start().map_err(native_error)?;
        *self
            .response_future
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner) = Some(response_future);
        Ok(())
    }

    /// Waits for the headers of a request already started by `start`.
    fn await_response(&self, py: Python<'_>) -> PyResult<PyResponse> {
        let future = self
            .response_future
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .take()
            .ok_or_else(|| native_error("request is not started"))?;
        py.detach(|| {
            let response = future.wait().map_err(native_error)?;
            let (head, body) = response_parts(response);
            *self
                .body_stream
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner) = Some(body);
            Ok(head)
        })
    }

    fn next_body(&self, py: Python<'_>) -> PyResult<Option<Vec<u8>>> {
        py.detach(|| {
            let mut stream = self
                .body_stream
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            let stream = stream
                .as_mut()
                .ok_or_else(|| native_error("request body stream is not started"))?;
            stream.blocking_next().transpose().map_err(native_error)
        })
    }

    /// Reads the whole body with the GIL released.  Saves one Python round trip
    /// per chunk on the non-streaming synchronous path.
    fn read_body(&self, py: Python<'_>) -> PyResult<Vec<u8>> {
        py.detach(|| {
            let mut stream = self
                .body_stream
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            let stream = stream
                .as_mut()
                .ok_or_else(|| native_error("request body stream is not started"))?;
            stream.blocking_read_to_end().map_err(native_error)
        })
    }

    /// Starts a request and arranges a thread-safe notification on an
    /// asyncio-compatible event loop. The callback only schedules `notify`; it
    /// never runs user Python code or waits for network I/O.
    #[pyo3(signature = (loop_, notify, batch=true))]
    fn start_async(
        &self,
        py: Python<'_>,
        loop_: Py<PyAny>,
        notify: Py<PyAny>,
        batch: bool,
    ) -> PyResult<()> {
        self.attach_async(py, loop_, notify, batch);
        let response_future = self.inner.start().map_err(native_error)?;
        *self
            .response_future
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner) = Some(response_future);
        Ok(())
    }

    /// Registers the asyncio bridge without starting the request, for chunked
    /// uploads that must be fed after `start`.
    #[pyo3(signature = (loop_, notify, batch=true))]
    fn attach_async(&self, py: Python<'_>, loop_: Py<PyAny>, notify: Py<PyAny>, batch: bool) {
        self.install_event_bridge(py, loop_, notify, batch);
    }

    /// Drains up to `limit` events in one call.  Batching keeps a large download
    /// from costing one event-loop round trip per Core chunk.
    #[pyo3(signature = (limit=64))]
    fn poll_events(&self, py: Python<'_>, limit: usize) -> PyResult<Vec<PyEvent>> {
        self.notify_scheduled.store(false, Ordering::Release);
        let mut drained = Vec::new();
        while drained.len() < limit.max(1) {
            match self.poll_one(py)? {
                Some(event) => {
                    let terminal = matches!(event.0, "done" | "error");
                    drained.push(event);
                    if terminal {
                        break;
                    }
                }
                None => break,
            }
        }
        Ok(drained)
    }
}

impl PyRequest {
    /// Installs the asyncio notification bridge.
    ///
    /// The hook holds strong references to the event loop and to the Python
    /// `notify` callable, and `notify` holds this `PyRequest`. That cycle
    /// passes through Rust, so Python's GC cannot break it; `finish` clears the
    /// callback to release it. Both `start_async` and `attach_async` install
    /// exactly this bridge, so it lives here once.
    fn install_event_bridge(
        &self,
        py: Python<'_>,
        loop_: Py<PyAny>,
        notify: Py<PyAny>,
        batch: bool,
    ) {
        // ABI 16: when the engine has a batch consumer, the Core wakes the loop
        // once per batch. Leaving the per-request closure installed would restore
        // exactly the N-wakeups-per-request cost the batch exists to remove, so
        // this request reports a token instead; if the Core refuses the token the
        // direct bridge below still runs, so the request cannot go deaf.
        if batch && self.batch.is_active() {
            let token = self.batch.take_token();
            let entry = BatchEntry {
                notify: notify.clone_ref(py),
                scheduled: Arc::clone(&self.notify_scheduled),
            };
            self.batch
                .entries
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner)
                .insert(token, entry);
            self.batch_token.store(token, Ordering::Release);
            if self
                .inner
                .set_wakeup_token(token as *mut core::ffi::c_void)
                .is_ok()
            {
                return;
            }
            self.batch.remove(token);
            self.batch_token.store(0, Ordering::Release);
        }
        let scheduled = Arc::clone(&self.notify_scheduled);
        let loop_ref = loop_.clone_ref(py);
        let notify_ref = notify.clone_ref(py);
        self.inner.set_event_callback(Arc::new(move || {
            if scheduled.swap(true, Ordering::AcqRel) {
                return;
            }
            Python::attach(|py| {
                if loop_ref
                    .call_method1(py, "call_soon_threadsafe", (notify_ref.clone_ref(py),))
                    .is_err()
                {
                    scheduled.store(false, Ordering::Release);
                }
            });
        }));
    }

    fn poll_one(&self, py: Python<'_>) -> PyResult<Option<PyEvent>> {
        // Redirects are reported before the response in every mode, and in
        // manual mode the response never arrives until `follow_redirect`, so the
        // hop has to reach the caller as an event of its own.
        if let Some(hop) = self.inner.take_redirect() {
            let fields = hop
                .fields
                .into_iter()
                .map(|header| (header.name, header.value))
                .collect();
            return Ok(Some((
                "redirect",
                hop.status_code,
                hop.headers,
                PyBytes::new(py, hop.new_url.as_bytes()).unbind(),
                Some(hop.new_method),
                fields,
            )));
        }

        // A published response has consumed its future. All subsequent body
        // chunks and EOF can skip the response_future mutex.
        let response = if self.response_metadata.get().is_some() {
            None
        } else {
            let mut future = self
                .response_future
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            let response = future.as_mut().and_then(ResponseFuture::try_take);
            if response.is_some() {
                future.take();
            }
            response
        };
        if let Some(response) = response {
            return Ok(Some(match response {
                Ok(response) => {
                    let _ = self.response_metadata.set((
                        http_version_name(response.http_version),
                        ech_status_name(response.ech_status),
                    ));
                    *self
                        .body_stream
                        .lock()
                        .unwrap_or_else(std::sync::PoisonError::into_inner) = Some(response.body);
                    // The reason phrase and the parsed fields ride along in this
                    // event, because the response head they came from is consumed
                    // right here: a facade that read them off the request
                    // afterwards got None and re-parsed the raw block in Python --
                    // measured, one parse_raw_headers call per asynchronous
                    // response against zero on the synchronous path, which is the
                    // one place the facade still redid the Core's grammar
                    // (AGENTS.md 1.1).
                    //
                    // Protocol and ECH metadata are stashed with the consumed
                    // head so the facade can fetch both with one native call.
                    let fields = response
                        .header_fields
                        .into_iter()
                        .map(|header| (header.name, header.value))
                        .collect();
                    (
                        "response",
                        response.status_code,
                        response.headers,
                        PyBytes::new(py, &[]).unbind(),
                        Some(response.reason_phrase),
                        fields,
                    )
                }
                Err(error) => {
                    if self.done.swap(true, Ordering::AcqRel) {
                        return Ok(None);
                    }
                    self.finish();
                    (
                        "error",
                        0,
                        Vec::new(),
                        PyBytes::new(py, &[]).unbind(),
                        Some(error.to_string()),
                        Vec::new(),
                    )
                }
            }));
        }

        let body_event = {
            let mut stream = self
                .body_stream
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            stream
                .as_mut()
                .and_then(|stream| stream.try_next_with(|chunk| PyBytes::new(py, chunk).unbind()))
        };
        if let Some(body_event) = body_event {
            return Ok(Some(match body_event {
                Some(Ok(body)) => ("body", 0, Vec::new(), body, None, Vec::new()),
                Some(Err(error)) => {
                    if self.done.swap(true, Ordering::AcqRel) {
                        return Ok(None);
                    }
                    self.finish();
                    (
                        "error",
                        0,
                        Vec::new(),
                        PyBytes::new(py, &[]).unbind(),
                        Some(error.to_string()),
                        Vec::new(),
                    )
                }
                None => {
                    if self.done.swap(true, Ordering::AcqRel) {
                        return Ok(None);
                    }
                    self.finish();
                    (
                        "done",
                        0,
                        Vec::new(),
                        PyBytes::new(py, &[]).unbind(),
                        None,
                        Vec::new(),
                    )
                }
            }));
        }

        Ok(None)
    }
}

/// Normalises the impersonation aliases the facade accepts (`chrome136`,
/// `chrome_136`) onto the profile identifiers the Core registers.
fn profile_identifier(value: String) -> String {
    if let Some(version) = value.strip_prefix("chrome") {
        let version = version.strip_prefix('_').unwrap_or(version);
        if !version.is_empty() && version.chars().all(|character| character.is_ascii_digit()) {
            return format!("chrome_{version}");
        }
    }
    value
}

#[pyclass]
struct PyEngine {
    inner: Engine,
    /// ABI 16: shared with every request this engine creates.
    batch: Arc<BatchRegistry>,
}

#[pymethods]
impl PyEngine {
    /// ABI 16: registers the batch wakeup consumer for this engine.
    ///
    /// The compatibility `notify_batch` argument is accepted for the existing
    /// binding ABI. The native bridge uses one private callable that drains a
    /// shared pending queue, so consecutive Core reports can share one
    /// `call_soon_threadsafe` while the event loop is busy.
    fn set_wakeup_batch(
        &self,
        py: Python<'_>,
        loop_: Py<PyAny>,
        _notify_batch: Py<PyAny>,
    ) -> PyResult<()> {
        let wakeup = Py::new(
            py,
            BatchWakeup {
                registry: Arc::downgrade(&self.batch),
            },
        )?
        .into_any();
        let mut target = self
            .batch
            .target
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        target.event_loop = Some(loop_.clone_ref(py));
        target.wakeup = Some(wakeup);
        drop(target);
        let registry = Arc::clone(&self.batch);
        self.inner
            .set_wakeup_batch(
                Arc::new(move |tokens: &[usize]| {
                    Python::attach(|py| {
                        let target = registry
                            .target
                            .lock()
                            .unwrap_or_else(std::sync::PoisonError::into_inner);
                        let loop_ref = target.event_loop.as_ref().map(|value| value.clone_ref(py));
                        let wakeup_ref = target.wakeup.as_ref().map(|value| value.clone_ref(py));
                        drop(target);
                        let (Some(loop_ref), Some(wakeup_ref)) = (loop_ref, wakeup_ref) else {
                            return;
                        };
                        let mut queued = false;
                        if let (Ok(entries), Ok(mut pending)) =
                            (registry.entries.lock(), registry.pending.lock())
                        {
                            for token in tokens {
                                if let Some(entry) = entries.get(token) {
                                    if entry.claim_notification() {
                                        pending.push(entry.notify.clone_ref(py));
                                        queued = true;
                                    }
                                }
                            }
                        }
                        if !queued {
                            return;
                        }
                        if registry.scheduled.swap(true, Ordering::AcqRel) {
                            return;
                        }
                        if loop_ref
                            .call_method1(py, "call_soon_threadsafe", (wakeup_ref,))
                            .is_err()
                        {
                            registry.scheduled.store(false, Ordering::Release);
                            if let Ok(mut pending) = registry.pending.lock() {
                                pending.clear();
                            }
                            if let Ok(entries) = registry.entries.lock() {
                                for entry in entries.values() {
                                    entry.scheduled.store(false, Ordering::Release);
                                }
                            }
                        }
                    });
                }),
                64,
            )
            .map_err(native_error)
    }

    #[new]
    #[pyo3(signature = (
        impersonate=None,
        proxy=None,
        verify=true,
        ca_pem=None,
        user_agent=None,
        accept_language=None,
        proxy_username=None,
        proxy_password=None,
        http_version=None,
        cache=true,
        profile_namespace=None,
        host_mapping=None,
        dns_nameservers=None,
        doh_template=None,
        dns_secure_mode=0,
        dns_over_tls=false,
        dns_rotate=false,
        dns_padding=false,
        hsts_bypass=None,
        proxy_chain=None,
        platform="windows",
        max_sockets_per_group=0,
    ))]
    #[allow(clippy::too_many_arguments)]
    fn new(
        py: Python<'_>,
        impersonate: Option<String>,
        proxy: Option<String>,
        verify: bool,
        ca_pem: Option<Vec<u8>>,
        user_agent: Option<String>,
        accept_language: Option<String>,
        proxy_username: Option<String>,
        proxy_password: Option<String>,
        http_version: Option<&str>,
        cache: bool,
        profile_namespace: Option<String>,
        host_mapping: Option<String>,
        dns_nameservers: Option<String>,
        doh_template: Option<String>,
        dns_secure_mode: u8,
        dns_over_tls: bool,
        dns_rotate: bool,
        dns_padding: bool,
        hsts_bypass: Option<String>,
        proxy_chain: Option<String>,
        platform: &str,
        max_sockets_per_group: u32,
    ) -> PyResult<Self> {
        let tls_verify = if !verify {
            TlsVerifyMode::Insecure
        } else if ca_pem.is_some() {
            TlsVerifyMode::CustomCa
        } else {
            TlsVerifyMode::ChromiumDefault
        };
        let config = EngineConfig {
            profile_id: impersonate.map(profile_identifier),
            profile_namespace,
            user_agent,
            accept_language,
            proxy_rules: proxy,
            proxy_username,
            proxy_password,
            http_cache: if cache {
                HttpCacheMode::Enabled
            } else {
                HttpCacheMode::Disabled
            },
            protocol: protocol_mode(http_version)?,
            tls_verify,
            custom_ca_pem: ca_pem,
            host_mapping_rules: host_mapping,
            dns_nameservers,
            doh_template,
            hsts_bypass_list: hsts_bypass,
            proxy_chain,
            dns_secure_mode,
            dns_over_tls: u8::from(dns_over_tls),
            dns_rotate: u8::from(dns_rotate),
            dns_padding: u8::from(dns_padding),
            platform: platform_mode(platform)?,
            // The facade injects the captured browser header set itself, so the
            // Core path stays off here. See the note on EngineConfig in
            // crates/minicronet/src/lib.rs: turning both on merges the same set
            // twice and pushes Pragma/Cache-Control behind the captured block.
            inject_client_hints: false,
            max_sockets_per_group,
        };
        // Building an engine constructs a URLRequestContext on the Core's
        // network thread (Engine::Start posts and waits on a WaitableEvent) and
        // blocks here for ~10-40 ms. Without detach the GIL is held across that
        // whole wait, and a thread parked inside C++ cannot be preempted, so
        // every other Python thread -- including the asyncio loop -- stops.
        // Measured: the request that builds the engine starved a probe thread
        // for 14.4 ms max; through detach the same phase peaks at 1.5 ms.
        // Nothing in the closure needs the interpreter: config is owned and the
        // result is a Rust handle.
        let engine = py.detach(|| Engine::new(config).map_err(native_error))?;
        Ok(Self {
            inner: engine,
            batch: Arc::new(BatchRegistry::default()),
        })
    }

    // ---- cookie store (ABI v9).
    //
    // Each returns plain Python data: the facade builds its own jar from
    // these instead of mirroring what it thinks the store holds, which is the
    // compensation the Core replaced.

    /// Reads the store. `url=None` returns everything; otherwise the cookies a
    /// request to that URL would carry.
    #[pyo3(signature = (url=None))]
    fn cookies(&self, py: Python<'_>, url: Option<String>) -> PyResult<Vec<PyCookie>> {
        // Each call posts to the Core's network thread and waits on a
        // WaitableEvent (core/source/engine.cc, RunOnNetworkThread). Holding
        // the GIL across that wait stalls every other Python thread -- an
        // interpreter that never releases cannot be preempted while it is
        // parked inside C++. Measured per call: 366 us p50 / 1189 us p99.
        // Nothing in the closure needs the interpreter: the arguments are owned
        // Strings and the result is plain data built after the wait.
        py.detach(|| {
            let cookies = self.inner.cookies(url.as_deref()).map_err(native_error)?;
            Ok(cookies.into_iter().map(cookie_tuple).collect())
        })
    }

    /// Writes one cookie through the store's own validation.
    #[allow(clippy::too_many_arguments)]
    fn set_cookie(
        &self,
        py: Python<'_>,
        name: String,
        value: String,
        domain: String,
        path: String,
        source_url: String,
        secure: bool,
        http_only: bool,
        same_site: &str,
        has_expiry: bool,
        expiry_unix_seconds: i64,
    ) -> PyResult<()> {
        let cookie = Cookie {
            name,
            value,
            domain,
            path,
            expiry_unix_seconds,
            has_expiry,
            secure,
            http_only,
            same_site: cookie_same_site(same_site)?,
        };
        py.detach(|| {
            self.inner
                .set_cookie(&cookie, &source_url)
                .map_err(native_error)
        })
    }

    /// Deletes every cookie matching the triple; returns how many went.
    fn delete_cookie(
        &self,
        py: Python<'_>,
        domain: String,
        path: String,
        name: String,
    ) -> PyResult<usize> {
        py.detach(|| {
            self.inner
                .delete_cookie(&domain, &path, &name)
                .map_err(native_error)
        })
    }

    /// Empties the store.
    fn clear_cookies(&self, py: Python<'_>) -> PyResult<()> {
        py.detach(|| self.inner.clear_cookies().map_err(native_error))
    }

    /// Registers the client certificate presented to one server.
    ///
    /// `cert_pem` is a chain of PEM CERTIFICATE blocks and `key_pem` a single
    /// unencrypted PEM private key, both as bytes. The certificate is sent only
    /// when the server issues a CertificateRequest, so registering one cannot
    /// change the ClientHello of any other connection.
    ///
    /// Releases the GIL for the same reason the cookie methods do: the Core
    /// posts to its network thread and waits on a WaitableEvent.
    fn set_client_certificate(
        &self,
        py: Python<'_>,
        host: String,
        port: u16,
        cert_pem: Vec<u8>,
        key_pem: Vec<u8>,
    ) -> PyResult<()> {
        py.detach(|| {
            self.inner
                .set_client_certificate(&host, port, &cert_pem, &key_pem)
                .map_err(native_error)
        })
    }

    /// Forgets the certificate registered for (host, port).
    fn clear_client_certificate(&self, py: Python<'_>, host: String, port: u16) -> PyResult<()> {
        py.detach(|| {
            self.inner
                .clear_client_certificate(&host, port)
                .map_err(native_error)
        })
    }

    #[staticmethod]
    fn family_profiles() -> &'static str {
        minicronet::family_profiles()
    }

    #[staticmethod]
    fn abi_version() -> u32 {
        Engine::core_abi_version()
    }

    #[staticmethod]
    fn core_version() -> Option<String> {
        Engine::core_version().map(|value| value.to_string_lossy().into_owned())
    }

    /// The User-Agent group and sec-ch-ua-platform this build emits.
    ///
    /// Returned as a pair so a caller cannot ask for one and invent the other:
    /// the two strings are one fact about a browser build, and the Core owns it.
    #[staticmethod]
    fn platform_identity(platform: &str) -> PyResult<(String, String)> {
        Engine::platform_identity(platform_mode(platform)?).map_err(native_error)
    }

    /// What this Core artifact was compiled with, as a bitmask.
    ///
    /// Readable before any session exists. A binding asks this instead of
    /// attempting a request and interpreting its error, which cannot tell
    /// "this build refuses the scheme" from "the peer refused the connection".
    #[staticmethod]
    fn capabilities() -> PyResult<u32> {
        Engine::core_capabilities()
            .map(|flags| flags.bits())
            .map_err(native_error)
    }

    #[pyo3(signature = (
        method,
        url,
        headers=None,
        body=None,
        timeout=None,
        allow_redirects=true,
        redirect=None,
        cache=None,
        priority=None,
        chunked=false,
        strip_authorization=None,
        take_body_buffers=None,
        header_policy=None,
        request_context=None,
        suppressed_headers=None,
    ))]
    #[allow(clippy::too_many_arguments)]
    fn request(
        &self,
        method: &str,
        url: &str,
        headers: Option<Vec<(String, String)>>,
        body: Option<&[u8]>,
        timeout: Option<f64>,
        allow_redirects: bool,
        redirect: Option<&str>,
        cache: Option<&str>,
        priority: Option<&str>,
        chunked: bool,
        strip_authorization: Option<bool>,
        take_body_buffers: Option<bool>,
        header_policy: Option<&str>,
        request_context: Option<&str>,
        suppressed_headers: Option<Vec<String>>,
    ) -> PyResult<PyRequest> {
        let mut config = RequestConfig::get(url.to_owned());
        config.method = method.to_owned();
        config.timeout = duration(timeout)?;
        config.redirect = match redirect {
            Some(name) => redirect_mode(Some(name))?,
            None if allow_redirects => RedirectMode::Follow,
            None => RedirectMode::Manual,
        };
        config.cache = cache_mode(cache)?;
        config.priority = request_priority(priority)?;
        // ABI 12. Off unless asked for: an ABI 11 caller never dropped the
        // header on a cross-origin hop and must not start doing so silently.
        config.strip_authorization_on_cross_origin_redirect = strip_authorization.unwrap_or(false);
        config.take_body_buffers = take_body_buffers.unwrap_or(false);
        // ABI 15. Reject is the default because it is what every ABI 14 caller
        // got: a reserved name was refused before the request existed.
        config.header_policy = header_policy_mode(header_policy)?;
        config.request_context = RequestContext::parse(request_context).map_err(native_error)?;
        config.suppressed_headers = suppressed_headers.unwrap_or_default();
        config.headers = headers
            .unwrap_or_default()
            .into_iter()
            .map(|(name, value)| Header::new(name, value))
            .collect();
        let inner = if chunked {
            config.upload = Upload::Chunked;
            self.inner.request(config)
        } else if let Some(body) = body {
            self.inner.request_with_body(config, body)
        } else {
            self.inner.request(config)
        }
        .map_err(native_error)?;
        Ok(PyRequest {
            batch: Arc::clone(&self.batch),
            batch_token: AtomicUsize::new(0),
            inner,
            response_future: Mutex::new(None),
            body_stream: Mutex::new(None),
            response_metadata: std::sync::OnceLock::new(),
            notify_scheduled: Arc::new(AtomicBool::new(false)),
            done: AtomicBool::new(false),
        })
    }

    // Eight parameters, and a PyO3 signature cannot be collapsed into a struct
    // without changing how Python calls it. Same shape as the three constructors
    // above that already carry this allow.
    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (url, origin="", headers=None, timeout=None, protocols=None,
                        max_send_queue_bytes=None, close_timeout=None))]
    fn websocket(
        &self,
        url: &str,
        origin: &str,
        headers: Option<Vec<(String, String)>>,
        timeout: Option<f64>,
        protocols: Option<Vec<String>>,
        // ABI 18. None keeps the v17 behaviour: no send-queue bound, and
        // Chromium's own 60 s closing-handshake timeout.
        max_send_queue_bytes: Option<u32>,
        close_timeout: Option<f64>,
    ) -> PyResult<PyWebSocket> {
        let mut config = WebSocketConfig::new(url, origin);
        config.headers = headers
            .unwrap_or_default()
            .into_iter()
            .map(|(name, value)| Header::new(name, value))
            .collect();
        config.protocols = protocols.unwrap_or_default();
        config.timeout = duration(timeout)?;
        config.max_send_queue_bytes = max_send_queue_bytes;
        config.close_timeout = duration(close_timeout)?;
        Ok(PyWebSocket {
            inner: self.inner.websocket(config).map_err(native_error)?,
            events: Mutex::new(None),
            notify_scheduled: Arc::new(AtomicBool::new(false)),
        })
    }
}

// The callback bridge attaches to Python to schedule asyncio callbacks and
// the public facade owns mutable Python state; retain the GIL on free-threaded
// interpreters until a dedicated Python 3.13t test matrix is available.
/// Reports what the Core does with one header name, as MN_HEADER_FLAG_* bits.
///
/// The facade asks this instead of keeping a list of reserved names: the table
/// belongs to the Core, and a second copy in Python is how the same request
/// starts behaving differently per binding.
#[pyfunction]
fn header_flags(name: &str, scope: &str) -> PyResult<u32> {
    let scope = match scope {
        "request" => HeaderScope::Request,
        "websocket" => HeaderScope::WebSocket,
        other => {
            return Err(PyValueError::new_err(format!(
                "header scope must be 'request' or 'websocket', not {other:?}"
            )))
        }
    };
    minicronet::header_disposition(name, scope)
        .map_err(|_| PyValueError::new_err(format!("the Core refused a header query for {name:?}")))
}

#[pymodule(gil_used = true)]
fn chrome_client_native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<PyEngine>()?;
    module.add_class::<PyRequest>()?;
    module.add_class::<PyResponse>()?;
    module.add_class::<PyWebSocket>()?;
    module.add_function(wrap_pyfunction!(header_flags, module)?)?;
    module.add("abi_version", Engine::core_abi_version())?;
    Ok(())
}

#[cfg(test)]
mod batch_wakeup_tests {
    use super::claim_wakeup;
    use std::sync::{
        atomic::{AtomicBool, AtomicUsize, Ordering},
        Arc, Barrier,
    };

    #[test]
    fn one_pending_poll_is_claimed_once_and_can_be_rearmed() {
        let scheduled = Arc::new(AtomicBool::new(false));
        let successful_claims = Arc::new(AtomicUsize::new(0));
        let start = Arc::new(Barrier::new(33));
        let workers = (0..32)
            .map(|_| {
                let scheduled = Arc::clone(&scheduled);
                let successful_claims = Arc::clone(&successful_claims);
                let start = Arc::clone(&start);
                std::thread::spawn(move || {
                    start.wait();
                    if claim_wakeup(&scheduled) {
                        successful_claims.fetch_add(1, Ordering::Relaxed);
                    }
                })
            })
            .collect::<Vec<_>>();
        start.wait();
        for worker in workers {
            worker.join().expect("wake claim worker");
        }
        assert_eq!(successful_claims.load(Ordering::Relaxed), 1);

        // poll_events clears this flag before draining; a later Core batch then
        // owns the next event-loop notification.
        scheduled.store(false, Ordering::Release);
        assert!(claim_wakeup(&scheduled));
    }
}
