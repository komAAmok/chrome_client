use std::{
    collections::VecDeque,
    future::Future,
    panic::{catch_unwind, AssertUnwindSafe},
    pin::Pin,
    ptr::NonNull,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Condvar, Mutex,
    },
    task::{Context, Poll, Waker},
    time::Duration,
};

use futures_core::Stream;
use minicronet_sys as sys;

use crate::{
    copy_bytes, copy_string, ffi_bytes, lock, result, timeout_ms, Engine, Error, WAIT_SLICE,
};

// Backpressure ceiling per request. Reaching it answers on_body with
// MN_READ_PAUSE, so the Core stops issuing reads instead of holding a callback
// thread; consumers resume it after taking a chunk.
const BODY_BUFFER_LIMIT: usize = 1024 * 1024;

/// Read-side queue measurements for one request.
///
/// ``queued_bytes`` is what is still in the Rust queue right now.  ``peak_bytes``
/// and ``pause_count`` are monotonic for the request's lifetime, so a binding can
/// sample them after the consumer has drained the queue and still report what
/// happened.  ``pause_count`` counts transitions into the paused state, not the
/// number of paused callbacks: a Core callback that arrives while the queue is
/// already paused is the same pause continuing.
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
pub struct BufferStats {
    pub queued_bytes: usize,
    pub peak_bytes: usize,
    pub pause_count: u64,
    pub paused: bool,
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Header {
    pub name: String,
    pub value: String,
}

impl Header {
    pub fn new(name: impl Into<String>, value: impl Into<String>) -> Self {
        Self {
            name: name.into(),
            value: value.into(),
        }
    }
}

#[derive(Clone, Debug, Default, Eq, PartialEq)]
pub enum Upload {
    #[default]
    None,
    Fixed(Vec<u8>),
    Chunked,
}

#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
pub enum CacheMode {
    #[default]
    Default,
    Validate,
    Bypass,
    NoStore,
    Force,
    OnlyIfCached,
}

#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
pub enum RedirectMode {
    #[default]
    Follow,
    Manual,
    Error,
}

/// What a request does with a header name the Core cannot write.
///
/// The names themselves are the Core's table (mn_header_disposition); this is
/// only the choice between refusing and removing, which is a policy decision
/// and therefore belongs to the caller.
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
pub enum HeaderPolicy {
    /// Refuse the request with InvalidArgument. The default: sending a value
    /// other than the caller's is the silent substitution AGENTS.md section 8
    /// forbids.
    #[default]
    Reject,
    /// Remove the field and continue, so the profile's own value ships.
    Drop,
}

/// Header context selected by the binding or inferred by the Core.
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
pub enum RequestContext {
    /// Preserve the pre-v19 request path.
    #[default]
    Legacy,
    Auto,
    NavigationDocument,
    NavigationClick,
    Image,
    FetchCors,
    FetchCorsPost,
    SignedFetch,
    MediaVideo,
    MediaAudio,
    FormNavigation,
}

impl RequestContext {
    /// Parses the public spelling and aliases once at the binding boundary.
    pub fn parse(value: Option<&str>) -> Result<Self, Error> {
        let Some(value) = value else {
            return Ok(Self::Legacy);
        };
        let normalized = value.trim().to_ascii_lowercase().replace('-', "_");
        let context = match normalized.as_str() {
            "legacy" => Self::Legacy,
            "auto" => Self::Auto,
            "navigation_document" | "navigation" | "document" | "navigate" => {
                Self::NavigationDocument
            }
            "navigation_click" | "click" => Self::NavigationClick,
            "image" => Self::Image,
            "fetch_cors" | "fetch" => Self::FetchCors,
            "fetch_cors_post" | "fetch_post" | "json" => Self::FetchCorsPost,
            "signed_fetch" | "signed" | "signature" => Self::SignedFetch,
            "media_video" | "video" | "media" => Self::MediaVideo,
            "media_audio" | "audio" => Self::MediaAudio,
            "form_navigation" | "form" => Self::FormNavigation,
            _ => {
                return Err(Error::InvalidArgument);
            }
        };
        Ok(context)
    }
}

impl From<RequestContext> for sys::mn_request_context_t {
    fn from(value: RequestContext) -> Self {
        match value {
            RequestContext::Legacy => Self::MN_REQUEST_CONTEXT_LEGACY,
            RequestContext::Auto => Self::MN_REQUEST_CONTEXT_AUTO,
            RequestContext::NavigationDocument => Self::MN_REQUEST_CONTEXT_NAVIGATION_DOCUMENT,
            RequestContext::NavigationClick => Self::MN_REQUEST_CONTEXT_NAVIGATION_CLICK,
            RequestContext::Image => Self::MN_REQUEST_CONTEXT_IMAGE,
            RequestContext::FetchCors => Self::MN_REQUEST_CONTEXT_FETCH_CORS,
            RequestContext::FetchCorsPost => Self::MN_REQUEST_CONTEXT_FETCH_CORS_POST,
            RequestContext::SignedFetch => Self::MN_REQUEST_CONTEXT_SIGNED_FETCH,
            RequestContext::MediaVideo => Self::MN_REQUEST_CONTEXT_MEDIA_VIDEO,
            RequestContext::MediaAudio => Self::MN_REQUEST_CONTEXT_MEDIA_AUDIO,
            RequestContext::FormNavigation => Self::MN_REQUEST_CONTEXT_FORM_NAVIGATION,
        }
    }
}

impl From<HeaderPolicy> for sys::mn_header_policy_t {
    fn from(value: HeaderPolicy) -> Self {
        match value {
            HeaderPolicy::Reject => Self::MN_HEADER_POLICY_REJECT,
            HeaderPolicy::Drop => Self::MN_HEADER_POLICY_DROP,
        }
    }
}

#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
pub enum RequestPriority {
    #[default]
    Default,
    Highest,
    Medium,
    Low,
    Lowest,
    Idle,
}

#[derive(Clone, Debug)]
pub struct RequestConfig {
    pub url: String,
    pub method: String,
    pub headers: Vec<Header>,
    pub timeout: Option<Duration>,
    pub upload: Upload,
    pub cache: CacheMode,
    pub redirect: RedirectMode,
    pub priority: RequestPriority,
    /// ABI 12: drop a caller-supplied Authorization when a redirect changes the
    /// origin. Off by default, matching what ABI 11 callers got.
    pub strip_authorization_on_cross_origin_redirect: bool,
    /// Wrap the Core body buffer instead of copying it while the queue is under
    /// the ceiling. Rust-side only: the ABI has no field for this, because the
    /// choice is expressed by returning MN_READ_TAKE_BUFFER from on_body.
    pub take_body_buffers: bool,
    /// ABI 15: what to do with a header name the Core cannot write. Reject
    /// unless the caller asks for Drop, which is what an ABI 14 caller got.
    pub header_policy: HeaderPolicy,
    /// ABI 19: context plan to apply in the Core.
    pub request_context: RequestContext,
    /// ABI 19: caller-deleted header names that must suppress generated defaults.
    pub suppressed_headers: Vec<String>,
}

impl RequestConfig {
    pub fn get(url: impl Into<String>) -> Self {
        Self {
            url: url.into(),
            method: "GET".into(),
            headers: Vec::new(),
            timeout: None,
            upload: Upload::None,
            cache: CacheMode::Default,
            redirect: RedirectMode::Follow,
            strip_authorization_on_cross_origin_redirect: false,
            take_body_buffers: false,
            header_policy: HeaderPolicy::Reject,
            request_context: RequestContext::Legacy,
            suppressed_headers: Vec::new(),
            priority: RequestPriority::Default,
        }
    }
}

/// One response header field, owned.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct ResponseHeader {
    pub name: String,
    pub value: String,
}

/// Everything the response callback delivered about the head.
#[derive(Clone, Debug)]
pub struct ResponseHead {
    pub status_code: i32,
    /// The reason phrase as the Core extracted it; empty when the peer sent none.
    pub reason_phrase: String,
    /// Parsed fields, duplicates and arrival order preserved.
    pub header_fields: Vec<ResponseHeader>,
    /// The raw block, for callers that reproduce bytes rather than fields.
    pub raw_headers: Vec<u8>,
}

/// Copies a Core-owned UTF-8 string that is valid for the current call only.
fn copy_utf8(data: *const i8, length: usize) -> String {
    if data.is_null() || length == 0 {
        return String::new();
    }
    let bytes = unsafe { std::slice::from_raw_parts(data.cast::<u8>(), length) };
    String::from_utf8_lossy(bytes).into_owned()
}

/// Copies the Core's header array, whose strings live only for the call.
fn copy_header_fields(data: *const sys::mn_header_t, count: usize) -> Vec<ResponseHeader> {
    if data.is_null() || count == 0 {
        return Vec::new();
    }
    let raw = unsafe { std::slice::from_raw_parts(data, count) };
    raw.iter()
        .map(|field| ResponseHeader {
            name: copy_utf8(field.name, field.name_length),
            value: copy_utf8(field.value, field.value_length),
        })
        .collect()
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct RequestError {
    pub error: Error,
    pub net_error: i32,
}

impl std::fmt::Display for RequestError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            formatter,
            "{} (Chromium net error {})",
            self.error, self.net_error
        )
    }
}

impl std::error::Error for RequestError {}

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Redirect {
    pub status_code: i32,
    /// Parsed fields, duplicates kept in arrival order. ABI 12 sends these so a
    /// hop no longer needs its raw block re-split in every binding.
    pub fields: Vec<ResponseHeader>,
    pub headers: Vec<u8>,
    pub new_url: String,
    pub new_method: String,
}

