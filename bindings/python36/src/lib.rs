//! Python 3.6 compatibility extension.
//!
//! This deliberately keeps the ABI-3 surface small.  The requests-shaped
//! facade is shared with the modern package; this module supplies the same
//! native primitives using the last PyO3 release supporting Python 3.6.
//!
//! Keep this in step with `bindings/python/src/lib.rs`: one Python package
//! ships against both extensions, so a method missing here becomes an
//! `AttributeError` on Python 3.6 only.

use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, Mutex,
};
use std::time::{Duration, Instant};

use minicronet::{
    CacheMode, CloseInfo, Cookie, CookieSameSite, EchStatus, Engine as CoreEngine,
    EngineConfig, Header, HttpCacheMode, HttpVersion, MessageType, Platform, ProtocolMode,
    HeaderPolicy, HeaderScope, Redirect, RedirectMode, RequestConfig, RequestContext, RequestPriority,
    ResponseFuture, ResponseStream,
    TlsVerifyMode, Upload, WebSocketConfig, WebSocketEvent, WebSocketEvents,
};
use pyo3::{
    exceptions::{PyRuntimeError, PyValueError},
    prelude::*,
    types::PyBytes,
};

fn error(value: impl std::fmt::Display) -> PyErr {
    PyRuntimeError::new_err(value.to_string())
}

/// A rejected argument, as opposed to a failed call.
///
/// The modern extension raises ValueError for the same inputs and the facade is
/// shared, so a caller's except ValueError worked on one wheel and not the
/// other. Measured: set_cookie(same_site="sideways") raised RuntimeError here
/// and ValueError there.
fn value_error(value: impl std::fmt::Display) -> PyErr {
    PyValueError::new_err(value.to_string())
}

// The facade is shared with the modern package and unpacks both tuples
// positionally, so their arity is part of the contract between the two crates.
// It was 5/4 here while the facade unpacked 6/5: the shapes had drifted and
// nothing compared them, which is why tools/audit-python36-artifact.py now
// drives a redirect and an async request through the legacy extension
// instead of only importing it.
//
// The three byte-carrying fields are PyBytes, not Vec<u8>: pyo3 0.15 converts a
// Vec<u8> into a Python LIST of ints, while the modern binding pyo3 0.30
// converts it into bytes. The facade is shared, so it treats a body chunk as
// bytes -- b''.join(state.body) on the async path raised
// "sequence item 0: expected a bytes-like object, list found" for every
// non-streaming async request through this extension. Converting at the
// boundary is what makes both extensions hand the same Python types to the
// same facade.
type PyEvent = (
    String,
    i32,
    Py<PyBytes>,
    Py<PyBytes>,
    Option<String>,
    Vec<(String, String)>,
);
// The fifth element is the frame FIN bit, appended so every existing positional
// unpack keeps working. This crate lagged the modern one: the facade unpacks
// five elements, so a four-element event raised ValueError on the first frame
// of any WebSocket on the cp36 wheel, and the ABI 18 options below were
// rejected as unexpected keywords. audit-binding-surface.py now compares both,
// because comparing only the names a facade reads could not see either.
type PyWebSocketEvent = (String, Py<PyBytes>, Option<u16>, Option<String>, bool);
type PyRedirect = (i32, Py<PyBytes>, String, String, Vec<(String, String)>);
type PyHead = (i32, Py<PyBytes>);
/// `(redirect, head)` with exactly one side set, or both `None` on timeout.
type PyManualWait = (Option<PyRedirect>, Option<PyHead>);

fn redirect_tuple(py: Python, redirect: Redirect) -> PyRedirect {
    (
        redirect.status_code,
        PyBytes::new(py, &redirect.headers).into(),
        redirect.new_url,
        redirect.new_method,
        redirect
            .fields
            .into_iter()
            .map(|field| (field.name, field.value))
            .collect(),
    )
}

/// Maps the negotiated protocol onto the string the facade reports.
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

/// Maps the Core's ECH result onto the string the facade reports.
fn ech_status_name(value: EchStatus) -> Option<&'static str> {
    Some(match value {
        EchStatus::Success => "success",
        EchStatus::Rejected => "rejected",
        EchStatus::NotAttempted => "not_attempted",
    })
}

/// Maps the Core's SameSite value onto the string the facade reports.
///
/// The vocabulary is the facade's, and it is the same in both extensions: the
/// attribute a caller reads is documented as "lax", "strict", "none" or empty,
/// and this crate answered "no_restriction" / "unspecified" instead, so a caller
/// comparing against the documented values got False on the cp36 wheel only.
/// Only the output is aligned here; the input side below keeps accepting every
/// spelling a server or a caller-built jar can send.
fn cookie_same_site_name(value: CookieSameSite) -> &'static str {
    match value {
        CookieSameSite::NoRestriction => "none",
        CookieSameSite::Lax => "lax",
        CookieSameSite::Strict => "strict",
        CookieSameSite::Unspecified => "",
    }
}

fn cookie_same_site(name: &str) -> PyResult<CookieSameSite> {
    // Case-insensitive, and "none" accepted as an alias for no_restriction,
    // exactly as the modern binding does: a `SameSite=None` cookie reaches
    // this from the jar with the server's own capitalization.
    Ok(match name.to_ascii_lowercase().as_str() {
        // The facade passes an empty string for "the jar had no SameSite".
        "" | "unspecified" => CookieSameSite::Unspecified,
        "none" | "no_restriction" => CookieSameSite::NoRestriction,
        "lax" => CookieSameSite::Lax,
        "strict" => CookieSameSite::Strict,
        other => {
            return Err(value_error(format!(
                "unknown SameSite value {other:?}; expected none, lax, strict or empty"
            )))
        }
    })
}

/// One cookie, flattened for Python. Same order as the modern binding.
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

fn cookie_tuple(cookie: Cookie) -> PyCookie {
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
fn duration(seconds: Option<f64>) -> PyResult<Option<Duration>> {
    seconds
        .map(|value| {
            if !value.is_finite() || value < 0.0 {
                return Err(error("timeout must be a finite non-negative number"));
            }
            // See the modern binding: from_secs_f64 panics on an out-of-range
            // value, and a PanicException escapes `except Exception`.
            Duration::try_from_secs_f64(value)
                .map_err(|_| error("timeout must be a finite non-negative number"))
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
        other => return Err(error(format!("unknown cache mode {:?}", other))),
    })
}

fn request_priority(name: Option<&str>) -> PyResult<RequestPriority> {
    Ok(match name.unwrap_or("default") {
        "default" => RequestPriority::Default,
        "highest" => RequestPriority::Highest,
        "medium" => RequestPriority::Medium,
        "low" => RequestPriority::Low,
        "lowest" => RequestPriority::Lowest,
        "idle" => RequestPriority::Idle,
        other => return Err(error(format!("unknown priority {:?}", other))),
    })
}

fn redirect_mode(name: Option<&str>) -> PyResult<RedirectMode> {
    Ok(match name.unwrap_or("follow") {
        "follow" => RedirectMode::Follow,
        "manual" => RedirectMode::Manual,
        "error" => RedirectMode::Error,
        other => return Err(error(format!("unknown redirect mode {:?}", other))),
    })
}

fn protocol_mode(name: Option<&str>) -> PyResult<ProtocolMode> {
    Ok(match name {
        None | Some("native") | Some("auto") => ProtocolMode::Native,
        Some("v1") | Some("http/1.1") | Some("h1") => ProtocolMode::ForceH1,
        Some("v2") | Some("http/2") | Some("h2") => ProtocolMode::ForceH2,
        Some("v3") | Some("http/3") | Some("h3") => ProtocolMode::ForceH3,
        Some(other) => return Err(error(format!("unknown http version {:?}", other))),
    })
}

fn platform_mode(name: Option<&str>) -> PyResult<Platform> {
    Ok(match name {
        None | Some("auto") => Platform::Auto,
        Some("windows") => Platform::Windows,
        Some("macos") => Platform::Macos,
        Some("linux") => Platform::Linux,
        Some(_) => {
            return Err(value_error(
                "unknown platform; expected one of auto, windows, macos, linux",
            ))
        }
    })
}

fn profile_identifier(value: String) -> String {
    if let Some(version) = value.strip_prefix("chrome") {
        let version = version.strip_prefix('_').unwrap_or(version);
        if !version.is_empty() && version.chars().all(|c| c.is_ascii_digit()) {
            return format!("chrome_{}", version);
        }
    }
    value
}

#[pyclass]
struct PyResponse {
    status_code: i32,
    headers: Vec<u8>,
    /// The reason phrase the Core extracted, empty when the peer sent none.
    reason_phrase: String,
    /// Parsed header fields, duplicates and arrival order preserved.
    header_fields: Vec<(String, String)>,
    /// The protocol the connection actually used; None when the Core does not
    /// know (a response served from the HTTP cache).
    http_version: Option<&'static str>,
    /// Whether Encrypted ClientHello was used. The facade reads this off the
    /// head object, so the 3.6 extension needs it for the same reason the
    /// modern one does -- without it Response.ech_status is always None.
    ech_status: Option<&'static str>,
}

#[pymethods]
impl PyResponse {
    #[getter]
    fn status_code(&self) -> i32 {
        self.status_code
    }
    #[getter]
    fn headers<'p>(&self, py: Python<'p>) -> &'p PyBytes {
        PyBytes::new(py, &self.headers)
    }
    #[getter]
    fn ech_status(&self) -> Option<&'static str> {
        self.ech_status
    }

    /// The reason phrase the Core extracted. The facade reads it off the head
    /// object, so without this getter Response.reason was derived from the
    /// status line instead of reported.
    #[getter]
    fn reason_phrase(&self) -> String {
        self.reason_phrase.clone()
    }

    /// The parsed header fields of the response head, duplicates preserved.
    #[getter]
    fn header_fields(&self) -> Vec<(String, String)> {
        self.header_fields.clone()
    }

    /// The protocol the connection used, or None when the Core does not know.
    ///
    /// Without it Response.http_version was None on every response served over
    /// this extension: the facade asks the head object first and falls back to
    /// the status line, which cannot tell HTTP/1.1 from a normalised HTTP/2.
    #[getter]
    fn http_version(&self) -> Option<&'static str> {
        self.http_version
    }
}