/// Whether Encrypted ClientHello was used.
///
/// Mirrors `mn_ech_status_t`. `Failed` is unreachable by construction: SSLInfo
/// carries one boolean, false both for "tried and rejected" and "never tried".
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum EchStatus {
    NotAttempted,
    Success,
    Rejected,
}

impl From<sys::mn_ech_status_t> for EchStatus {
    fn from(value: sys::mn_ech_status_t) -> Self {
        match value.0 {
            1 => Self::Success,
            2 => Self::Rejected,
            _ => Self::NotAttempted,
        }
    }
}

/// The protocol a response arrived over.
///
/// Mirrors `mn_http_version_t`. `Unknown` is produced by Chromium itself, so it
/// is reported rather than guessed away.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum HttpVersion {
    Unknown,
    Http09,
    Http10,
    Http11,
    Http2,
    Http3,
}

impl From<sys::mn_http_version_t> for HttpVersion {
    fn from(value: sys::mn_http_version_t) -> Self {
        match value.0 {
            1 => Self::Http09,
            2 => Self::Http10,
            3 => Self::Http11,
            4 => Self::Http2,
            5 => Self::Http3,
            _ => Self::Unknown,
        }
    }
}

pub struct Response {
    pub status_code: i32,
    pub headers: Vec<u8>,
    /// The reason phrase the peer sent, empty when it sent none.
    pub reason_phrase: String,
    /// Parsed header fields, duplicates and arrival order preserved.
    pub header_fields: Vec<ResponseHeader>,
    /// The protocol the connection actually used.
    ///
    /// `Unknown` is a real answer, not a placeholder: Chromium reports
    /// `kUNKNOWN` when it genuinely does not know (a response served from the
    /// HTTP cache), and reporting HTTP/1.1 there would be a lie.
    pub http_version: HttpVersion,
    /// Whether Encrypted ClientHello was used for this connection.
    ///
    /// Read here, next to `http_version`, for the same reason: both are facts
    /// about the connection the Core only exposes while the request is still
    /// alive, and a binding that asked for it later would have to reach back
    /// into the request. The Python facade used to read it off the response
    /// head, which never carried it, so `Response.ech_status` was permanently
    /// `None` on every synchronous request.
    pub ech_status: EchStatus,
    pub body: ResponseStream,
}

#[derive(Default)]
struct RequestState {
    response: Option<ResponseHead>,
    response_taken: bool,
    body: VecDeque<BodyChunk>,
    /// ABI 12: wrap the Core buffer instead of copying it, while the queue is
    /// under the ceiling. Set once at construction.
    take_body_buffers: bool,
    /// The public handle, needed to hand a taken buffer back. Null until the
    /// request exists, which is why the take path also requires it non-null.
    public_handle: *mut sys::mn_request_t,
    body_bytes: usize,
    /// High-water mark of `body_bytes`, retained after the queue drains.
    body_peak: usize,
    /// Number of times this request entered the paused state.
    body_pauses: u64,
    // Set when on_body answered MN_READ_PAUSE. The consumer clears it and calls
    // `Request::resume_read` once the queue drops back under the ceiling.
    read_paused: bool,
    // Set when the body stream was dropped. Nothing will drain the queue again,
    // so on_body stops queueing and stops pausing; the Core reads to EOF and
    // completes instead of stalling on a pause no consumer can lift.
    body_abandoned: bool,
    redirects: VecDeque<Redirect>,
    terminal: Option<Result<i32, RequestError>>,
    terminal_error_taken: bool,
    response_waker: Option<Waker>,
    body_waker: Option<Waker>,
}

/// A body chunk the Core lent us, handed back when this is dropped.
///
/// The bytes live in a Chromium `IOBufferWithSize`, which partition_alloc
/// allocates, not the Rust allocator. Taking them into a `Vec` and letting
/// Rust free that pointer would free partition_alloc memory through the
/// system allocator, so the buffer is kept as a raw view and returned through
/// the ABI instead.
pub struct TakenChunk {
    request: *mut sys::mn_request_t,
    data: *const u8,
    len: usize,
}

impl TakenChunk {
    /// Views the bytes. Valid until this value is dropped.
    pub fn as_slice(&self) -> &[u8] {
        if self.len == 0 {
            return &[];
        }
        // SAFETY: the Core keeps the pointer valid and unmoved until
        // mn_request_release_buffer, which only Drop calls.
        unsafe { std::slice::from_raw_parts(self.data, self.len) }
    }
}

impl Drop for TakenChunk {
    fn drop(&mut self) {
        if !self.data.is_null() {
            // SAFETY: data came from this request on_body and has not been
            // released; Drop runs once.
            unsafe { sys::mn_request_release_buffer(self.request, self.data) };
        }
    }
}

// SAFETY: the pointer is only read through as_slice and returned on drop; the
// Core documents both as safe from any thread.
unsafe impl Send for TakenChunk {}

/// One queued body chunk: an owned copy, or a Core buffer still to be returned.
pub enum BodyChunk {
    Owned(Vec<u8>),
    Taken(TakenChunk),
}

impl BodyChunk {
    fn len(&self) -> usize {
        match self {
            BodyChunk::Owned(bytes) => bytes.len(),
            BodyChunk::Taken(chunk) => chunk.len,
        }
    }

    fn as_slice(&self) -> &[u8] {
        match self {
            BodyChunk::Owned(bytes) => bytes,
            BodyChunk::Taken(chunk) => chunk.as_slice(),
        }
    }

    fn into_bytes(self) -> Vec<u8> {
        match self {
            BodyChunk::Owned(bytes) => bytes,
            // Vec consumers need Rust-owned storage. Consumers that can copy
            // directly into their own runtime use try_next_with instead.
            BodyChunk::Taken(chunk) => chunk.as_slice().to_vec(),
        }
    }
}

// SAFETY: the raw field added for ABI 12 is public_handle, the Core handle
// this request owns. It is written once, under the state lock, before the
// request can run, and only read to pass back to mn_request_release_buffer,
// which the Core documents as safe from any thread. Nothing dereferences it
// through Rust, so it is an opaque token, exactly like the one RequestInner
// already stores.
unsafe impl Send for RequestState {}

struct RequestShared {
    state: Mutex<RequestState>,
    changed: Condvar,
    event_callback: Mutex<Option<Arc<dyn Fn() + Send + Sync>>>,
    event_callback_installed: AtomicBool,
    callback_ref_live: AtomicBool,
}

/// Wakers taken under the state lock and woken after it is released.
struct Wakeups {
    response: Option<Waker>,
    body: Option<Waker>,
}

impl Wakeups {
    fn wake(self) {
        if let Some(waker) = self.response {
            waker.wake();
        }
        if let Some(waker) = self.body {
            waker.wake();
        }
    }
}

impl RequestShared {
    fn new() -> Self {
        Self {
            state: Mutex::new(RequestState::default()),
            changed: Condvar::new(),
            event_callback: Mutex::new(None),
            event_callback_installed: AtomicBool::new(false),
            callback_ref_live: AtomicBool::new(true),
        }
    }

    /// Takes the pending wakers and wakes the condvar waiters.
    ///
    /// The returned wakers MUST be woken only after the caller drops the state
    /// guard. `Waker::wake` runs arbitrary consumer code; invoking it with
    /// `state` held deadlocks any consumer whose wake path re-enters this
    /// mutex, which is exactly what an inline poll or a state-reading hook does.
    fn notify(&self, state: &mut RequestState) -> Wakeups {
        let wakeups = Wakeups {
            response: state.response_waker.take(),
            body: state.body_waker.take(),
        };
        self.changed.notify_all();
        wakeups
    }

    /// Marks the body queue abandoned so Core reads keep flowing to completion.
    ///
    /// Without this, dropping a stream while `on_body` had answered
    /// MN_READ_PAUSE stranded the request forever: the Core waits for a
    /// `resume_read` that only a live consumer would send, so the request never
    /// reaches its terminal callback. Measured against an 8 MiB body: the
    /// request was still unfinished 6 s after the stream was dropped.
    ///
    /// Returns whether the caller must issue `resume_read`, which it must do
    /// after releasing the state lock.
    fn abandon_body(&self) -> bool {
        let mut state = lock(&self.state);
        state.body_abandoned = true;
        // Free what the abandoned consumer will never take.
        state.body.clear();
        state.body_bytes = 0;
        let resume = clear_pause(&mut state);
        self.changed.notify_all();
        resume
    }

    /// Whether a dropped body stream must cancel the Core request.
    ///
    /// Dropping the queue while the request is still running used to leave the
    /// Core draining the body to EOF -- `abandon_body` resumes the read so the
    /// request is not stranded in a pause.  That cost a whole download nobody
    /// asked for: measured against a 256 MiB response, a stream abandoned at
    /// 3.44 MiB pulled the remaining 252.56 MiB in 1.5 s before the socket
    /// closed, while an explicit `close()` froze at 3.44 MiB.  Cancelling
    /// terminates the request too, so nothing is stranded, and it is the same
    /// thing `Response.close()` already did.
    ///
    /// False once the terminal callback has run, where `mn_request_cancel`
    /// answers MN_ERROR_INVALID_STATE and the request is already over.
    fn body_needs_cancel(&self) -> bool {
        lock(&self.state).terminal.is_none()
    }

    fn schedule_event(&self) {
        // Synchronous requests never install a notification hook. Body callbacks
        // can arrive many times per response, so avoid taking the callback mutex
        // on that common path. The mutex remains authoritative after the fast
        // check: a concurrent clear may make the slot empty before the clone.
        if !self.event_callback_installed.load(Ordering::Acquire) {
            return;
        }
        // The callback only schedules work on the consumer's event loop. It
        // must not perform user work or wait for network progress here.
        //
        // The hook must run with no Rust lock held. Bindings acquire a host
        // runtime lock inside it (the Python GIL), while a consumer thread that
        // already holds that lock may call `clear_event_callback`. Cloning into
        // a binding and releasing the guard first keeps that ordering one-way.
        let callback = lock(&self.event_callback).clone();
        if let Some(callback) = callback {
            // This runs on a Core callback thread. A panic here would unwind
            // into the C ABI, and `extern "C"` cannot unwind: the runtime turns
            // that into "panic in a function that cannot unwind" and aborts the
            // host process. Record the panic instead, and deliberately do not
            // re-invoke the hook -- it is the thing that just failed.
            if catch_unwind(AssertUnwindSafe(|| callback())).is_err() {
                self.record_callback_panic();
                // Drop the broken hook so later callbacks stop re-running it,
                // but preserve a replacement installed while the old callback
                // ran. The hook executes without this lock by design, so a
                // replacement can race with its panic.
                let broken = {
                    let mut slot = lock(&self.event_callback);
                    if slot
                        .as_ref()
                        .is_some_and(|installed| Arc::ptr_eq(installed, &callback))
                    {
                        let broken = slot.take();
                        self.event_callback_installed
                            .store(false, Ordering::Release);
                        broken
                    } else {
                        None
                    }
                };
                drop(broken);
            }
        }
    }

    fn set_event_callback(&self, callback: Arc<dyn Fn() + Send + Sync>) {
        let mut slot = lock(&self.event_callback);
        // Publish before the slot while still holding the mutex. A concurrent
        // callback that sees true then waits on this lock and clones the fully
        // installed hook; one that saw false happened before installation.
        self.event_callback_installed.store(true, Ordering::Release);
        *slot = Some(callback);
    }

    fn clear_event_callback(&self) {
        let callback = {
            let mut slot = lock(&self.event_callback);
            let callback = slot.take();
            self.event_callback_installed
                .store(false, Ordering::Release);
            callback
        };
        drop(callback);
    }

    /// Marks the request failed because a Rust callback panicked, returning
    /// whether this call is the one that recorded the failure.
    ///
    /// This never re-invokes the event hook: the caller is either the hook's
    /// own panic guard or a path whose hook call already failed.
    fn record_callback_panic(&self) -> bool {
        let mut state = lock(&self.state);
        if state.terminal.is_some() {
            return false;
        }
        state.terminal = Some(Err(RequestError {
            error: Error::CallbackPanic,
            net_error: 0,
        }));
        let wakeups = self.notify(&mut state);
        drop(state);
        wakeups.wake();
        true
    }

    /// Records a panic raised outside the event hook, then wakes the consumer.
    /// The hook is still invoked here because it is not what failed.
    fn callback_panicked(&self) {
        if self.record_callback_panic() {
            self.schedule_event();
        }
    }
}

struct RequestInner {
    raw: NonNull<sys::mn_request_t>,
    shared: Arc<RequestShared>,
    user_data: *const RequestShared,
    started: AtomicBool,
}

unsafe impl Send for RequestInner {}
unsafe impl Sync for RequestInner {}

impl Drop for RequestInner {
    fn drop(&mut self) {
        unsafe { sys::mn_request_release(self.raw.as_ptr()) };
        if !self.started.load(Ordering::Acquire) {
            release_callback_ref(self.user_data);
        }
    }
}

#[derive(Clone)]
pub struct Request(Arc<RequestInner>);

impl Request {
    /// ABI 16: sets the opaque token this request reports through the engine's
    /// batch callback, or clears it with null.
    ///
    /// The Core stores and compares the value and never dereferences it, which is
    /// why this stays a safe method over a raw pointer: the caller owns whatever
    /// the token names, and an id (the usual choice) names nothing at all.
    #[allow(clippy::not_unsafe_ptr_arg_deref)]
    pub fn set_wakeup_token(&self, token: *mut core::ffi::c_void) -> Result<(), Error> {
        let result = unsafe { sys::mn_request_set_wakeup_token(self.raw(), token) };
        if result != sys::mn_result_t::MN_OK {
            return Err(result.into());
        }
        Ok(())
    }

    pub(crate) fn raw(&self) -> *mut sys::mn_request_t {
        self.0.raw.as_ptr()
    }

    /// The protocol the connection used, or `None` when the Core does not know.
    ///
    /// Readable from the response onwards; before that the Core answers
    /// `MN_ERROR_INVALID_STATE` and this returns `None`.
    /// The response head the callback delivered, or `None` before it arrives.
    ///
    /// Readable after completion as well: the state keeps it until the response
    /// is taken, which is why this clones rather than moving.
    pub fn response_head(&self) -> Option<ResponseHead> {
        lock(&self.0.shared.state).response.clone()
    }

    /// Whether Encrypted ClientHello was used for this connection.
    ///
    /// `None` when the Core cannot answer yet (no response). The three reachable
    /// values are NotAttempted, Success and Rejected; MN_ECH_FAILED exists in the
    /// enum but is unreachable, see core/source/request.cc:452.
    pub fn ech_status(&self) -> Option<EchStatus> {
        let mut value = sys::mn_ech_status_t::MN_ECH_NOT_ATTEMPTED;
        let result = unsafe { sys::mn_request_ech_status(self.raw(), &mut value) };
        (result == sys::mn_result_t::MN_OK).then(|| EchStatus::from(value))
    }

    pub fn negotiated_protocol(&self) -> Option<HttpVersion> {
        let mut value = sys::mn_http_version_t::MN_HTTP_VERSION_UNKNOWN;
        let result = unsafe { sys::mn_request_negotiated_protocol(self.raw(), &mut value) };
        (result == sys::mn_result_t::MN_OK).then(|| HttpVersion::from(value))
    }

    /// Read-side queue measurements, retained after the queue drains.
    ///
    /// This is deliberately a snapshot of the binding's own queue, not a Core
    /// counter: the Core's IOBuffer lifetime and the queue ceiling are what the
    /// caller needs to reason about, and they are both held here.
    pub fn buffer_stats(&self) -> BufferStats {
        let state = lock(&self.0.shared.state);
        BufferStats {
            queued_bytes: state.body_bytes,
            peak_bytes: state.body_peak,
            pause_count: state.body_pauses,
            paused: state.read_paused,
        }
    }

    pub(crate) fn new(
        engine: &Engine,
        config: RequestConfig,
        fixed_body: Option<&[u8]>,
    ) -> Result<Self, Error> {
        // mn_request_create copies the payload (core/source/minicronet.cc:1100-1106).
        // Reject conflicting sources before allocating the callback reference.
        let (upload_mode, body) = match (&config.upload, fixed_body) {
            (Upload::None, None) => (sys::mn_upload_mode_t::MN_UPLOAD_NONE, &[][..]),
            (Upload::Fixed(body), None) => {
                (sys::mn_upload_mode_t::MN_UPLOAD_FIXED, body.as_slice())
            }
            (Upload::Chunked, None) => (sys::mn_upload_mode_t::MN_UPLOAD_CHUNKED, &[][..]),
            (Upload::None, Some(body)) => (sys::mn_upload_mode_t::MN_UPLOAD_FIXED, body),
            (_, Some(_)) => return Err(Error::InvalidArgument),
        };
        let shared = Arc::new(RequestShared::new());
        {
            // Seeded before the request exists so on_body never sees a
            // half-set pair. public_handle is filled in below, once the
            // Core returns it.
            let mut state = lock(&shared.state);
            state.take_body_buffers = config.take_body_buffers;
        }
        let user_data = Arc::into_raw(Arc::clone(&shared));
        let headers = config.headers;
        let raw_headers: Vec<_> = headers
            .iter()
            .map(|header| sys::mn_header_t {
                name: header.name.as_ptr().cast(),
                name_length: header.name.len(),
                value: header.value.as_ptr().cast(),
                value_length: header.value.len(),
            })
            .collect();
        let raw_suppressed_headers: Vec<_> = config
            .suppressed_headers
            .iter()
            .map(|name| sys::mn_string_t {
                data: name.as_ptr().cast(),
                length: name.len(),
            })
            .collect();
        let callbacks = sys::mn_request_callbacks_t {
            size: std::mem::size_of::<sys::mn_request_callbacks_t>() as u32,
            version: sys::MN_ABI_VERSION,
            user_data: user_data.cast_mut().cast(),
            on_response: Some(on_response),
            on_body: Some(on_body),
            on_complete: Some(on_complete),
            on_redirect: Some(on_redirect),
        };
        let raw_config = sys::mn_request_config_t {
            size: std::mem::size_of::<sys::mn_request_config_t>() as u32,
            version: sys::MN_ABI_VERSION,
            url: config.url.as_ptr().cast(),
            url_length: config.url.len(),
            method: config.method.as_ptr().cast(),
            method_length: config.method.len(),
            headers: if raw_headers.is_empty() {
                std::ptr::null()
            } else {
                raw_headers.as_ptr()
            },
            header_count: raw_headers.len(),
            timeout_ms: timeout_ms(config.timeout),
            callbacks,
            body: ffi_bytes(body),
            body_length: body.len(),
            upload_mode,
            cache_mode: cache_mode(config.cache),
            redirect_mode: redirect_mode(config.redirect),
            priority: priority(config.priority),
            strip_authorization_on_cross_origin_redirect: u8::from(
                config.strip_authorization_on_cross_origin_redirect,
            ),
            header_policy: config.header_policy.into(),
            request_context: config.request_context.into(),
            suppressed_headers: if raw_suppressed_headers.is_empty() {
                std::ptr::null()
            } else {
                raw_suppressed_headers.as_ptr()
            },
            suppressed_header_count: raw_suppressed_headers.len(),
        };
        let mut raw = std::ptr::null_mut();
        let result = unsafe { sys::mn_request_create(engine.raw(), &raw_config, &mut raw) };
        if result != sys::mn_result_t::MN_OK {
            release_callback_ref(user_data);
            return Err(result.into());
        }
        let Some(raw) = NonNull::new(raw) else {
            release_callback_ref(user_data);
            return Err(Error::InitializationFailed);
        };
        {
            // The Core only returns the handle once the request exists, so the
            // take path could not record it at construction. Without it a taken
            // buffer could never be returned.
            let mut state = lock(&shared.state);
            state.public_handle = raw.as_ptr();
        }
        Ok(Self(Arc::new(RequestInner {
            raw,
            shared,
            user_data,
            started: AtomicBool::new(false),
        })))
    }