#[pyclass]
struct PyRequest {
    inner: minicronet::Request,
    response_future: Mutex<Option<ResponseFuture>>,
    body_stream: Mutex<Option<ResponseStream>>,
    notify_scheduled: Arc<AtomicBool>,
    done: AtomicBool,
}

#[pyclass]
struct PyWebSocket {
    inner: minicronet::WebSocket,
    events: Mutex<Option<WebSocketEvents>>,
    notify_scheduled: Arc<AtomicBool>,
}

fn websocket_event(py: Python, event: WebSocketEvent) -> PyWebSocketEvent {
    match event {
        WebSocketEvent::Open { protocol, .. } => (
            "open".into(),
            PyBytes::new(py, protocol.as_bytes()).into(),
            None,
            None,
            true,
        ),
        WebSocketEvent::Message {
            message_type,
            final_fragment,
            data,
        } => {
            // The Core resolves a continuation onto the message it continues
            // (core/source/websocket.cc, OnMessage), so this arm sees TEXT or
            // BINARY. The Continuation arm is unreachable for traffic from
            // this Core and labels it like a text tail only because the enum
            // still holds the value: inferring "binary" from the enum is what
            // made this wheel disagree with the modern one.
            let kind = match message_type {
                MessageType::Binary => "binary",
                MessageType::Text | MessageType::Continuation => "text",
            };
            (
                kind.into(),
                PyBytes::new(py, &data).into(),
                None,
                None,
                final_fragment,
            )
        }
        WebSocketEvent::Closing => (
            "closing".into(),
            PyBytes::new(py, &[]).into(),
            None,
            None,
            true,
        ),
        WebSocketEvent::Closed(CloseInfo { code, reason, .. }) => (
            "closed".into(),
            PyBytes::new(py, &[]).into(),
            Some(code),
            Some(reason),
            true,
        ),
        WebSocketEvent::Failure(failure) => (
            "error".into(),
            PyBytes::new(py, &[]).into(),
            None,
            Some(failure.to_string()),
            true,
        ),
    }
}