    pub fn start(&self) -> Result<ResponseFuture, Error> {
        if self
            .0
            .started
            .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
            .is_err()
        {
            return Err(Error::InvalidState);
        }
        let result = unsafe { sys::mn_request_start(self.0.raw.as_ptr()) };
        if result != sys::mn_result_t::MN_OK {
            self.0.started.store(false, Ordering::Release);
            return Err(result.into());
        }
        Ok(ResponseFuture {
            shared: Arc::clone(&self.0.shared),
            request: self.clone(),
        })
    }

    /// Resumes Core body reads after the queue ceiling paused them. Streams call
    /// this automatically; it is idempotent and safe after completion.
    pub fn resume_read(&self) -> Result<(), Error> {
        result(unsafe { sys::mn_request_resume_read(self.0.raw.as_ptr()) })
    }

    /// Installs a lightweight notification hook for event-driven bindings.
    /// The hook is invoked from Core callback threads and must return quickly.
    pub fn set_event_callback(&self, callback: Arc<dyn Fn() + Send + Sync>) {
        self.0.shared.set_event_callback(callback);
    }

    /// Removes the binding notification hook and releases captured loop
    /// objects after completion or cancellation.
    pub fn clear_event_callback(&self) {
        self.0.shared.clear_event_callback();
    }

    pub fn cancel(&self) -> Result<(), Error> {
        result(unsafe { sys::mn_request_cancel(self.0.raw.as_ptr()) })
    }

    /// Releases the queued body of a cancelled request without dropping the stream.
    ///
    /// Nothing drains a cancelled request, so its queue -- up to
    /// `BODY_BUFFER_LIMIT` of Chromium-owned buffers -- would otherwise live
    /// until Python collects the request object; measured, a timed-out async
    /// stream still held 1.03 MiB in 35 chunks until the response was closed.
    /// The stream itself is deliberately kept: a wakeup already queued on the
    /// event loop still calls `poll_events`, and a missing stream would answer
    /// "request body stream is not started" -- an error the facade would report
    /// as a request failure.  An abandoned queue reports end-of-body instead.
    pub fn discard_body(&self) {
        if self.0.shared.abandon_body() {
            let _ = self.resume_read();
        }
    }

    pub fn upload_write(&self, data: &[u8], final_chunk: bool) -> Result<(), Error> {
        result(unsafe {
            sys::mn_request_upload_write(
                self.0.raw.as_ptr(),
                ffi_bytes(data),
                data.len(),
                i32::from(final_chunk),
            )
        })
    }

    pub fn upload_finish(&self) -> Result<(), Error> {
        self.upload_write(&[], true)
    }

    pub fn follow_redirect(&self) -> Result<(), Error> {
        result(unsafe { sys::mn_request_follow_redirect(self.0.raw.as_ptr()) })
    }

    pub fn take_redirect(&self) -> Option<Redirect> {
        lock(&self.0.shared.state).redirects.pop_front()
    }

    pub fn wait_for_redirect(&self, timeout: Duration) -> Result<Option<Redirect>, RequestError> {
        let mut state = lock(&self.0.shared.state);
        if let Some(redirect) = state.redirects.pop_front() {
            return Ok(Some(redirect));
        }
        // The response can win the race between the caller's try_take()
        // and this lock. Its notification has already been delivered.
        if state.response.is_some() || state.terminal.is_some() {
            return match state.terminal {
                Some(Err(error)) if state.response.is_none() => Err(error),
                _ => Ok(None),
            };
        }
        let (state_after_wait, wait_result) = self
            .0
            .shared
            .changed
            .wait_timeout(state, timeout)
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        state = state_after_wait;
        if let Some(redirect) = state.redirects.pop_front() {
            return Ok(Some(redirect));
        }
        if wait_result.timed_out() {
            Ok(None)
        } else if let Some(Err(error)) = state.terminal {
            // The whole RequestError, not its `.error` category: the category
            // alone is just "Proxy", and dropping net_error is what made a
            // manual-redirect failure print `Proxy` with no Chromium code,
            // while the follow-redirect path named the error properly.
            Err(error)
        } else {
            Ok(None)
        }
    }

    pub fn is_finished(&self) -> bool {
        lock(&self.0.shared.state).terminal.is_some()
    }
}

pub struct ResponseFuture {
    shared: Arc<RequestShared>,
    request: Request,
}

impl ResponseFuture {
    /// Takes the response without blocking. `None` means Core has not produced
    /// a response yet; the installed request event callback will wake callers.
    pub fn try_take(&mut self) -> Option<Result<Response, RequestError>> {
        let mut state = lock(&self.shared.state);
        take_response(&self.shared, &self.request, &mut state)
    }

    pub fn wait(self) -> Result<Response, RequestError> {
        let mut state = lock(&self.shared.state);
        loop {
            if let Some(response) = take_response(&self.shared, &self.request, &mut state) {
                return response;
            }
            // take_response returns None once response_taken is set, so a
            // second pass cannot deliver anything: leaving the loop here is
            // what keeps this from spinning forever if the terminal callback
            // somehow set the flag without a payload.
            if state.response_taken {
                return Err(RequestError {
                    error: Error::Network,
                    net_error: 0,
                });
            }
            let (next, _) = self
                .shared
                .changed
                .wait_timeout(state, WAIT_SLICE)
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            state = next;
        }
    }
}

impl Future for ResponseFuture {
    type Output = Result<Response, RequestError>;

    fn poll(self: Pin<&mut Self>, context: &mut Context<'_>) -> Poll<Self::Output> {
        let mut state = lock(&self.shared.state);
        if let Some(response) = take_response(&self.shared, &self.request, &mut state) {
            return Poll::Ready(response);
        }
        state.response_waker = Some(context.waker().clone());
        Poll::Pending
    }
}

pub struct ResponseStream {
    shared: Arc<RequestShared>,
    request: Request,
}

impl std::fmt::Debug for ResponseStream {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("ResponseStream")
            .finish_non_exhaustive()
    }
}

impl Drop for ResponseStream {
    fn drop(&mut self) {
        let paused = self.shared.abandon_body();
        if self.shared.body_needs_cancel() {
            // Nothing will drain this queue again, so leaving the Core to read
            // to EOF is pure cost (see `body_needs_cancel`).  Cancelling also
            // lifts any pause, which is why the resume below is skipped.
            let _ = self.request.cancel();
        } else if paused {
            // The Core treats a resume that arrives before the pause lands, or
            // after completion, as a no-op.
            let _ = self.request.resume_read();
        }
    }
}

impl ResponseStream {
    /// Takes one body event without blocking. `None` means no event is ready.
    pub fn try_next(&mut self) -> Option<Option<Result<Vec<u8>, RequestError>>> {
        self.try_next_chunk()
            .map(|event| event.map(|chunk| chunk.map(BodyChunk::into_bytes)))
    }

    /// Converts one ready body chunk directly from its backing storage.
    ///
    /// The view is valid only during `consume`, which runs after the queue lock
    /// is released. A taken Core buffer is returned when `consume` finishes,
    /// including on panic. This avoids an intermediate Vec when a binding needs
    /// to create its own runtime's bytes object.
    pub fn try_next_with<T>(
        &mut self,
        consume: impl FnOnce(&[u8]) -> T,
    ) -> Option<Option<Result<T, RequestError>>> {
        self.try_next_chunk()
            .map(|event| event.map(|chunk| chunk.map(|chunk| consume(chunk.as_slice()))))
    }

    fn try_next_chunk(&mut self) -> Option<Option<Result<BodyChunk, RequestError>>> {
        let mut state = lock(&self.shared.state);
        let item = take_body(&mut state)?;
        let resume = clear_pause(&mut state);
        self.shared.changed.notify_all();
        drop(state);
        self.resume_if(resume);
        Some(item)
    }

    pub fn blocking_next(&mut self) -> Option<Result<Vec<u8>, RequestError>> {
        self.blocking_next_chunk()
            .map(|chunk| chunk.map(BodyChunk::into_bytes))
    }

    /// Collects the remaining body, reusing the first chunk's allocation.
    /// Returns the stream error rather than a partial body if reading fails.
    pub fn blocking_read_to_end(&mut self) -> Result<Vec<u8>, RequestError> {
        let Some(first) = self.blocking_next() else {
            return Ok(Vec::new());
        };
        let mut body = first?;
        while let Some(chunk) = self.blocking_next() {
            body.extend_from_slice(&chunk?);
        }
        Ok(body)
    }