#[pymethods]
impl PyWebSocket {
    fn connect(&self) -> PyResult<()> {
        *self.events.lock().unwrap_or_else(std::sync::PoisonError::into_inner) = Some(self.inner.start().map_err(error)?);
        Ok(())
    }
    fn send_text(&self, text: &str) -> PyResult<()> {
        self.inner.send_text(text).map_err(error)
    }
    fn send_bytes(&self, data: Vec<u8>) -> PyResult<()> {
        self.inner.send_binary(&data).map_err(error)
    }
    fn recv(&self, py: Python) -> PyResult<Option<PyWebSocketEvent>> {
        let event = py.allow_threads(|| {
            let mut events = self.events.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
            let events = events
                .as_mut()
                .ok_or_else(|| error("WebSocket is not connected"))?;
            Ok::<Option<WebSocketEvent>, PyErr>(events.blocking_next())
        })?;
        Ok(event.map(|event| websocket_event(py, event)))
    }
    fn close(&self, code: u16, reason: &str) -> PyResult<()> {
        let result = self.inner.close(code, reason).map_err(error);
        self.inner.clear_event_callback();
        result
    }
    fn cancel(&self) -> PyResult<()> {
        let result = self.inner.cancel().map_err(error);
        self.inner.clear_event_callback();
        result
    }
    fn detach_callback(&self) {
        self.inner.clear_event_callback();
    }
    fn is_finished(&self) -> bool {
        self.inner.is_finished()
    }
    fn start_async(&self, py: Python, loop_: PyObject, notify: PyObject) -> PyResult<()> {
        let scheduled = Arc::clone(&self.notify_scheduled);
        let loop_ref = loop_.clone_ref(py);
        let notify_ref = notify.clone_ref(py);
        self.inner.set_event_callback(Arc::new(move || {
            if scheduled.swap(true, Ordering::AcqRel) {
                return;
            }
            Python::with_gil(|py| {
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
    #[args(limit = "64")]
    fn poll_events(&self, py: Python, limit: usize) -> PyResult<Vec<PyWebSocketEvent>> {
        self.notify_scheduled.store(false, Ordering::Release);
        let mut events = self.events.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
        let events = events
            .as_mut()
            .ok_or_else(|| error("WebSocket is not connected"))?;
        let cap = if limit == 0 { 1 } else { limit };
        let mut drained = Vec::new();
        let mut terminal = false;
        while drained.len() < cap {
            match events.try_next() {
                Some(event) => {
                    let event = websocket_event(py, event);
                    terminal = event.0 == "closed" || event.0 == "error";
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

impl PyRequest {
    /// Releases everything a terminal event makes unreachable.  Clearing the
    /// Core event callback drops the captured event loop and `notify` callable,
    /// which is the only way to break the Rust-spanning reference cycle the
    /// asyncio bridge creates.
    fn finish(&self) {
        self.inner.clear_event_callback();
        self.response_future.lock().unwrap_or_else(std::sync::PoisonError::into_inner).take();
    }

    fn poll_one(&self, py: Python) -> PyResult<Option<PyEvent>> {
        // Redirects are reported before the response in every mode, and in
        // manual mode the response never arrives until `follow_redirect`, so the
        // hop has to reach the caller as an event of its own.
        if let Some(hop) = self.inner.take_redirect() {
            let fields = hop
                .fields
                .iter()
                .map(|field| (field.name.clone(), field.value.clone()))
                .collect();
            return Ok(Some((
                "redirect".into(),
                hop.status_code,
                PyBytes::new(py, &hop.headers).into(),
                PyBytes::new(py, hop.new_url.as_bytes()).into(),
                Some(hop.new_method),
                fields,
            )));
        }
        let response = self
            .response_future
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .as_mut()
            .and_then(ResponseFuture::try_take);
        if let Some(response) = response {
            self.response_future
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner)
                .take();
            return Ok(Some(match response {
                Ok(response) => {
                    *self
                        .body_stream
                        .lock()
                        .unwrap_or_else(std::sync::PoisonError::into_inner) = Some(response.body);
                    // The reason phrase and the parsed fields ride along in this
                    // event, because the response head they came from is consumed
                    // right here. Filling element 4 with None and element 5 with
                    // an empty Vec -- what this crate did -- left the facade with
                    // no way to learn either, so on the cp36 wheel every
                    // asynchronous response re-parsed the raw header block in
                    // Python, which is the one thing the facade must not do
                    // (AGENTS.md 1.1). The tuple keeps its six elements, so no
                    // other unpack site changes.
                    let fields = response
                        .header_fields
                        .into_iter()
                        .map(|header| (header.name, header.value))
                        .collect();
                    (
                        "response".into(),
                        response.status_code,
                        PyBytes::new(py, &response.headers).into(),
                        PyBytes::new(py, &[]).into(),
                        Some(response.reason_phrase),
                        fields,
                    )
                }
                Err(err) => {
                    if self.done.swap(true, Ordering::AcqRel) {
                        return Ok(None);
                    }
                    self.finish();
                    (
                        "error".into(),
                        0,
                        PyBytes::new(py, &[]).into(),
                        PyBytes::new(py, &[]).into(),
                        Some(err.to_string()),
                        Vec::new(),
                    )
                }
            }));
        }
        let body = self
            .body_stream
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .as_mut()
            .and_then(ResponseStream::try_next);
        if let Some(body) = body {
            return Ok(Some(match body {
                Some(Ok(chunk)) => (
                    "body".into(),
                    0,
                    PyBytes::new(py, &[]).into(),
                    PyBytes::new(py, &chunk).into(),
                    None,
                    Vec::new(),
                ),
                Some(Err(err)) => {
                    if self.done.swap(true, Ordering::AcqRel) {
                        return Ok(None);
                    }
                    self.finish();
                    (
                        "error".into(),
                        0,
                        PyBytes::new(py, &[]).into(),
                        PyBytes::new(py, &[]).into(),
                        Some(err.to_string()),
                        Vec::new(),
                    )
                }
                None => {
                    if self.done.swap(true, Ordering::AcqRel) {
                        return Ok(None);
                    }
                    self.finish();
                    (
                        "done".into(),
                        0,
                        PyBytes::new(py, &[]).into(),
                        PyBytes::new(py, &[]).into(),
                        None,
                        Vec::new(),
                    )
                }
            }));
        }
        Ok(None)
    }
}

#[pymethods]
impl PyRequest {
    fn cancel(&self) -> PyResult<()> {
        let result = self.inner.cancel().map_err(error);
        // Mirrors bindings/python: a cancelled request is never drained again,
        // so release its queued body now instead of at collection time.  The
        // stream itself stays put, so a wakeup already scheduled on the loop
        // reports end-of-body rather than "request body stream is not started".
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

    fn upload_write(&self, py: Python, data: Vec<u8>, final_chunk: bool) -> PyResult<()> {
        py.allow_threads(|| self.inner.upload_write(&data, final_chunk).map_err(error))
    }

    fn upload_finish(&self, py: Python) -> PyResult<()> {
        py.allow_threads(|| self.inner.upload_finish().map_err(error))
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

    /// Whether Encrypted ClientHello was used, once a response has started.
    fn ech_status(&self) -> Option<&'static str> {
        self.inner.ech_status().map(|value| match value {
            EchStatus::Success => "success",
            EchStatus::Rejected => "rejected",
            EchStatus::NotAttempted => "not_attempted",
        })
    }

    /// The reason phrase the Core extracted, if a response has started.
    fn reason_phrase(&self) -> Option<String> {
        self.inner.response_head().map(|head| head.reason_phrase)
    }

    /// The protocol the connection used, or None when the Core does not know.
    fn http_version(&self) -> Option<&'static str> {
        http_version_name(self.inner.negotiated_protocol()?)
    }

    /// Read-side queue measurements: (queued, peak, pauses, paused).
    ///
    /// The values are monotonic for peak/pauses, so a binding can read this
    /// after the body has drained and still report what the queue did.
    fn buffer_stats(&self) -> (usize, usize, u64, bool) {
        let stats = self.inner.buffer_stats();
        (stats.queued_bytes, stats.peak_bytes, stats.pause_count, stats.paused)
    }

    fn follow_redirect(&self) -> PyResult<()> {
        self.inner.follow_redirect().map_err(error)
    }

    fn take_redirects(&self, py: Python) -> Vec<PyRedirect> {
        let mut hops = Vec::new();
        while let Some(redirect) = self.inner.take_redirect() {
            hops.push(redirect_tuple(py, redirect));
        }
        hops
    }

    /// Blocks until the Core reports a deferred redirect or the response
    /// headers arrive, whichever happens first.  See the modern binding for the
    /// reasoning: waiting only on the response would hang in manual mode.
    #[args(timeout = "None")]
    fn wait_manual(&self, py: Python, timeout: Option<f64>) -> PyResult<PyManualWait> {
        let total = duration(timeout)?.unwrap_or_else(|| Duration::from_secs(86_400));
        // `Instant + Duration` panics once the sum leaves the range the clock
        // can represent, and a PanicException derives from BaseException, so it
        // slips past every `except Exception` and kills the caller. `checked_add`
        // keeps an unrepresentable deadline an ordinary Python error.
        let deadline = Instant::now()
            .checked_add(total)
            .ok_or_else(|| error("timeout is too large for the system clock"))?;
        // Waits without the GIL, then builds the tuple with it. The hop carries
        // PyBytes now, which cannot be constructed on a detached thread.
        enum Waited {
            Hop(Redirect),
            Head(i32, Vec<u8>),
            Nothing,
        }
        let waited = py.allow_threads(|| {
            loop {
                if let Some(hop) = self.inner.take_redirect() {
                    return Ok(Waited::Hop(hop));
                }
                let taken = self
                    .response_future
                    .lock()
                    .unwrap_or_else(std::sync::PoisonError::into_inner)
                    .as_mut()
                    .and_then(ResponseFuture::try_take);
                if let Some(result) = taken {
                    self.response_future
                        .lock()
                        .unwrap_or_else(std::sync::PoisonError::into_inner)
                        .take();
                    let response = match result {
                        Ok(response) => response,
                        Err(err) => {
                            self.finish();
                            return Err(error(err));
                        }
                    };
                    let head = (response.status_code, response.headers);
                    *self
                        .body_stream
                        .lock()
                        .unwrap_or_else(std::sync::PoisonError::into_inner) = Some(response.body);
                    return Ok(Waited::Head(head.0, head.1));
                }
                let now = Instant::now();
                if now >= deadline {
                    return Ok(Waited::Nothing);
                }
                let slice = std::cmp::min(deadline - now, Duration::from_millis(50));
                if let Some(hop) = self.inner.wait_for_redirect(slice).map_err(error)? {
                    return Ok(Waited::Hop(hop));
                }
            }
        })?;
        Ok(match waited {
            Waited::Hop(hop) => (Some(redirect_tuple(py, hop)), None),
            Waited::Head(status_code, headers) => (
                None,
                Some((status_code, PyBytes::new(py, &headers).into())),
            ),
            Waited::Nothing => (None, None),
        })
    }

    fn start_stream(&self, py: Python) -> PyResult<PyResponse> {
        py.allow_threads(|| {
            let response = self.inner.start().map_err(error)?.wait().map_err(error)?;
            *self.body_stream.lock().unwrap_or_else(std::sync::PoisonError::into_inner) = Some(response.body);
            Ok(PyResponse {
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
            })
        })
    }

    /// Starts the request and drains the body while the GIL is released.
    ///
    /// The shared facade uses this for non-streaming responses. Keeping the
    /// combined path in the cp36 extension avoids a second native call and
    /// keeps the old wheel's request lifecycle identical to the modern one.
    fn start_and_read(&self, py: Python) -> PyResult<(PyResponse, Py<PyBytes>)> {
        let (response, body) = py.allow_threads(|| {
            let response = self.inner.start().map_err(error)?.wait().map_err(error)?;
            let minicronet::Response {
                status_code,
                headers,
                reason_phrase,
                header_fields,
                http_version,
                ech_status,
                mut body,
            } = response;
            let mut bytes = Vec::new();
            while let Some(chunk) = body.blocking_next() {
                bytes.extend_from_slice(&chunk.map_err(error)?);
            }
            Ok::<_, PyErr>((
                PyResponse {
                    status_code,
                    headers,
                    reason_phrase,
                    header_fields: header_fields
                        .into_iter()
                        .map(|field| (field.name, field.value))
                        .collect(),
                    http_version: http_version_name(http_version),
                    ech_status: ech_status_name(ech_status),
                },
                bytes,
            ))
        })?;
        Ok((response, PyBytes::new(py, &body).into()))
    }

    fn start(&self) -> PyResult<()> {
        let future = self.inner.start().map_err(error)?;
        *self.response_future.lock().unwrap_or_else(std::sync::PoisonError::into_inner) = Some(future);
        Ok(())
    }

    fn await_response(&self, py: Python) -> PyResult<PyResponse> {
        let future = self
            .response_future
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .take()
            .ok_or_else(|| error("request is not started"))?;
        py.allow_threads(|| {
            let response = future.wait().map_err(error)?;
            *self.body_stream.lock().unwrap_or_else(std::sync::PoisonError::into_inner) = Some(response.body);
            Ok(PyResponse {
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
            })
        })
    }

    fn next_body(&self, py: Python) -> PyResult<Option<Vec<u8>>> {
        py.allow_threads(|| {
            let mut stream = self.body_stream.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
            let stream = stream
                .as_mut()
                .ok_or_else(|| error("request body stream is not started"))?;
            stream.blocking_next().transpose().map_err(error)
        })
    }

    /// Reads the rest of the body as a Python ``bytes``.
    ///
    /// The ``Vec<u8>`` return below is the modern crate's signature, and pyo3
    /// 0.30 turns it into ``bytes``; pyo3 0.15 turned the same ``Vec<u8>`` into
    /// a ``list[int]``, so the two wheels answered this one method with two
    /// different types. The facade joins either shape, which is why nothing
    /// noticed; a caller holding the native object saw the difference.
    /// ``PyBytes`` is built here instead, so both extensions return ``bytes``.
    fn read_body(&self, py: Python) -> PyResult<Py<PyBytes>> {
        let body = py.allow_threads(|| {
            let mut stream = self.body_stream.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
            let stream = stream
                .as_mut()
                .ok_or_else(|| error("request body stream is not started"))?;
            let mut body = Vec::new();
            while let Some(chunk) = stream.blocking_next() {
                body.extend_from_slice(&chunk.map_err(error)?);
            }
            Ok::<Vec<u8>, PyErr>(body)
        })?;
        Ok(PyBytes::new(py, &body).into())
    }

    #[args(batch = "true")]
    fn start_async(
        &self,
        py: Python,
        loop_: PyObject,
        notify: PyObject,
        batch: bool,
    ) -> PyResult<()> {
        // ABI 16 batch wakeup is not wired into the 3.6 crate: it registers no
        // batch consumer, so the facade's getattr finds nothing and every request
        // keeps its own wakeup. The argument still has to exist: one Python
        // package ships both extensions and the facade passes it, so a shorter
        // signature here is a TypeError on every async request of the cp36 wheel.
        let _ = batch;
        self.attach_async(py, loop_, notify, batch);
        let future = self.inner.start().map_err(error)?;
        *self.response_future.lock().unwrap_or_else(std::sync::PoisonError::into_inner) = Some(future);
        Ok(())
    }

    #[args(batch = "true")]
    fn attach_async(
        &self,
        py: Python,
        loop_: PyObject,
        notify: PyObject,
        batch: bool,
    ) {
        let _ = batch;
        let scheduled = Arc::clone(&self.notify_scheduled);
        let loop_ref = loop_.clone_ref(py);
        let notify_ref = notify.clone_ref(py);
        self.inner.set_event_callback(Arc::new(move || {
            if scheduled.swap(true, Ordering::AcqRel) {
                return;
            }
            Python::with_gil(|py| {
                if loop_ref
                    .call_method1(py, "call_soon_threadsafe", (notify_ref.clone_ref(py),))
                    .is_err()
                {
                    scheduled.store(false, Ordering::Release);
                }
            });
        }));
    }

    #[args(limit = "64")]
    fn poll_events(&self, py: Python, limit: usize) -> PyResult<Vec<PyEvent>> {
        self.notify_scheduled.store(false, Ordering::Release);
        let cap = if limit == 0 { 1 } else { limit };
        let mut drained = Vec::new();
        while drained.len() < cap {
            match self.poll_one(py)? {
                Some(event) => {
                    let terminal = event.0 == "done" || event.0 == "error";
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

#[pyclass]
struct PyEngine {
    inner: CoreEngine,
}

#[pymethods]
impl PyEngine {
    #[new]
    // The shared facade passes every option the modern extension accepts, by
    // keyword, and it does so unconditionally: it cannot know which extension it
    // is talking to. A keyword this constructor does not declare is a TypeError
    // on the FIRST REQUEST, not at import, so the whole 3.6 wheel was unusable
    // while tools/audit-python36-artifact.py still passed -- it only imported the
    // module. Every option is therefore declared here, and forwarded: a keyword
    // that is accepted and then ignored is the silent ignore AGENTS.md section 8
    // forbids.
    #[args(
        impersonate = "None",
        proxy = "None",
        verify = "true",
        ca_pem = "None",
        user_agent = "None",
        accept_language = "None",
        proxy_username = "None",
        proxy_password = "None",
        http_version = "None",
        cache = "true",
        profile_namespace = "None",
        host_mapping = "None",
        dns_nameservers = "None",
        doh_template = "None",
        dns_secure_mode = "None",
        dns_over_tls = "false",
        dns_rotate = "false",
        dns_padding = "false",
        hsts_bypass = "None",
        proxy_chain = "None",
        platform = "None",
        max_sockets_per_group = "0"
    )]
    #[allow(clippy::too_many_arguments)]
    fn new(
        impersonate: Option<String>,
        proxy: Option<String>,
        verify: bool,
        ca_pem: Option<Vec<u8>>,
        user_agent: Option<String>,
        accept_language: Option<String>,
        proxy_username: Option<String>,
        proxy_password: Option<String>,
        http_version: Option<String>,
        cache: bool,
        profile_namespace: Option<String>,
        host_mapping: Option<String>,
        dns_nameservers: Option<String>,
        doh_template: Option<String>,
        dns_secure_mode: Option<i32>,
        dns_over_tls: bool,
        dns_rotate: bool,
        dns_padding: bool,
        hsts_bypass: Option<String>,
        proxy_chain: Option<String>,
        platform: Option<String>,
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
            protocol: protocol_mode(http_version.as_deref())?,
            tls_verify,
            custom_ca_pem: ca_pem,
            host_mapping_rules: host_mapping,
            dns_nameservers,
            doh_template,
            hsts_bypass_list: hsts_bypass,
            proxy_chain,
            dns_secure_mode: dns_secure_mode.unwrap_or(0) as u8,
            dns_over_tls: u8::from(dns_over_tls),
            dns_rotate: u8::from(dns_rotate),
            dns_padding: u8::from(dns_padding),
            platform: platform_mode(platform.as_deref())?,
            // The facade injects the captured header set; see the note on
            // EngineConfig in crates/minicronet/src/lib.rs.
            inject_client_hints: false,
            max_sockets_per_group,
        };
        Ok(PyEngine {
            inner: CoreEngine::new(config).map_err(error)?,
        })
    }

    /// Reads the store. url=None returns everything; otherwise the cookies a
    /// request to that URL would carry.
    #[args(url = "None")]
    fn cookies(&self, py: Python, url: Option<String>) -> PyResult<Vec<PyCookie>> {
        py.allow_threads(|| {
            let cookies = self.inner.cookies(url.as_deref()).map_err(error)?;
            Ok(cookies.into_iter().map(cookie_tuple).collect())
        })
    }

    /// Writes one cookie through the store own validation.
    ///
    /// No #[args] defaults: the facade always passes all eleven positionally,
    /// exactly as it does for the modern extension, and a default here would be
    /// a second place the argument order could drift.
    #[allow(clippy::too_many_arguments)]
    fn set_cookie(
        &self,
        py: Python,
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
        py.allow_threads(|| self.inner.set_cookie(&cookie, &source_url).map_err(error))
    }

    /// Deletes every cookie matching the triple; returns how many went.
    fn delete_cookie(
        &self,
        py: Python,
        domain: String,
        path: String,
        name: String,
    ) -> PyResult<usize> {
        py.allow_threads(|| self.inner.delete_cookie(&domain, &path, &name).map_err(error))
    }

    /// Empties the store.
    fn clear_cookies(&self, py: Python) -> PyResult<()> {
        py.allow_threads(|| self.inner.clear_cookies().map_err(error))
    }

    /// Registers the client certificate presented to one server.
    fn set_client_certificate(
        &self,
        py: Python,
        host: String,
        port: u16,
        cert_pem: Vec<u8>,
        key_pem: Vec<u8>,
    ) -> PyResult<()> {
        py.allow_threads(|| {
            self.inner
                .set_client_certificate(&host, port, &cert_pem, &key_pem)
                .map_err(error)
        })
    }

    /// Forgets the certificate registered for (host, port).
    fn clear_client_certificate(&self, py: Python, host: String, port: u16) -> PyResult<()> {
        py.allow_threads(|| self.inner.clear_client_certificate(&host, port).map_err(error))
    }
    #[staticmethod]
    fn abi_version() -> u32 {
        CoreEngine::core_abi_version()
    }

    #[staticmethod]
    fn core_version() -> Option<String> {
        CoreEngine::core_version().map(|value| value.to_string_lossy().into_owned())
    }

    /// The User-Agent group and sec-ch-ua-platform this build emits.
    ///
    /// The shared facade calls this on every request that names a profile, and
    /// this extension is the one a cp36-abi3 wheel loads -- so leaving it out
    /// made a session with `impersonate=` fail on its first request, with an
    /// UnsupportedFeature message that blamed the Core. The Core was fine; the
    /// method was missing here. Returned as one pair because the two strings are
    /// one fact about a browser build, and a caller that could ask for one alone
    /// would invent the other.
    #[staticmethod]
    fn platform_identity(platform: &str) -> PyResult<(String, String)> {
        CoreEngine::platform_identity(platform_mode(Some(platform))?).map_err(error)
    }

    /// What this Core artifact was compiled with, as a bitmask.
    ///
    /// Same reason as above: `chrome_client.capabilities()` is public API and
    /// had no implementation on this extension.
    #[staticmethod]
    fn capabilities() -> PyResult<u32> {
        CoreEngine::core_capabilities().map(|flags| flags.bits()).map_err(error)
    }

    // The facade passes the first eleven positionally, exactly as it does for the
    // modern extension: strip_authorization is the eleventh and the two body
    // options follow by keyword. A shorter signature here was a TypeError on the
    // first request rather than at import.
    #[args(
        headers = "None",
        body = "None",
        timeout = "None",
        allow_redirects = "true",
        redirect = "None",
        cache = "None",
        priority = "None",
        chunked = "false",
        strip_authorization = "None",
        take_body_buffers = "None",
        header_policy = "None",
        request_context = "None",
        suppressed_headers = "None"
    )]
    #[allow(clippy::too_many_arguments)]
    fn request(
        &self,
        method: &str,
        url: &str,
        headers: Option<Vec<(String, String)>>,
        body: Option<Vec<u8>>,
        timeout: Option<f64>,
        allow_redirects: bool,
        redirect: Option<String>,
        cache: Option<String>,
        priority: Option<String>,
        chunked: bool,
        strip_authorization: Option<bool>,
        take_body_buffers: Option<bool>,
        header_policy: Option<String>,
        request_context: Option<String>,
        suppressed_headers: Option<Vec<String>>,
    ) -> PyResult<PyRequest> {
        let mut config = RequestConfig::get(url);
        config.method = method.to_owned();
        config.timeout = duration(timeout)?;
        config.redirect = match redirect.as_deref() {
            Some(name) => redirect_mode(Some(name))?,
            None if allow_redirects => RedirectMode::Follow,
            None => RedirectMode::Manual,
        };
        config.cache = cache_mode(cache.as_deref())?;
        config.priority = request_priority(priority.as_deref())?;
        // ABI 12. Off unless asked for, matching what an ABI 11 caller got.
        config.strip_authorization_on_cross_origin_redirect =
            strip_authorization.unwrap_or(false);
        config.take_body_buffers = take_body_buffers.unwrap_or(false);
        // ABI 15, same default as the modern extension.
        config.header_policy = match header_policy.as_deref() {
            None | Some("reject") => HeaderPolicy::Reject,
            Some("drop") => HeaderPolicy::Drop,
            Some(other) => {
                return Err(PyValueError::new_err(format!(
                    "header policy must be 'reject' or 'drop', not {:?}",
                    other
                )))
            }
        };
        config.request_context = RequestContext::parse(request_context.as_deref()).map_err(error)?;
        config.suppressed_headers = suppressed_headers.unwrap_or_default();
        config.headers = headers
            .unwrap_or_default()
            .into_iter()
            .map(|(name, value)| Header::new(name, value))
            .collect();
        config.upload = if chunked {
            Upload::Chunked
        } else {
            match body {
                Some(body) => Upload::Fixed(body),
                None => Upload::None,
            }
        };
        Ok(PyRequest {
            inner: self.inner.request(config).map_err(error)?,
            response_future: Mutex::new(None),
            body_stream: Mutex::new(None),
            notify_scheduled: Arc::new(AtomicBool::new(false)),
            done: AtomicBool::new(false),
        })
    }

    // Eight parameters, and a PyO3 signature cannot be collapsed into a struct
    // without changing how Python calls it. The facade passes the two ABI 18
    // options on every call, so omitting them here made every WebSocket raise
    // TypeError on this wheel rather than only the calls that set a bound.
    #[allow(clippy::too_many_arguments)]
    #[args(
        origin = "\"\"",
        headers = "None",
        timeout = "None",
        protocols = "None",
        max_send_queue_bytes = "None",
        close_timeout = "None"
    )]
    fn websocket(
        &self,
        url: &str,
        origin: &str,
        headers: Option<Vec<(String, String)>>,
        timeout: Option<f64>,
        protocols: Option<Vec<String>>,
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
        // ABI 18. None keeps the v17 behaviour exactly: no send-queue bound and
        // Chromium's own 60 s closing-handshake timeout.
        config.max_send_queue_bytes = max_send_queue_bytes;
        config.close_timeout = duration(close_timeout)?;
        Ok(PyWebSocket {
            inner: self.inner.websocket(config).map_err(error)?,
            events: Mutex::new(None),
            notify_scheduled: Arc::new(AtomicBool::new(false)),
        })
    }
}

/// Reports what the Core does with one header name, as MN_HEADER_FLAG_* bits.
///
/// The modern extension exposes the same function; the facade asks the Core
/// rather than keeping a list, on both interpreters.
#[pyfunction]
fn header_flags(name: &str, scope: &str) -> PyResult<u32> {
    let scope = match scope {
        "request" => HeaderScope::Request,
        "websocket" => HeaderScope::WebSocket,
        other => {
            return Err(PyValueError::new_err(format!(
                "header scope must be 'request' or 'websocket', not {:?}",
                other
            )))
        }
    };
    minicronet::header_disposition(name, scope).map_err(|_| {
        PyValueError::new_err(format!("the Core refused a header query for {:?}", name))
    })
}

#[pymodule]
fn chrome_client_native36(_py: Python, module: &PyModule) -> PyResult<()> {
    module.add_class::<PyEngine>()?;
    module.add_class::<PyRequest>()?;
    module.add_class::<PyResponse>()?;
    module.add_class::<PyWebSocket>()?;
    module.add_function(wrap_pyfunction!(header_flags, module)?)?;
    module.add("abi_version", CoreEngine::core_abi_version())?;
    Ok(())
}