    fn blocking_next_chunk(&mut self) -> Option<Result<BodyChunk, RequestError>> {
        let mut state = lock(&self.shared.state);
        loop {
            if let Some(item) = take_body(&mut state) {
                let resume = clear_pause(&mut state);
                self.shared.changed.notify_all();
                drop(state);
                self.resume_if(resume);
                return item;
            }
            let (next, _) = self
                .shared
                .changed
                .wait_timeout(state, WAIT_SLICE)
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            state = next;
        }
    }

    /// Resumes Core reads outside the state lock. The Core treats a resume that
    /// arrives before the pause lands, or after completion, as a no-op.
    fn resume_if(&self, resume: bool) {
        if resume {
            let _ = self.request.resume_read();
        }
    }
}

impl Stream for ResponseStream {
    type Item = Result<Vec<u8>, RequestError>;

    fn poll_next(self: Pin<&mut Self>, context: &mut Context<'_>) -> Poll<Option<Self::Item>> {
        let mut state = lock(&self.shared.state);
        if let Some(item) = take_body(&mut state) {
            let resume = clear_pause(&mut state);
            self.shared.changed.notify_all();
            drop(state);
            self.resume_if(resume);
            return Poll::Ready(item.map(|chunk| chunk.map(BodyChunk::into_bytes)));
        }
        state.body_waker = Some(context.waker().clone());
        Poll::Pending
    }
}

fn take_response(
    shared: &Arc<RequestShared>,
    request: &Request,
    state: &mut RequestState,
) -> Option<Result<Response, RequestError>> {
    if !state.response_taken {
        if let Some(head) = state.response.take() {
            state.response_taken = true;
            // Read before the response is handed over: the Core keeps it
            // readable after completion, but this is where the request still
            // carries the state that proves it.
            let mut http_version = sys::mn_http_version_t::MN_HTTP_VERSION_UNKNOWN;
            let negotiated =
                unsafe { sys::mn_request_negotiated_protocol(request.raw(), &mut http_version) };
            let http_version = if negotiated == sys::mn_result_t::MN_OK {
                HttpVersion::from(http_version)
            } else {
                HttpVersion::Unknown
            };
            // Same read-now rule as the protocol: the ABI answers
            // MN_ERROR_INVALID_STATE before a response starts, and this is the
            // last moment the request is guaranteed to still be here.
            let mut ech = sys::mn_ech_status_t::MN_ECH_NOT_ATTEMPTED;
            let ech_result = unsafe { sys::mn_request_ech_status(request.raw(), &mut ech) };
            let ech_status = if ech_result == sys::mn_result_t::MN_OK {
                EchStatus::from(ech)
            } else {
                EchStatus::NotAttempted
            };
            return Some(Ok(Response {
                status_code: head.status_code,
                headers: head.raw_headers,
                header_fields: head.header_fields,
                reason_phrase: head.reason_phrase,
                http_version,
                ech_status,
                body: ResponseStream {
                    shared: Arc::clone(shared),
                    request: request.clone(),
                },
            }));
        }
        if let Some(Err(error)) = state.terminal {
            state.response_taken = true;
            return Some(Err(error));
        }
    }
    None
}

/// Clears a recorded pause once the queue is back under the ceiling. The caller
/// must release the state lock before resuming Core reads.
fn clear_pause(state: &mut RequestState) -> bool {
    if state.read_paused && state.body_bytes < BODY_BUFFER_LIMIT {
        state.read_paused = false;
        true
    } else {
        false
    }
}

/// Whether on_body may hand the Core buffer over instead of copying it.
///
/// A taken buffer makes the Core allocate a fresh one for the next read, and
/// MN_READ_TAKE_BUFFER means "keep reading" -- so taking at the ceiling would
/// let the queue grow with no limit. Measured before the guard: a consumer that
/// stalled for 2 s let the server push 57.81 MiB, against 0.94 MiB on the
/// lending path.
fn may_take_buffer(opted_in: bool, body_bytes: usize, has_buffer: bool, length: usize) -> bool {
    opted_in && body_bytes < BODY_BUFFER_LIMIT && has_buffer && length > 0
}

fn take_body(state: &mut RequestState) -> Option<Option<Result<BodyChunk, RequestError>>> {
    if let Some(body) = state.body.pop_front() {
        state.body_bytes = state.body_bytes.saturating_sub(body.len());
        return Some(Some(Ok(body)));
    }
    match state.terminal {
        Some(Ok(_)) => Some(None),
        Some(Err(error)) if !state.terminal_error_taken => {
            state.terminal_error_taken = true;
            Some(Some(Err(error)))
        }
        Some(Err(_)) => Some(None),
        None => None,
    }
}

fn cache_mode(value: CacheMode) -> sys::mn_cache_mode_t {
    match value {
        CacheMode::Default => sys::mn_cache_mode_t::MN_CACHE_DEFAULT,
        CacheMode::Validate => sys::mn_cache_mode_t::MN_CACHE_VALIDATE,
        CacheMode::Bypass => sys::mn_cache_mode_t::MN_CACHE_BYPASS,
        CacheMode::NoStore => sys::mn_cache_mode_t::MN_CACHE_NO_STORE,
        CacheMode::Force => sys::mn_cache_mode_t::MN_CACHE_FORCE,
        CacheMode::OnlyIfCached => sys::mn_cache_mode_t::MN_CACHE_ONLY_IF_CACHED,
    }
}

fn redirect_mode(value: RedirectMode) -> sys::mn_redirect_mode_t {
    match value {
        RedirectMode::Follow => sys::mn_redirect_mode_t::MN_REDIRECT_FOLLOW,
        RedirectMode::Manual => sys::mn_redirect_mode_t::MN_REDIRECT_MANUAL,
        RedirectMode::Error => sys::mn_redirect_mode_t::MN_REDIRECT_ERROR,
    }
}

fn priority(value: RequestPriority) -> sys::mn_request_priority_t {
    match value {
        RequestPriority::Default => sys::mn_request_priority_t::MN_REQUEST_PRIORITY_DEFAULT,
        RequestPriority::Highest => sys::mn_request_priority_t::MN_REQUEST_PRIORITY_HIGHEST,
        RequestPriority::Medium => sys::mn_request_priority_t::MN_REQUEST_PRIORITY_MEDIUM,
        RequestPriority::Low => sys::mn_request_priority_t::MN_REQUEST_PRIORITY_LOW,
        RequestPriority::Lowest => sys::mn_request_priority_t::MN_REQUEST_PRIORITY_LOWEST,
        RequestPriority::Idle => sys::mn_request_priority_t::MN_REQUEST_PRIORITY_IDLE,
    }
}

unsafe fn shared<'a>(user_data: *mut std::ffi::c_void) -> &'a RequestShared {
    unsafe { &*user_data.cast::<RequestShared>() }
}

fn release_callback_ref(user_data: *const RequestShared) {
    let shared = unsafe { &*user_data };
    if shared.callback_ref_live.swap(false, Ordering::AcqRel) {
        unsafe { Arc::decrement_strong_count(user_data) };
    }
}

unsafe extern "C" fn on_response(
    user_data: *mut std::ffi::c_void,
    _request: *mut sys::mn_request_t,
    status_code: i32,
    reason_phrase: *const i8,
    reason_phrase_length: usize,
    header_fields: *const sys::mn_header_t,
    header_field_count: usize,
    headers: *const i8,
    headers_length: usize,
) {
    let shared = unsafe { shared(user_data) };
    // Copy before the callback returns: the Core borrows all three for the call.
    let reason = copy_utf8(reason_phrase, reason_phrase_length);
    let fields = copy_header_fields(header_fields, header_field_count);
    let raw = copy_bytes(headers.cast(), headers_length);
    if catch_unwind(AssertUnwindSafe(|| {
        let mut state = lock(&shared.state);
        state.response = Some(ResponseHead {
            status_code,
            reason_phrase: reason,
            header_fields: fields,
            raw_headers: raw,
        });
        let wakeups = shared.notify(&mut state);
        drop(state);
        wakeups.wake();
        shared.schedule_event();
    }))
    .is_err()
    {
        shared.callback_panicked();
    }
}

unsafe extern "C" fn on_body(
    user_data: *mut std::ffi::c_void,
    _request: *mut sys::mn_request_t,
    data: *const u8,
    data_length: usize,
) -> sys::mn_read_disposition_t {
    let shared = unsafe { shared(user_data) };
    match catch_unwind(AssertUnwindSafe(|| {
        let mut state = lock(&shared.state);
        let was_paused = state.read_paused;
        // An abandoned queue has no consumer, so storing the chunk would only
        // grow memory that nothing drains. Keep reading and let the Core finish.
        // A taken buffer costs the Core one fresh allocation for the next read,
        // so it is only worth it while the queue is under the ceiling. Once the
        // consumer has stopped draining, copying is the cheaper choice AND it
        // is the only one that can pause: MN_READ_TAKE_BUFFER means "keep
        // reading", so a taken chunk at the ceiling left the queue growing with
        // no limit -- measured, a consumer stalled for 2 s let the server push
        // 57.81 MiB against 0.94 MiB on the lending path.
        let take = may_take_buffer(
            state.take_body_buffers,
            state.body_bytes,
            !data.is_null(),
            data_length,
        );
        let handle = state.public_handle;
        let mut took = false;
        if !state.body_abandoned {
            let chunk = if take {
                took = true;
                BodyChunk::Taken(TakenChunk {
                    request: handle,
                    data,
                    len: data_length,
                })
            } else {
                BodyChunk::Owned(copy_bytes(data, data_length))
            };
            state.body.push_back(chunk);
            state.body_bytes = state.body_bytes.saturating_add(data_length);
            state.body_peak = state.body_peak.max(state.body_bytes);
        }
        // Never pause after a terminal result: nothing would resume the request.
        // An abandoned queue needs no separate check here: it never accumulates
        // bytes, so `body_bytes` stays 0 and this cannot fire for it.
        let pause = state.body_bytes >= BODY_BUFFER_LIMIT && state.terminal.is_none();
        if pause && !was_paused {
            state.body_pauses = state.body_pauses.saturating_add(1);
        }
        state.read_paused |= pause;
        let wakeups = shared.notify(&mut state);
        drop(state);
        wakeups.wake();
        shared.schedule_event();
        (pause, took)
    })) {
        // A paused chunk is always copied, so the two never collide:
        // take requires being under the ceiling, and pause is only set
        // at or above it.
        Ok((_, true)) => sys::mn_read_disposition_t::MN_READ_TAKE_BUFFER,
        Ok((true, false)) => sys::mn_read_disposition_t::MN_READ_PAUSE,
        Ok((false, false)) => sys::mn_read_disposition_t::MN_READ_CONTINUE,
        Err(_) => {
            shared.callback_panicked();
            // Keep reading so a panicking consumer cannot strand the Core
            // request in a paused state that nothing will resume.
            sys::mn_read_disposition_t::MN_READ_CONTINUE
        }
    }
}

unsafe extern "C" fn on_redirect(
    user_data: *mut std::ffi::c_void,
    _request: *mut sys::mn_request_t,
    status_code: i32,
    header_fields: *const sys::mn_header_t,
    header_field_count: usize,
    headers: *const i8,
    headers_length: usize,
    new_url: *const i8,
    new_url_length: usize,
    new_method: *const i8,
    new_method_length: usize,
) {
    let shared = unsafe { shared(user_data) };
    if catch_unwind(AssertUnwindSafe(|| {
        let mut state = lock(&shared.state);
        state.redirects.push_back(Redirect {
            status_code,
            fields: copy_header_fields(header_fields, header_field_count),
            headers: copy_bytes(headers.cast(), headers_length),
            new_url: copy_string(new_url, new_url_length),
            new_method: copy_string(new_method, new_method_length),
        });
        let wakeups = shared.notify(&mut state);
        drop(state);
        wakeups.wake();
        shared.schedule_event();
    }))
    .is_err()
    {
        shared.callback_panicked();
    }
}

unsafe extern "C" fn on_complete(
    user_data: *mut std::ffi::c_void,
    _request: *mut sys::mn_request_t,
    result: sys::mn_result_t,
    net_error: i32,
) {
    let shared = unsafe { shared(user_data) };
    if catch_unwind(AssertUnwindSafe(|| {
        let mut state = lock(&shared.state);
        state.terminal = Some(if result == sys::mn_result_t::MN_OK {
            Ok(net_error)
        } else {
            Err(RequestError {
                error: result.into(),
                net_error,
            })
        });
        let wakeups = shared.notify(&mut state);
        drop(state);
        wakeups.wake();
        shared.schedule_event();
    }))
    .is_err()
    {
        shared.callback_panicked();
    }
    release_callback_ref(user_data.cast());
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wait_for_redirect_preserves_the_net_error() {
        // The manual-redirect path used to unwrap `RequestError` down to its
        // `.error` category, so a -111 tunnel failure surfaced as the bare word
        // "Proxy" while the follow-redirect path named ERR_TUNNEL_CONNECTION_FAILED.
        // The net_error field is the only place that code lives.
        let error = RequestError {
            error: Error::Proxy,
            net_error: -111,
        };
        assert_eq!(format!("{error}"), "Proxy (Chromium net error -111)");
    }

    #[test]
    fn response_and_body_preserve_callback_order() {
        let shared = Arc::new(RequestShared::new());
        // Two fields, one of them duplicated: the array must survive both.
        let fields = [
            sys::mn_header_t {
                name: b"Set-Cookie".as_ptr().cast(),
                name_length: 10,
                value: b"a=1".as_ptr().cast(),
                value_length: 3,
            },
            sys::mn_header_t {
                name: b"Set-Cookie".as_ptr().cast(),
                name_length: 10,
                value: b"b=2".as_ptr().cast(),
                value_length: 3,
            },
        ];
        let user_data = Arc::into_raw(Arc::clone(&shared)).cast_mut().cast();
        unsafe {
            on_response(
                user_data,
                std::ptr::null_mut(),
                200,
                b"OK".as_ptr().cast(),
                2,
                fields.as_ptr(),
                fields.len(),
                b"h\n".as_ptr().cast(),
                2,
            );
            on_body(user_data, std::ptr::null_mut(), b"body".as_ptr(), 4);
            on_complete(user_data, std::ptr::null_mut(), sys::mn_result_t::MN_OK, 0);
        }
        // Asserted against the shared state rather than through ResponseStream:
        // building one needs a live Core request handle, which these offline
        // tests do not have.
        let mut state = lock(&shared.state);
        let head = state.response.take().unwrap();
        assert_eq!(head.status_code, 200);
        assert_eq!(head.raw_headers, b"h\n");
        // The reason phrase is its own ABI parameter now.
        assert_eq!(head.reason_phrase, "OK");
        // Duplicates and order both survive: Set-Cookie depends on them.
        assert_eq!(head.header_fields.len(), 2);
        assert_eq!(head.header_fields[0].name, "Set-Cookie");
        assert_eq!(head.header_fields[0].value, "a=1");
        assert_eq!(head.header_fields[1].value, "b=2");
        assert_eq!(
            take_body(&mut state).unwrap().unwrap().unwrap().as_slice(),
            b"body"
        );
        assert!(take_body(&mut state).unwrap().is_none());
        drop(state);
        assert!(!shared.callback_ref_live.load(Ordering::Acquire));
    }

    #[test]
    fn body_pauses_at_the_ceiling_and_resumes_after_draining() {
        let shared = Arc::new(RequestShared::new());
        let user_data = Arc::into_raw(Arc::clone(&shared)).cast_mut().cast();
        let chunk = vec![0u8; BODY_BUFFER_LIMIT / 2];

        // The first half-ceiling chunk keeps Core reading; the second reaches the
        // ceiling and must pause instead of blocking this thread.
        let first =
            unsafe { on_body(user_data, std::ptr::null_mut(), chunk.as_ptr(), chunk.len()) };
        assert_eq!(first, sys::mn_read_disposition_t::MN_READ_CONTINUE);
        let second =
            unsafe { on_body(user_data, std::ptr::null_mut(), chunk.as_ptr(), chunk.len()) };
        assert_eq!(second, sys::mn_read_disposition_t::MN_READ_PAUSE);
        {
            let state = lock(&shared.state);
            assert!(state.read_paused);
            assert_eq!(state.body_pauses, 1);
            assert_eq!(state.body_peak, BODY_BUFFER_LIMIT);
        }

        // Draining one chunk drops below the ceiling and asks for a resume once.
        let mut state = lock(&shared.state);
        assert!(take_body(&mut state).is_some());
        assert!(clear_pause(&mut state));
        assert!(!clear_pause(&mut state));
        assert!(!state.read_paused);
        // The high-water mark and the pause count survive the drain.
        assert_eq!(state.body_peak, BODY_BUFFER_LIMIT);
        assert_eq!(state.body_pauses, 1);
        drop(state);

        release_callback_ref(user_data.cast());
    }

    #[test]
    fn a_dropped_stream_cancels_only_while_the_request_is_running() {
        let shared = Arc::new(RequestShared::new());
        let user_data = Arc::into_raw(Arc::clone(&shared)).cast_mut().cast();

        // Still running: dropping the queue must cancel, because nothing will
        // drain it and the Core would otherwise read the body to EOF.
        assert!(shared.body_needs_cancel());
        unsafe { on_complete(user_data, std::ptr::null_mut(), sys::mn_result_t::MN_OK, 0) };
        // Terminal reached: a cancel here would be answered with
        // MN_ERROR_INVALID_STATE, so the drop must not ask for one.
        assert!(!shared.body_needs_cancel());
    }

    #[test]
    fn body_never_pauses_after_a_terminal_result() {
        let shared = Arc::new(RequestShared::new());
        let user_data = Arc::into_raw(Arc::clone(&shared)).cast_mut().cast();
        unsafe { on_complete(user_data, std::ptr::null_mut(), sys::mn_result_t::MN_OK, 0) };

        // A pause here would strand the Core request: no consumer resume can
        // follow a terminal callback.
        let chunk = vec![0u8; BODY_BUFFER_LIMIT + 1];
        let disposition =
            unsafe { on_body(user_data, std::ptr::null_mut(), chunk.as_ptr(), chunk.len()) };
        assert_eq!(disposition, sys::mn_read_disposition_t::MN_READ_CONTINUE);
        {
            let state = lock(&shared.state);
            assert!(!state.read_paused);
            assert_eq!(state.body_pauses, 0);
        }
        assert!(!shared.callback_ref_live.load(Ordering::Acquire));
    }

    #[test]
    fn event_hook_runs_without_the_callback_lock_held() {
        let shared = Arc::new(RequestShared::new());
        let observed = Arc::new(AtomicBool::new(false));
        let hook_shared = Arc::downgrade(&shared);
        let hook_observed = Arc::clone(&observed);
        shared.set_event_callback(Arc::new(move || {
            let Some(shared) = hook_shared.upgrade() else {
                return;
            };
            // A binding hook acquires the host runtime lock here, so the caller
            // must no longer hold `event_callback`.
            let free = shared.event_callback.try_lock().is_ok();
            hook_observed.store(free, Ordering::Release);
        }));

        let user_data = Arc::into_raw(Arc::clone(&shared)).cast_mut().cast();
        unsafe { on_body(user_data, std::ptr::null_mut(), b"x".as_ptr(), 1) };
        release_callback_ref(user_data.cast());

        assert!(
            observed.load(Ordering::Acquire),
            "schedule_event held event_callback while invoking the hook"
        );
    }

    #[test]
    fn sync_callback_fast_path_does_not_wait_for_empty_hook_mutex() {
        use std::sync::mpsc;
        use std::time::Duration;

        let shared = Arc::new(RequestShared::new());
        let (locked_tx, locked_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let holder = Arc::clone(&shared);
        let holder_thread = std::thread::spawn(move || {
            let _guard = lock(&holder.event_callback);
            locked_tx.send(()).unwrap();
            release_rx.recv().unwrap();
        });
        locked_rx.recv().unwrap();

        let scheduled = Arc::clone(&shared);
        let (done_tx, done_rx) = mpsc::channel();
        let caller_thread = std::thread::spawn(move || {
            scheduled.schedule_event();
            done_tx.send(()).unwrap();
        });
        let returned_without_lock = done_rx.recv_timeout(Duration::from_secs(1)).is_ok();
        release_tx.send(()).unwrap();
        holder_thread.join().unwrap();
        caller_thread.join().unwrap();
        assert!(
            returned_without_lock,
            "a synchronous callback touched the empty event-hook mutex"
        );
    }

    #[test]
    fn callback_flag_tracks_serialized_install_and_clear() {
        let shared = Arc::new(RequestShared::new());
        assert!(!shared.event_callback_installed.load(Ordering::Acquire));
        shared.set_event_callback(Arc::new(|| {}));
        assert!(shared.event_callback_installed.load(Ordering::Acquire));
        shared.schedule_event();
        shared.clear_event_callback();
        assert!(!shared.event_callback_installed.load(Ordering::Acquire));
        shared.schedule_event();
        assert!(lock(&shared.event_callback).is_none());
    }

    #[test]
    fn concurrent_hook_replacement_and_clear_leave_flag_consistent() {
        let shared = Arc::new(RequestShared::new());
        let mut workers = Vec::new();
        for index in 0..4 {
            let shared = Arc::clone(&shared);
            workers.push(std::thread::spawn(move || {
                for _ in 0..250 {
                    if index % 2 == 0 {
                        shared.set_event_callback(Arc::new(|| {}));
                    } else {
                        shared.clear_event_callback();
                    }
                    shared.schedule_event();
                }
            }));
        }
        for worker in workers {
            worker.join().unwrap();
        }
        let present = lock(&shared.event_callback).is_some();
        assert_eq!(
            shared.event_callback_installed.load(Ordering::Acquire),
            present
        );
    }

    #[test]
    fn a_panicking_hook_does_not_remove_its_replacement() {
        use std::sync::mpsc;

        let shared = Arc::new(RequestShared::new());
        let (entered_tx, entered_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let release_rx = std::sync::Mutex::new(release_rx);
        shared.set_event_callback(Arc::new(move || {
            entered_tx.send(()).unwrap();
            release_rx.lock().unwrap().recv().unwrap();
            panic!("old hook exploded");
        }));

        let scheduled = Arc::clone(&shared);
        let worker = std::thread::spawn(move || scheduled.schedule_event());
        entered_rx.recv().unwrap();
        let replacements = Arc::new(AtomicBool::new(false));
        let count = Arc::clone(&replacements);
        shared.set_event_callback(Arc::new(move || {
            count.store(true, Ordering::SeqCst);
        }));
        release_tx.send(()).unwrap();
        worker.join().unwrap();

        assert!(lock(&shared.event_callback).is_some());
        assert!(shared.event_callback_installed.load(Ordering::Acquire));
        shared.schedule_event();
        assert!(replacements.load(Ordering::SeqCst));
    }

    #[test]
    fn a_lost_wakeup_does_not_pin_a_waiter_forever() {
        // What this guards: a wakeup that never arrives even though the state
        // already holds the answer. Condvar::wait only re-checks its predicate
        // when woken, so a lost notify parks the waiter until the next unrelated
        // one -- and if none comes, forever. A bounded park re-checks on its
        // own, so the answer is picked up within one slice.
        //
        // What this does NOT claim: a request whose terminal callback never
        // arrives still waits, because the state never changes at all. That is
        // a caller asking for no deadline, and the Core owns that policy.
        //
        // The answer is written AFTER the waiter is parked, otherwise the loop
        // would find it on entry and never exercise the wait.
        let shared = Arc::new(RequestShared::new());
        let waiter = Arc::clone(&shared);
        let handle = std::thread::spawn(move || {
            let mut state = lock(&waiter.state);
            let started = std::time::Instant::now();
            loop {
                if state.terminal.is_some() {
                    return started.elapsed();
                }
                let (next, _) = waiter
                    .changed
                    .wait_timeout(state, crate::WAIT_SLICE)
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                state = next;
            }
        });

        // Let the waiter park, then publish the answer without notifying:
        // this is exactly the lost-wakeup shape.
        std::thread::sleep(std::time::Duration::from_millis(50));
        {
            let mut state = lock(&shared.state);
            state.terminal = Some(Ok(204));
        }

        let elapsed = handle.join().expect("join");
        assert!(
            elapsed < crate::WAIT_SLICE * 3,
            "a parked waiter must re-check on its own, but it took {:?}",
            elapsed
        );
    }
}

#[cfg(test)]
mod abi_regressions {
    use super::*;
    use std::sync::atomic::AtomicUsize;
    use std::task::{RawWaker, RawWakerVTable, Waker};
    use std::time::Duration;

    /// A waker whose wake path re-enters the state mutex, the way an inline
    /// poll does. Waking this while the state lock is held deadlocks.
    fn reentrant_waker(shared: Arc<RequestShared>, hits: Arc<AtomicUsize>) -> Waker {
        unsafe fn clone(data: *const ()) -> RawWaker {
            let inner = unsafe { &*(data as *const (Arc<RequestShared>, Arc<AtomicUsize>)) };
            let boxed = Box::new((Arc::clone(&inner.0), Arc::clone(&inner.1)));
            RawWaker::new(Box::into_raw(boxed) as *const (), &VTABLE)
        }
        unsafe fn wake(data: *const ()) {
            let boxed =
                unsafe { Box::from_raw(data as *mut (Arc<RequestShared>, Arc<AtomicUsize>)) };
            boxed.1.fetch_add(1, Ordering::SeqCst);
            let _guard = lock(&boxed.0.state);
        }
        unsafe fn wake_by_ref(data: *const ()) {
            let inner = unsafe { &*(data as *const (Arc<RequestShared>, Arc<AtomicUsize>)) };
            inner.1.fetch_add(1, Ordering::SeqCst);
            let _guard = lock(&inner.0.state);
        }
        unsafe fn drop_fn(data: *const ()) {
            drop(unsafe { Box::from_raw(data as *mut (Arc<RequestShared>, Arc<AtomicUsize>)) });
        }
        static VTABLE: RawWakerVTable = RawWakerVTable::new(clone, wake, wake_by_ref, drop_fn);
        let boxed = Box::new((shared, hits));
        unsafe { Waker::from_raw(RawWaker::new(Box::into_raw(boxed) as *const (), &VTABLE)) }
    }

    #[test]
    fn notify_does_not_wake_the_waker_under_the_state_lock() {
        let shared = Arc::new(RequestShared::new());
        let hits = Arc::new(AtomicUsize::new(0));
        {
            let mut state = lock(&shared.state);
            state.body_waker = Some(reentrant_waker(Arc::clone(&shared), Arc::clone(&hits)));
        }

        let (tx, rx) = std::sync::mpsc::channel();
        let worker = Arc::clone(&shared);
        std::thread::spawn(move || {
            let mut state = lock(&worker.state);
            let wakeups = worker.notify(&mut state);
            drop(state);
            wakeups.wake();
            let _ = tx.send(());
        });

        // Pre-fix this blocked forever: wake() re-entered the mutex the worker
        // still held.
        rx.recv_timeout(Duration::from_secs(5))
            .expect("notify() woke the waker while the state lock was held");
        assert_eq!(hits.load(Ordering::SeqCst), 1, "the waker ran exactly once");
    }

    #[test]
    fn every_supplied_deadline_survives_the_millisecond_field() {
        // The ABI reads 0 as "no deadline" (request.cc arms the timer only when
        // timeout_ms_ > 0), so no supplied duration may encode to it -- not a
        // sub-millisecond one, and not Duration::ZERO either. ZERO is the
        // strongest request to stop, so mapping it to "wait forever" inverted
        // the caller's meaning.
        assert_eq!(timeout_ms(Some(Duration::from_nanos(1))), 1);
        assert_eq!(timeout_ms(Some(Duration::from_micros(999))), 1);
        assert_eq!(timeout_ms(Some(Duration::from_micros(1000))), 1);
        assert_eq!(timeout_ms(Some(Duration::from_millis(1500))), 1500);
        assert_eq!(timeout_ms(Some(Duration::ZERO)), 1);
        // Only "no deadline supplied" is encoded as 0.
        assert_eq!(timeout_ms(None), 0);
        // The mapping is monotonic: Some(_) is always a real deadline.
        for nanos in [0u64, 1, 999_999, 1_000_000, 1_000_000_000] {
            assert!(timeout_ms(Some(Duration::from_nanos(nanos))) >= 1);
        }
    }

    #[test]
    fn borrowed_upload_rejects_conflicting_sources() {
        let engine = Engine::new(crate::EngineConfig::default()).expect("engine");
        for upload in [Upload::Chunked, Upload::Fixed(Vec::new())] {
            let mut config = RequestConfig::get("http://127.0.0.1/");
            config.upload = upload;
            assert!(matches!(
                engine.request_with_body(config, b"payload"),
                Err(Error::InvalidArgument)
            ));
        }
    }

    fn queued_stream(
        chunks: Vec<Vec<u8>>,
        terminal: Option<Result<i32, RequestError>>,
    ) -> ResponseStream {
        // A real, unstarted handle exercises the stream methods and Drop. No
        // network request is made; the queue is populated as callbacks do.
        let engine = crate::Engine::new(crate::EngineConfig::default()).expect("engine");
        let request = engine
            .request(RequestConfig::get("http://127.0.0.1/"))
            .expect("request");
        let shared = Arc::clone(&request.0.shared);
        {
            let mut state = lock(&shared.state);
            state.body_bytes = chunks.iter().map(Vec::len).sum();
            state.body = chunks.into_iter().map(BodyChunk::Owned).collect();
            state.terminal = terminal;
        }
        ResponseStream { shared, request }
    }

    #[test]
    fn collecting_a_single_chunk_reuses_its_allocation() {
        let mut first = Vec::with_capacity(4096);
        first.extend_from_slice(b"single chunk");
        let allocation = first.as_ptr();
        let capacity = first.capacity();
        let mut stream = queued_stream(vec![first], Some(Ok(200)));
        let body = stream.blocking_read_to_end().expect("body");
        assert_eq!(body, b"single chunk");
        assert_eq!(body.as_ptr(), allocation, "the first chunk was copied");
        assert_eq!(body.capacity(), capacity);
        assert!(stream.blocking_read_to_end().expect("EOF").is_empty());
    }

    #[test]
    fn collecting_chunks_preserves_order_and_reports_errors() {
        let mut stream = queued_stream(
            vec![b"first".to_vec(), Vec::new(), b"last".to_vec()],
            Some(Ok(200)),
        );
        assert_eq!(stream.blocking_read_to_end().expect("body"), b"firstlast");
        let failure = RequestError {
            error: Error::Network,
            net_error: -100,
        };
        let mut stream = queued_stream(vec![b"partial".to_vec()], Some(Err(failure)));
        assert_eq!(stream.blocking_read_to_end().unwrap_err(), failure);
        assert!(stream.blocking_next().is_none(), "error is consumed once");
    }

    #[test]
    fn chunk_conversion_uses_the_original_storage_outside_the_queue_lock() {
        let bytes = b"direct conversion".to_vec();
        let allocation = bytes.as_ptr();
        let mut stream = queued_stream(vec![bytes], Some(Ok(200)));
        let shared = Arc::clone(&stream.shared);
        let converted = stream
            .try_next_with(|bytes| {
                let state = shared
                    .state
                    .try_lock()
                    .expect("conversion holds queue lock");
                assert_eq!(state.body_bytes, 0);
                assert_eq!(bytes.as_ptr(), allocation);
                bytes.to_vec()
            })
            .expect("ready")
            .expect("chunk")
            .expect("bytes");
        assert_eq!(converted, b"direct conversion");
        assert!(stream
            .try_next_with(|_| panic!("converter called at EOF"))
            .expect("EOF")
            .is_none());
    }

    #[test]
    fn a_panicking_converter_leaves_the_remaining_stream_readable() {
        let mut stream = queued_stream(
            vec![b"consumed".to_vec(), b"remaining".to_vec()],
            Some(Ok(200)),
        );
        assert!(catch_unwind(AssertUnwindSafe(|| {
            stream.try_next_with(|_| panic!("conversion failed"));
        }))
        .is_err());
        assert_eq!(
            stream.blocking_read_to_end().expect("remaining body"),
            b"remaining"
        );
    }

    #[test]
    fn chunk_conversion_does_not_run_without_bytes() {
        let mut stream = queued_stream(Vec::new(), None);
        assert!(stream
            .try_next_with(|_| panic!("converter called without an event"))
            .is_none());
        let failure = RequestError {
            error: Error::Canceled,
            net_error: 0,
        };
        lock(&stream.shared.state).terminal = Some(Err(failure));
        assert_eq!(
            stream
                .try_next_with(|_| panic!("converter called on error"))
                .expect("ready")
                .expect("error"),
            Err(failure)
        );
    }

    #[test]
    fn a_taken_chunk_is_only_used_below_the_ceiling() {
        // Calls the same rule on_body uses. An earlier version of this test only
        // compared two integers, so removing the guard from on_body left it
        // green -- it asserted the constant, not the decision.
        assert!(may_take_buffer(true, BODY_BUFFER_LIMIT - 1, true, 1024));
        assert!(
            !may_take_buffer(true, BODY_BUFFER_LIMIT, true, 1024),
            "at the ceiling the chunk must be copied so it can pause"
        );
        assert!(!may_take_buffer(false, 0, true, 1024), "opt-in only");
        assert!(!may_take_buffer(true, 0, false, 1024), "needs a buffer");
        assert!(!may_take_buffer(true, 0, true, 0), "needs bytes");
    }

    #[test]
    fn an_owned_chunk_reports_its_length() {
        let chunk = BodyChunk::Owned(vec![7u8; 32]);
        assert_eq!(chunk.len(), 32);
        assert_eq!(chunk.into_bytes(), vec![7u8; 32]);
    }

    #[test]
    fn a_taken_chunk_with_no_handle_releases_nothing() {
        // Drop skips the ABI call for a null pointer, so this exercises the
        // path without a live Core request.
        let chunk = TakenChunk {
            request: std::ptr::null_mut(),
            data: std::ptr::null(),
            len: 0,
        };
        assert!(chunk.as_slice().is_empty());
        drop(chunk);
    }

    #[test]
    fn take_body_buffers_defaults_to_off() {
        assert!(!RequestConfig::get("http://example.test/").take_body_buffers);
        assert!(
            !RequestConfig::get("http://example.test/")
                .strip_authorization_on_cross_origin_redirect
        );
    }

    #[test]
    fn a_panicking_event_hook_does_not_escape_the_callback() {
        // schedule_event runs on a Core callback thread. An unguarded panic
        // there unwinds into `extern "C"`, which cannot unwind, so the runtime
        // aborts the host process. Measured before the guard: SIGABRT in 6/6
        // runs of a program that only installed a panicking hook.
        let shared = Arc::new(RequestShared::new());
        let panics = Arc::new(AtomicUsize::new(0));
        let counter = Arc::clone(&panics);
        shared.set_event_callback(Arc::new(move || {
            counter.fetch_add(1, Ordering::SeqCst);
            panic!("hook exploded");
        }));

        // Must return rather than abort.
        shared.schedule_event();

        assert_eq!(panics.load(Ordering::SeqCst), 1, "the hook ran once");
        assert!(
            lock(&shared.event_callback).is_none(),
            "the broken hook is dropped so it cannot re-run on every callback"
        );
        assert!(!shared.event_callback_installed.load(Ordering::Acquire));
        let state = lock(&shared.state);
        match state.terminal {
            Some(Err(error)) => assert_eq!(error.error, Error::CallbackPanic),
            _ => panic!("a panicking hook must record Error::CallbackPanic"),
        }
    }

    #[test]
    fn dropping_the_body_stream_never_strands_a_paused_request() {
        // A drop while on_body had answered MN_READ_PAUSE left the Core waiting
        // for a resume_read that only a live consumer sends, so the request
        // never completed. Against an 8 MiB body it was still unfinished after
        // 6 s. The fix marks the queue abandoned, which stops the pause.
        let shared = Arc::new(RequestShared::new());
        let user_data = Arc::into_raw(Arc::clone(&shared)).cast_mut().cast();
        let chunk = vec![0u8; BODY_BUFFER_LIMIT];
        let paused =
            unsafe { on_body(user_data, std::ptr::null_mut(), chunk.as_ptr(), chunk.len()) };
        assert_eq!(paused, sys::mn_read_disposition_t::MN_READ_PAUSE);
        assert!(lock(&shared.state).read_paused);

        // This is what ResponseStream::drop runs. Building a real ResponseStream
        // here would need a live Core handle (RequestInner::drop releases it),
        // so the Drop -> abandon_body wiring is covered end to end by the
        // 8 MiB integration probe instead of by this offline unit test.
        assert!(
            shared.abandon_body(),
            "an abandoned queue must report that Core reads need a resume"
        );
        assert!(lock(&shared.state).body_abandoned);

        // A later chunk must neither be buffered nor pause again.
        let later =
            unsafe { on_body(user_data, std::ptr::null_mut(), chunk.as_ptr(), chunk.len()) };
        assert_eq!(later, sys::mn_read_disposition_t::MN_READ_CONTINUE);
        let state = lock(&shared.state);
        assert!(
            !state.read_paused,
            "nothing can lift a pause with no consumer"
        );
        assert!(state.body.is_empty(), "an abandoned queue stores nothing");
        drop(state);

        release_callback_ref(user_data.cast());
    }
}
