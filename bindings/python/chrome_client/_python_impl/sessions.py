"""Sessions.

One ``Session`` owns one Chromium engine per distinct configuration it is asked
for, and keeps them (see ``engine.EngineCache``).  That is what makes a session a
session: the engine holds the connection pool, the TLS session cache, and the
cookie store, so reusing it is what preserves server-side state across requests.

Cookie handling is a two-store problem described in ``cookies.py``.  The short
version, as implemented in ``_outgoing_cookie_header``: the Core's store wins
whenever it holds a cookie for the target URL, so the facade sends a ``Cookie``
header only when the store would send nothing, and rebuilds the engine (dropping
its store) when the caller's jar and the store disagree.
"""

import asyncio
import http.cookiejar as cookielib
import math
import operator
import os
import random
import queue
import threading
import time
import warnings
import weakref
from collections import OrderedDict, deque
from urllib.parse import unquote, urljoin, urlsplit

try:
    from collections.abc import Mapping
except ImportError:  # Python 3.6
    from collections import Mapping

from . import multipart as _multipart
from ._native import native as _native
from .browser_headers import (_effective_platform, browser_headers, default_accept_language,
                              full_header_order as browser_header_order)
from .auth import build_auth
from .cookies import RequestsCookieJar, cookiejar_from_dict, merge_cookies
from .engine import (CAPABILITY_QUIC_PROXY, DEFAULT_MAX_ENGINES,
                     EngineCache, EngineConfig, EngineSlot, SessionBinding,
                     capabilities)
from .exceptions import (ImpersonateError, InvalidProxyURL, InvalidURL, ProxyError,
                         RequestException, ResponseTooLarge, SessionClosed,
                         SSLError, Timeout, TooManyRedirects,
                         UnsupportedFeature, map_native_error)
from .impersonate import (default_impersonate, default_priority,
                          normalize_http_version, normalize_impersonate,
                          validate_extra_fp)
from .models import (PreparedRequest, Request, Response, AsyncResponse,
                     build_url,
                     DEFAULT_REDIRECT_LIMIT,
                     _headers_from_fields, _negotiated_http_version, compose_status_line,
                     ech_of, parse_raw_headers,
                     reason_from_status_line)
from .structures import CaseInsensitiveDict, Headers
from .utils import (check_header_validity, default_headers as _default_headers,
                    _environment_proxy_for_url,
                    _resolve_proxies_with_environment, environ_proxy_map,
                    get_netrc_auth, resolve_proxies,
                    should_bypass_proxies, to_key_val_list)

#: Ceiling on the events drained from the Core per event-loop wakeup.
#:
#: A CEILING, not a target.  The Core posts one event per read, so draining a
#: single response gets one event per call: measured on a 4 MiB body, 156
#: ``poll_events`` calls carrying 159 events, batch sizes {1: 154, 5: 1}.  The
#: batching that does happen comes from OTHER requests that are ready at the same
#: instant -- 64 concurrent 1 KiB responses gave {1: 101, 2: 26, 3: 13}.
#:
#: So the per-chunk loop round trip is still paid.  Removing it needs the Core to
#: coalesce its own events, not a larger number here: raising this changes
#: nothing, because the queue is empty (not the ceiling) when a single-response
#: drain ends.  See docs/NEXT_STEPS.md, "提案 2：批量唤醒投递".
ASYNC_POLL_BATCH = 64

#: Compiled header sets a session keeps.  A crawler presents the same profile,
#: the same field values and a handful of origins, so the entries that matter
#: are few; the ceiling exists to bound memory when a caller varies a field
#: per request, where every entry would miss anyway.
_HEADER_CACHE_SIZE = 512
_ADAPTER_MISSING = object()
_ENVIRONMENT_UNSET = object()

#: Endpoints the learned cache policy remembers.  Bounded so a crawl over
#: generated paths cannot grow the table without limit; the entries that matter
#: are the repeated endpoints, and those are few.
_CACHE_HINT_SIZE = 2048

_SEND_OPTION_KEYS = frozenset({
    "timeout", "proxies", "stream", "verify", "cert", "impersonate",
    "proxy", "http_version", "allow_redirects", "max_response_bytes",
    "default_encoding", "discard_cookies", "retry", "cache_mode",
    "priority", "content_callback", "raise_for_status",
})

#: Optional request arguments read from the locals() snapshot.  The normal
#: request path has every one of these keys, so itemgetter keeps the extraction
#: in C; the compatibility fallback below preserves partial mapping support.
_PREPARE_CALL_FIELDS = (
    "request_context", "extra_fp", "headers", "data", "files", "content",
    "json", "params", "auth", "cookies", "hooks", "allow_redirects",
    "stream", "max_response_bytes", "impersonate", "priority", "retry",
    "proxy", "proxies", "verify", "cert", "http_version", "timeout",
    "cache_mode", "default_encoding", "content_callback",
    "raise_for_status", "discard_cookies",
)
_PREPARE_CALL_GET = operator.itemgetter(*_PREPARE_CALL_FIELDS)

#: Hops Chromium follows inside one ``URLRequest``, from
#: ``net::URLRequest::kMaxRedirects`` (net/url_request/url_request.h:110:
#: "If request's redirect count is twenty, return a network error"). The Core
#: installs no redirect limit of its own -- core/source/request.cc leaves
#: Chromium's ``redirect_limit_`` at its default -- so this is the ceiling of the
#: native follow path, and the facade must not claim more. A ``max_redirects``
#: at or above it raises UnsupportedFeature instead of letting Chromium fail
#: at hop 21 with a limit the caller never set.
#:
#: ``models.DEFAULT_REDIRECT_LIMIT`` (30) is deliberately NOT used here. It is
#: requests' own default and a public name callers import, so it stays in
#: ``models``; but adopting it as this session's default would promise 30 hops
#: from a build that stops at 20. ``max_redirects=None`` means "Chromium's
#: ceiling", which is the only default this build can actually honour.
CHROMIUM_MAX_REDIRECTS = 20

#: Bytes buffered per streaming async response before the reader is throttled.
STREAM_BUFFER_LIMIT = 1024 * 1024

#: Planning unit for the last events of a streaming drain.
#:
#: ``poll_events`` returns chunks, not bytes, so a full ``ASYNC_POLL_BATCH`` can
#: overshoot the Python watermark by 64 chunks.  Measured with 64 KiB chunks:
#: ``python_peak`` was 2,097,152 bytes for a 1 MiB limit (2.00x).  When the
#: remaining headroom is smaller than a full batch, narrow the poll so one
#: event is the most that can cross the limit.  The Core's read buffer is the
#: floor for this estimate; the exact chunk size is only known after ``poll_events``.
STREAM_POLL_CHUNK_BUDGET = 64 * 1024


#: Chromium derives the Referer from `URLRequest::SetReferrer`, not from the
#: extra headers. The Core routes a caller-supplied Referer there
#: (core/source/request.cc), so the value reaches the wire through the same
#: path a real Chrome uses.


def _forbidden_ws_headers(names):
    """Returns the handshake fields the Core refuses, in the caller's order.

    The set is the Core's (MN_HEADER_SCOPE_WEBSOCKET): Chromium derives the
    Host, Origin, Upgrade, Connection and Sec-WebSocket-* fields itself, and the
    User-Agent in particular is part of the impersonated fingerprint. This asks
    instead of listing them, so the refusal and mn_websocket_create cannot
    disagree about which names those are.
    """
    return [name for name in names
            if not _header_flags(name, "websocket") & _HEADER_SETTABLE]


def _websocket_http_url(url):
    """Maps a ``ws(s)://`` URL to its HTTP equivalent for cookie matching."""
    if url.startswith("wss://"):
        return "https://" + url[len("wss://"):]
    if url.startswith("ws://"):
        return "http://" + url[len("ws://"):]
    return url


def _http_origin(parts):
    """Origin identity for adapter redirects and per-endpoint size hints."""
    try:
        port = parts.port
    except ValueError:
        return None
    if port is None:
        port = {"http": 80, "https": 443}.get(parts.scheme)
    return parts.scheme, parts.hostname or "", port


def _default_websocket_origin(url):
    """Derives the handshake ``Origin`` when the caller supplies none.

    The Core rejects an empty or opaque origin, and there is no page here to
    inherit one from, so the closest honest default is the WebSocket URL's own
    origin -- what a same-origin page connection looks like on the wire.
    """
    parts = urlsplit(_websocket_http_url(url))
    if not parts.scheme or not parts.netloc:
        raise InvalidURL("Invalid WebSocket URL %r" % (url,))
    return "%s://%s" % (parts.scheme, parts.netloc)


def _now():
    return time.monotonic()


def _elapsed(started):
    import datetime
    return datetime.timedelta(seconds=max(0.0, _now() - started))


def _check_timeout(value):
    """Validates one deadline in seconds and returns the value to send.

    ``timeout=0`` used to pass straight through. The Core installs its deadline
    timer only for a positive millisecond count (``core/source/request.cc``:
    ``if (timeout_ms_ > 0)``), so zero silently meant "no deadline at all" and
    the call ran until the server answered -- the opposite of what the caller
    asked for. requests raises ``ValueError`` for the same input, so this does
    too. A sub-millisecond deadline is rounded up to 1ms because the ABI carries
    whole milliseconds: truncating 0.0005s to 0 would recreate the same
    no-timeout hole.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("timeout must be a number of seconds, not %r" % (value,))
    if not math.isfinite(number):
        raise ValueError("timeout must be finite, not %r" % (value,))
    if number <= 0:
        raise ValueError(
            "timeout=%r is not a deadline: pass a positive number of seconds, "
            "or None to wait forever" % (value,))
    return number if number >= 0.001 else 0.001


def _split_timeout(timeout):
    """Reduces a requests deadline to the one number ABI v8 can carry.

    ABI v8 has a single deadline per request, and Chromium owns both the
    connect and the read side of it. A ``(connect, read)`` pair therefore has no
    faithful representation: the two halves cannot be told apart.

    This used to take ``max(connect, read)``, which silently deleted the only
    thing the pair is for. Measured against a server that accepts and never
    answers, ``timeout=(0.2, 10)`` waited 10.0s where requests waits 0.2s,
    and the error was ``Timeout`` rather than ``ConnectTimeout``. Silently
    honouring the larger half is exactly the degradation this project refuses
    elsewhere (``max_redirects``, ``extra_fp``), so a pair with two *different*
    values now fails closed. A pair whose halves agree is one deadline by
    definition and is accepted.
    """
    if timeout is None:
        return None
    if isinstance(timeout, (tuple, list)):
        if len(timeout) != 2:
            raise ValueError("timeout tuple must be (connect, read)")
        values = [_check_timeout(value) for value in timeout if value is not None]
        if not values:
            return None
        if len(set(values)) > 1:
            raise UnsupportedFeature(
                "timeout=(connect, read) cannot be honoured: ABI v8 carries one "
                "deadline per request and Chromium owns both halves, so %r would "
                "silently wait %r for a connection the caller capped at %r. Pass a "
                "single number instead." % (tuple(timeout), max(values), min(values)))
        return values[0]
    return _check_timeout(timeout)

def _cancel_quietly(native):
    """Cancels a Core request, ignoring "already finished".

    ``Request::Cancel`` answers ``MN_ERROR_INVALID_STATE`` once the
    request is complete (``core/source/request.cc``:142), which the pyo3 layer
    turns into a ``RuntimeError``. Cancelling during teardown must not
    replace the caller's own exception with that bookkeeping failure.
    """
    try:
        native.cancel()
    except RuntimeError:
        pass

def _validate_max_response_bytes(value):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("max_response_bytes must be a non-negative integer or None")
    return value



#: Flag bits mn_header_disposition reports (core/abi/minicronet.h).
#:
#: The rules themselves -- which name cannot be set, which cannot be removed,
#: which the "drop" policy removes -- live in the Core and nowhere else. What
#: used to live here were three copies of them (_CORE_OWNED_HEADERS,
#: _HOP_BY_HOP_HEADERS, _DROPPED_IN_DROP_POLICY); a name added to one copy was
#: silently accepted by the others, and the day two of them disagreed the same
#: request behaved differently depending on the binding that sent it. Asking
#: costs one call per name and cannot drift.
_HEADER_SETTABLE = 1
_HEADER_REMOVABLE = 2
_HEADER_DROPPED = 4
_HEADER_FLAGS_CACHE = {}
_HEADER_FLAGS_CACHE_LIMIT = 256
_HEADER_POLICY_CLEAN_CACHE = {}
_HEADER_POLICY_CLEAN_CACHE_LIMIT = 256
_HEADER_FLAGS_CACHE_LOCK = threading.Lock()
_HEADER_POLICY_CLEAN_CACHE_LOCK = threading.Lock()


def _header_flags(name, scope="request"):
    """Returns the Core's verdict for one header name, as flag bits.

    Args:
        name: The header name, in any case.
        scope: "request" or "websocket". The Core answers differently for the
            same name -- Origin is derived on a handshake and the caller's on a
            request -- so the scope is always passed, never defaulted there.

    Returns:
        The bit set above.
    """
    key = (scope, name.lower())
    cached = _HEADER_FLAGS_CACHE.get(key)
    if cached is not None:
        return cached
    flags = _native.header_flags(name, scope)
    # Reads remain lock-free. Misses serialize only the bounded-table update
    # and recheck first, so concurrent callers cannot evict an entry while
    # another thread is iterating the dictionary.
    with _HEADER_FLAGS_CACHE_LOCK:
        cached = _HEADER_FLAGS_CACHE.get(key)
        if cached is not None:
            return cached
        if len(_HEADER_FLAGS_CACHE) >= _HEADER_FLAGS_CACHE_LIMIT:
            _HEADER_FLAGS_CACHE.pop(next(iter(_HEADER_FLAGS_CACHE)))
        _HEADER_FLAGS_CACHE[key] = flags
        return flags


#: Fields Chromium inserts before it merges the caller's headers, in its order:
#: Host, Connection (Proxy-Connection through a plain proxy), Content-Length or
#: Transfer-Encoding, Pragma/Cache-Control (load flags), Authorization (proxy
#: then server) -- net/http/http_network_transaction.cc:1449-1497,
#: BuildRequestHeaders. Everything else comes from MergeFrom(extra_headers) and
#: therefore keeps the order the caller (or the captured table) gave it.
#:
#: What is observable, measured on 0.2.17's Linux Core: Pragma and Cache-Control
#: move (Chromium only inserts them itself under a cache load flag), while
#: Host/Connection/Content-Length are Chromium's own insertions -- the caller's
#: position is irrelevant because the field is written either way -- and
#: Authorization is appended by MergeFrom when Chromium has no credentials of its
#: own, so it stays last. The table is the source's order throughout, not a list
#: of fields that happen to be movable.
_WIRE_PREFIX = (
    "host",
    "connection",
    "content-length",
    "transfer-encoding",
    "pragma",
    "cache-control",
    "authorization",
)


#: Default for `header_policy` when a session does not name one.
#:
#: `"compat"` (the default): the six hop-by-hop fields -- Connection,
#: Proxy-Connection, Keep-Alive, TE, Trailer, Upgrade -- are removed and counted
#: in session.dropped_headers. Chromium can never write them: it owns the
#: connection on HTTP/1.1, and RFC 9113 8.2.2 / RFC 9114 4.2 forbid them on
#: h2/h3. A header block copied out of devtools carries
#: `Connection: keep-alive`, so refusing turned every such script into an edit.
#: Nothing else changes: Cookie, Host, Content-Length, Transfer-Encoding and
#: Accept-Encoding behave exactly as under `strict` -- dropping those too is a
#: different promise (the profile's values win), and it stays opt-in.
#:
#: `"strict"`: those six raise UnsupportedFeature instead -- the behaviour
#: before this default changed, and still what AGENTS.md section 8 asks a
#: call-forwards-to-Core path to offer.
#: `"drop"`: those six plus the five fields Chromium overwrites or owns.
#:
#: `"profile"`: keeps only the fields that profile's own capture carries and that
#: the Core can write, in capture order. A name in the capture keeps the caller's
#: value (so User-Agent or Accept can be overridden without losing the block); a
#: name the capture does not carry is removed and counted. This is the policy
#: that answers "does this request look like Chrome of version N", and it needs
#: a pinned profile: with none there is no set to keep, and it raises.
#:
#: The ABI's own zero value is MN_HEADER_POLICY_REJECT, which binds callers that
#: drive mn_request_create directly (Go/Node/C). This default is a policy choice
#: of the Python binding, and the value is passed explicitly on every request.

_DEFAULT_HEADER_POLICY = {}


def _normalize_header_allow(value):
    """Validates the extra names ``header_policy="profile"`` keeps.

    Each entry must be a header name the Core can write, because a name it cannot
    write would be promised here and then removed by the Core anyway. A name
    outside the profile's capture that is listed here is added to the allowed
    set; nothing else changes, so the policy still reproduces the capture plus
    exactly these fields.

    Args:
        value: ``None``, a string, or an iterable of strings.

    Returns:
        A tuple of the names, in the caller's order.

    Raises:
        ValueError: An entry is not a string, or is a header the Core refuses.
    """
    if value is None:
        return ()
    if isinstance(value, str):
        value = (value,)
    names = []
    for entry in value:
        if not isinstance(entry, str) or not entry:
            raise ValueError(
                "header_allow entries must be non-empty strings, not %r" % (entry,))
        if not _header_flags(entry) & _HEADER_SETTABLE:
            raise ValueError(
                "header_allow cannot name %r: Chromium never writes that field, "
                "so allowing it would promise a header the Core removes anyway"
                % (entry,))
        names.append(entry)
    return tuple(names)


def _normalize_header_policy(value):
    if value not in ("compat", "strict", "drop", "profile"):
        raise ValueError(
            "header_policy must be 'compat', 'strict', 'drop' or 'profile', "
            "not %r" % (value,))
    return value


def set_default_header_policy(policy):
    """Sets the policy new sessions get when they do not name one.

    The library default is `"compat"`; this exists so a process can pick another
    scripts does not have to repeat `header_policy="drop"` on every call. The
    CHROME_CLIENT_HEADER_POLICY environment variable does the same before any
    session exists, which is how a shell or a CI job sets it once.

    Args:
        policy: `"strict"` (refuse) or `"drop"` (remove and count).

    Raises:
        ValueError: The value is neither, so a typo cannot silently pick one.
    """
    _DEFAULT_HEADER_POLICY["value"] = _normalize_header_policy(policy)


def _default_header_policy():
    """Resolves the process default once, from the setter or the environment."""
    value = _DEFAULT_HEADER_POLICY.get("value")
    if value is None:
        value = _normalize_header_policy(
            os.environ.get("CHROME_CLIENT_HEADER_POLICY") or "compat")
        _DEFAULT_HEADER_POLICY["value"] = value
    return value


def _check_header_policy(headers, policy):
    """Fails closed for fields the Core will not write.

    The verdict is the Core's (mn_header_disposition, enforced again by
    mn_request_create under MN_HEADER_POLICY_REJECT); this only turns a bit into
    a message, because a caller needs the field names and the reason rather than
    "invalid argument".

    Called from request() (through _prepare_call) and again from both send()
    entry points, because request() is not the only way a header reaches the
    wire: a session-level session.headers["Connection"] lands in the prepared
    set during prepare_request, and the requests contract also lets a caller
    build a PreparedRequest by hand and pass it straight to send(). Both
    bypassed the guard when it lived on the request() path only -- measured
    before this moved: connection: close, keep-alive, upgrade, trailer and te
    were all sent on HTTP/1.1, which is exactly the degradation the refusal
    exists to prevent.

    Args:
        headers: The prepared request headers, or None.
        policy: "strict" raises; under "drop" the Core removes these fields
            instead, and _apply_header_policy counts them.

    Raises:
        UnsupportedFeature: A field the Core cannot write was set or removed and
            the session header_policy is "strict". The message names every
            offending field and says why it cannot work.
    """
    if headers is None or policy != "strict":
        return
    # Lower-cased because the message is read by a caller who typed "Keep-Alive"
    # and the field he has to remove is named keep-alive on the wire; the Core's
    # verdict is case-insensitive either way.
    present = {name.lower() for name, _value in headers.multi_items()}
    removed = {name.lower() for name in headers.deleted_names}
    offending = sorted(name for name in present.union(removed)
                       if not _header_flags(name) & _HEADER_SETTABLE)
    if not offending:
        return
    raise UnsupportedFeature(
        "%s cannot be set: Chromium owns connection lifetime, and extra headers "
        "do not reach the connection pool. On HTTP/2 and HTTP/3 these fields are "
        "discarded outright (RFC 9113 section 8.2.2, RFC 9114 section 4.2), so "
        "accepting a value would make behaviour depend on the negotiated "
        "protocol. This session asked for header_policy='strict'; the default "
        "drops these fields and counts them in dropped_headers."
        % (", ".join(offending),))


def _profile_header_names(profile, platform=None):
    """Lower-cased names one profile/platform capture carries, in order.

    The set is not written here: it is ``profiles/chrome_<major>/h1/
    captures.json``, six independent connections per release whose header order
    is identical in all six, which is also what :func:`browser_headers` uses for
    the values. A release that predates ``sec-ch-ua`` simply has fewer names,
    which is the point -- 86 through 98 carry a smaller set than 158 and the
    policy must reproduce that rather than a modern superset.

    Args:
        profile: A Chrome or capture-derived family profile name, or ``None``.
        platform: The identity platform for a family profile, or ``None`` to use
            the Core catalog's resolved default.

    Returns:
        Lower-cased names in capture order, or an empty tuple when the profile
        is not pinned.
    """
    order = browser_header_order(profile) or []
    if not order and profile:
        # Family header values stay in Core. The catalog is a Core-owned
        # capability query; only its ordered names are needed here so the
        # existing header_policy='profile' API can filter caller fields. Select
        # the same platform variant that Core will use for the request.
        from .impersonate import _family_profile
        row = _family_profile(profile, platform) or {}
        order = row.get('header_names', ())
    return tuple(name.lower() for name in order)


#: Representation metadata: fields that say how to read the body the caller is
#: sending. They are kept under ``header_policy="profile"`` even though no
#: capture carries them, because every capture is a bodyless GET and therefore
#: could not have carried them. Without this, a POST under that policy went out
#: with ``Content-Length`` and no ``Content-Type`` -- a form endpoint cannot read
#: that -- and a ``files=`` upload lost the multipart boundary with it.
#:
#: ``Content-Length``/``Transfer-Encoding`` are not listed: the Core computes
#: them, they are not the caller's to send, and the settable test below already
#: excludes them.
BODY_DESCRIPTORS = ("content-type", "content-encoding")


def _apply_profile_policy(headers, profile, sink, allow=(), platform=None):
    """Keeps only the headers that profile's capture carries and can be written.

    Two conditions, both required, so the surviving block is exactly what that
    Chrome release sends plus the fields Chromium inserts itself:

    * the name appears in that profile's capture (so ``X-Trace`` and a modern
      ``sec-ch-ua`` on a release that had none are removed), and
    * the Core can write it (so ``Connection``, which the capture shows but which
      is Chromium's to insert, is not a caller field).

    A name in both sets is **kept with the caller's value**: that is what makes
    a per-request ``User-Agent`` or ``Accept`` usable without losing the rest of
    the block. Order is untouched -- ``PreparedRequest.wire_headers`` sorts by
    the capture order and Chromium inserts Host/Connection before merging -- so
    no extra field and no reordering can come from here.

    One exception, because the evidence cannot speak to it: fields that describe
    the *body* (:data:`BODY_DESCRIPTORS`) survive even though no capture carries
    them. Every capture is a bodyless GET, so its silence about
    ``Content-Type`` is not evidence that the release never sent one; treating
    it as evidence stripped the header from every POST under this policy, which
    left a body with no type and a multipart part with no boundary.

    Args:
        headers: The prepared request headers, or None.
        profile: The effective ``chrome_<major>`` name.
        sink: A mutable mapping counting what was removed, by lower-cased name.

    Returns:
        The headers to send: the same object when everything survives, otherwise
        a copy without the removed names.

    Raises:
        UnsupportedFeature: No pinned profile is in play, so there is no set to
            keep and the policy cannot answer its own question.
    """
    allowed = _profile_header_names(profile, platform)
    if not allowed:
        raise UnsupportedFeature(
            "header_policy='profile' keeps exactly the headers one profile's own "
            "capture carries; %r is not a pinned profile, so there is no set to "
            "keep. Pass impersonate='chrome_<major>' or use header_policy="
            "'compat'." % (profile,))
    if headers is None:
        return headers
    allowed_set = set(allowed) | {name.lower() for name in allow}
    kept = Headers()
    removed = 0
    for name, value in headers.multi_items():
        lowered = name.lower()
        # Both conditions: named by the capture or by the caller's allow list,
        # and writable by the Core. Body descriptors are the documented
        # exception: the capture never had a body to describe.
        if (lowered in BODY_DESCRIPTORS
                or lowered in allowed_set) and _header_flags(name) & _HEADER_SETTABLE:
            kept.add(name, value)
            continue
        sink[lowered] = sink.get(lowered, 0) + 1
        removed += 1
    if not removed:
        return headers
    for name in headers.deleted_names:
        kept._remove(name)
    return kept


def _apply_header_policy(headers, policy, sink):
    """Applies one policy to a header set, returning what to send.

    Three policies, one question: what happens to a name Chromium will not
    write. Which names those are is the Core's answer (mn_header_disposition);
    this function never decides that, it only acts on the flags.

    * `compat` (the default) removes the six names whose
      MN_HEADER_FLAG_SETTABLE bit is clear -- the hop-by-hop fields, which
      Chromium cannot write under any circumstances -- and counts them. Those
      values are filtered here rather than by the Core because the request is
      created with MN_HEADER_POLICY_REJECT: everything left in the set is
      accepted, so a settable-but-elsewhere-decided field such as Cookie keeps
      the behaviour it had before this policy existed.
    * `strict` removes nothing (the refusal happens in
      _check_header_policy).
    * `drop` removes everything carrying MN_HEADER_FLAG_DROPPED, and the Core
      does the removing: the request is created with MN_HEADER_POLICY_DROP and
      mn_request_create omits those names, so the profile's own value is what
      ships. Nothing is rewritten here in that case -- a second implementation
      of the decision is what the Core-side table replaced.

    Forgetting a removal of a name this policy removes is bookkeeping the ABI has
    no field for: removing a field that is not sent is already a no-op.

    Args:
        headers: The prepared request headers, or None.
        policy: "compat", "strict" or "drop".
        sink: A mutable mapping counting what was removed, by lower-cased name.

    Returns:
        The headers to send: the same object when nothing is removed, otherwise
        a copy without the removed names and their removal records.
    """
    if headers is None or policy == "strict":
        return headers
    if policy == getattr(headers, "_policy_clean_for", None):
        return headers
    clean_key = None
    if isinstance(headers, Headers):
        # Disposition only depends on the name. The lookup index already
        # contains each lower-case name once. Only clean results are cached,
        # so repeated rejected fields still count individually below.
        clean_key = (policy, tuple(headers._store), tuple(headers._deleted))
        if clean_key in _HEADER_POLICY_CLEAN_CACHE:
            return headers
    if policy == "drop":
        unwanted = _HEADER_DROPPED
        matches = lambda flags: flags & unwanted
    else:
        matches = lambda flags: not flags & _HEADER_SETTABLE
    removed = [name for name, _value in headers.multi_items()
               if matches(_header_flags(name))]
    for name in removed:
        lowered = name.lower()
        sink[lowered] = sink.get(lowered, 0) + 1
    removals = [name for name in headers.deleted_names
                if matches(_header_flags(name))]
    if policy == "drop" and removed and not removals:
        # The Core removes these names; the facade only counts them.
        return headers
    if not removed and not removals:
        if clean_key is not None:
            with _HEADER_POLICY_CLEAN_CACHE_LOCK:
                if clean_key not in _HEADER_POLICY_CLEAN_CACHE:
                    if len(_HEADER_POLICY_CLEAN_CACHE) >= _HEADER_POLICY_CLEAN_CACHE_LIMIT:
                        _HEADER_POLICY_CLEAN_CACHE.pop(next(iter(_HEADER_POLICY_CLEAN_CACHE)))
                    _HEADER_POLICY_CLEAN_CACHE[clean_key] = True
        return headers
    removed_lower = {name.lower() for name in removed}
    forget = set(removals)
    kept = Headers()
    for name, value in headers.multi_items():
        if name.lower() not in removed_lower:
            kept.add(name, value)
    for name in headers.deleted_names:
        if name not in forget:
            kept._remove(name)
    return kept


def _reorder_wire_prefix(headers):
    """Puts the fields Chromium inserts first at the front, in its own order.

    HttpRequestHeaders is an ordered vector, SetHeader replaces a value in place
    and an unknown name appends (net/http/http_request_headers.cc,
    SetHeaderInternal), and the wire order is that vector order (the request is
    built as request_line + headers in net/http/http_stream_parser.cc:236).
    HttpNetworkTransaction::BuildRequestHeaders inserts Host, Connection,
    Content-Length/Transfer-Encoding, Pragma/Cache-Control and Authorization
    before it merges the request's extra headers
    (net/http/http_network_transaction.cc:1449-1497), so those names belong in
    front of everything a caller adds -- anywhere else and the block disagrees
    with what the same Chromium build emits for its own request.

    A name this table does not know keeps its original position: the rest of the
    order is the browser's own insertion order, which the captured profile table
    already carries, and the source pins nothing further for unknown fields.

    Args:
        headers: The merged Headers, or None.

    Returns:
        A Headers with the prefix fields first, or the input unchanged when none
        of them is present.
    """
    if headers is None:
        return None
    items = list(headers.multi_items())
    if not items:
        return headers
    lowered = {name.lower() for name, _value in items}
    if not lowered & set(_WIRE_PREFIX):
        return headers
    ordered = []
    for prefix_name in _WIRE_PREFIX:
        ordered.extend((name, value) for name, value in items
                       if name.lower() == prefix_name)
    ordered.extend((name, value) for name, value in items
                   if name.lower() not in _WIRE_PREFIX)
    rebuilt = Headers()
    for name, value in ordered:
        rebuilt.add(name, value)
    for name in headers.deleted_names:
        rebuilt._remove(name)
    return rebuilt


def _merge_profile_headers_preordered(captured, caller, suppressed=()):
    """Merges caller fields into a captured block without a second sort.

    Chromium seeds one ``HttpRequestHeaders`` vector and then calls
    ``SetHeader`` for the caller's fields. Replacing an existing name keeps its
    slot; a new name appends. The old facade path built the captured block,
    called :meth:`Headers.update` (which removes and appends replacements), and
    repaired the result with ``wire_headers()``'s ranking sort on every request.

    This helper performs the same operation while the pair list is being
    built. It is deliberately limited to the already captured, profile-owned
    block: Core-owned fields are still handled by :func:`_reorder_wire_prefix`
    and Chromium's own ``BuildRequestHeaders`` path.

    Args:
        captured: Ordered ``(name, value)`` pairs from one browser profile.
        caller: A :class:`Headers` block, or ``None``.
        suppressed: Lower-case names the caller explicitly deleted.

    Returns:
        A pair list in the order that should be handed to the Core.
    """
    if caller is None:
        suppressed = set(suppressed)
        if not suppressed:
            return list(captured)
        return [(name, value) for name, value in captured
                if name.lower() not in suppressed]

    suppressed = set(suppressed)
    suppressed.update(caller.deleted_names)
    captured_names = {name.lower() for name, _value in captured}

    replacements = {}
    extras = []
    for lowered, name, value in caller._list:
        if lowered in suppressed:
            continue
        if lowered in captured_names:
            replacements.setdefault(lowered, []).append((name, value))
        else:
            extras.append((name, value))

    ordered = []
    for name, value in captured:
        lowered = name.lower()
        if lowered in suppressed:
            continue
        replacement = replacements.pop(lowered, None)
        if replacement is None:
            ordered.append((name, value))
        else:
            # A duplicate caller field stays in the captured field's slot, in
            # the caller's relative order. This matches the stable grouping
            # produced by the old ranking path while avoiding its sort.
            ordered.extend(replacement)

    # Every replacement key came from ``captured_names``. Keep this guard
    # explicit so a future change to the input representation cannot silently
    # drop a caller field.
    for values in replacements.values():
        ordered.extend(values)
    ordered.extend(extras)
    return ordered


def _reject_core_owned_removals(headers):
    """Fails closed when a caller asks to remove a header the Core owns.

    Checked on the request headers and again on the session's own: a removal
    recorded on session.headers used to reach no check at all, because the merge
    copies only the caller's deletion record. Which names those are is the
    Core's answer (MN_HEADER_FLAG_REMOVABLE, enforced by the same table
    mn_request_create reads); this only words the refusal.

    Args:
        headers: A header mapping, or None.

    Raises:
        UnsupportedFeature: A removal was requested for a header whose value the
            Core produces. The message names the headers and what to do instead.
    """
    if headers is None or (type(headers) is Headers and not headers._deleted):
        return
    removed = sorted(name for name in headers.deleted_names
                     if not _header_flags(name) & _HEADER_REMOVABLE)
    if not removed:
        return
    raise UnsupportedFeature(
        "%s cannot be removed: Chromium owns %s for every request it sends, and "
        "the ABI only lets the binding add extra headers, never delete one. Set "
        "the value you want instead, or choose a profile whose captured header "
        "list already omits it."
        % (", ".join(removed), "it" if len(removed) == 1 else "them"))


#: Fields Chromium produces itself and whose value it has already decided by the
#: time the request is built. A caller value here is silently outranked or
#: overwritten, so accepting it would make the wire disagree with what the caller
#: asked for -- the fail-closed rule section 8 states. Dropping them is the
#: behaviour the caller wants anyway: the profile already carries a correct value.
#:
#: This is a different question from the Core's header table: "settable" there
#: means the value reaches the wire (Host and Accept-Encoding do, and Chromium
#: then overwrites them; User-Agent is settable and kept), while this set is
#: about the facade's own default-header merge, where a caller value would
#: replace the captured one in place. Accept-Language belongs here only when
#: something else produces it -- SetHeaderIfMissing keeps a caller value
#: (net/url_request/url_request_http_job.cc:750-758) -- which is why the caller
#: passes keep_accept_language.
_CORE_OVERRIDDEN_HEADERS = frozenset((
    "host",
    "accept-encoding",
    "accept-language",
))


def _strip_core_overridden_headers(headers, keep_accept_language=False):
    """Drops fields Chromium decides for itself, rather than forwarding them.

    Section 8 asks for a refusal when an option cannot be honoured, but here the
    caller is not asking for anything that has no implementation -- it is asking
    for a field whose value Chromium has already fixed by the time the request
    block is built. Two measured outcomes, both wrong to expose:

    * ``Accept-Encoding`` -- Chromium sets it from the engine's compression and
      stream settings (url_request_http_job.cc AddExtraHeaders), so a caller
      value is overwritten and the wire shows something the caller did not ask
      for.
    * ``Accept-Language`` -- the same function fills it from
      ``http_user_agent_settings`` when the request has none.

    Dropping them keeps the caller's intent (the profile already carries a
    correct value) and makes the wire match the profile, which is what a
    fingerprint client is for. A caller that wants a different language sets
    ``accept_language=`` on the session, which reaches the ABI field.

    Args:
        headers: A header mapping, or ``None``.

    Returns:
        ``(kept, stripped)`` where *kept* is the same mapping minus the dropped
        names and *stripped* is the lower-cased set that was removed.
    """
    if headers is None:
        return headers, set()
    candidates = _CORE_OVERRIDDEN_HEADERS
    if keep_accept_language:
        # Chromium fills this one with SetHeaderIfMissing
        # (net/url_request/url_request_http_job.cc:750-758), so a caller value
        # survives -- but only when nothing else produces the field. The caller
        # of this function decides that; see _browser_headers.
        candidates = candidates - {"accept-language"}
    stripped = {name.lower() for name, _value in headers.multi_items()} \
        & candidates
    if not stripped:
        return headers, set()
    # Copy the deletion record explicitly. ``Headers(iterable)`` takes the
    # generator branch of ``_ingest``, which copies items only -- the branch that
    # carries ``deleted_names`` is the one for a Headers *source*. Building the
    # result from a generator therefore dropped every removal the caller had
    # recorded, so ``headers={"Sec-Fetch-User": None}`` came back on the wire.
    # It happens to stay suppressed today because the captured-set filter reads
    # the record computed from the original mapping, but a helper that silently
    # discards half its input is a defect regardless of who currently notices.
    kept = Headers()
    for name, value in headers.multi_items():
        if name.lower() not in stripped:
            kept.add(name, value)
    for name in headers.deleted_names:
        # _remove is the same entry point __delitem__ and a None value use, so a
        # name recorded here is indistinguishable from one removed directly.
        kept._remove(name)
    return kept, stripped


#: Schemes Chromium's rule parser accepts in a proxy URI, from
#: ``GetSchemeFromUriScheme`` in net/base/proxy_string_util.cc.  These are
#: passed through untouched -- the Core parses them itself, and rewriting a form
#: Chromium already understands is how the facade would break it.
#: Schemes this facade passes to the Core. ``quic`` is listed because the Core
#: accepts it; whether *this artifact* can dial it is a capability bit, checked
#: in ``_require_quic_proxy_support`` rather than by removing it from the tuple.
_PROXY_SCHEMES = ("http", "https", "socks", "socks4", "socks5", "quic")

#: Per-scheme rule keys accepted by ``MapUrlSchemeToProxyListNoFallback`` plus the
#: special ``socks`` key.  ``http=h:p;https=h:p`` is Chromium's own spelling for
#: "a different proxy per destination scheme", and it must not be rewritten:
#: ``ParseFromString`` splits on ``;`` and then on ``=``, so treating the whole
#: string as one URI produced a rule naming a host literally called "http".
_NATIVE_RULE_KEYS = ("http", "https", "ftp", "socks")

#: ``direct://`` is a real Chromium token meaning "no proxy".  It is only valid
#: as the sole entry of a list (``MultiProxyUrisToProxyChain`` rejects it next to
#: other servers), and it is why the facade must not demand a host.
_NATIVE_DIRECT = "direct://"

#: Pool spellings that are pure renames of a native scheme. ``socks5h`` differs
#: from ``socks5`` only in name: Chromium's SOCKS5 client always sends the
#: hostname to the proxy and lets it resolve (socks5_client_socket.cc), so the
#: "h" is already the behaviour. This is an extension, applied only because
#: Chromium rejects the spelling itself with -336.
_PROXY_SCHEME_ALIASES = {"socks5h": "socks5"}

#: Spellings that request behaviour the Core cannot provide. These fail closed
#: rather than being rewritten, because the difference is observable at the
#: proxy: Chromium resolves SOCKS4 hostnames locally (socks_client_socket.cc
#: DoResolveHost) and ABI v8 exposes no remote-resolve mode, so accepting
#: ``socks4a`` would silently send the caller's DNS out through this machine.
_PROXY_SCHEME_UNSUPPORTED = {
    "socks4a": "Chromium resolves SOCKS4 hostnames locally and the Core exposes "
               "no SOCKS4a (remote-resolve) mode; use socks5 or socks5h, which "
               "send the hostname to the proxy",
}

#: ``quic://`` is decided by the artifact, not by this facade. Chromium gates it
#: behind ENABLE_QUIC_PROXY_SUPPORT, which upstream sets to is_debug; this
#: project turns it on for every artifact it ships (see the args.gn block in
#: tools/build-core-*.sh), but a third-party build of the same ABI may not have
#: it. Hardcoding either answer here would be wrong for the other case, so the
#: question goes to the Core: mn_engine_capabilities reports the bit, and
#: mn_engine_create rejects the scheme when it is clear -- two places, one answer.
_QUIC_PROXY_SCHEME = "quic"


def _require_quic_proxy_support():
    """Raises unless the loaded Core reports it can dial a quic:// proxy.

    The bit comes from ``mn_engine_capabilities``, not from a constant here:
    the same ABI is built nine times, and a third-party artifact of this ABI may
    have been built without ENABLE_QUIC_PROXY_SUPPORT. A facade constant would
    be right for the artifacts this repository ships and wrong for that one.

    A Core that cannot answer raises rather than being read as "no support":
    swallowing the error would report a broken binding as a clean capability
    answer, and the two need different fixes. Both outcomes do stop a quic://
    proxy from being attempted, which is the fail-closed direction section 8
    asks for.
    """
    try:
        flags = capabilities()
    except Exception as error:  # noqa: BLE001 - re-raised with context below
        raise UnsupportedFeature(
            "cannot read the Core capability mask, so quic:// cannot be "
            "verified as supported: %s" % (error,)) from error
    if not flags & CAPABILITY_QUIC_PROXY:
        raise UnsupportedFeature(
            "the loaded Core reports no QUIC proxy support "
            "(mn_engine_capabilities bit MN_CAPABILITY_QUIC_PROXY is clear), "
            "so a quic:// proxy cannot be dialled by this artifact")


def _native_uri_scheme(uri):
    """Returns the scheme prefix of a proxy URI, or ``None`` when absent.

    Mirrors ``ProxyUriToProxyServer``: a scheme exists only when ``://`` follows
    it, so ``h:p`` has none and Chromium applies the rule's default scheme.
    """
    marker = uri.find("://")
    if marker == -1:
        return None
    return uri[:marker].strip().lower()


def _is_native_rule_list(text):
    """True when *text* is a rule Chromium parses as more than one proxy URI.

    Detection follows ``ParseFromString``: it tokenizes on ``;`` and, when a
    token contains ``=``, treats it as ``<scheme>=<uri-list>``. A bare ``;`` or a
    ``,`` therefore signals the native multi-proxy forms, and ``direct://`` is a
    single token whose meaning (no proxy) needs no host.
    """
    if text.lower() == _NATIVE_DIRECT:
        return True
    if ";" in text:
        return True
    if "," in text:
        return True
    # "http=h:p" has an "=" before any "://"; a URI never does.
    equals = text.find("=")
    if equals != -1 and (text.find("://") == -1 or equals < text.find("://")):
        return True
    return False


def _validate_native_rule_list(text):
    """Rejects native rule syntaxes this build would fail on, otherwise no-op.

    Everything Chromium can parse is left byte-identical. Only the two shapes it
    cannot express are rejected, each with a message naming the problem instead
    of letting the Core answer with the opaque -336.
    """
    # A rule list made only of separators parses to an empty rule list, and an
    # empty ProxyRules means "direct" to Chromium. The Core rejects it instead
    # (non-empty input that yields no rule -> MN_ERROR_INVALID_ARGUMENT), so it
    # is reported here as an unusable proxy rule rather than as a URL error.
    if not any(part.strip() for part in text.split(";")):
        raise InvalidProxyURL(
            "proxy rule %r contains no rule; pass a proxy URL or leave the "
            "option unset for a direct connection" % (text,))

    for token in text.split(";"):
        token = token.strip()
        if not token:
            continue
        value = token
        if "=" in token:
            key, value = token.split("=", 1)
            key = key.strip().lower()
            if key not in _NATIVE_RULE_KEYS:
                raise InvalidProxyURL(
                    "proxy rule %r uses %r as a rule key; Chromium accepts %s"
                    % (text, key, ", ".join(_NATIVE_RULE_KEYS)))
        uris = [uri.strip() for uri in value.split(",") if uri.strip()]
        if not uris:
            continue
        if any(uri.lower() == _NATIVE_DIRECT for uri in uris) and len(uris) > 1:
            raise InvalidProxyURL(
                "proxy rule %r mixes direct:// with other servers; Chromium "
                "accepts direct:// only as the sole entry" % (text,))
        for uri in uris:
            if "@" in uri:
                raise InvalidProxyURL(
                    "proxy rule %r carries credentials inside a rule list; "
                    "Chromium rejects userinfo in a proxy rule, so pass the "
                    "credentials with proxy_auth= instead" % (text,))
            scheme = _native_uri_scheme(uri)
            if scheme is None or scheme == "direct":
                continue
            if scheme in _PROXY_SCHEME_UNSUPPORTED:
                raise UnsupportedFeature(_PROXY_SCHEME_UNSUPPORTED[scheme])
            if scheme not in _PROXY_SCHEMES:
                raise InvalidProxyURL(
                    "proxy rule %r uses scheme %r; Chromium accepts %s"
                    % (text, scheme, ", ".join(_PROXY_SCHEMES)))
            if scheme == _QUIC_PROXY_SCHEME:
                _require_quic_proxy_support()


def _split_authority(authority):
    """Splits ``[userinfo@]host[:port]`` into ``(host, userinfo, port_text)``.

    ``urlsplit`` is not used here because it silently drops a ``:0`` port and
    keeps the userinfo in the netloc, and both of those matter to Chromium: port
    0 is a real port to ``ParsePort``, and userinfo has to be moved into the
    Engine's separate credential fields. ``port_text`` is ``None`` when there is
    no colon at all, and ``""`` when the colon is present but nothing follows.
    """
    userinfo = None
    if "@" in authority:
        userinfo, authority = authority.rsplit("@", 1)
    if authority.startswith("["):
        # An IPv6 literal keeps its brackets and its colons are not a port.
        end = authority.find("]")
        if end == -1:
            return authority, userinfo, None
        host = authority[:end + 1]
        remainder = authority[end + 1:]
        if not remainder:
            return host, userinfo, None
        if remainder.startswith(":"):
            return host, userinfo, remainder[1:]
        # Anything else after "]" is junk; report it as trailing text.
        return host, userinfo, remainder
    if ":" in authority:
        host, port_text = authority.rsplit(":", 1)
        return host, userinfo, port_text
    return authority, userinfo, None


def normalize_proxy_url(proxy):
    """Normalises one proxy URL into a rule Chromium can parse.

    Chromium's rule parser is strict about the shape of a proxy rule and the
    facade used to hand it the caller's string untouched, so a pool string with
    a trailing newline, a comment, a path or a fragment parsed to an empty rule
    list and every request failed with ``ERR_NO_SUPPORTED_PROXIES`` (-336).

    Chromium's rules also cannot carry userinfo: ``ParseFromString`` rejects an
    ``@`` in the rule, so ``http://user:pass@host:port`` used to parse to an
    empty rule list as well.  The credentials therefore travel in the Engine's
    separate proxy_username / proxy_password fields, which is also how requests
    does it.

    Returns ``(rule, username, password)``.  ``None`` credentials mean the
    caller supplied none; the session-level ``proxy_auth`` then decides.
    """
    if not proxy or not isinstance(proxy, str):
        return proxy, None, None

    # Native Chromium rule syntax is passed through untouched. ParseFromString
    # already understands per-scheme lists (http=h:p;https=h:p), comma-separated
    # fallback lists and direct://; rewriting those is how the facade would
    # break a form the Core parses correctly on its own.
    rule = proxy.strip()
    if rule and _is_native_rule_list(rule):
        _validate_native_rule_list(rule)
        return rule, None, None

    # A value with no content at all means "no proxy", as an empty string does
    # in requests, so it is not an error. Leading/trailing whitespace is not
    # whitespace to Chromium's tokenizer: a newline inside the rule list splits
    # it, which is why the strip happens before any parsing.
    if not rule:
        return "", None, None

    scheme = None
    rest = rule
    if "://" in rule:
        scheme, rest = rule.split("://", 1)
        scheme = scheme.strip().lower()
        if scheme in _PROXY_SCHEME_UNSUPPORTED:
            raise UnsupportedFeature(_PROXY_SCHEME_UNSUPPORTED[scheme])
        scheme = _PROXY_SCHEME_ALIASES.get(scheme, scheme)
        if scheme not in _PROXY_SCHEMES:
            raise InvalidProxyURL(
                "unsupported proxy scheme %r; Chromium accepts %s"
                % (scheme, ", ".join(_PROXY_SCHEMES)))
        if scheme == _QUIC_PROXY_SCHEME:
            _require_quic_proxy_support()

    # Drop everything that is not authority.  A pool entry such as
    # "http://host:port/path#frag" would otherwise parse to no proxy at all.
    # A pool that returns "socks5://host:port" fed into f"http://{raw}" arrives
    # as "http://socks5://host:port". Splitting on the first "://" would leave a
    # host of "socks5", so the doubled scheme is refused instead of being
    # silently turned into a request to a machine named after a protocol.
    if "://" in rest:
        raise InvalidProxyURL(
            "proxy URL %r has two schemes; the pool entry probably already "
            "carries one, so do not prefix it again" % (proxy,))

    rest = rest.split("#", 1)[0].split("/", 1)[0]
    if "?" in rest:
        raise InvalidProxyURL(
            "proxy URL %r has a query string; a proxy rule is host:port only"
            % (proxy,))
    # Trailing text after the authority -- a pool comment, for instance -- would
    # otherwise be handed to urlsplit as part of the port and reported as an
    # "invalid port", which points the caller at the wrong part of the string.
    rest = rest.strip()

    host, userinfo, port_text = _split_authority(rest)
    if not host:
        raise InvalidProxyURL("proxy URL %r has no host" % (proxy,))
    if port_text is None:
        port = None
    elif port_text == "":
        # Chromium rejects a rule whose port is present but empty
        # (ProxySchemeHostAndPortToProxyServer), and silently reading it as the
        # scheme default would turn an input Chromium refuses into a request.
        raise InvalidProxyURL(
            "proxy URL %r ends with an empty port; drop the colon or give a port"
            % (proxy,))
    elif not port_text.isdigit():
        raise InvalidProxyURL(
            "proxy URL %r has trailing text after the authority; a proxy rule is "
            "host:port only" % (proxy,))
    else:
        port = int(port_text)
        if port > 65535:
            raise InvalidProxyURL(
                "proxy URL %r has an invalid port" % (proxy,))
    if ":" in host and not host.startswith("["):
        host = "[%s]" % host
    # Port 0 is a real value to Chromium (ParsePort returns 0, not the default).
    # Falsy-testing it here quietly turned ":0" into the scheme default.
    authority = "%s:%d" % (host, port) if port is not None else host

    username = password = None
    if userinfo is not None:
        name, separator, secret = userinfo.partition(":")
        username = unquote(name) if name else None
        password = unquote(secret) if separator else None
    return "%s://%s" % (scheme or "http", authority), username, password


def split_proxy_credentials(proxy):
    """Returns ``(rule, username, password)`` for *proxy*.

    Kept as the historical name; the parsing lives in
    :func:`normalize_proxy_url`, which also repairs the URL shapes Chromium
    rejects.
    """
    return normalize_proxy_url(proxy)


#: Proxy failures that say nothing about the origin: the proxy itself was
#: unreachable (-130) or refused the tunnel (-111). A rotating pool produces
#: both on healthy traffic, so they are retried once by default even when the
#: caller asked for no retry policy. Reaching the proxy is what failed, so the
#: origin never saw the request and re-sending it cannot duplicate an effect.
#: Excluded: -375 (ERR_TOO_MANY_RETRIES) means the proxy rejected credentials,
#: and retrying spends another 32 Chromium restarts to fail the same way.
RETRIABLE_PROXY_ERRORS = ("ERR_PROXY_CONNECTION_FAILED",
                          "ERR_TUNNEL_CONNECTION_FAILED")

#: Extra attempt granted to the errors above, but only while the effective
#: retry policy is inert (``count == 0``). A caller who configured a policy
#: keeps exactly that many attempts instead of getting one more on top, so
#: ``retry=2`` always means three attempts whichever way a request failed.
#: One attempt, not a loop: a pool whose endpoint is genuinely dead must still
#: fail the caller quickly rather than absorb the request for a long time.
DEFAULT_PROXY_RETRY_COUNT = 1


def _selected_proxy_entry(url, proxies):
    """Returns ``(found, value)`` for the first matching proxy mapping key.

    ``None`` is a meaningful value in a requests proxy mapping: it explicitly
    asks for a direct connection for that scope. Returning only the value loses
    the distinction between "no entry matched" and "this entry says direct", so
    the caller cannot stop the environment/session fallback from putting a
    proxy back. Keep that distinction here; ``proxy_from_proxies`` still exposes
    the historical value-only surface.

    Args:
        url: The target URL.
        proxies: A mapping of scheme (or scheme://host) to proxy URL, or None.

    Returns:
        ``(False, None)`` when no key matched, otherwise ``(True, value)``.
    """
    if proxies is None:
        return False, None
    if not hasattr(proxies, "items"):
        raise TypeError("proxies must be a mapping of schemes to proxy URLs")
    values = {}
    for key, value in proxies.items():
        key = str(key).lower()
        if value is not None and not isinstance(value, str):
            raise TypeError("proxy values must be strings or None")
        values[key] = value
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    proxy_scheme = {"ws": "http", "wss": "https"}.get(scheme, scheme)
    keys = []
    if parts.hostname:
        keys.extend((scheme + "://" + parts.hostname,
                     proxy_scheme + "://" + parts.hostname))
    keys.extend((scheme, proxy_scheme))
    if parts.hostname:
        keys.append("all://" + parts.hostname)
    keys.append("all")
    for key in keys:
        if key in values:
            return True, values[key]
    return False, None


def proxy_from_proxies(url, proxies):
    """Selects a requests-style proxy mapping entry for *url*."""
    found, value = _selected_proxy_entry(url, proxies)
    return value if found else None



def _read_pem(path, what):
    """Reads one PEM file the caller named for a client certificate.

    Paths only, never inline PEM text: ``requests`` accepts either, but a
    private key passed as a string literal has already been copied into the
    caller's source, shell history and process arguments by the time this
    runs, and reading the file keeps that decision in the caller's hands
    rather than making it silent.

    Args:
        path: Filesystem path to read.
        what: Which half of the pair this is, for the error message.

    Returns:
        The file contents as bytes.

    Raises:
        UnsupportedFeature: The file could not be read.
    """
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError as error:
        raise UnsupportedFeature(
            "cert= could not read the %s file %r: %s" % (what, path, error))


def normalize_host_mapping(rules):
    """Validates the shape of a MappedHostResolver rule list.

    The syntax belongs to Chromium: ``HostMappingRules`` parses it, and a second
    parser here would drift from it the first time either changed. So this only
    rejects what cannot be a rule string at all -- a non-string, an empty
    entry -- and leaves the grammar to the Core, which reports what it could not
    parse.

    Args:
        rules: A string of rules separated by newlines (Chromium also accepts
            commas), a list of such strings, or ``None``.

    Returns:
        A newline-joined string, or ``None`` when nothing was given.

    Raises:
        UnsupportedFeature: The value is not a rule string or a list of them,
            or one entry is empty.

    Example:
        >>> normalize_host_mapping("MAP example.test 93.184.216.34")
        'MAP example.test 93.184.216.34'
        >>> normalize_host_mapping(["MAP a.test 10.0.0.1", "MAP b.test 10.0.0.2"])
        'MAP a.test 10.0.0.1,MAP b.test 10.0.0.2'
        >>> normalize_host_mapping(None) is None
        True
    """
    if rules is None:
        return None
    if isinstance(rules, str):
        entries = [line.strip() for line in rules.replace(",", "\n").splitlines()]
    elif isinstance(rules, (list, tuple)):
        entries = []
        for item in rules:
            if not isinstance(item, str):
                raise UnsupportedFeature(
                    "host_mapping entries must be strings, not %r" % (item,))
            entries.append(item.strip())
    else:
        raise UnsupportedFeature(
            "host_mapping accepts a rule string or a list of them, not %r" % (rules,))
    kept = [entry for entry in entries if entry]
    if not kept:
        raise UnsupportedFeature(
            "host_mapping was given but contains no rule; drop the argument to "
            "use the system resolver")
    for entry in kept:
        _check_host_mapping_rule(entry)
    # Chromium splits this string on commas
    # (net/base/host_mapping_rules.cc, SetRulesFromString -> SplitStringPiece(",")),
    # not on newlines, so a newline-joined list reaches it as one unparsable
    # rule. It then logs and skips it -- SetRulesFromString has no failure
    # return -- and the request silently resolves through the real DNS instead.
    # Joining with a comma is what makes a multi-rule list actually work.
    return ",".join(kept)


#: The two rule keywords Chromium accepts
#: (net/base/host_mapping_rules.cc, AddRuleFromString). Anything else is
#: rejected there by logging and returning false, and SetRulesFromString has no
#: way to report that -- so the check has to be here or a typo resolves through
#: the real DNS as if no rule had been given.
_HOST_MAPPING_KEYWORDS = ("map", "exclude")


def _check_host_mapping_rule(rule):
    """Rejects a rule Chromium would parse and then silently drop.

    Chromium takes exactly two shapes: ``MAP <pattern> <host>[:<port>]`` and
    ``EXCLUDE <pattern>``, split on single spaces. Checking the shape here is
    not a second implementation of the grammar -- it is the only way to report
    a mistake, because ``HostMappingRules::SetRulesFromString`` cannot fail:
    it logs ``Failed parsing rule`` and moves on, so a misspelled rule means the
    request resolves normally and the mapping looks like it worked.

    Args:
        rule: One rule, already stripped.

    Raises:
        UnsupportedFeature: The rule is not one of the two accepted shapes.
    """
    parts = rule.split()
    keyword = parts[0].lower() if parts else ""
    if keyword == "map":
        if len(parts) != 3:
            raise UnsupportedFeature(
                "host_mapping rule %r needs exactly MAP <pattern> <host>[:port]"
                % (rule,))
        return
    if keyword == "exclude":
        if len(parts) != 2:
            raise UnsupportedFeature(
                "host_mapping rule %r needs exactly EXCLUDE <pattern>" % (rule,))
        return
    raise UnsupportedFeature(
        "host_mapping rule %r must start with MAP or EXCLUDE; Chromium logs and "
        "skips anything else, so it would be accepted and never applied" % (rule,))

def normalize_dns_nameservers(value):
    """Validates the shape of a nameserver list.

    Chromium takes ``host[:port]`` entries separated by commas and parses each
    one itself; this only rejects values that cannot be an entry list at all.

    Args:
        value: A comma-separated string, a list of strings, or ``None``.

    Returns:
        A comma-joined string, or ``None``.

    Raises:
        UnsupportedFeature: The value is not a string or string list.
    """
    return _join_entries(value, "dns_nameservers")


def normalize_doh(doh_template, secure_mode):
    """Validates a DoH template together with its secure-DNS mode.

    A template with mode 0 is a contradiction -- one says DoH may be used, the
    other forbids it -- and the Core rejects it. Reporting it here names both
    arguments instead of surfacing a bare ``InvalidArgument`` from engine
    construction.

    Args:
        doh_template: An ``https://`` DoH template, or ``None``.
        secure_mode: ``None``/0 off, 1 opportunistic, 2 secure.

    Returns:
        ``(doh_template, secure_mode)``.

    Raises:
        UnsupportedFeature: The mode is out of range, or a template has no mode.
    """
    mode = 0 if secure_mode is None else int(secure_mode)
    if mode < 0 or mode > 2:
        raise UnsupportedFeature(
            "dns_secure_mode must be 0 (off), 1 (opportunistic) or 2 (secure), "
            "not %r" % (secure_mode,))
    if doh_template is None:
        return None, mode
    if not isinstance(doh_template, str) or not doh_template.strip():
        raise UnsupportedFeature(
            "doh_template must be a non-empty https:// template, not %r"
            % (doh_template,))
    if mode == 0:
        raise UnsupportedFeature(
            "doh_template= needs dns_secure_mode=1 or 2: a template with secure "
            "DNS off says both \"DoH may be used\" and \"DoH must not be used\"")
    return doh_template.strip(), mode


def normalize_hsts_bypass(value):
    """Validates an HSTS-preload bypass list.

    Chromium's TransportSecurityState matches bypass entries by single label
    and silently ignores anything else in a release build, so a dotted entry
    would be accepted and never applied. The Core rejects those; this reports
    which entry and why.

    Args:
        value: A comma-separated string, a list of strings, or ``None``.

    Returns:
        A comma-joined string, or ``None``.

    Raises:
        UnsupportedFeature: An entry is empty or contains a dot.
    """
    joined = _join_entries(value, "hsts_bypass")
    if joined is None:
        return None
    for entry in joined.split(","):
        if "." in entry:
            raise UnsupportedFeature(
                "hsts_bypass entry %r must be a single label: Chromium matches "
                "these by label and silently ignores a dotted one" % (entry,))
    return joined


def normalize_proxy_chain(value):
    """Validates a multi-hop proxy chain.

    ``proxy=`` and ``proxy_chain=`` describe the same connection path twice,
    and the Core refuses both at once rather than silently picking one.

    Args:
        value: Comma-separated ``scheme://host:port`` entries, or ``None``.

    Returns:
        The stripped string, or ``None``.

    Raises:
        UnsupportedFeature: The value is not a non-empty string.
    """
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise UnsupportedFeature(
            "proxy_chain must be a comma-separated list of scheme://host:port "
            "entries, not %r" % (value,))
    # The Core parses each entry itself and, on anything it cannot turn into a
    # ProxyServer, gives up and leaves the context unbuilt -- the caller then
    # sees InitializationFailed with no mention of the chain. Rejecting the
    # shape here names the option instead.
    for entry in (part.strip() for part in value.split(",")):
        scheme, separator, rest = entry.partition("://")
        if not separator or not rest.rsplit(":", 1)[-1].isdigit() \
                or ":" not in rest:
            raise UnsupportedFeature(
                "proxy_chain entry %r is not scheme://host:port" % (entry,))
        if scheme.lower() not in _PROXY_SCHEMES:
            raise UnsupportedFeature(
                "proxy_chain entry %r uses scheme %r; Chromium accepts %s"
                % (entry, scheme, ", ".join(_PROXY_SCHEMES)))
        if scheme.lower() == _QUIC_PROXY_SCHEME:
            _require_quic_proxy_support()
    return value.strip()


def normalize_platform(value):
    """Validates the platform identity the engine presents.

    The User-Agent group, ``sec-ch-ua-platform`` and ``sec-ch-ua-mobile`` are
    three statements of one fact, so all three derive from this value.

    Unset is Windows, not AUTO.  The per-release header table is a Windows
    capture, so Windows is the only value that reproduces it without rewriting a
    field; an AUTO engine on a Linux host would pair a Linux User-Agent group
    with the Windows-versioned release strings stored beside it, which is a
    combination no real browser sends.  ``"auto"`` remains available for a
    caller that really does want the platform the Core runs on.

    Args:
        value: ``None`` (Windows), ``"auto"``, ``"windows"``, ``"macos"`` or
            ``"linux"``.

    Returns:
        The lower-cased name; ``"windows"`` when unset.

    Raises:
        UnsupportedFeature: The name is not one of the four.
    """
    name = "windows" if value is None else str(value).strip().lower()
    if name not in ("auto", "windows", "macos", "linux"):
        raise UnsupportedFeature(
            "platform must be auto, windows, macos or linux, not %r" % (value,))
    return name


def normalize_max_sockets(value):
    """Validates the per-origin connection ceiling.

    0 keeps Chromium's own limit (6 per origin for normal traffic). Raising it
    is an observable deviation from the browser being imitated -- real Chrome
    never opens a seventh connection to one origin -- so it stays opt-in.

    Args:
        value: ``0`` for Chromium's default, otherwise 1..256.

    Returns:
        The value as an int.

    Raises:
        UnsupportedFeature: The value is negative or above the pool ceiling.
    """
    limit = int(value or 0)
    if limit < 0 or limit > 256:
        raise UnsupportedFeature(
            "max_sockets_per_group must be 0 (Chromium default) or 1..256, "
            "not %r" % (value,))
    return limit


#: Cache modes defined in terms of what this session's HTTP cache already
#: holds.  A ``discard_cookies`` request runs on its own engine (see
#: :meth:`BaseSession._throwaway_slot`), and an engine owns its ``HttpCache``
#: partition (core/source/engine.cc:863-869, EnableHttpCache on the per-engine
#: URLRequestContext), so that cache is always empty. Asking for one of these
#: on such a request would silently answer a different question:
#: ``only_if_cached`` turns a local read into a network round trip and then
#: reports ERR_CACHE_MISS, and ``force`` re-fetches what it promised to take
#: from the cache. AGENTS section 8: refuse what cannot be honoured.
_DISCARD_INCOMPATIBLE_CACHE_MODES = ("only_if_cached", "force")


#: One shared worker for dropping throwaway engines off the caller's thread.
#: ``mn_engine_release`` posts a shutdown task to the Core's network thread and
#: waits on a WaitableEvent (core/source/engine.cc:493-521), so the drop of the
#: last reference blocks for a full round trip. On the asyncio loop that is a
#: loop stall proportional to the number of discard requests in flight: measured
#: 83 ms at 16 concurrent discards, against 2.5 ms for the same load without
#: discard_cookies. One daemon thread, not a pool: the work is a single wait and
#: a pool would just add queueing.
_RETIRED = queue.Queue()


def _retire_worker():
    """Drops retired engines until the process ends."""
    while True:
        slot = _RETIRED.get()
        try:
            if slot is not None:
                # release_engine() drops the reference and is idempotent, so a
                # slot that reached the queue twice cannot raise here.
                slot.release_engine()
        except Exception:
            # Nothing here may kill the worker: it serves every session.
            pass
        finally:
            _RETIRED.task_done()


def _start_retire_worker():
    """Starts the retirement worker once per process."""
    thread = threading.Thread(target=_retire_worker, name="chrome-client-retire",
                              daemon=True)
    thread.start()


_RETIRE_START_LOCK = threading.Lock()
_retire_started = False


def retire_engine_slot(slot):
    """Drops a throwaway engine without blocking the calling thread.

    The Core releases a URLRequestContext on its own network thread and this call
    waits for that, so doing it inline parks whichever thread called it -- for an
    async request that is the event loop. The slot is handed to a daemon worker
    instead; the engine is unreachable from anywhere else once the request that
    built it returns, which is what makes releasing it later safe.

    Thread-safe and idempotent: the first caller starts the worker under a lock,
    so two threads cannot start two workers and leave one of them parked on a
    queue nothing will ever fill.

    Args:
        slot: An :class:`EngineSlot` nobody else holds, or ``None``.

    Returns:
        ``None``.
    """
    if slot is None:
        return
    global _retire_started
    if not _retire_started:
        with _RETIRE_START_LOCK:
            if not _retire_started:
                _start_retire_worker()
                _retire_started = True
    _RETIRED.put(slot)


def check_discard_cache_mode(discard, cache_mode):
    """Refuses cache modes a discard request cannot honour.

    Args:
        discard: Whether this request asked for "neither send nor record".
        cache_mode: The ``cache_mode=`` value, or ``None``.

    Returns:
        ``None``.

    Raises:
        UnsupportedFeature: The mode reads a cache this engine cannot have.

    Example:
        >>> check_discard_cache_mode(True, "no_store") is None
        True
    """
    if not discard or cache_mode is None:
        return None
    if cache_mode in _DISCARD_INCOMPATIBLE_CACHE_MODES:
        raise UnsupportedFeature(
            "cache_mode=%r with discard_cookies=True: a discard request runs on "
            "its own engine, whose HTTP cache is empty by construction, so %r "
            "would silently do something else. Use cache_mode='default', "
            "'no_store' or 'bypass' for a discard request, or drop "
            "discard_cookies=True and read the session's cache."
            % (cache_mode, cache_mode))
    return None


def check_discard_explicit_cookies(discard, prepared):
    """Refuses a ``cookies=`` mapping on a request that discards cookies.

    ``discard_cookies=True`` promises "neither send nor record", measured as an
    empty ``Cookie`` header; ``cookies=...`` promises "carry this on THIS
    request". They cannot both hold, and the implementation used to resolve the
    contradiction by silently dropping what the caller passed: measured,
    ``get(url, cookies={"d": "4"}, discard_cookies=True)`` reached the origin
    with no ``Cookie`` header at all and raised nothing, so the caller got a
    request it had not described. AGENTS section 8: refuse what cannot be
    honoured.

    Deliberately NOT extended to a literal ``Cookie`` header. That case is
    already pinned by ``test_session_defects.DiscardDoesNotRewriteTheCallers
    RequestTests`` as "discard wins, and the caller's own object keeps its
    header": ``_discard_config`` drops the field from a COPY, so the option
    keeps its promise without rewriting a request the caller may send again.
    Refusing it here would break that contract without fixing a silent loss --
    the caller already expressed the intent twice, and the loud one wins.

    Args:
        discard: Whether this request asked for "neither send nor record".
        prepared: The prepared request.

    Returns:
        ``None``.

    Raises:
        UnsupportedFeature: The request passed a ``cookies=`` mapping the
            option would drop.

    Example:
        >>> check_discard_explicit_cookies(False, None) is None
        True
    """
    if not discard or prepared is None:
        return None
    supplied = list(getattr(prepared, "_cookie_additions", None) or [])
    if not supplied:
        return None
    raise UnsupportedFeature(
        "cookies=%r with discard_cookies=True: the option means neither send "
        "nor record a cookie, and this mapping asks for one. Measured, the "
        "value was dropped without a word. Drop discard_cookies=True to send "
        "it, or drop cookies= to discard cookies."
        % (sorted(cookie.name for cookie in supplied),))


def _join_entries(value, name):
    """Normalises a comma-separated entry list shared by two options.

    Args:
        value: A string, a list of strings, or ``None``.
        name: The argument name, for the error message.

    Returns:
        A comma-joined string, or ``None``.

    Raises:
        UnsupportedFeature: The value is not a string or a list of them.
    """
    if value is None:
        return None
    if isinstance(value, str):
        entries = [part.strip() for part in value.split(",")]
    elif isinstance(value, (list, tuple)):
        entries = []
        for item in value:
            if not isinstance(item, str):
                raise UnsupportedFeature(
                    "%s entries must be strings, not %r" % (name, item))
            entries.append(item.strip())
    else:
        raise UnsupportedFeature(
            "%s accepts a comma-separated string or a list of them, not %r"
            % (name, value))
    kept = [entry for entry in entries if entry]
    if not kept:
        raise UnsupportedFeature(
            "%s was given but contains no entry; drop the argument to keep the "
            "system setting" % name)
    return ",".join(kept)

def _read_ca_bundle(path):
    """Reads a CA bundle the caller named with ``verify=``.

    ``verify="/missing.pem"`` used to escape as a bare ``FileNotFoundError`` from
    inside ``open()``: not a ``RequestException``, so ``except RequestException``
    around a request missed it, and the message named no option. ``cert=`` has
    always reported the same situation as a ``RequestException`` naming its
    option, so this path does too.

    Args:
        path: Filesystem path to read.

    Returns:
        The file contents as bytes.

    Raises:
        SSLError: The bundle could not be read.
    """
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError as error:
        raise SSLError(
            "verify= could not read the CA bundle %r: %s" % (path, error))


def normalize_client_cert(cert):
    """Turns ``cert=`` into ``(cert_pem, key_pem)`` bytes, or ``None``.

    Accepts the two spellings ``requests`` and ``curl_cffi`` both use:

    * ``"combined.pem"`` -- one file holding the certificate chain and its key.
      The Core separates the blocks itself (``PemBlocksToDer``), so the file
      is passed through whole rather than split here.
    * ``("cert.pem", "key.pem")`` -- the two halves in separate files.

    Returns:
        ``None`` when unset, otherwise ``(cert_pem, key_pem)``.

    Raises:
        UnsupportedFeature: The value is not one of those two shapes, or a
            file could not be read.
    """
    if cert is None:
        return None
    if isinstance(cert, (str, bytes, os.PathLike)) and not isinstance(cert, tuple):
        combined = _read_pem(cert, "combined certificate")
        # The Core needs a key in the same buffer; passing the combined file as
        # both halves is how a single-file cert= reaches it. PemBlocksToDer
        # picks the CERTIFICATE blocks out of one and the PrivateKey out of the
        # other, so the duplication costs one memcpy and keeps this side free
        # of PEM splitting rules.
        return combined, combined
    if isinstance(cert, tuple) and len(cert) == 2:
        return _read_pem(cert[0], "certificate"), _read_pem(cert[1], "private key")
    raise UnsupportedFeature(
        "cert= accepts a combined PEM path or a (cert, key) pair of paths, "
        "not %r" % (cert,))

# Kept as a private alias: the regression suite imports this name.
_proxy_from_proxies = proxy_from_proxies


def merge_setting(request_setting, session_setting, dict_class=CaseInsensitiveDict):
    """requests' merge rule: request wins, and a ``None`` value deletes a key.

    When ``dict_class`` is :class:`Headers`, a deletion recorded by the request
    side is carried onto the result.  ``requests`` gets this for free because a
    deletion is just a ``None`` value in the merge; ``Headers`` applies the
    deletion immediately, so the record has to be forwarded explicitly or the
    session-level default of that name comes back.

    Args:
        request_setting: The per-request mapping, or ``None``.
        session_setting: The session-level mapping, or ``None``.
        dict_class: The mapping type to build.

    Returns:
    The merged mapping.
    """
    if session_setting is None:
        return request_setting
    if request_setting is None:
        return session_setting
    if not (isinstance(session_setting, Mapping) and isinstance(request_setting, Mapping)):
        return request_setting
    if dict_class is Headers and isinstance(session_setting, Headers):
        # Flattening either side to mapping items loses duplicate fields and
        # deletions. update() also clears a removal when a field is restored.
        merged = session_setting.copy()
        merged.update(request_setting)
        return merged
    # The normal request path carries an empty params mapping on both sides.
    # Avoid materializing two temporary key/value lists for a merge that has no
    # entries. Headers with recorded deletions must keep the full path because
    # an empty mapping can still carry caller intent.
    if (not request_setting and not session_setting
            and not getattr(request_setting, "deleted_names", None)
            and not getattr(session_setting, "deleted_names", None)):
        return dict_class()
    merged = dict_class(to_key_val_list(session_setting))
    merged.update(to_key_val_list(request_setting))
    for key, value in request_setting.items():
        if value is None:
            merged.pop(key, None)
    recorded = getattr(request_setting, "deleted_names", None)
    if recorded:
        # Headers applies a deletion immediately, so the merge above never sees
        # it as a None value.  Without this the session-level default of that
        # name survived: measured, Session(headers={"X-Gone": "yes"}).get(url,
        # headers={"X-Gone": None}) still sent X-Gone: yes.
        for name in recorded:
            merged.pop(name, None)
        if hasattr(merged, "deleted_names"):
            for name in recorded:
                merged._remove(name)
    return merged


def merge_hooks(request_hooks, session_hooks, dict_class=dict):
    if session_hooks is None or not session_hooks.get("response"):
        return request_hooks
    if request_hooks is None or not request_hooks.get("response"):
        return session_hooks
    return merge_setting(request_hooks, session_hooks, dict_class)


#: Headers that describe the body a redirect may have dropped. requests removes
#: all three from every non-307/308 hop, including a 301 that keeps its method.
_REDIRECT_BODY_HEADERS = ("Content-Length", "Content-Type", "Transfer-Encoding")


def _redirect_method(status_code, method):
    """Returns the method Chromium uses for a redirect hop.

    The Core supplies ``new_method`` on the manual redirect path, so this is
    only the fallback for an unfollowed response's ``next`` and for a hop built
    by an ABI that does not carry the field. It mirrors requests' rebuild rule.
    """
    method = (method or "").upper()
    if not method or method == "HEAD":
        return method or None
    if status_code in (302, 303):
        return "GET"
    if status_code == 301 and method == "POST":
        return "GET"
    return method


def _redirect_request(request, status_code, method, url):
    """Returns the request the next redirect hop actually sends.

    ``PreparedRequest.copy()`` copies the method, body and framing headers. A
    302/303 rewrites anything but HEAD to GET, and every non-307/308 hop drops
    the body, so a plain copy described a GET as a POST with a stale
    Content-Length. That copy is what ``Response.history`` exposes and what
    ``resolve_redirects(yield_requests=True)`` yields, so callers saw a request
    that was never sent.

    Args:
        request: The request that produced the redirect.
        status_code: The redirect status.
        method: The Core's ``new_method``, or ``None`` to derive it.
        url: The next hop's URL, already resolved against the redirect.

    Returns:
        A copied request ready to describe (or send) the next hop.
    """
    following = request.copy()
    following.url = url
    rewritten = method or _redirect_method(status_code, request.method)
    if rewritten:
        following.method = rewritten.upper()
    if status_code in (307, 308):
        return following
    if following.headers is not None:
        for name in _REDIRECT_BODY_HEADERS:
            if name in following.headers:
                del following.headers[name]
    following.body = None
    following.stream_body = False
    return following


class RetryStrategy(object):
    """curl_cffi-shaped retry policy."""

    def __init__(self, count, delay=0.0, jitter=0.0, backoff="linear",
                 codes=(429, 500, 502, 503, 504)):
        if count < 0:
            raise ValueError("retry count must be >= 0")
        if delay < 0 or jitter < 0:
            raise ValueError("retry delay and jitter must be >= 0")
        if backoff not in ("linear", "exponential"):
            raise ValueError("backoff must be 'linear' or 'exponential'")
        self.count = int(count)
        self.delay = float(delay)
        self.jitter = float(jitter)
        self.backoff = backoff
        self.codes = frozenset(codes or ())

    @classmethod
    def coerce(cls, value):
        if value is None:
            return cls(0)
        if isinstance(value, RetryStrategy):
            return value
        return cls(int(value))

    def sleep_for(self, attempt):
        if self.backoff == "exponential":
            delay = self.delay * (2 ** max(0, attempt - 1))
        else:
            delay = self.delay * attempt
        if self.jitter:
            delay += random.uniform(0, self.jitter)
        return delay

    def should_retry_status(self, status_code):
        return status_code in self.codes


def _body_can_be_resent(prepared):
    """True when *prepared*'s body can be produced a second time.

    A transport failure never reached the origin, so replaying the request
    cannot duplicate an effect and the method does not matter -- but the body
    still has to exist. A streamed body has already been consumed from the
    caller's one-shot iterator, so a second attempt sends whatever is left of
    it. Measured before this guard: a two-chunk upload retried after a -130
    reached the origin as the single fragment ``PART2``, because the first
    attempt had already taken ``PART1`` from the generator.
    """
    return not prepared.stream_body


def _request_is_replayable(prepared):
    """True when re-sending *prepared* cannot duplicate an effect at the origin.

    Stricter than :func:`_body_can_be_resent` because it is also used for
    status-code retries: a 5xx is a response *from* the origin, so the first
    attempt was already delivered and only an idempotent method may be sent
    again. A streamed body is excluded either way.
    """
    if prepared.method.upper() not in ("GET", "HEAD", "OPTIONS", "TRACE", "PUT",
                                       "DELETE"):
        return False
    return _body_can_be_resent(prepared)


def _is_retriable_proxy_failure(error):
    """True when *error* is a proxy failure that never reached the origin."""
    if not isinstance(error, ProxyError):
        return False
    text = str(error)
    return any(name in text for name in RETRIABLE_PROXY_ERRORS)


def _record_stream_size(hint, total):
    session_ref, url = hint
    session = session_ref()
    if session is not None:
        session._note_body_size(url, total)


class _SyncBodyReader(object):
    """Pull-based body reader with a limit check.

    ``__del__`` is a safety net, not the intended path: an abandoned
    ``stream=True`` response would otherwise leave the Core request alive with a
    paused body queue.
    """

    def __init__(self, request, limit, lease=None):
        self._request = request
        self._limit = limit
        self._total = 0
        self._size_hint = None
        self._closed = False
        self._cancelled = False
        #: The engine pin, transferred here when the caller asked for the body
        #: unread: the slot is in use for as long as this reader can still call
        #: into it, which is exactly the body's lifetime.
        self._lease = lease
        #: The body reached its end, so nothing was abandoned.
        self._exhausted = False
        #: The owner gave the reader up on purpose (``Response.close()``, the
        #: ``content`` setter, a limit violation).  Only a reader that was
        #: neither exhausted nor released warns from ``__del__``: the other two
        #: are the caller doing the right thing.
        self._released = False

    def __iter__(self):
        while not self._closed:
            try:
                chunk = self._request.next_body()
            except RuntimeError as error:
                self._released = True
                self.close(cancel=False)
                raise map_native_error(error)
            if chunk is None:
                self._exhausted = True
                self.close()
                if self._size_hint is not None:
                    _record_stream_size(self._size_hint, self._total)
                return
            self._total += len(chunk)
            if self._limit is not None and self._total > self._limit:
                self._released = True
                self.close(cancel=True)
                raise ResponseTooLarge(
                    "response exceeded max_response_bytes=%d" % self._limit)
            yield bytes(chunk)

    def close(self, cancel=None):
        # ``cancel=None`` means "cancel unless the body was exhausted": the
        # generator that calls this is the one place that cannot tell a dropped
        # stream from a finished one, and a finished body needs only a detach.
        # An explicit True/False still wins, because the limit violation and the
        # Core-error paths know which they are.
        #
        # ``cancel`` is honoured even when the reader is already closed.  The first
        # close is usually the non-cancelling detach from ``_stream_chunks``'s
        # ``finally``, and the cancelling one arrives afterwards from ``__del__``
        # or ``Response.close()``; returning early there dropped the only
        # ``mn_request_cancel`` the caller ever asked for.  ``_cancelled`` makes it
        # idempotent, because the ABI cancel is not free (it posts to the Core).
        # Any close means no further reads, so the pin goes back here rather than
        # in each exit path: __iter__ reaches this on end-of-body, on a Core
        # error and on a limit violation, and the generator calls it when it is
        # dropped.
        self._release_lease()
        if cancel is None:
            cancel = not self._exhausted
        if cancel and not self._cancelled:
            self._cancelled = True
            try:
                self._request.cancel()
            except RuntimeError:
                pass
        if self._closed:
            return
        self._closed = True
        try:
            self._request.detach_callback()
        except RuntimeError:
            pass

    def _release_lease(self):
        """Drops the transferred pin.

        Only a one-request engine goes to the retire worker.  Handing a CACHED
        slot there is wrong, and it was measured as a crash: the worker calls
        EngineSlot.release_engine(), which nulls the engine attribute, so the next
        request served by that cached slot failed with a NoneType has no attribute
        request AttributeError.  A pooled slot is kept alive by the cache anyway,
        so dropping the lease reference costs nothing.
        """
        lease, self._lease = self._lease, None
        if lease is None:
            return
        slot = lease.release()
        if slot is not None and slot.single_use:
            retire_engine_slot(slot)

    def release(self):
        """Closes the reader because its owner gave it up on purpose.

        ``Response.close()`` and the ``content`` setter use this instead of
        ``close(cancel=True)`` so the teardown is not later mistaken for the
        caller dropping a live stream: only the garbage-collected path warns.
        """
        self._released = True
        self.close(cancel=True)

    def __del__(self):
        try:
            if not self._exhausted and not self._released:
                # The caller dropped a live stream without close().  Before the
                # cancel below existed this was silent AND the Core kept reading
                # to EOF, so the only observable was a download nobody asked
                # for; ResourceWarning is what makes the drop site findable.
                warnings.warn(
                    "unclosed streaming response: a Response returned by "
                    "stream=True was collected without close(); its body has "
                    "been cancelled. Use 'with session.get(url, stream=True) as "
                    "response:' or call response.close().",
                    ResourceWarning, stacklevel=2)
        except Exception:
            # Promoting ResourceWarning to an exception must not skip cleanup.
            pass
        try:
            # ``cancel=not self._exhausted``: an exhausted body has already
            # reached the terminal callback, where the ABI answers
            # MN_ERROR_INVALID_STATE -- a round trip that buys nothing and that
            # this path used to skip only because ``close`` returned early.
            self.close(cancel=not self._exhausted)
        except Exception:
            pass


class _SessionGate(object):
    """A session-wide permit count with waiters on their own event loops.

    A fresh asyncio.Semaphore for each loop lets both loops spend the entire
    budget. Only the waiting Futures are loop-specific. No loop needs to be
    running on behalf of another, and the uncontended path creates no Future.
    Wakeups are notifications, not permit transfers: a resumed waiter claims
    under the lock. Waiters are grouped by loop, with at most the available
    permit count notified per loop. A stopped loop cannot block another loop,
    and one release does not wake every request waiting on the same loop.
    """

    __slots__ = ("_value", "_waiters", "_lock")

    def __init__(self, value):
        if value < 0:
            raise ValueError("Semaphore initial value must be >= 0")
        self._value = value
        self._waiters = OrderedDict()
        self._lock = threading.Lock()

    async def acquire(self, loop):
        waiter = None
        while True:
            with self._lock:
                resumed = waiter is not None
                if resumed:
                    self._remove_waiter_locked(loop, waiter)
                self._prune_waiters_locked()
                if self._value and (resumed or loop not in self._waiters):
                    self._value -= 1
                    self._notify_waiters_locked()
                    return
                waiter = loop.create_future()
                self._waiters.setdefault(loop, OrderedDict())[waiter] = False
                self._notify_waiters_locked()
            try:
                await waiter
            except BaseException:
                with self._lock:
                    self._remove_waiter_locked(loop, waiter)
                    self._notify_waiters_locked()
                raise

    def _remove_waiter_locked(self, loop, waiter):
        waiters = self._waiters.get(loop)
        if waiters is not None:
            waiters.pop(waiter, None)
            if not waiters:
                self._waiters.pop(loop, None)

    def _prune_waiters_locked(self):
        if not self._waiters:
            return
        for loop, waiters in list(self._waiters.items()):
            if loop.is_closed():
                self._waiters.pop(loop, None)
                continue
            while waiters and next(iter(waiters)).cancelled():
                waiters.popitem(last=False)
            if not waiters:
                self._waiters.pop(loop, None)

    def _deliver(self, loop, waiter):
        with self._lock:
            waiters = self._waiters.get(loop)
            if waiters is None or waiter not in waiters:
                return
            if waiter.cancelled():
                self._remove_waiter_locked(loop, waiter)
            elif not waiter.done():
                waiter.set_result(None)
                return
            self._notify_waiters_locked()

    def _notify_waiters_locked(self):
        """Wake queued waiters without assigning permits to their loops."""
        if self._value <= 0:
            return
        self._prune_waiters_locked()
        if not self._waiters:
            return
        try:
            running = getattr(asyncio, "get_running_loop", None)
            current = running() if running is not None else None
        except RuntimeError:  # e.g. release from a GC thread
            current = None
        for loop, waiters in list(self._waiters.items()):
            for index, (waiter, notified) in enumerate(waiters.items()):
                if index >= self._value:
                    break
                if notified or waiter.done():
                    continue
                waiters[waiter] = True
                if current is loop:
                    waiter.set_result(None)
                    continue
                try:
                    loop.call_soon_threadsafe(self._deliver, loop, waiter)
                except RuntimeError:
                    waiters[waiter] = False
                    if loop.is_closed():
                        self._waiters.pop(loop, None)
                        break
                    raise

    def release(self):
        with self._lock:
            self._value += 1
            self._notify_waiters_locked()


class _StreamPermit(object):
    """One slot in an ``AsyncSession``'s active-stream budget.

    The permit is acquired before the request starts and is transferred to the
    asynchronous body reader when the response head arrives.  The reader releases
    it on EOF, ``aclose()``, cancellation or an error, so the budget covers the
    whole body phase rather than only the wait for headers.
    """

    __slots__ = ("_gate", "_released", "transferred")

    def __init__(self, gate):
        self._gate = gate
        self._released = False
        #: Set when the body reader owns the permit.  The ``_send_once``
        #: cleanup must not release a permit that was handed over.
        self.transferred = False

    def transfer(self):
        """Hands the permit to the body reader."""
        self.transferred = True

    def release(self):
        """Returns the slot exactly once."""
        if not self._released:
            self._released = True
            self._gate.release()


class _AsyncBodyReader(object):
    def __init__(self, state, limit, lease=None, stream_permit=None):
        self._state = state
        self._limit = limit
        self._total = 0
        self._size_hint = None
        self._closed = False
        #: Same pin as the synchronous reader: held until the body ends.
        self._lease = lease
        #: The active-stream slot, when the session configured one.
        self._stream_permit = stream_permit

    @property
    def state(self):
        """The :class:`_AsyncState` this reader drains.

        Public so ``AsyncResponse._release_async_body`` can find the owning
        event loop to cancel from.
        """
        return self._state

    @property
    def buffer_stats(self):
        """Python/Rust buffer high-water marks and pause counts for this body."""
        return self._state.buffer_stats

    def __aiter__(self):
        return self

    async def __anext__(self):
        state = self._state
        while True:
            if state.chunks:
                chunk = state.chunks.popleft()
                state.buffered -= len(chunk)
                state.resume()
                self._total += len(chunk)
                if self._limit is not None and self._total > self._limit:
                    await self.aclose(cancel=True)
                    raise ResponseTooLarge(
                        "response exceeded max_response_bytes=%d" % self._limit)
                return chunk
            if state.error is not None:
                error = state.error
                await self.aclose()
                raise error
            if self._closed:
                raise StopAsyncIteration
            if state.done:
                await self.aclose()
                if self._size_hint is not None:
                    _record_stream_size(self._size_hint, self._total)
                raise StopAsyncIteration
            try:
                await state.wait()
            except asyncio.CancelledError:
                await self.aclose(cancel=True)
                raise
            except Timeout:
                await self.aclose(cancel=True)
                raise

    async def aclose(self, cancel=False):
        self.release_without_loop(cancel=cancel)

    def release_without_loop(self, cancel=False):
        """Finishes the reader without needing a running event loop.

        ``aclose`` exists so callers can ``await`` the teardown, but every
        step it takes -- ``state.finish`` cancels the Core request, detaches
        the callback and clears the buffer -- is synchronous. A caller that
        must release from *outside* the loop (an abandoned response being
        closed from another thread, or a loop that already stopped) needs
        this form: scheduling a coroutine on a loop that will never run it
        leaves the native request alive and the socket open.
        """
        if self._closed:
            return
        self._closed = True
        # Release the stream budget before the engine pin: a new body may start
        # on the same engine while this reader's teardown is still running.
        permit, self._stream_permit = self._stream_permit, None
        if permit is not None:
            permit.release()
        lease, self._lease = self._lease, None
        if lease is not None:
            slot = lease.release()
            if slot is not None and slot.single_use:
                # Only a one-shot engine; see _SyncBodyReader._release_lease.
                retire_engine_slot(slot)
        self._state.finish(cancel=cancel)


#: Set CHROME_CLIENT_WAKEUP_BATCH=0 to run ABI 16 with per-request wakeups.
#: Kept as a measurement switch: the only difference between the two arms of a
#: batch A/B is then this flag, not a different library or a different build.
_WAKEUP_BATCH_DISABLED = os.environ.get("CHROME_CLIENT_WAKEUP_BATCH", "1") == "0"


def _batch_drain(notifies):
    """Drains one Core batch on the loop thread for legacy native modules.

    Current native modules use a private coalescing callback in the extension;
    this function remains the ABI-compatible callable passed by older modules.

    Args:
        notifies: The per-request notify callables for this batch.
    """
    for notify in notifies:
        notify()


class _AsyncState(object):
    """Per-request asyncio bridge.

    The Core wakes the loop with ``call_soon_threadsafe``; this drains up to
    ``ASYNC_POLL_BATCH`` events per wakeup instead of one, so a multi-megabyte
    body does not pay an event-loop round trip per Core chunk.  A deadline uses a
    single ``call_later`` timer rather than ``wait_for``, which would add a Task
    and a Future per request.
    """

    __slots__ = ("request", "loop", "future", "chunks", "buffered", "done", "error",
                 "status", "raw_headers", "body", "stream", "limit", "total",
                 "wake", "timer", "closed", "throttled", "hops", "follow",
                 "http_version", "header_fields", "reason_phrase", "ech_status",
                 "python_buffer_peak", "python_pauses", "native_buffer_peak",
                 "native_pauses", "native_paused", "notify_calls", "poll_calls",
                 "events_seen")

    def __init__(self, request, loop, stream, limit, timeout, follow=True):
        self.request = request
        self.loop = loop
        self.future = None if stream else loop.create_future()
        self.stream = stream
        self.limit = limit
        self.chunks = deque() if stream else None
        self.buffered = 0
        #: Peaks and pause transitions are diagnostic, not a public API.  The
        #: Python deque and the Rust queue are separate buffers; each is counted
        #: separately so a threshold cannot be tuned from one and blamed on the
        #: other.
        self.python_buffer_peak = 0
        self.python_pauses = 0
        self.native_buffer_peak = 0
        self.native_pauses = 0
        self.native_paused = False
        #: Wakeup diagnostics.  ``notify_calls`` is what the Core (or the batch
        #: dispatcher) called; ``poll_calls`` is the number of drains, and
        #: ``events_seen`` the total events those drains carried.
        self.notify_calls = 0
        self.poll_calls = 0
        self.events_seen = 0
        self.total = 0
        self.done = False
        self.error = None
        self.status = 0
        self.raw_headers = b""
        #: The protocol the Core reported, or ``None`` when it did not know.
        self.http_version = None
        #: Parsed header fields from the Core, or ``None`` before a response.
        self.header_fields = None
        #: Reason phrase from the Core, or ``None`` before a response.
        self.reason_phrase = None
        #: ECH status the Core reported, or ``None`` before a response.
        self.ech_status = None
        self.body = None if stream else []
        self.wake = asyncio.Event() if stream else None
        self.closed = False
        self.throttled = False
        self.hops = []
        self.follow = follow
        self.timer = loop.call_later(timeout, self._expire) if timeout else None

    # -- loop-thread callbacks ---------------------------------------------
    # There is deliberately no bulk drain-everything helper here. One used to
    # exist and nothing called it; worse, it cleared the buffered count and the
    # throttled flag without re-arming the reader. Once a stream is throttled the
    # Core has already stopped reading and will not post another event, so
    # clearing that flag is the one operation that cannot be undone by hand: the
    # request would stay asleep forever. resume() below is the only place that
    # clears it, and it re-arms with call_soon.

    def notify(self):
        if self.closed or self.done:
            return
        self.notify_calls += 1
        if self.stream and self.buffered >= STREAM_BUFFER_LIMIT:
            if not self.throttled:
                self.throttled = True
                self.python_pauses += 1
            return
        self.poll_calls += 1
        batch = ASYNC_POLL_BATCH
        if self.stream:
            # A full batch can add 64 chunks at once.  Once the remaining room
            # is smaller than that, drain one event at a time so the Python
            # buffer cannot jump to twice the watermark (measured 2.00x before
            # this guard).
            headroom = STREAM_BUFFER_LIMIT - self.buffered
            if headroom <= batch * STREAM_POLL_CHUNK_BUDGET:
                batch = max(1, headroom // STREAM_POLL_CHUNK_BUDGET)
        try:
            events = self.request.poll_events(batch)
        except RuntimeError as error:
            self._fail(map_native_error(error))
            return
        self.events_seen += len(events)
        for kind, code, raw_headers, chunk, message, fields in events:
            if kind == "body":
                self._on_body(chunk)
            elif kind == "response":
                self.status = code
                self.raw_headers = raw_headers
                # The Core parsed the block; the binding hands the fields and
                # the reason phrase over in this event because the response head
                # it took them from is consumed by the same call. Reading them
                # off the request instead (header_fields() / reason_phrase())
                # answered None on every asynchronous response, so _finalize
                # fell back to parse_raw_headers and the facade redid the Core's
                # grammar in Python -- measured, one parse per response.
                #
                # Both extensions report the fields and the phrase: the cp36 crate
                # used to send an empty list and a None message, which made this
                # fallback parse on every asynchronous response there while the
                # modern crate parsed none. The two are filled identically now, so
                # the fallback below is reached only for a hop or a Core answer of
                # UNKNOWN, not for one binding's gap.
                self.reason_phrase = message
                self.header_fields = fields
                self.http_version, self.ech_status = self.request.response_metadata()
                if self.stream:
                    self._signal()
            elif kind == "redirect":
                self._on_redirect(code, raw_headers, chunk, fields, message)
            elif kind == "done":
                self._on_done()
            elif kind == "error":
                self._fail(map_native_error(message or "request failed"))
            if self.closed or self.done:
                return
        if len(events) == batch:
            # The requested ceiling, not an empty queue, ended the drain, so
            # nothing else will wake us: re-arm explicitly.  A narrowed batch
            # (near the Python watermark) takes the same path; otherwise the
            # remaining events would sit in the native queue with no wakeup.
            self.loop.call_soon(self.notify)

    def error_is_lazy(self):
        """True when the pending error belongs to the body consumer.

        Two failures can be recorded while the head is still being awaited,
        and they belong to different owners:

        * A deadline (``Timeout``) is a property of the request, so it must
          surface from ``get()`` -- a streaming caller waiting on headers
          should not be left asleep.
        * ``max_response_bytes`` is a property of the body, so it must surface
          while the caller is consuming, the same place the synchronous path
          reports it. Raising it from ``get()`` would deny the caller the
          streaming response it asked for.
        """
        return self.stream and isinstance(self.error, ResponseTooLarge)

    def _on_body(self, chunk):
        self.total += len(chunk)
        if self.limit is not None and self.total > self.limit:
            self._fail(ResponseTooLarge(
                "response exceeded max_response_bytes=%d" % self.limit), cancel=True)
            return
        if self.stream:
            self.chunks.append(bytes(chunk))
            self.buffered += len(chunk)
            if self.buffered > self.python_buffer_peak:
                self.python_buffer_peak = self.buffered
            self._signal()
        else:
            # A list of the Core's own buffers, joined once when the response is
            # assembled.  Extending a bytearray copied every chunk on arrival and
            # then copied the whole body again on ``bytes(...)``, so a large
            # download paid two full copies; joining once pays one.
            self.body.append(chunk)

    def _sample_native(self):
        """Samples the Rust queue without making diagnostics a hard dependency.

        The two extensions ship together, but a caller can still load an older
        native module against a newer facade; a missing method must not turn a
        request into a failure.
        """
        sample = getattr(self.request, "buffer_stats", None)
        if sample is None:
            return
        try:
            queued, peak, pauses, paused = sample()
        except (AttributeError, RuntimeError, TypeError, ValueError):
            return
        if peak > self.native_buffer_peak:
            self.native_buffer_peak = peak
        if pauses > self.native_pauses:
            self.native_pauses = pauses
        self.native_paused = bool(paused)

    @property
    def buffer_stats(self):
        """Returns the Python and Rust buffer high-water marks and pauses.

        Rust statistics are sampled only when requested, so diagnostic reads do
        not add a native mutex/FFI round trip to each asyncio wakeup.
        """
        self._sample_native()
        return {
            "python_peak": self.python_buffer_peak,
            "python_pauses": self.python_pauses,
            "native_peak": self.native_buffer_peak,
            "native_pauses": self.native_pauses,
            "native_paused": self.native_paused,
        }

    @property
    def wakeup_stats(self):
        """Returns per-request callback, poll and event counts."""
        return {
            "notify_calls": self.notify_calls,
            "poll_calls": self.poll_calls,
            "events_seen": self.events_seen,
        }

    def _on_redirect(self, status_code, raw_headers, new_url, fields=None, method=None):
        if self.follow:
            self.hops.append((status_code, raw_headers, bytes(new_url).decode(
                "utf-8", "replace"), method or "", fields))
            return
        # Chromium defers the hop waiting for `follow_redirect`; the caller asked
        # not to follow, so the 3xx is the response.
        self.status = status_code
        self.raw_headers = raw_headers
        self.done = True
        self._cancel_timer()
        try:
            self.request.cancel()
        except RuntimeError:
            pass
        if self.future is not None and not self.future.done():
            self.future.set_result(True)
        self._signal()

    def _on_done(self):
        self.done = True
        self._cancel_timer()
        if not self.stream and not self.future.done():
            self.future.set_result(True)
        self._signal()

    def _fail(self, error, cancel=False):
        if self.error is None:
            self.error = error
        self.done = True
        self._cancel_timer()
        if cancel:
            try:
                self.request.cancel()
            except RuntimeError:
                pass
        # A streaming consumer waits on `wake`, never on `future`; resolving the
        # future instead of signalling would leave that consumer asleep forever,
        # and would also leave an exception nobody retrieves.
        if not self.stream and not self.future.done():
            self.future.set_exception(error)
        # A failure that belongs to the request rather than to the body (a
        # deadline, a Core error) makes every buffered chunk unreachable: the
        # reader raises instead of yielding, so the deque would only be cleared
        # by a later close() or __del__.  Measured: a timed-out stream still held
        # 1.03 MiB in 35 chunks until the response was closed.  ``ResponseTooLarge``
        # is deliberately NOT cleared here -- that failure is reported while the
        # caller is consuming, so the bytes already buffered still belong to it.
        if self.chunks is not None and not self.error_is_lazy():
            self.chunks.clear()
            self.buffered = 0
        self._signal()

    def _expire(self):
        self.timer = None
        self._fail(Timeout("request timed out"), cancel=True)

    def _signal(self):
        if self.wake is not None:
            self.wake.set()

    def _cancel_timer(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None

    # -- consumer side ------------------------------------------------------
    def resume(self):
        if self.throttled and not self.done and self.buffered < STREAM_BUFFER_LIMIT:
            self.throttled = False
            self.loop.call_soon(self.notify)

    async def wait(self):
        self.wake.clear()
        await self.wake.wait()

    def finish(self, cancel=False):
        if self.closed:
            return
        self.closed = True
        self._cancel_timer()
        if cancel:
            try:
                self.request.cancel()
            except RuntimeError:
                pass
        try:
            self.request.detach_callback()
        except RuntimeError:
            pass
        if self.chunks is not None:
            self.chunks.clear()
        self.buffered = 0
        self._signal()
        if self.future is not None and not self.future.done():
            self.future.cancel()


def _data_body(request):
    """True when the body is form-encoded, the plan's signal for ``Origin``.

    ``data_body`` is not "some bytes exist".  A raw string/bytes body and a
    streamed upload have no form Content-Type; treating them as form data made
    the plan assert ``application/x-www-form-urlencoded`` for a body that never
    had it.

    Args:
        request: The caller's :class:`Request`.

    Returns:
        ``True`` when ``data=`` produced a form-encoded body.
    """
    data = getattr(request, "data", None)
    return bool(data) \
        and getattr(request, "json", None) is None \
        and not getattr(request, "files", None) \
        and not isinstance(data, (str, bytes, bytearray, memoryview)) \
        and not _multipart.is_stream_body(data)


class _RequestExecution(object):
    """One prepared request on a pinned lease, shared by both drivers.

    This is deliberately not a pool and not a third request implementation. The
    caller still acquires the lease and still owns the wait loop, cancellation,
    body reader and stream permit. What lives here is the part that must not
    differ between the blocking and asyncio drivers: resolving request-scoped
    cookies on the chosen slot, rebinding the lease when that resolution
    produced a replacement engine, registering a per-request certificate,
    constructing the native request, and retiring the slot/cookies exactly once
    on every exit.

    It performs no blocking I/O, never ``await``s and never transfers the lease
    to a body reader. Those are driver decisions, and keeping them out is what
    lets the synchronous and asynchronous paths share policy without sharing a
    wait loop.
    """

    def __init__(self, session, lease, prepared, options, discard):
        self.session = session
        self.lease = lease
        self.prepared = prepared
        self.options = options
        self.discard = discard
        self.slot = lease.slot
        # A stream may have waited for admission while the session changed.
        # Check the actual lease before writing cookies or starting any I/O.
        platform = prepared._prepared_platform
        if platform is not None:
            config = self.slot.config
            if (config.impersonate != prepared._prepared_profile or
                    (config.platform != platform and
                     _effective_platform(config.platform) != _effective_platform(platform))):
                raise ImpersonateError(
                    "the engine profile or platform conflicts with the prepared headers. "
                    "Prepare a new request for the selected identity")
        self.written = ()
        self.previous = ()
        self.throwaway = False
        self.stream = bool(options.get("stream"))
        self.limit = options.get("max_response_bytes")
        self.follow = bool(options.get("allow_redirects", True))
        self.native = None
        self.started = None
        self._retired = False

    def prepare(self):
        """Resolves cookies on the current slot and adopts the result."""
        resolved = self.session._resolve_cookies(
            self.slot, self.prepared, self.discard)
        return self.adopt(*resolved)

    def adopt(self, slot, prepared, written=None, previous=None):
        """Moves this execution onto the engine that will actually send it.

        Called by the synchronous path after :meth:`prepare`, and by the
        asyncio path after it has built a discard engine in its executor. The
        certificate is registered before the request starts and the lease is
        rebound so ``inflight`` follows the replacement engine rather than the
        one the request abandoned.
        """
        self.slot = slot
        self.prepared = prepared
        self.written = written or ()
        self.previous = previous or ()
        self.lease.rebind(slot)
        self.throwaway = bool(getattr(slot, "single_use", False))
        cert = self.session._effective_client_cert(prepared.url, self.options)
        if cert is not None:
            slot.set_client_certificate(*cert)
        return self

    def begin(self):
        """Starts the elapsed clock after slot preparation, as before."""
        self.started = _now()

    def native_request(self):
        """Builds the Core request; maps a Core construction error once."""
        try:
            self.native = self.session._native_request(
                self.slot, self.prepared, self.options.get("timeout"),
                self.follow, self.options.get("cache_mode"),
                self.options.get("priority"))
        except RuntimeError as error:
            # ``UnsupportedFeature`` inherits from both RequestException and
            # RuntimeError; the facade raised it on purpose and its wording must
            # not be re-classified as a Core error.
            if isinstance(error, RequestException):
                raise
            raise map_native_error(error, request=self.prepared)
        return self.native

    def new_response(self, async_mode=False):
        """Creates the response shell; the driver picks its blocking model."""
        return self.session._new_response(async_mode=async_mode)

    def transfer_stream(self):
        """The reader now owns both the pin and any one-shot retirement."""
        if self.lease is not None:
            self.lease.transfer()
            self.throwaway = False

    def finalize(self, response, status_code, raw_headers, hops, body=None,
                 http_version=None, header_fields=None, reason_phrase=None,
                 ech_status=None):
        """Assembles a response through the one shared finalizer."""
        return self.session._finalize(
            response, self.prepared, status_code, raw_headers, hops,
            self.started, self.slot, self.discard, body=body,
            http_version=http_version, header_fields=header_fields,
            reason_phrase=reason_phrase, ech_status=ech_status,
            default_encoding=self.options.get("default_encoding"))

    def retire(self):
        """Retires request-scoped cookies and a one-request engine, once."""
        if self._retired:
            return
        self._retired = True
        try:
            if self.written or self.previous:
                self.session._retire_request_cookies(
                    self.slot, self.written, self.previous, self.prepared.url)
        finally:
            if self.throwaway:
                retire_engine_slot(self.slot)


class _StreamFlag(int):
    """``Session.stream`` as both the requests flag and curl_cffi's helper.

    requests documents ``Session.stream`` as a boolean; curl_cffi documents
    ``Session.stream(method, url)`` as a streaming context manager.  This is an
    ``int`` -- so it behaves as the flag in every conditional and comparison --
    that is also callable, so both spellings work.  Only ``is True`` / ``is False``
    identity checks would see the difference.
    """

    def __new__(cls, value, session):
        instance = int.__new__(cls, 1 if value else 0)
        instance._session = session
        return instance

    def __call__(self, method, url, **kwargs):
        return self._session._stream_context(method, url, **kwargs)

    def __repr__(self):
        return repr(bool(self))


def _forget_rejected_cookie(session, cookie):
    """Drops a cookie the store refused from the jar that just recorded it.

    The store is the truth and the jar is its view, so an entry the store
    declined must not stay where ``session.cookies`` reports it: the jar would
    name a cookie that this response and every later request does not send, and
    the divergence has no reconciler -- the request path sends what the store
    holds.

    ``cookielib``'s own clear, not ``RequestsCookieJar.clear``: the jar's
    clear writes the removal through to the sink, and there is no row to delete.
    It would also resolve its slot from ``cookies.default_source`` instead of
    the URL this write used, which can be a different engine.

    Args:
        session: The owning :class:`BaseSession`.
        cookie: The ``cookielib.Cookie`` the store refused.
    """
    jar = getattr(session, "cookies", None)
    if jar is None:
        return
    cookielib.CookieJar.clear(jar, cookie.domain, cookie.path, cookie.name)


class _SessionJarSink(object):
    """Forwards a jar mutation to the session's engine store.

    A jar can be created before any engine exists (``Session(cookies=...)``)
    and can outlive one (the cache evicts), so the sink resolves the session per
    call rather than capturing a slot. The three methods are exactly what
    :class:`~.cookies.RequestsCookieJar` calls.

    The session is held weakly, and that is what makes the whole object graph
    collectable by reference counting instead of waiting for a cyclic
    collection. A strong reference here closes a cycle --
    session -> jar -> sink -> session -- and an object in a cycle never reaches
    a refcount of zero even after every external reference is gone. The session
    holds its native resources as attributes (``_engines`` -> ``EngineSlot`` ->
    the Chromium context and its socket pool), so nothing releases them until the
    cyclic collector visits that generation. Measured with the collector
    disabled: 200 create/request/close cycles left 200 sessions and 403 open
    descriptors, all reclaimed by a single ``gc.collect()``. With the weak
    reference the same loop leaves 0.
    """

    __slots__ = ("_session",)

    def __init__(self, session):
        """Binds the sink to the session whose store it mirrors.

        Args:
            session: The owning :class:`BaseSession`.
        """
        self._session = weakref.ref(session)

    def _owner(self):
        """Resolves the session, or refuses once it is gone.

        Returns:
            The live session.

        Raises:
            SessionClosed: The session was collected; only the jar is left.
        """
        session = self._session()
        if session is None:
            raise SessionClosed("Session was closed")
        return session

    @staticmethod
    def _slot(session, source_url):
        """Returns the slot whose store a write for *source_url* belongs to.

        Resolved once per URL per absorption, not once per cookie. The source
        URL is a property of the response, so every ``Set-Cookie`` line
        of one response resolves to the same slot, and resolving it walks
        `_store_slot` -> `_effective_proxy` -> `_engine_config`:
        measured on 40 responses carrying 20 cookies each, 800 `_store_slot`
        calls, 840 `_effective_proxy` and 840 `_engine_config`, with a
        p50 of 28.1 us per `_store_slot` -- 22 ms of that measurement spent
        answering the same question 800 times.

        The cache is only consulted while an absorption is running, and it is
        dropped when the outermost one ends (see `_absorb_cookies`), so a
        slot the request path has evicted since is not kept alive by a stale
        entry.

        Args:
            session: The owning :class:`BaseSession`.
            source_url: The URL the cookie came from, or None.

        Returns:
            The :class:`EngineSlot` for that URL's route.
        """
        if not source_url or not session._absorbing_cookies:
            return session._store_slot(source_url)
        slot = session._absorbed_slots.get(source_url)
        if slot is None:
            slot = session._store_slot(source_url)
            session._absorbed_slots[source_url] = slot
        return slot

    def write_cookie(self, cookie, source_url):
        """Writes one cookie through to the store.

        Under the session's cookie lock, because the jar retires the scopes a
        caller assignment covers and then writes the replacement: two threads
        interleaving those steps can retire each other's work, so the pair has
        to be one critical section rather than two.

        Args:
            cookie: A ``cookielib.Cookie``.
            source_url: The URL the cookie came from.
        """
        session = self._owner()
        with session._cookie_lock:
            try:
                self._slot(session, source_url).write_cookie(cookie, source_url)
            except (ValueError, RequestException):
                # A ``Set-Cookie`` the store refused is not a failure of the
                # request. The response arrived, and Chromium's own answer to a
                # cookie it cannot store -- ``SameSite=None`` without
                # ``Secure`` over plain http, a value over 4096 bytes, a
                # control character -- is to drop that one cookie and keep the
                # rest (net/cookies/parsed_cookie.cc,
                # net/cookies/canonical_cookie.cc). Letting the rejection escape
                # turned a complete 200 into ``InvalidURL: InvalidArgument``:
                # measured, a server sending
                # ``Set-Cookie: a=1; SameSite=None; Path=/`` over http made
                # ``get()`` raise before the caller could read the headers and
                # the body it already held.
                #
                # Only while absorbing. A caller assignment reaches this same
                # sink through ``RequestsCookieJar.set_cookie``, and there the
                # rejection is the caller's to see -- it is the only way to learn
                # the value did not take (AGENTS section 8).
                if not session._absorbing_cookies:
                    raise
                _forget_rejected_cookie(session, cookie)

    def remove_cookie(self, domain, path, name):
        """Deletes one cookie from the store.

        A store that refuses the removal cannot be honoured any further than
        this: the jar has already dropped the entry, and there is no value left
        to write back. During an absorption that is swallowed with the same
        reasoning as :meth:`write_cookie`; outside it the error is the
        caller's.

        Args:
            domain: Cookie domain.
            path: Cookie path.
            name: Cookie name.
        """
        session = self._owner()
        with session._cookie_lock:
            try:
                self._slot(session, None).remove_cookie(domain, path, name)
            except (ValueError, RequestException):
                if not session._absorbing_cookies:
                    raise

    def clear_cookies(self):
        """Empties the store.

        Raises:
            RequestException: The store refused the clear, outside an absorption.
        """
        session = self._owner()
        with session._cookie_lock:
            try:
                self._slot(session, None).clear_cookies()
            except (ValueError, RequestException):
                if not session._absorbing_cookies:
                    raise


class BaseSession(object):
    """Shared configuration, engine selection, and cookie policy."""

    @property
    def max_sockets_per_group(self):
        """Per-origin TCP connection ceiling for engines this session builds.

        Returns:
            ``0`` for Chromium's own limit, otherwise 1..256.
        """
        return self._max_sockets_per_group

    @max_sockets_per_group.setter
    def max_sockets_per_group(self, value):
        """Validates the ceiling on every assignment, not only in the constructor.

        ``normalize_max_sockets`` used to run once, against the constructor
        argument. Assigning the attribute afterwards put the raw value straight
        into the engine cache key, and the Core rejected anything above its
        per-pool soft cap with ``MN_ERROR_INVALID_ARGUMENT`` -- which
        ``map_native_error`` reports as ``InvalidURL``, telling the caller its URL
        was malformed when the URL had nothing to do with it. Measured:
        ``session.max_sockets_per_group = 9999`` then a request raised
        ``InvalidURL``.

        Args:
            value: ``0`` for Chromium's default, otherwise 1..256.

        Raises:
            UnsupportedFeature: The value is negative or above the pool ceiling.
        """
        self._max_sockets_per_group = normalize_max_sockets(value)

    @property
    def stream(self):
        return _StreamFlag(self._stream, self)

    @stream.setter
    def stream(self, value):
        self._stream = bool(value)

    def __init__(self, impersonate=None, proxy=None, proxies=None, proxy_auth=None,
                 verify=True, timeout=None, headers=None, cookies=None, params=None,
                 auth=None, cert=None, stream=False, hooks=None,
                 trust_env=True,
                 allow_redirects=True, max_response_bytes=None,
                 strip_authorization=False, take_body_buffers=False,
                 base_url=None,
                 http_version=None, extra_fp=None,
                 default_headers=True, default_encoding="utf-8",
                 discard_cookies=False, raise_for_status=False, retry=0, cache=True,
                 user_agent=None, accept_language=None,
                 max_engines=DEFAULT_MAX_ENGINES,
                 response_class=None, host_mapping=None, dns_nameservers=None,
                 doh_template=None, dns_secure_mode=None,
                 dns_rotate=False, hsts_bypass=None,
                 proxy_chain=None, platform=None, max_sockets_per_group=0,
                 header_policy=None, header_allow=None, cache_max_bytes=None):
        """Configures defaults shared by requests made through this session.

        ``impersonate`` selects a pinned Chromium profile; omitted, it selects
        the newest one this build ships (``chrome_159`` today), and
        ``impersonate=""`` keeps the bare transport. ``http_version`` can
        pin ``v1``, ``v2`` or ``v3``, and ``proxy``/``proxies`` select the route.
        ``verify`` accepts a boolean or CA bundle path; ``timeout`` accepts one
        deadline or a ``(connect, read)`` pair. Request methods may override these
        defaults for one call.

        Options curl_cffi and libcurl accept that this Core cannot honour are not
        parameters any more: `ja3`/`akamai`/`perk`, `interface`, `doh_url`, `curl_options`,
        `max_recv_speed`, `max_redirects`, `dns_over_tls` and `dns_padding` were removed, so an
        unknown keyword raises `TypeError` instead of being accepted and then
        ignored. docs/COMPATIBILITY_BOUNDARY.md lists the replacement for each.
        """
        self.header_order, self.form_boundary = validate_extra_fp(extra_fp)

        self.impersonate = normalize_impersonate(impersonate)
        if impersonate is None and user_agent is None:
            # Omitting the option means "the newest profile this build ships",
            # not "no profile".  None reaches the Core as chromium_current,
            # whose UA names the revision the Core was built from (measured:
            # Chrome/156.0.0.0) and whose wire block is four fields, so the
            # default identity was older than the newest captured release.
            # "impersonate=''" still selects the bare transport.
            #
            # A caller-supplied ``user_agent`` suppresses the implicit profile:
            # the Core rejects a UA whose version differs from the pinned
            # profile's (ProfileConflict), so defaulting to chrome_158 would
            # turn ``Session(user_agent="Engine/1.0")`` -- a working call --
            # into a construction-time error. The explicit UA is itself an
            # identity choice, and no pinned release claims it.
            self.impersonate = default_impersonate()
        self.http_version = normalize_http_version(http_version)
        self.proxy = proxy
        self.proxies = dict(proxies) if proxies else {}
        self.proxy_auth = proxy_auth
        # ``None`` is not a documented value here, and bool(None) is False:
        # passing one silently turned certificate verification OFF at the
        # engine, which is the one setting where a silent downgrade is
        # unacceptable. The constructor default is True, so an explicit None
        # is read as "leave it at the default" rather than "disable it".
        self.verify = True if verify is None else verify
        #: Chromium MappedHostResolver rules, e.g. "MAP example.test 93.184.216.34".
        #: A rule rewrites only the resolution result: SNI, the Host header and
        #: certificate verification keep using the URL host, which is what makes a
        #: CDN IP reachable without turning its certificate into an IP-SAN one.
        self.host_mapping = normalize_host_mapping(host_mapping)
        #: Resolver configuration. Each of these makes the Core build a
        #: standalone HostResolver instead of using the system one, which is why
        #: they are engine-level and part of the cache key.
        self.dns_nameservers = normalize_dns_nameservers(dns_nameservers)
        self.doh_template, self.dns_secure_mode = normalize_doh(
            doh_template, dns_secure_mode)
        self.dns_over_tls = False
        self.dns_rotate = bool(dns_rotate)
        self.dns_padding = False
        self.hsts_bypass = normalize_hsts_bypass(hsts_bypass)
        # The ABI rejects both at once (core/abi/minicronet.h: proxy_chain and
        # proxy_rules "describe the same connection path twice"), but the
        # rejection used to arrive with the FIRST REQUEST as InvalidURL /
        # InvalidArgument -- a URL error for a configuration conflict. The
        # combination is decidable here, so it is refused here.
        if proxy is not None and proxy_chain is not None:
            raise InvalidProxyURL(
                "proxy= and proxy_chain= both describe the connection path; "
                "set one of them")
        self.proxy_chain = normalize_proxy_chain(proxy_chain)
        self.platform = normalize_platform(platform)
        self.max_sockets_per_group = max_sockets_per_group
        #: Client certificate for mTLS, parsed to (cert_pem, key_pem) bytes.
        #: The certificate is registered on the engine per (host, port) just
        #: before a request needs it -- see _register_client_cert -- because the
        #: Core keys it by server and an engine may be shared by many hosts.
        self.cert = normalize_client_cert(cert)
        #: Per-(host, port) client certificates, registered at runtime.
        self._client_certs = {}
        #: Constructor ``cert=`` applies to every server this session reaches.
        #: The host is only known when a request is made, so it is kept here
        #: and resolved per request rather than keyed by host at construction.
        self._client_cert_default = self.cert
        self.timeout = timeout
        self.params = dict(params) if params else {}
        self.auth = build_auth(auth)
        self.stream = stream
        self.hooks = {"response": []}
        #: Cap on redirects, or None for Chromium's own ceiling
        #: (CHROMIUM_MAX_REDIRECTS). requests defaults this to 30, but this
        #: build cannot follow 30: Chromium stops at 20 inside one URLRequest,
        #: so accepting 30 would promise a limit that never holds. None means
        #: "no caller cap"; an explicit value at or above 20 raises from
        #: _validate_max_redirects rather than being clamped to 20.
        # Each of these is documented as a flag with a True/False default, never
        # None. bool(None) is False, so an explicit None silently SELECTED the
        # off state -- measured: cache=None disabled the HTTP cache, and
        # default_headers=None dropped every captured browser header. None is
        # read here as "leave the default", the same rule verify= follows.
        self.trust_env = True if trust_env is None else trust_env
        # Environment proxy resolution is stable for the lifetime of a Session
        # in the common case. Capture it lazily so constructing an unused
        # session remains free, then pass the snapshot through the request path
        # instead of reading eight process variables on every request.
        self._environment_proxy_cache = _ENVIRONMENT_UNSET
        self._environment_proxy_lock = threading.Lock()
        self.allow_redirects = True if allow_redirects is None else allow_redirects
        #: Drop a caller-supplied ``Authorization`` when a redirect changes the
        #: origin. Off by default: this was silently broken before ABI 12 (the
        #: header reached the new host), so turning it on is a behaviour change
        #: callers opt into. See docs/COMPATIBILITY_BOUNDARY.md.
        self.strip_authorization = bool(strip_authorization)
        #: Wrap the Core body buffer instead of copying it, handing the memory
        #: back through the ABI when the chunk is dropped. Off by default: the
        #: copy is about 1.6% of a 64 MiB local stream, so this exists for the
        #: allocation behaviour, not for throughput.
        self.take_body_buffers = bool(take_body_buffers)
        self.base_url = base_url
        self.default_encoding = default_encoding
        self.discard_cookies = discard_cookies
        self.raise_for_status = raise_for_status
        self.retry = RetryStrategy.coerce(retry)
        self.cache = True if cache is None else cache
        self.user_agent = user_agent
        self.accept_language = accept_language
        self.response_class = response_class
        self.max_response_bytes = _validate_max_response_bytes(max_response_bytes)
        self.extra_fp = extra_fp

        #: Whether the profile's captured browser headers are injected.  Stored,
        #: not just consumed at construction: :meth:`_browser_headers` reads it on
        #: every request, and a session that says "no default headers" must keep
        #: saying so for its whole life.
        self.default_headers = True if default_headers is None else bool(default_headers)
        # A pinned release carries a measured Accept-Language.  The Core emits
        # this field from the engine settings when it is absent from extra
        # headers, which is required around Referer: Chromium strips Referer
        # from extra headers and re-adds it before the language field.  The
        # fallback is only for the profile path; default_headers=False means
        # the caller asked for the bare transport and gets no profile value.
        if self.accept_language is None and self.impersonate and self.default_headers:
            # Per platform, not per profile alone: the Linux build of the same
            # release ships a different UI locale, and taking the Windows value
            # here would leave the engine field disagreeing with the header set
            # for every Linux session.
            self._accept_language_state = (
                default_accept_language(self.impersonate, self.platform),
                (self.impersonate, self.platform))
        self.headers = Headers(_default_headers() if self.default_headers else None)
        #: "strict" refuses a hop-by-hop field; "drop" removes it and counts it
        #: in dropped_headers. See _apply_header_policy for what each removed
        #: field would have done (nothing) and what forwarding it would cost.
        # None means "the process default": set once with
        # CHROME_CLIENT_HEADER_POLICY or set_default_header_policy(). An explicit
        # value always wins, so a session can still ask for strict in a process
        # that defaults to drop.
        if header_policy is None:
            header_policy = _default_header_policy()
        self.header_policy = _normalize_header_policy(header_policy)
        #: Names header_policy="profile" must keep even though the profile's
        #: capture does not carry them. A signed API needs its signature fields
        #: on the wire, and a capture is a plain navigation: no request in it
        #: ever carried ``X-Signature``. Every name here is one field the wire
        #: gains over the capture, so it is opt-in and reported by header_allow.
        self._header_allow = _normalize_header_allow(header_allow)
        self._dropped_headers = {}
        #: Compiled header results, keyed by everything that decides them.
        #: Each hit copies the lookup index and field list into private
        #: containers and shares only immutable wire pairs and metadata.
        self._header_cache = OrderedDict()
        #: OrderedDict is not safe when one synchronous Session is shared by
        #: worker threads. Keep the lock around short LRU operations only;
        #: header construction stays outside it so a miss never serializes the
        #: expensive path for unrelated keys.
        self._header_cache_lock = threading.Lock()
        # The overwhelmingly common request shape has no per-call headers,
        # uses the session profile, and is a GET without a body.  Its complete
        # cache key is stable until one of the session header/profile inputs
        # changes, so retain that key instead of rebuilding the large tuple on
        # every request.  This is only a key memo: the immutable header snapshot
        # remains in the bounded cache above and all ownership rules stay the
        # same.
        self._static_header_cache = None
        #: Above this many bytes, an endpoint is fetched with ``no_store``.
        #:
        #: The Core decides caching before the response exists, so the ceiling
        #: cannot be applied to the response that crosses it -- only to the next
        #: request for the same endpoint. The cache transaction and its body
        #: copy cost 0.12 ms at 4 KB and 1.13 ms at 256 KB (measured), which is
        #: what this trades away for the endpoints that are large and stable.
        #: ``None`` leaves the cache policy untouched.
        if cache_max_bytes is not None:
            if not isinstance(cache_max_bytes, int) or cache_max_bytes < 1:
                raise ValueError("cache_max_bytes must be a positive integer "
                                 "or None")
        self.cache_max_bytes = cache_max_bytes
        #: ``(origin, path) -> body size last seen``, bounded by _CACHE_HINT_SIZE.
        # Sessions without this optional policy do not need a hint container.
        self._body_size_hint = OrderedDict() if cache_max_bytes is not None else None
        self._body_size_hint_lock = threading.Lock()
        if headers:
            self.headers.update(headers)
        self.cookies = cookiejar_from_dict(cookies) \
            if not isinstance(cookies, RequestsCookieJar) else cookies
        # The jar writes through to the engine's store (ABI v9), so a caller
        # edit reaches the wire without a reconciliation step. The sink is
        # resolved lazily because the engine does not exist yet at construction
        # -- see _SessionJarSink.
        self.cookies._sink = _SessionJarSink(self)
        #: Cookies that arrived before the sink existed (Session(cookies=...))
        #: and have not been written to a store yet. Flushed once, before the
        #: first request that has a URL to give them as their source.
        self._pending_store_cookies = True
        #: Slots whose store already mirrors the jar.
        #:
        #: Keyed by the slot itself, not by ``id(slot)``. CPython reuses an id
        #: once the object is freed, so an id-keyed set can mistake a brand-new
        #: slot -- empty store, same recycled id -- for one already seeded, and
        #: skip it. Measured: after the engine cache cycled with max_engines=1,
        #: the session's cookie stopped being sent. A strong reference also
        #: keeps the entry alive, which is correct: the slot is alive for as long
        #: as it is cached, and that is exactly when the entry is meaningful.
        #:
        #: A dropped slot keeps itself out of this set: the cache holds the only
        #: other reference, so eviction frees the object and CPython removes the
        #: entry. Measured over 60 engine cycles with max_engines=1 (59
        #: evictions): the set held 1 entry, so no pruning pass is needed.
        self._seeded_slots = set()
        for event, hook in (hooks or {}).items():
            self.hooks.setdefault(event, [])
            if callable(hook):
                self.hooks[event].append(hook)
            elif hook:
                self.hooks[event].extend(item for item in hook if callable(item))

        from .adapters import HTTPAdapter
        self.adapters = {}
        self._adapter_order = None
        self.mount("https://", HTTPAdapter())
        self.mount("http://", HTTPAdapter())

        self._engines = EngineCache(max_engines)
        # Jar edits enter the sink holding CookieJar's RLock. Response
        # absorption and store seeding must use that same lock, since they
        # enter the jar while holding the session lock.
        self._cookie_lock = self.cookies._cookies_lock
        #: Per-thread record of the `Set-Cookie` absorption in progress, if
        #: any: `depth` counts nesting, `slots` caches the resolved engine
        #: slot per source URL for the outermost one. Thread-local because the
        #: jar's sink cannot ask who called it -- a store rejection while a
        #: response is being absorbed is one that response survives, and the
        #: same rejection from a caller assignment is the caller's to see. The
        #: absorption is a synchronous block (see `_absorb_cookies`) that never
        #: yields on its thread, so a depth above zero here means the write came
        #: from inside it.
        self._absorb_state = threading.local()
        #: ``verify=<path>`` -> `((st_mtime_ns, st_size), bytes)`, so a request does
        #: not re-read a CA bundle that has not changed (see `_ca_bundle`).
        self._ca_bundles = {}
        self._closed = False

    @property
    def _absorbing_cookies(self):
        """How many `Set-Cookie` absorptions this thread is inside.

        `_SessionJarSink` reads it to tell a cookie the server offered and the
        store refused (drop that one cookie, keep the response) from a cookie
        the caller assigned and the store refused (the caller has to learn about
        it). Both arrive at the same sink method.

        Returns:
            The nesting depth on this thread; `0` when nothing is absorbing.
        """
        return getattr(self._absorb_state, "depth", 0)

    @property
    def _absorbed_slots(self):
        """`source_url -> EngineSlot` cache for this thread's absorption.

        Returns:
            The cache, or `None` when no absorption is running on this thread.
        """
        return getattr(self._absorb_state, "slots", None)

    # -- requests Session surface ------------------------------------------

    @property
    def headers(self):
        """The session-level header mapping, as a :class:`Headers`."""
        return self._headers

    @property
    def dropped_headers(self):
        """What this session removed because Chromium cannot honour it.

        Only populated under header_policy="drop", where a session keeps working
        instead of raising at the first hop-by-hop field. The keys are
        lower-cased field names and the values are how many times each was
        removed, so a caller migrating old code can see exactly which lines were
        dropped instead of assuming none were.

        Returns:
            A new dict (a copy: mutating it does not change the session).
        """
        return dict(self._dropped_headers)

    def _check_header_policy(self, headers):
        """Raises for a field the session's header_policy refuses.

        Args:
            headers: The prepared request headers, or None.

        Raises:
            UnsupportedFeature: A hop-by-hop field was set or removed and
                header_policy is "strict".
        """
        _check_header_policy(headers, self.header_policy)

    def _request_profile(self, request, options=None):
        """Returns the profile a request will run under.

        Three sources, highest first: the profile ``_prepare_call`` stamped on
        the request from the per-call ``impersonate=``, that same per-call value
        in the options (for a Request that reached send() without the stamp),
        and the session's own. A PreparedRequest built by hand and handed to
        send() has none of the first two, which is why the session value is a
        fallback rather than the only source.

        Args:
            request: The prepared request.
            options: The resolved call options, or None.

        Returns:
            A ``chrome_<major>`` name, or None.
        """
        per_call = (options or {}).get("impersonate")
        if per_call is not None:
            # ``""`` is the explicit spelling for the bare transport.  Using
            # truthiness here treated it as "not supplied" and fell back to the
            # session profile, so ``header_policy="profile"`` filtered the
            # request against a capture the caller had just opted out of
            # instead of refusing it like the constructor spelling does.
            return normalize_impersonate(per_call)
        return getattr(request, "impersonate", None) or self.impersonate

    def _apply_profile_policy(self, headers, profile):
        """Applies ``header_policy="profile"`` to one request.

        Args:
            headers: The prepared request headers, or None.
            profile: The profile this request runs under, or None.

        Returns:
            The headers to send.
        """
        return _apply_profile_policy(headers, profile, self._dropped_headers,
                                    self.header_allow, self.platform)

    @property
    def header_allow(self):
        """Names ``header_policy="profile"`` keeps beyond the capture.

        Returns:
            A tuple of header names.
        """
        return self._header_allow

    @header_allow.setter
    def header_allow(self, value):
        """Replaces the allow list, validating on every assignment.

        Args:
            value: ``None``, a string, or an iterable of strings.
        """
        self._header_allow = _normalize_header_allow(value)

    def _apply_header_policy(self, headers):
        """Returns the headers to send after the session's policy is applied.

        Args:
            headers: The prepared request headers, or None.

        Returns:
            The same headers under "strict"; under "drop", a copy without the
            fields Chromium cannot honour, counted in dropped_headers.
        """
        return _apply_header_policy(headers, self.header_policy,
                                    self._dropped_headers)

    @headers.setter
    def headers(self, value):
        """Replaces the session headers, coercing whatever a caller assigns.

        `requests` lets a session be handed a plain dict, and a dict assigned
        here used to stay a dict: the first method that touched it,
        `Headers.multi_items()` in :func:`_strip_core_overridden_headers`,
        raised `"dict" object has no attribute "multi_items"` from inside
        `prepare_request` -- five frames away from the line that caused it.
        Coercing at the boundary keeps one type in the pipeline, which is the
        only version of this that cannot be re-broken from outside.

        Args:
            value: A mapping, an iterable of `(name, value)` pairs, an existing
                :class:`Headers`, or `None` for an empty mapping.
        """
        self._headers = Headers(value)

    def mount(self, prefix, adapter):
        self.adapters[prefix] = adapter
        for key in sorted((key for key in self.adapters if len(key) < len(prefix)),
                          key=len, reverse=True):
            self.adapters[key] = self.adapters.pop(key)
        self._adapter_order = None

    def get_adapter(self, url):
        # The public dict can be edited without mount(). Compare its keys in
        # insertion order, even when a more specific prefix sorts ahead of them.
        # Publish the snapshot and its search order together. Values stay live.
        keys = tuple(self.adapters)
        memo = self._adapter_order
        if memo is None or memo[0] != keys:
            order = tuple((prefix.lower(), prefix)
                          for prefix in sorted(keys, key=len, reverse=True))
            self._adapter_order = (keys, order)
        else:
            order = memo[1]
        lowered_url = url.lower()
        for lowered_prefix, prefix in order:
            if lowered_url.startswith(lowered_prefix):
                adapter = self.adapters.get(prefix, _ADAPTER_MISSING)
                if adapter is not _ADAPTER_MISSING:
                    return adapter
        from .exceptions import InvalidSchema
        raise InvalidSchema("No connection adapters were found for %r" % (url,))

    def merge_environment_settings(self, url, proxies, stream, verify, cert):
        if self.trust_env:
            environment_proxies, environment_no_proxy = self._environment_proxy_settings()
            environment_proxies = _resolve_proxies_with_environment(
                url, {}, trust_env=True, environment=environment_proxies,
                environment_no_proxy=environment_no_proxy)
            if environment_proxies:
                # ``proxies`` is optional here, and requests' own spelling of
                # this merge is a bare ``proxies.setdefault(...)``, so a caller
                # that passed None got "AttributeError: 'NoneType' object has
                # no attribute 'setdefault'" the moment the environment named
                # a proxy. Copy into a dict instead of mutating the caller's
                # mapping, and only when there is something to merge.
                merged = dict(proxies) if proxies else {}
                for key, value in environment_proxies.items():
                    merged.setdefault(key, value)
                proxies = merged
            if verify is True or verify is None:
                verify = os.environ.get("REQUESTS_CA_BUNDLE") \
                    or os.environ.get("CURL_CA_BUNDLE") or verify
        return {"proxies": merge_setting(proxies, self.proxies, dict_class=dict),
                "stream": merge_setting(stream, self.stream),
                "verify": merge_setting(verify, self.verify),
                "cert": merge_setting(cert, self.cert)}

    def _environment_proxy_settings(self):
        """Returns the process proxy environment captured for this session.

        Only the first concurrent caller takes the lock. The steady-state
        request path is a sentinel check plus a tuple read.
        """
        cached = self._environment_proxy_cache
        if cached is _ENVIRONMENT_UNSET:
            with self._environment_proxy_lock:
                cached = self._environment_proxy_cache
                if cached is _ENVIRONMENT_UNSET:
                    cached = (environ_proxy_map(),
                              os.environ.get("no_proxy")
                              or os.environ.get("NO_PROXY") or "")
                    self._environment_proxy_cache = cached
        return cached

    def prepare_request(self, request):
        """Merges session defaults into a ``Request`` and returns a ``PreparedRequest``.

        When the session names a profile, the header set that profile's own Chrome
        sent is merged in underneath the caller's headers -- see
        :meth:`_browser_headers`.  This is the single place both sessions pass
        through, so the synchronous and asynchronous paths cannot disagree about
        what the wire looks like.

        Args:
            request: The caller's :class:`Request`.

        Returns:
            A :class:`PreparedRequest` with session defaults applied.
        """
        cookies = request.cookies
        if cookies:
            if not isinstance(cookies, RequestsCookieJar):
                cookies = cookiejar_from_dict(cookies)
        else:
            # Empty mappings and jars have no additions to prepare. Avoid
            # converting the common ``cookies=None`` case into a temporary
            # jar. PreparedRequest supplies one on first inspection.
            cookies = ()
        # merged_cookies exists only for requests-compatibility: it is what a
        # caller inspecting prepared._cookies expects to see. It is NOT what goes
        # on the wire -- the Core CookieMonster owns the Cookie header -- and
        # building it is not free: it copies the whole session jar, and copying
        # through set_cookie writes every entry through to the store again.
        # Measured with 200 session cookies: 200 redundant store writes and 200
        # redundant lock acquisitions per request, p50 468 ms against 12 ms with an
        # empty jar, 17 req/s against 614, and 17 req/s under 8 threads. So the
        # copy is built only when the caller actually asked for per-request
        # cookies. Otherwise the empty jar is created on first access.
        if cookies:
            merged_cookies = merge_cookies(
                merge_cookies(RequestsCookieJar(), self.cookies), cookies)
        else:
            merged_cookies = None
        auth = request.auth
        if auth is None and self.trust_env:
            auth = get_netrc_auth(request.url)
        prepared = PreparedRequest()
        params = request.params
        defaults = self.params
        prepared_params = (None if type(params) is dict and not params
                           and type(defaults) is dict and not defaults else
                           merge_setting(params, defaults, dict_class=dict))
        prepared_url = build_url(self._absolute_url(request.url), prepared_params)
        # Header planning and final preparation share this normalized URL. This
        # avoids re-coercing bytes/custom inputs and keeps URL errors owned by
        # ``build_url`` instead of the optional header cache.
        prepared._header_url = prepared_url
        prepared._url_ready = True
        # The body-framing decision belongs to the request (it is the only place
        # that knows whether a body exists), but which policy applies is the
        # session's, so it is handed over before prepare() can consult it.
        prepared.header_policy = self.header_policy
        prepared.header_order = (getattr(request, "header_order", None)
                                 or self.header_order)
        prepared.quote = getattr(request, "quote", None)
        # The already prepared fields and the transport selected on resend
        # have to use the same profile, including an explicit bare transport.
        profile = getattr(request, "_resolved_profile", None)
        if profile is None:
            supplied = getattr(request, "impersonate", None)
            profile = normalize_impersonate(self.impersonate if supplied is None else supplied)
        prepared._prepared_profile = profile or ""
        if profile and self.default_headers:
            prepared._prepared_platform = self.platform
        headers = self._browser_headers(request, prepared)
        # A removal recorded on the session object reached no check at all: the
        # merge below only copies the *caller's* deletion record, so
        # ``session.headers.pop("User-Agent")`` sent the profile UA with no
        # error -- measured -- which is exactly the silent no-op this module
        # refuses for the per-request spelling of the same removal. Judged here
        # and only here because ``PreparedRequest.prepare`` has not run yet: the
        # Content-Length that ``prepare_content_length`` drops for a streaming
        # body is not on this object, so no legitimate deletion can be caught.
        _reject_core_owned_removals(self.headers)
        prepared.prepare(
            method=request.method.upper() if request.method else "GET",
            url=prepared_url,
            files=request.files,
            data=request.data,
            json=request.json,
            headers=headers,
            params=None,
            auth=build_auth(auth) or self.auth,
            cookies=merged_cookies,
            hooks=merge_hooks(request.hooks, self.hooks),
        )
        # The per-request additions are exactly the caller-supplied cookies: the
        # session jar is already in the store (the jar is a view of it since ABI
        # v9), so writing it again was a no-op that still took the lock and made a
        # store call per cookie per request.
        prepared._cookie_additions = list(cookies) if cookies else ()
        # The jar mirrors the store; remembering the resolved URL lets a caller
        # assignment that names no domain inherit a source for the store to
        # check it against.
        self.cookies.default_source = prepared.url
        for name, count in prepared.dropped_headers.items():
            # Same ledger the policy removals use: a caller that set a
            # Content-Length this request could not honour reads it there.
            self._dropped_headers[name] = self._dropped_headers.get(name, 0) + count
        self._flush_pending_store_cookies()
        return prepared

    def _cache_hint_key(self, url):
        """Returns the cache-hint key for *url*: origin and path, no query.

        Query strings separate pages of one endpoint, and the hint answers "is
        this endpoint big", so collapsing them keeps one entry per endpoint
        instead of one per parameter set.

        Args:
            url: The request URL.

        Returns:
            A ``(origin, path)`` tuple or None for an invalid port.
        """
        parsed = urlsplit(str(url))
        origin = _http_origin(parsed)
        return (origin, parsed.path or "/") if origin is not None else None

    def _effective_cache_mode(self, url, requested):
        """Returns the Core cache mode for one request.

        The Core decides caching before the response exists, so a size ceiling
        can only be learned: an endpoint whose previous response exceeded
        ``cache_max_bytes`` is asked for with ``no_store`` from then on. The
        first oversized response still pays the cache transaction, which is the
        price of not knowing its size in advance.

        Args:
            url: The request URL.
            requested: The caller's ``cache_mode``, or ``None``. There is no
                session-level default for this option, so a non-``None`` value
                here always came from the caller of this request -- the
                distinction between "session default" and "explicit" that would
                otherwise matter does not exist.

        Returns:
            The mode to hand to the Core.
        """
        if requested is not None or self.cache_max_bytes is None:
            return requested
        key = self._cache_hint_key(url)
        with self._body_size_hint_lock:
            size = self._body_size_hint.get(key)
        if size is not None and size > self.cache_max_bytes:
            return "no_store"
        return requested

    def _note_body_size(self, url, size):
        """Records a completed response's body size for the cache policy.

        Args:
            url: The request URL.
            size: The body length in bytes.
        """
        if self.cache_max_bytes is None or not size:
            return
        key = self._cache_hint_key(url)
        if key is None:
            return
        with self._body_size_hint_lock:
            hints = self._body_size_hint
            hints[key] = size
            hints.move_to_end(key)
            if len(hints) > _CACHE_HINT_SIZE:
                hints.popitem(last=False)

    def _header_cache_key(self, request, prepared, data_body):
        """Returns the identity of a compiled header set, or ``None``.

        Every input :meth:`_browser_headers_uncached` reads is in the key,
        including the caller's *values*: a key built from names alone could
        hand one request another request's Referer or Origin. The captured
        blocks are URL-independent, and ABI v19 generates URL-dependent context
        fields in the Core from each native request's final URL. Neither path
        needs the URL in this cache key.

        Args:
            request: The caller's :class:`Request`.
            prepared: The :class:`PreparedRequest` being built.
            data_body: Whether the body is form-encoded, already computed.

        Returns:
            A hashable tuple, or ``None`` when an input is not a string -- the
            caller then takes the uncached path.
        """
        headers = request.headers
        if headers is None:
            caller_pairs = ()
            caller_deleted = ()
        elif isinstance(headers, Headers):
            caller_pairs = tuple(headers.multi_items())
            caller_deleted = tuple(sorted(headers.deleted_names))
        else:
            try:
                items = headers.items()
            except AttributeError:
                return None
            pairs = []
            for name, value in items:
                if type(name) is not str:
                    return None
                if value is not None and type(value) is not str:
                    return None
                pairs.append((name, value))
            caller_pairs = tuple(pairs)
            caller_deleted = tuple(sorted(self._deleted_headers(headers)))
        session_headers = self.headers
        if not isinstance(session_headers, Headers):
            return None
        request_context = getattr(request, "request_context", None)
        if request_context is not None and type(request_context) is not str:
            return None
        key = (
            prepared._prepared_profile,
            bool(self.default_headers),
            self._accept_language_state,
            prepared._prepared_platform or self.platform,
            session_headers._cache_token,
            session_headers._version,
            prepared.header_order,
            request.method.upper() if request.method else "GET",
            request_context,
            caller_pairs,
            caller_deleted,
            getattr(request, "json", None) is not None,
            data_body,
        )
        try:
            hash(key)
        except TypeError:
            # A caller-supplied ``header_order`` or ``request_context`` that is
            # not hashable cannot key a cache; the uncached path still serves it.
            return None
        return key

    def _browser_headers(self, request, prepared):
        """Returns the header set this request puts on the wire.

        The compiled result is reused while every input that decides it is
        unchanged (see :meth:`_header_cache_key`).  What is stored is the pair
        list and the resulting ``header_order``, not a ``Headers`` object, so
        the object handed to ``PreparedRequest.prepare`` is never shared
        between requests.

        Args:
            request: The caller's :class:`Request`.
            prepared: The :class:`PreparedRequest` being built.

        Returns:
            The merged :class:`Headers`.
        """
        data_body = _data_body(request)
        # With no caller fields, the Core context path has no header block to
        # cache. Avoid key construction, LRU locking and snapshot cloning for
        # this empty input. Custom fields retain the merged-header cache.
        if (request.headers is None and not self.headers
                and not self.headers.deleted_names
                and self.default_headers and not prepared.header_order):
            profile = prepared._prepared_profile
            requested_context = getattr(request, "request_context", None)
            legacy_context = (isinstance(requested_context, str)
                              and requested_context.strip().lower().replace("-", "_")
                              == "legacy")
            if profile == "chrome_158" and not legacy_context:
                return self._browser_headers_uncached(request, prepared, data_body)
        static_shape = (
            request.headers is None
            and getattr(request, "request_context", None) is None
            and not prepared.header_order
            and (request.method or "GET").upper() == "GET"
            and request.json is None
            and not data_body
        )
        if static_shape:
            session_headers = self.headers
            signature = (
                prepared._prepared_profile, bool(self.default_headers),
                self._accept_language_state, prepared._prepared_platform or self.platform,
                session_headers._cache_token, session_headers._version,
                self.header_order,
            )
            memo = self._static_header_cache
            if memo is not None and signature == memo[0]:
                key = memo[1]
            else:
                key = self._header_cache_key(request, prepared, data_body)
                # The identity and key must become visible together. Separate
                # stores let another worker pair this signature with the old
                # key and reuse headers from before a completed session edit.
                self._static_header_cache = (signature, key)
        else:
            key = self._header_cache_key(request, prepared, data_body)
        cache = self._header_cache
        if key is not None:
            # A cache below its bounded capacity cannot evict anything, so a
            # hit does not need the LRU lock at all.  The dict read is protected
            # by the GIL and the cached snapshot is immutable; only a full
            # cache needs the short locked recheck/move that preserves LRU
            # behaviour for the eviction boundary.  This removes one lock
            # acquisition from the normal single-profile path while retaining
            # the concurrent eviction guarantee covered by the perf tests.
            cached = cache.get(key)
            if cached is not None and len(cache) >= _HEADER_CACHE_SIZE:
                with self._header_cache_lock:
                    cached = cache.get(key)
                    if cached is not None:
                        cache.move_to_end(key)
            if cached is not None:
                (entries, store, pairs, deleted, order, core_context,
                 core_suppressed, policy_clean_for) = cached
                prepared.header_order = order
                prepared._core_request_context = core_context
                prepared._core_suppressed_headers = core_suppressed
                # LRU, not FIFO. A caller that cycles through more distinct
                # header sets than the cache holds would otherwise evict the
                # entries it keeps coming back to and pay a miss on every one
                # of them; the bound stays the same either way.
                return Headers._from_cached(
                    entries, store, pairs, deleted=deleted, isolated=True,
                    policy_clean_for=policy_clean_for)
        headers = self._browser_headers_uncached(request, prepared, data_body)
        if key is not None and headers is not None:
            snapshot = (tuple(headers._list),
                        headers._store.copy(),
                        tuple(headers.multi_items()),
                        tuple(headers.deleted_names),
                        prepared.header_order,
                        getattr(prepared, "_core_request_context", None),
                        getattr(prepared, "_core_suppressed_headers", ()),
                        getattr(headers, "_policy_clean_for", None))
            with self._header_cache_lock:
                if key in cache:
                    cache.move_to_end(key)
                else:
                    if len(cache) >= _HEADER_CACHE_SIZE:
                        cache.popitem(last=False)
                    cache[key] = snapshot
        return headers

    def _browser_headers_uncached(self, request, prepared, data_body):
        """Merges the profile's captured header set under the caller's headers.

        ``impersonate=`` used to own only the ``User-Agent`` version string, so a
        ``chrome_155`` session sent four headers where that release sends twelve.
        The set now comes from ``profiles/chrome_<major>/h1/captures.json`` -- six
        independent captures of that release's own build, all identical -- via
        :mod:`.browser_headers`, and it is applied here rather than in the Core
        because ``net::URLRequestContextBuilder`` exposes no hook for it.

        Precedence, lowest first: the captured set, the session's ``headers``, the
        request's ``headers``.  A caller therefore overrides one field without
        losing the rest, which is what makes ``Sec-Fetch-*`` usable for a
        subresource fetch: pass the two fields you need and the other ten stay.

        Two things are deliberately *not* injected:

        * Nothing at all when the effective profile is ``None`` or
          ``default_headers=False``.  A session that asked for no profile
          (``impersonate=""``) must not start looking like Chrome, and the
          switch is how a caller who wants the bare transport turns it off.
        * ``Accept-Language`` keeps the caller's value when the session set
          ``accept_language=``.  The Core emits that field itself, so injecting a
          second copy would send the header twice.

        Args:
            request: The caller's :class:`Request`, for its profile and headers.
            prepared: The :class:`PreparedRequest` being built; its
                ``header_order`` is set from the profile when the caller did not
                pick an order of its own.
            data_body: Whether ``data=`` produced a form-encoded body; see
                :func:`_data_body`.

        Returns:
            The merged :class:`Headers`.
        """
        explicit_header_order = bool(prepared.header_order)
        profile = prepared._prepared_profile or None
        platform = prepared._prepared_platform or self.platform
        # ``merge_setting`` implements requests' "a None value deletes a key" by
        # dropping the entry, which also erases the caller's *intent* to delete.
        # Without collecting it first, ``headers={"Sec-Fetch-User": None}`` did
        # nothing: the captured value came back on the next line.
        dropped = self._deleted_headers(request.headers)
        caller = merge_setting(request.headers, self.headers, dict_class=Headers)
        if caller is not None:
            # The caller's own pairs are the only untrusted ones here; the
            # captured profile below is a shipped constant. Validating only
            # these keeps the check off the ~15 profile fields every request
            # carries. ``prepare_headers`` still checks everything a hand-built
            # PreparedRequest brings, because that object has no marker.
            caller_pairs_for_check = (caller.multi_items()
                                      if hasattr(caller, "multi_items")
                                      else caller.items())
            if not (caller is self.headers
                    and getattr(caller, "_validated", False)):
                for pair in caller_pairs_for_check:
                    check_header_validity(pair)
                if caller is self.headers:
                    # Session headers are shared input, so remember that this
                    # exact block passed validation.  Headers mutations clear
                    # the marker and make the next request check the new value.
                    caller._validated = True
        family_profile = bool(profile and not profile.startswith("chrome_"))
        if family_profile:
            # The family header block is emitted by Core. Keep the binding as a
            # thin adapter by passing only caller deletions and, when the
            # session disabled default headers, the Core-owned field names to
            # the existing suppression channel. Values never get duplicated in
            # Python.
            suppressed = set(dropped)
            if caller is not None:
                suppressed.update(caller.deleted_names)
            if not self.default_headers:
                # The Core catalog lookup is only needed for this opt-out path;
                # normal family requests already get the immutable captured
                # block from Core and avoid per-request metadata work.
                from .impersonate import _family_profile
                family_row = _family_profile(profile, platform) or {}
                family_names = tuple(name.lower() for name in family_row.get(
                    "header_names", ()))
                suppressed.update(family_names)
            prepared._core_suppressed_headers = tuple(sorted(suppressed))
        else:
            prepared._core_suppressed_headers = ()
        # Strip before merging so a caller's Accept-Encoding never becomes the
        # captured value's replacement -- and so the strip applies even when the
        # profile path below is skipped.
        #
        # Accept-Language is stripped only when something else will produce it:
        # the session's accept_language= (the Core emits that from
        # http_user_agent_settings) or the profile's captured value below.
        # Stripping it with neither in play sent no Accept-Language at all --
        # measured on 0.2.17: headers={"Accept-Language": "zh-CN,zh;q=0.9"} left
        # the field off the wire entirely, while Chromium's SetHeaderIfMissing
        # would have kept it.
        language = self._effective_accept_language(profile)
        replaced = bool(language) or bool(profile and self.default_headers)
        caller, _stripped = _strip_core_overridden_headers(
            # Core merges family defaults before caller headers, so a caller's
            # language is an override rather than a value Chromium discards.
            caller, keep_accept_language=family_profile or not replaced)
        if not self.default_headers or not profile:
            result = _reorder_wire_prefix(caller)
            if isinstance(result, Headers):
                result._validated = True
            return result
        owned_names = {"host", "connection", "content-length",
                       "transfer-encoding"}
        caller_pairs = caller.multi_items() if caller is not None else ()
        has_owned = any(name.lower() in owned_names for name, _ in caller_pairs)
        # Chrome 158's context plan is now emitted by the Core. The binding
        # passes only caller/session fields and the explicit deletion names;
        # this keeps one protocol implementation for sync, async, Go and Node.
        # The legacy captured path remains for older profiles and for the
        # explicit extra_fp.header_order compatibility override.
        requested_context = getattr(request, "request_context", None)
        legacy_context = (isinstance(requested_context, str)
                          and requested_context.strip().lower().replace("-", "_")
                          == "legacy")
        if (profile == "chrome_158" and not legacy_context
                and not prepared.header_order
                and not has_owned):
            prepared._core_request_context = (
                requested_context or "auto")
            suppressed = set(dropped)
            if caller is not None:
                suppressed.update(caller.deleted_names)
            prepared._core_suppressed_headers = tuple(sorted(suppressed))
            if isinstance(caller, Headers):
                caller._validated = True
            return caller
        prepared._core_request_context = None
        if not family_profile:
            prepared._core_suppressed_headers = ()
        # ``self.accept_language`` is passed as-is: when it is empty the Core
        # produces the header from the engine field and the captured value must
        # stay out of the way, which is exactly what a falsy override does in
        # ``browser_headers``. A branch here used to rewrite falsy to ``None``,
        # which cannot change the pair list -- only the memo key.
        captured = browser_headers(profile, language, platform)
        if not captured:
            if isinstance(caller, Headers):
                caller._validated = True
            return caller
        if explicit_header_order:
            # ``extra_fp.header_order`` is an explicit compatibility override.
            # Keep the old ranking path for it: the caller asked for an order
            # that may differ from the profile's own map slots.
            merged = Headers(captured)
            if caller is not None:
                merged.update(caller)
            result = _reorder_wire_prefix(merged)
        else:
            # The normal profile path is already a final, ordered pair list.
            # Chromium's SetHeader replacement semantics are applied here, so
            # PreparedRequest.wire_headers() can hand the list to the Core
            # without rebuilding a ranking dictionary and sorting every field.
            ordered = _merge_profile_headers_preordered(
                captured, caller, suppressed=dropped)
            result = Headers._from_pairs(
                ordered,
                deleted=(caller.deleted_names if caller is not None else dropped),
                isolated=True)
            # No rank table is needed: ``result`` is the emission order.
            prepared.header_order = None
            result = _reorder_wire_prefix(result)
        if isinstance(result, Headers):
            result._validated = True
            # The result is newly allocated from the captured profile and the
            # caller's values, so PreparedRequest may own it directly.
            result._isolated = True
            if (self.header_policy == "compat"
                    and not result.deleted_names
                    and all(_header_flags(name) & _HEADER_SETTABLE
                            for _lowered, name, _value in result._list)):
                result._policy_clean_for = "compat"
        return result

    @staticmethod
    def _deleted_headers(headers):
        """Returns the lower-cased names the caller asked to remove.

        ``requests`` spells deletion as ``headers={"Name": None}``.  A
        :class:`Headers` records the removal in ``deleted_names``; a plain
        mapping still carries the ``None`` values, so both spellings are read.
        Without this the injected default came straight back:
        ``get(url, headers={"Sec-Fetch-User": None})`` still sent the header.

        Args:
            headers: The caller's header mapping, or ``None``.

        Returns:
            A set of lower-cased header names.
        """
        if headers is None:
            return set()
        recorded = getattr(headers, "deleted_names", None)
        if recorded is not None:
            return set(recorded)
        try:
            items = headers.items()
        except AttributeError:
            return set()
        return {str(name).lower() for name, value in items if value is None}

    def _absolute_url(self, url):
        if not self.base_url:
            return url
        try:
            relative = not urlsplit(str(url)).scheme
        except ValueError:
            # An unterminated IPv6 literal raises here, before build_url can
            # turn it into InvalidURL. Leave the string untouched so the one
            # URL validator reports it as a RequestException.
            return url
        if relative:
            return urljoin(self.base_url, str(url))
        return url

    def close(self):
        """Closes the session, releasing every engine it owns.

        Idempotent.  A request already in flight still completes: the Core's
        request object holds its own reference to the Chromium context, so
        closing the session ends the reuse of the pool, not the work running on
        it.  What a closed session refuses is a *new* request, which
        ``_ensure_open`` enforces.

        Returns:
            ``None``.
        """
        self._closed = True
        self._engines.close()
        # The cache just dropped its slots, but _seeded_slots is a second strong
        # reference to the same EngineSlot objects, and _prune_seeded_slots only
        # runs when a not-yet-seeded slot appears -- which a closed session never
        # produces. Left alone, close() would release the pool and keep every
        # engine, and its sockets, alive until the cyclic collector. Measured:
        # after close(), stats reported live=0 while the PyEngine count was still
        # 1 and its five sockets were still open.
        self._seeded_slots.clear()
        for adapter in self.adapters.values():
            try:
                adapter.close()
            except NotImplementedError:
                pass

    @property
    def stats(self):
        """Returns the transport counters for this session.

        ``builds`` counts engines that had to be constructed, ``hits`` the
        requests that reused one, and ``live`` how many are cached now.  A
        ``builds`` that keeps climbing is the signature of a per-request
        transport change -- a rotating proxy pool wider than ``max_engines``, for
        instance -- and every one of those builds is a fresh Chromium context and
        a fresh TCP connection (docs/LESSONS.md section 29).  This counter makes
        that cost visible instead of leaving it to be discovered as
        ``ERR_PROXY_CONNECTION_FAILED`` once the ephemeral port range runs out.

        Returns:
            A dict with ``live``, ``hits``, ``builds``, ``evictions``,
            ``deferred``, ``inflight``, ``builds`` and ``max_engines``.
        """
        snapshot = self._engines.stats
        snapshot["inflight"] = self._engines.inflight()
        snapshot["max_engines"] = self._engines.max_engines
        return snapshot

    def upkeep(self):
        """curl_cffi parity hook. Chromium keeps idle sockets warm itself.

        Returns:
            Always ``0``: there is no facade-level pool to prune.
        """
        return 0

    def _ensure_open(self):
        if self._closed:
            raise SessionClosed("Session is closed")

    # -- engine selection ---------------------------------------------------
    def binding(self, url=None):
        """Returns the transport context a request to *url* would use.

        This is the session as a value: the pinned profile (which fixes the
        JA3/JA4 ClientHello, the HTTP/2 SETTINGS and pseudo-header set, and the
        QUIC transport parameters together), the proxy the session routes
        through, and the TLS verification policy.  Two requests whose bindings
        compare equal share one Chromium ``URLRequestContext`` -- and therefore one
        socket pool, TLS session cache and HTTP/2/3 session pool.  Two that do
        not, do not.

        It is the same value the engine cache keys on, so it answers the question
        ``"is this request going to reuse the connection I just warmed up?"``
        before the request is sent.

        Args:
            url: The URL the request would go to; selects the proxy from a
                per-scheme ``proxies`` mapping.  ``None`` answers for the
                session-level ``proxy=`` only.

        Returns:
            A :class:`SessionBinding`.
        """
        proxy = self._effective_proxy(url, None, None)
        if proxy is None and self.proxies and url is None:
            # A per-scheme mapping cannot be resolved without a URL, and
            # guessing one scheme's proxy would answer for the wrong request.
            # Say so instead of reporting a direct connection that this session
            # would never make.
            raise InvalidProxyURL(
                "binding() needs a URL to resolve the session's per-scheme "
                "proxies= mapping; pass binding(url)")
        return self._binding(None, proxy, None, None, url)

    def _binding(self, impersonate, proxy, verify, http_version, url=None,
                 request_proxies=None, *,
                 result_type=SessionBinding):
        """Resolves one request into the transport context it will use.

        This is the only place that decides what a binding contains, so the
        engine cache, the WebSocket handshake and the public :meth:`binding`
        cannot drift apart.

        Args:
            impersonate: Per-request profile override, or ``None``.
            proxy: The proxy rule this request will use, already resolved.
            verify: Per-request certificate policy, or ``None``.
            http_version: Per-request protocol pin, or ``None``.
            url: The request URL, for ``proxy_auth`` scoping.
            request_proxies: The caller's per-request ``proxies=`` mapping.
            result_type: ``SessionBinding`` for callers, ``EngineConfig`` for
                the cache. Both take the same resolved fields by keyword.

        Returns:
            The requested representation of the resolved transport settings.
        """
        # Credentials embedded in the proxy URL have to be moved into the
        # Engine's separate fields: Chromium's proxy rule parser rejects
        # userinfo, so leaving them inline made the rule list empty and every
        # request failed with ERR_NO_SUPPORTED_PROXIES before opening a socket.
        # The URL's own credentials win over the session-level proxy_auth.
        #
        # proxy_auth is session state, but an Engine is per-proxy, so it may only
        # be attached when this request actually uses the session's own proxy.
        # Attaching it unconditionally sent the session's credentials to whatever
        # proxy a proxied pool happened to select for one call.
        proxy, url_user, url_password = split_proxy_credentials(proxy)
        # ``verify`` is a flag or a CA bundle path. An unreadable bundle is an
        # SSL failure, not a URL one: it used to escape as a bare
        # FileNotFoundError, and the Core rejected the bytes as
        # InvalidArgument -> InvalidURL, which blamed the caller's URL.
        ca_pem = None
        if isinstance(verify, str):
            ca_pem = self._ca_bundle(verify)
            verify_flag = True
        elif verify is None:
            verify_flag = True
            if isinstance(self.verify, str):
                ca_pem = self._ca_bundle(self.verify)
            else:
                verify_flag = bool(self.verify)
        else:
            verify_flag = bool(verify)
        username, password = url_user, url_password
        if username is None and self.proxy_auth \
                and self._proxy_auth_applies(proxy, url, request_proxies):
            username, password = self.proxy_auth
        profile = normalize_impersonate(
            impersonate if impersonate is not None else self.impersonate)
        return result_type(
            # Normalise here, not only in __init__: a per-call ``impersonate=``
            # reaches the Core through this one function, and without it
            # ``"CHROME_155"``/``"chrome-155"`` were accepted at construction but
            # rejected as ``ProfileUnsupported`` when passed per request.
            impersonate=profile,
            proxy=proxy,
            verify=verify_flag,
            ca_pem=ca_pem,
            user_agent=self.user_agent,
            accept_language=self._effective_accept_language(profile),
            proxy_username=username,
            proxy_password=password,
            # Normalise per-request values too, for the same reason impersonate is:
            # ``Session(http_version="h2")`` is accepted at construction, and a
            # per-call ``http_version="h2"`` used to reach the Core verbatim and
            # fail with "unknown http version". It also split the engine cache:
            # "v2", "h2" and "HTTP/2" are one protocol but were three keys, so
            # one session built three contexts for the same wire identity.
            http_version=normalize_http_version(http_version)
            if http_version is not None else self.http_version,
            cache=self.cache,
            profile_namespace=None,
            host_mapping=self.host_mapping,
            dns_nameservers=self.dns_nameservers,
            doh_template=self.doh_template,
            dns_secure_mode=self.dns_secure_mode,
            dns_over_tls=self.dns_over_tls,
            dns_rotate=self.dns_rotate,
            dns_padding=self.dns_padding,
            hsts_bypass=self.hsts_bypass,
            proxy_chain=self.proxy_chain,
            platform=self.platform,
            max_sockets_per_group=self.max_sockets_per_group,
        )

    def _ca_bundle(self, path):
        """Returns the CA bundle at *path*, re-reading it only when it changed.

        ``verify=<path>`` is read while the binding is built, and the binding
        is built for every request (it is what the engine cache keys on), so
        every request used to open and read the whole bundle: measured, 20
        `_read_ca_bundle` calls for 20 requests, 205 KiB per call on the system
        bundle.

        The key is the file's identity as the filesystem reports it, so an
        edited or replaced bundle is a different key and is read again, and one
        path keeps one entry rather than one entry per version. An unchanged
        file hands back the same bytes object, which is also what
        `EngineConfig.key` hashes: the memo cannot fork a cache entry, it only
        avoids re-reading the file that produced it.

        Args:
            path: Filesystem path to read.

        Returns:
            The file contents as bytes.

        Raises:
            SSLError: The bundle could not be read.
        """
        try:
            info = os.stat(path)
        except OSError:
            # Let the read report it: _read_ca_bundle turns a missing or
            # unreadable bundle into the SSLError that names ``verify=``, and a
            # second wording here would be a second contract for one failure.
            return _read_ca_bundle(path)
        key = (info.st_mtime_ns, info.st_size)
        cached = self._ca_bundles.get(path)
        if cached is not None and cached[0] == key:
            return cached[1]
        data = _read_ca_bundle(path)
        self._ca_bundles[path] = (key, data)
        return data

    @property
    def accept_language(self):
        """The session language override, or its initial profile default."""
        return self._accept_language_state[0]

    @accept_language.setter
    def accept_language(self, value):
        self._accept_language_state = (value, None)

    def _effective_accept_language(self, profile):
        # Publish value and origin together. Assigning even the original
        # default explicitly makes it a caller override and invalidates caches.
        language, default_key = self._accept_language_state
        if default_key is not None:
            if not self.default_headers:
                return None
            if profile != default_key[0] or self.platform != default_key[1]:
                return default_accept_language(profile, self.platform)
        return language

    def _engine_config(self, impersonate, proxy, verify, http_version, url=None,
                        request_proxies=None):
        """Wraps the resolved binding in the engine cache key.

        The key is the binding, and nothing else: every
        field that changes the wire belongs to the binding, so a request that
        only changes its headers or its body cannot fork the connection pool.

        Args:
            impersonate: Per-request profile override, or ``None``.
            proxy: The proxy rule this request will use, already resolved.
            verify: Per-request certificate policy, or ``None``.
            http_version: Per-request protocol pin, or ``None``.
            url: The request URL, for ``proxy_auth`` scoping.
            request_proxies: The caller's per-request ``proxies=`` mapping.

        Returns:
            An :class:`EngineConfig` for these settings.
        """
        # Build only the object the cache needs, not a second keyed object
        # plus an intermediate dict on every request (including cache hits).
        return self._binding(impersonate, proxy, verify, http_version, url,
                             request_proxies,
                             result_type=EngineConfig)

    def _proxy_auth_applies(self, rule, url=None, request_proxies=None):
        """True when *rule* is the proxy this session's ``proxy_auth`` belongs to.

        ``proxy_auth`` is configured once on the session, while an Engine -- and
        therefore a proxy -- is chosen per request. A rotating pool selects a
        different proxy on most calls, so treating ``proxy_auth`` as applicable
        everywhere sent the session's username and password to every proxy in the
        pool.

        The session names its proxy directly (``proxy=``) or through the
        ``proxies`` mapping. Per-request overrides do not become credential
        owners. When none of the session spellings names a proxy there is
        nothing to scope against and the request's own proxy is the only
        candidate, which is what makes the credentials apply there.
        """
        # Only the SESSION's own spellings are candidates. A per-request
        # proxy= / proxies= is what the request will use, not what the session
        # configured, so treating it as an owner of proxy_auth is exactly the
        # leak this method exists to prevent.
        candidates = []
        session_proxy_configured = self.proxy is not None or bool(self.proxies)
        if self.proxy is not None:
            candidates.append(self.proxy)
        if self.proxies:
            # Session credentials are owned by the session's configuration.
            # A per-request mapping can select a different proxy, but it cannot
            # become an owner of the session's credentials. Passing the session
            # mapping directly also avoids a copy plus a request-only merge on
            # every request; proxy_from_proxies performs the one normalization
            # needed to preserve requests-style key matching.
            selected = proxy_from_proxies(url, self.proxies) if url is not None else None
            if selected is not None:
                candidates.append(selected)
        if not session_proxy_configured:
            return True
        if not candidates:
            return False
        for candidate in candidates:
            try:
                configured, _, _ = normalize_proxy_url(candidate)
            except (InvalidProxyURL, UnsupportedFeature):
                # An unusable session proxy cannot be the owner of the
                # credentials; Engine construction reports it separately.
                continue
            if configured == rule:
                return True
        return False

    def _effective_proxy(self, url, proxy, proxies):
        """Picks the proxy for one request.

        Precedence, highest first: the per-call ``proxy=``, the per-call
        ``proxies=``, the session's ``proxy=``, the session's ``proxies``, then
        the environment. The session-level ``proxy=`` used to be stored and
        never read, so ``Session(proxy=...)`` -- the documented way to send a
        whole session through one proxy -- silently sent every request direct.

        The answer here is what the binding will carry, not what the wire will
        do: Chromium appends ``SubtractImplicitBypassesRule` to every proxy
        configuration, so a loopback or link-local target goes direct even when
        this method returns a proxy. Measured: with ``HTTP_PROXY`` pointing at a
        dead port, a loopback request still returned 200 while a request to a
        non-loopback name went through the proxy. See
        docs/COMPATIBILITY_BOUNDARY.md ("Chromium implicitly bypasses localhost").
        """
        if proxy is not None:
            return proxy
        # A per-call ``proxies={"http": None}`` is an explicit request for a
        # direct connection, not a missing entry. Updating it into the mapping
        # and asking proxy_from_proxies() loses that distinction: the None
        # entry is selected (found) but then the session proxy and the
        # environment are consulted, so the request went through the very proxy
        # the caller disabled. requests treats the explicit None as a deletion.
        if proxies:
            found, per_call = _selected_proxy_entry(url, proxies)
            if found and per_call is None:
                return None
        # ``proxy_from_proxies`` only reads its mapping. Reuse the session
        # mapping on the common no per-call override path instead of
        # allocating and copying an empty dict for every request.
        mapping = self.proxies
        if proxies:
            mapping = dict(mapping)
            mapping.update(proxies)
        selected = proxy_from_proxies(url, mapping) if mapping else None
        if selected is None and self.proxy is not None:
            selected = self.proxy
        if selected is None and self.trust_env:
            # ``resolve_proxies`` already applies NO_PROXY: it returns an empty
            # mapping when the URL bypasses, so asking ``should_bypass_proxies``
            # first ran the same suffix/CIDR match twice per request. Measured
            # 3 calls of that function per request against 2 needed, 17.5 us
            # each on this host. The environment lookup itself stays -- that is
            # what decides the answer. Its result contains only environment
            # scheme keys, so selecting from it directly avoids parsing the
            # already-normalized URL a second time in ``proxy_from_proxies``.
            environment, environment_no_proxy = self._environment_proxy_settings()
            selected = _environment_proxy_for_url(
                url, environment, environment_no_proxy)
        return selected

    def _slot(self, url, impersonate, proxy, proxies, verify, http_version):
        """Returns the engine slot for one request, without pinning it.

        Only the WebSocket handshake uses this form: the Core's WebSocket owns
        its own reference to the Chromium context, so nothing has to be held
        after the handshake call returns.  Request paths use :meth:`_lease`,
        which keeps the slot pinned for as long as the facade still reads or
        writes its state.

        Args:
            url: The request URL; selects the proxy from a mapping.
            impersonate: Per-request profile override, or ``None``.
            proxy: Per-request proxy override.
            proxies: Per-request proxy mapping.
            verify: Per-request certificate policy.
            http_version: Per-request protocol pin.

        Returns:
            The matching :class:`EngineSlot`.
        """
        self._ensure_open()
        # The per-request proxy= / proxies= have to reach _engine_config too:
        # proxy_auth may only be attached to the proxy the session itself
        # configured, and a per-request mapping can select a different one.
        config = self._engine_config(
            impersonate, self._effective_proxy(url, proxy, proxies), verify,
            http_version, url, proxies)
        return self._engines.get(config)

    def _lease(self, url, impersonate, proxy, proxies, verify, http_version):
        """Returns a context manager that pins one engine for a request.

        The pin is the facade's statement that this request is using the
        engine, so an eviction that happens while it is held is counted as
        deferred rather than free.  The Chromium context itself survives an
        eviction -- the Core request holds a reference to it -- so the pin is
        about bookkeeping accuracy, not about keeping the socket alive.

        Args:
            url: The request URL; selects the proxy from a mapping.
            impersonate: Per-request profile override, or ``None``.
            proxy: Per-request proxy override.
            proxies: Per-request proxy mapping.
            verify: Per-request certificate policy.
            http_version: Per-request protocol pin.

        Returns:
            A context manager yielding the :class:`EngineSlot`; the
            yielded slot is also reachable afterwards through its `slot` property.
        """
        self._ensure_open()
        config = self._engine_config(
            impersonate, self._effective_proxy(url, proxy, proxies), verify,
            http_version, url, proxies)
        return self._engines.acquire(config)

    def _throwaway_slot(self, config):
        """Builds an engine no other request can reach, for one discard request.

        Args:
            config: The :class:`EngineConfig` this request would have used. Its
                binding is kept, so the wire identity is the one the caller
                asked for; only the store is new.

        Returns:
            A fresh :class:`EngineSlot`, not registered in the engine cache.
        """
        return EngineSlot(config.build(), config, single_use=True)

    # -- client certificates (ABI v11) --------------------------------------

    def set_client_certificate(self, host, port, cert, key=None):
        """Registers a client certificate for one server at runtime.

        Use this when the certificate only becomes available after the session
        was built -- an enrolment exchange, a token refresh, a rotated key. For
        a certificate known up front, pass it to the constructor as
        ``cert=("cert.pem", "key.pem")`` instead, which applies it to every
        request this session makes.

        The registration is per (host, port) and per engine. Every engine the
        session currently holds gets it, and engines built later pick it up the
        first time a request goes to that host, so a certificate set before the
        first request is not lost to a lazily built engine.

        Replacing a certificate makes the Core refresh that origin's connection
        group, closing the idle connections opened under the old certificate.
        Without that, the next request reuses the pooled connection and the
        server keeps seeing the previous certificate: measured by swapping
        certificates on a live session and reading the CN the server received.

        Args:
            host: Server hostname, e.g. ``"api.internal"``.
            port: Server port, e.g. ``443``.
            cert: Path to a certificate file, either a combined PEM or the
                certificate half of a pair.
            key: Path to the private key when it is not in ``cert``.

        Raises:
            UnsupportedFeature: A file could not be read, or the value is not a
                path.
            RequestException: The Core rejected the certificate or key.

        Example:
            >>> session.set_client_certificate(  # doctest: +SKIP
            ...     "api.internal", 443, "new.pem", "new.key")
        """
        cert_pem, key_pem = normalize_client_cert(
            cert if key is None else (cert, key))
        host = str(host)
        port = int(port)
        record = getattr(self, "_client_certs", None)
        if record is None:
            record = self._client_certs = {}
        record[(host, port)] = (cert_pem, key_pem)
        slots = self._engines.slots()
        if not slots:
            # Validate against the Core even when no engine exists yet. Looping
            # over an empty list made this call a silent no-op: a malformed or
            # passphrase-protected key was accepted here and only failed at the
            # first request, which reads as success at the call site that was
            # supposed to report the problem. Materialising the default engine
            # costs what the next request would have paid anyway.
            slots = [self._store_slot()]
        for slot in slots:
            slot.set_client_certificate(host, port, cert_pem, key_pem)

    def clear_client_certificate(self, host, port):
        """Forgets the client certificate registered for (host, port).

        Forgetting one that was never registered is not an error, so a caller
        does not have to track what it set.

        Args:
            host: Server hostname.
            port: Server port.

        Raises:
            RequestException: The Core rejected the call.
        """
        host = str(host)
        port = int(port)
        record = getattr(self, "_client_certs", None)
        if record:
            record.pop((host, port), None)
        for slot in self._engines.slots():
            slot.clear_client_certificate(host, port)

    def _client_cert_for(self, url):
        """Returns ``(host, port, cert_pem, key_pem)`` for *url*, or ``None``.

        The Core keys a client certificate by (host, port) while an engine is
        chosen by profile/proxy/verify, so one engine can serve several mTLS
        servers and needs one registration per server. Only the request path
        knows which server a request targets, which is why this lookup happens
        per request rather than once at construction.

        Args:
            url: The request URL.

        Returns:
            The matching registration, or ``None`` when this URL has none.
        """
        record = getattr(self, "_client_certs", None)
        if not record:
            return None
        parts = urlsplit(url)
        if not parts.hostname:
            return None
        default_port = 443 if parts.scheme.lower() in ("https", "wss") else 80
        port = parts.port or default_port
        entry = record.get((parts.hostname, port))
        if entry is None:
            return None
        return parts.hostname, port, entry[0], entry[1]

    def _effective_client_cert(self, url, options):
        """Returns ``(host, port, cert_pem, key_pem)`` for one transfer.

        A per-request ``cert=`` wins over the session default for this one
        request. It is registered on the engine without being recorded on the
        session, so a one-off override cannot silently apply to every later
        request that happens to reuse the same engine.

        Args:
            url: The request URL.
            options: The resolved call options; ``cert`` may be set there.

        Returns:
            The registration to apply, or ``None``.
        """
        override = (options or {}).get("cert")
        record = getattr(self, "_client_certs", None)
        default = getattr(self, "_client_cert_default", None)
        # The common request path has no client certificate configuration. Do
        # not parse the URL just to prove that there is nothing to register.
        if not override and not record and default is None:
            return None
        parts = urlsplit(url)
        if not parts.hostname:
            return None
        default_port = 443 if parts.scheme.lower() in ("https", "wss") else 80
        port = parts.port or default_port
        if override:
            cert_pem, key_pem = normalize_client_cert(override)
            return parts.hostname, port, cert_pem, key_pem
        if record:
            entry = record.get((parts.hostname, port))
            if entry is not None:
                return parts.hostname, port, entry[0], entry[1]
        if default is not None:
            return parts.hostname, port, default[0], default[1]
        return None

    def _register_client_cert(self, slot, url):
        """Registers the session's certificate on *slot* for the URL's server.

        Args:
            slot: The :class:`EngineSlot` the request will run on.
            url: The request URL.
        """
        found = self._client_cert_for(url)
        if found is not None:
            slot.set_client_certificate(*found)

    # -- cookie store (ABI v9) ---------------------------------------------

    def _store_slot(self, url=None):
        """Returns the slot whose store these helpers read and write.

        The store is per engine, and a session may own several (one per
        profile/proxy/verify combination). The one an ordinary request to
        *url* would use is the session's default route for that URL: the
        ``proxy=`` rule, the scheme's entry in ``proxies=``, or the
        environment's, in the same precedence the request path uses. A
        per-request override gets its own store and is not reachable from
        here by design.

        Resolving the route matters. A jar edit used to be written to the
        direct engine whenever the session selected its proxy through
        ``proxies=``, because only ``self.proxy`` was consulted; the request
        then ran on the proxy engine, whose store never saw the cookie.
        Measured as a WAF clearance cookie that ``session.cookies`` reported
        but the wire did not carry.

        Args:
            url: The URL whose route should be used, or ``None`` to use the
                last URL this session prepared.

        Returns:
            The :class:`EngineSlot` for the session's route to *url*.
        """
        url = url or self.cookies.default_source or None
        if url:
            proxy = self._effective_proxy(url, None, None)
        else:
            # Without a URL a per-scheme mapping cannot be resolved; the
            # session-level ``proxy=`` is the only route that is URL-free.
            proxy = self.proxy
        return self._engines.get(self._engine_config(
            None, proxy, self.verify, self.http_version, url))

    def _engine_cookies(self, url=None):
        """Returns the Core's own cookie store.

        This is the store the requests actually send from, as opposed to
        ``session.cookies``, which is the jar the caller edits. Both describe
        the same cookies once the jar is reconciled against the store.

        Args:
            url: Restrict to the cookies a request to this URL would carry.

        Returns:
            A list of ``(name, value, domain, path, expiry, has_expiry,
            secure, http_only, same_site)`` tuples.
        """
        self._ensure_open()
        return self._store_slot(url).cookies(url)

    # -- cookie policy ------------------------------------------------------
    def _discard_config(self, slot, prepared):
        """Drops the outgoing Cookie header and returns the engine config to use.

        Dropping the header is not enough on its own: CookieMonster owns the
        Cookie header and re-attaches whatever IT holds
        (net/url_request/url_request_http_job.cc:761-838), so the request has to
        run on an engine whose store is empty. Clearing the SESSION's store used
        to stand in for that, which is the same thing only while one thread uses
        the session: measured with one plain request and one discard request
        running together, 19 of 20 readings of the plain request's Cookie header
        were wrong. A throwaway engine is the isolation without the shared state.

        Split out from :meth:`_resolve_cookies` because the two callers build the
        engine differently: the synchronous path builds it inline, the asyncio
        path hands the build to an executor so a burst of discard requests does
        not stall the loop (measured: 16 concurrent builds, 3.4 ms each, 72 ms of
        loop stall).

        The Cookie header is dropped from a COPY, never from the object the
        caller handed in. ``send()`` takes a PreparedRequest the caller owns and
        may reuse, and ``pop``-ing its header made that request permanently
        cookie-free: measured, ``session.send(prepared, discard_cookies=True)``
        followed by ``session.send(prepared)`` sent no Cookie header on the
        second call either, because the caller's own object had been rewritten.
        ``requests`` never mutates a request it sends.

        Args:
            slot: The slot the request would otherwise have used.
            prepared: The prepared request.

        Returns:
            ``(config, prepared)``: the :class:`EngineConfig` for the throwaway
            engine, and the request to send on it -- the same object when it
            carried no Cookie header, otherwise a copy without one.
        """
        if prepared.headers is None or "Cookie" not in prepared.headers:
            return slot.config, prepared
        effective = prepared.copy()
        effective.headers.pop("Cookie", None)
        return slot.config, effective

    def _resolve_cookies(self, slot, prepared, discard):
        """Decides the outgoing ``Cookie`` header.

        The store and the jar are the same now: ``ServerCookieJar`` is a view
        over ``CookieMonster`` (ABI v9), so there is nothing to reconcile. What
        is left here is the one thing a view cannot express on its own --
        ``discard_cookies``, which means "neither send nor record" and therefore
        has to empty the store before the request rather than skip a header.

        Args:
            slot: The slot the request would otherwise use.
            prepared: The prepared request.
            discard: Whether the caller asked for "neither send nor record".

        Returns:
            ``(slot, prepared, written, previous)``. *slot* is the engine the request runs
            on -- the session's own unless ``discard_cookies`` asked for a
            throwaway; *prepared* is the request to send, which is a copy when
            the caller's own object had to lose its Cookie header; *written* is
            the list of ``(domain, path, name)`` triples this call put into the
            store for one request only, which the caller must delete again.
        """
        if discard:
            config, effective = self._discard_config(slot, prepared)
            return self._throwaway_slot(config), effective, [], []
        additions = getattr(prepared, "_cookie_additions", None)
        if additions:
            # A ``cookies=`` mapping gets its own store, for the same reason
            # ``discard_cookies`` does: a store is not request-scoped, and
            # writing the caller's value into the session's store made two
            # concurrent requests that borrowed the same cookie name overwrite
            # each other. Measured with 6 threads x 15 requests carrying
            # ``cookies={"k": <their index>}``: 1 of 90 requests went out with
            # ANOTHER thread's value, because both had written ``k`` into the
            # one store before either request started. Retiring afterwards
            # cannot fix that -- the collision happens before the wire.
            #
            # The isolation also makes the retire bookkeeping unnecessary: this
            # store belongs to one request and is dropped with the engine.
            return (self._request_scoped_slot(slot, prepared), prepared, [], [])
        # A per-request ``cookies=`` mapping goes into the store for this
        # request. A header would not do: CookieMonster owns the Cookie header
        # and re-attaches whatever it holds, so a cookie the store also has
        # would come out twice -- the caller's value has to be the one the store
        # holds.
        # An engine owns its store, so an override that selects a different
        # configuration starts with an empty one. The session jar has to seed
        # it -- once, so the seeding does not overwrite that engine's own
        # cookies on every later request.
        self._seed_store_from_jar(slot, prepared.url)
        # Session preparation records all additions. The nonempty case has
        # already taken the single-use path. Only a manually prepared request
        # may still need the compatibility write and restore bookkeeping.
        if additions is not None:
            return slot, prepared, (), ()
        # ``(domain, path, name)`` for every cookie this call writes into the
        # store on the caller's behalf. They are removed again when the request
        # finishes: a store is not request-scoped, and without this the value
        # was still on the wire for every later request -- measured,
        # ``get(url, cookies={"per": "P"})`` followed by a plain ``get(url)``
        # sent ``Cookie: per=P`` again, while requests sends nothing. The
        # triples recorded here are the ones the STORE accepted, read back from
        # it rather than guessed, because it normalises the empty domain to the
        # request host and an unnormalised delete would not match.
        written = []
        previous = []
        per_request = getattr(prepared, "_cookies", None)
        if per_request:
            # A hand-built request has no record of which cookies came
            # from the session jar. Restore all rows it may have shadowed.
            source = prepared.url or self.cookies.default_source
            additions = list(per_request)
            if additions:
                # Read the rows this request is about to shadow BEFORE it
                # shadows them, so the session can be restored afterwards.
                previous = self._overridden_cookies(slot, prepared.url, additions)
                host, path = self._request_cookie_scope(prepared.url)
                with self._cookie_lock:
                    for cookie in additions:
                        try:
                            self.cookies._write_through(cookie, source)
                        except Exception:
                            # Same rule as the seed path: one request-scoped
                            # cookie the store refuses must not abort the
                            # request. The caller asked for this single request,
                            # and failing the whole transfer over one bad entry
                            # is not a faithful reading of that.
                            continue
                        # A cookie that carries its own scope keeps it; a plain
                        # ``cookies={"k": "v"}`` has none, and the store files it
                        # under the request host and ``/``
                        # (``net/cookies/canonical_cookie.cc``). Deleting any
                        # other triple would miss the row that was actually
                        # written, and an unnormalised delete is a silent no-op.
                        written.append(((cookie.domain or host),
                                        (cookie.path or path), cookie.name,
                                        cookie.value))
        # The jar writes through to the store, so the header the Core emits is
        # the one the jar describes. Nothing to compare, nothing to replace.
        return slot, prepared, written, previous
    @staticmethod
    def _request_cookie_scope(url):
        """Returns the ``(domain, path)`` a per-request cookie is stored at.

        ``cookies=`` is a plain mapping with no scope of its own, so
        ``cookielib`` records an empty domain and an empty path, and the store
        normalises those to the request host and ``/``
        (``net/cookies/canonical_cookie.cc``). Retiring anything else would
        miss the row that was actually written, or delete a same-named cookie
        the caller set at a narrower path.

        Args:
            url: The request URL.

        Returns:
            ``(host, "/")``, or ``("", "/")`` when the URL carries no host.
        """
        return urlsplit(url or "").hostname or "", "/"

    @staticmethod
    def _overridden_cookies(slot, url, additions):
        """Returns the store rows a per-request ``cookies=`` about to replace.

        Without this a request-scoped cookie that shadows a session cookie
        would DELETE the session cookie on the way out instead of restoring it:
        measured, ``session.cookies.set("a", "1")`` then
        ``get(url, cookies={"a": "2"})`` left the store empty, so every later
        request sent no ``a`` at all while the jar still said ``a=1`` -- the jar
        and the store had diverged, which is the failure this module existed to
        remove in the first place.

        Args:
            slot: The engine the request runs on.
            url: The request URL.
            additions: The ``cookielib.Cookie`` objects this request will add.

        Returns:
            The matching 9-tuples from :meth:`EngineSlot.cookies`.
        """
        names = {cookie.name for cookie in additions}
        if not names:
            return []
        host, path = BaseSession._request_cookie_scope(url)
        scope = {((cookie.domain or host), (cookie.path or path))
                 for cookie in additions}
        try:
            stored = slot.cookies(url)
        except Exception:
            return []
        return [row for row in stored
                if row[0] in names and (row[2], row[3]) in scope]

    def _request_scoped_slot(self, slot, prepared):
        """Builds a throwaway engine seeded with the jar plus ``cookies=``.

        A per-request ``cookies=`` mapping cannot live in the session store:
        the store is shared by every in-flight request, so two requests that
        borrow the same cookie name overwrite each other BEFORE either reaches
        the wire. Measured with 6 threads x 15 requests carrying
        ``cookies={"k": <thread index>}``: 1 of 90 went out with another
        thread's value. Retiring afterwards cannot repair that, because the
        collision happens on the way in.

        A throwaway engine gives the request a store of its own, which is what
        "request-scoped" actually requires. It costs a Chromium context build
        for that request -- the same trade ``discard_cookies`` already makes,
        and the same warning applies (see docs/COMPATIBILITY_BOUNDARY.md).

        Args:
            slot: The slot the request would otherwise have used.
            prepared: The prepared request, carrying ``_cookie_additions``.

        Returns:
            A fresh :class:`EngineSlot` the caller must retire.
        """
        fresh = self._throwaway_slot(slot.config)
        source = prepared.url or self.cookies.default_source
        with self._cookie_lock:
            for cookie in list(self.cookies):
                try:
                    fresh.write_cookie(cookie, source)
                except Exception:
                    # One entry the store refuses must not keep the rest of the
                    # jar off this engine; same rule as the seed path.
                    continue
            for cookie in (getattr(prepared, "_cookie_additions", None) or []):
                try:
                    fresh.write_cookie(cookie, source)
                except Exception:
                    continue
        return fresh

    def _jar_holds(self, row):
        """Whether the session jar corroborates a stored row.

        Only a row the jar actually holds is a session value worth restoring.
        The store is shared by every in-flight request, so a row read from it
        can just as well be another request's borrowed value.

        Args:
            row: A 9-tuple from :meth:`EngineSlot.cookies`.
        Returns:
            ``True`` when the jar holds this exact ``(domain, path, name)``.
        """
        name, value = row[0], row[1]
        domain, path = row[2], row[3]
        for cookie in self.cookies:
            if cookie.name != name:
                continue
            if (cookie.domain or "") != (domain or ""):
                continue
            if (cookie.path or "/") != (path or "/"):
                continue
            if (cookie.value or "") != (value or ""):
                # Same triple, different value: the store row was written by
                # another in-flight request borrowing this name, and the jar
                # does not corroborate it. Restoring it would resurrect that
                # request's value as if the session had always held it.
                continue
            return True
        return False

    def _retire_request_cookies(self, slot, written, previous, url):
        """Undoes the store writes a ``cookies=`` mapping made for one request.

        A store is not request-scoped, so a per-request cookie used to outlive
        the request that asked for it: measured,
        ``get(url, cookies={"per": "P"})`` then a plain ``get(url)`` still sent
        ``Cookie: per=P``, while requests sends nothing on the second call.
        That made "request-level" the only level that silently persisted.

        Deleting afterwards rather than skipping the store is the only way that
        works: ``CookieMonster`` owns the header, so a per-request cookie has to
        BE in the store to be sent at all. Following redirects is one
        ``URLRequest``, so every hop already carried the value before this runs.

        A cookie this request shadowed is written back afterwards, so the
        session keeps the value it had. Two things can outrank that restore:

        * **The server.** A response carrying ``Set-Cookie`` for the same name
          has the last word. Measured before this check: ``cookies={"a":
          "OVERRIDE"}`` against a hop that answered ``Set-Cookie: a=NEW`` left
          the jar holding ``NEW`` and the store holding the restored ``OLD``, so
          the next request sent a value the jar no longer described -- the
          jar/store divergence this path exists to prevent, reintroduced by the
          restore itself.
        * **A later write by the same session.** If the store no longer holds
          the value this request put there, something else owns it now and it is
          left alone.

        Args:
            slot: The engine the request ran on.
            written: ``(domain, path, name, value)`` as this request wrote them,
                from :meth:`_resolve_cookies`.
            previous: The rows those triples replaced, from
                :meth:`_overridden_cookies`.
            url: The request URL, used as the restore source.
        """
        if not written and not previous:
            return
        with self._cookie_lock:
            kept = set()
            try:
                current = {(row[2], row[3], row[0]): row[1]
                           for row in slot.cookies(url)}
            except Exception:
                # A store that cannot be read cannot be reasoned about either;
                # fall back to the unconditional retire rather than leave the
                # caller's borrowed value behind.
                current = None
            if current is not None:
                for domain, path, name, value in written:
                    if current.get((domain, path, name)) != value:
                        # The server overwrote it (or someone else did), so the
                        # borrow is already gone and the restore must not
                        # resurrect the older value on top of it.
                        kept.add((domain, path, name))
            for domain, path, name, _value in written:
                if (domain, path, name) in kept:
                    continue
                try:
                    slot.delete_cookie(domain, path, name)
                except Exception:
                    # Teardown must not replace the caller's own exception, and
                    # a session already closed has no store left to clean.
                    continue
            for row in previous:
                if (row[2], row[3], row[0]) in kept:
                    continue
                if not self._jar_holds(row):
                    # ``previous`` is read from the shared store, so under
                    # concurrency it can also hold the value ANOTHER request
                    # borrowed for the same triple. Restoring that value would
                    # resurrect a request-scoped cookie after its own request
                    # retired it: measured with two threads, the final request
                    # carried ``k=A`` and nothing retired it again. The jar is
                    # the authority for what the session holds, so a row the
                    # jar does not corroborate is simply not restored.
                    continue
                try:
                    (name, value, domain, path, expiry, has_expiry, secure,
                     http_only, same_site) = row
                    slot.set_cookie(
                        (name, value, domain, path,
                         expiry if has_expiry else None, secure, http_only,
                         same_site), url)
                except Exception:
                    continue

    def _seed_store_from_jar(self, slot, source_url):
        """Writes the session jar into a store the session has not filled yet.

        One store per engine means a per-request override (``verify=``,
        ``proxy=``, ``impersonate=``) runs on an engine whose store is empty.
        Without seeding it, a cookie the session already holds would stop being
        sent the moment a request used that override -- measured: the echo came
        back empty after a verify=False request.

        Seeded exactly once per slot: after that the store is the authority for
        that engine, and re-seeding would undo cookies it had received.

        Args:
            slot: The slot the request will run on.
            source_url: The resolved request URL, used as each cookie's source.
        """
        if not source_url or slot in self._seeded_slots:
            return
        with self._cookie_lock:
            # The fast path above avoids serializing ordinary requests after
            # their engine has been seeded. Keep this check under the lock too
            # because several first requests can reach the same slot together.
            if slot in self._seeded_slots:
                return
            self._prune_seeded_slots()
            for cookie in list(self.cookies):
                try:
                    slot.write_cookie(cookie, source_url)
                except Exception:
                    # One entry the store refuses must not keep the rest of the
                    # jar off this engine. Measured: a jar holding a cookie with
                    # an unusable domain made every request on an override
                    # configuration raise, so the override path was unusable
                    # until the bad entry was removed by hand.
                    continue
            # Unlocked readers may start sending as soon as this is visible.
            self._seeded_slots.add(slot)

    def _prune_seeded_slots(self):
        """Forgets slots the engine cache no longer holds.

        Called under ``_cookie_lock`` from the only writer of
        ``_seeded_slots``.

        This is required, and the reason is not obvious: keying on the slot
        object was supposed to let CPython drop an evicted entry for free, and
        for a plain ``get()`` cycle it does. It does not when the request used
        an override -- the Core keeps the superseded engine alive through the
        request it served, so the object survives a ``gc.collect()``.
        Measured: 8 ``verify=False`` requests with ``max_engines=1`` (17 builds)
        left 9 entries behind the single live slot.
        """
        live = set(self._engines.slots())
        self._seeded_slots &= live

    def _flush_pending_store_cookies(self):
        """Writes the jar's pre-existing cookies into the store, once.

        ``Session(cookies={...})`` and any jar built before the first request
        predate the write-through sink, so those entries exist only in Python.
        They are flushed on the first request, when a URL exists to use as their
        source -- the store needs one to run its own domain checks, and inventing
        one earlier would mean writing cookies against the wrong origin.
        """
        if not self._pending_store_cookies:
            return
        source = self.cookies.default_source
        if not source:
            # No URL yet, so there is no origin to record these against. Leave the
            # flag set: the next request will have one. Clearing it here instead
            # would drop every pre-existing cookie the moment a request failed
            # before resolving its URL -- measured: the store stayed empty and the
            # cookies were never sent again, silently.
            return
        with self._cookie_lock:
            if not self._pending_store_cookies:
                return
            for cookie in list(self.cookies):
                try:
                    self.cookies._write_through(cookie, source)
                except Exception:
                    # One cookie the store rejects -- a domain that cannot apply to
                    # this URL, say -- must not stop the rest of the jar from
                    # reaching it. The first request is the only chance this batch
                    # gets, so a single throw here would drop every later cookie
                    # too.
                    continue
            # Only after the whole batch: a throw must leave the work pending.
            self._pending_store_cookies = False

    def _absorb_cookies(self, slot, response, discard=False):
        """Mirrors every ``Set-Cookie`` from the final hop and each redirect.

        Two jars are updated, and they serve different readers:

        * ``response.cookies`` reports what *this response* set.
        * ``self.cookies`` is the session jar the caller mutates and reads.

        There is no third copy for the engine: the store has already accepted
        these cookies, so recording them again would be duplicating the thing
        the jar is a view of.

        Both happen under ``_cookie_lock`` so a ``Set-Cookie`` is never visible
        to one reader and not the other.

        Args:
            slot: The engine slot the response arrived on.
            response: The assembled response, whose ``history_headers`` and
                headers carry the ``Set-Cookie`` lines.
            discard: When true the request asked for "neither send nor record",
                so the session jar is not changed.  ``response.cookies`` still
                reports what the response set; it is a per-response view, not a
                session record.

        Returns:
            ``None``.
        """
        # The joined header index can rule out cookies without scanning the
        # duplicate-preserving list or allocating temporary lists per response.
        if not response.history_headers and "set-cookie" not in response.headers:
            return
        pending = []
        for url, headers in response.history_headers:
            lines = headers.get_list("set-cookie")
            if lines:
                pending.append((url, lines))
        final_lines = response.headers.get_list("set-cookie")
        if not pending and not final_lines:
            return
        if discard:
            # ``discard_cookies`` promises not to send or record cookies for
            # the session.  It does not make the response lie about what the
            # server set: callers can inspect response.cookies without that
            # per-response view surviving into the shared jar.
            for url, lines in pending:
                response.cookies.absorb_set_cookie(url, lines, mirror=False)
            if final_lines:
                response.cookies.absorb_set_cookie(response.url, final_lines,
                                                   mirror=False)
            return
        # A request-scoped ``cookies=`` request runs on a single-use engine.
        # Its response may still populate ``response.cookies`` -- the caller
        # reads that from this response -- but it must not add NEW scopes to the
        # session jar. Updates stay: if the response replaces a cookie the
        # session already held at the same domain/path, that cookie has the last
        # word (test_compat's "server set cookie outranks the restore"). A new
        # name or a same-name cookie at a new path/domain is rolled back after
        # absorption, because a one-request override must not change what later
        # requests send.
        single_use = bool(getattr(slot, "single_use", False))
        # mirror=False on both: each call extracts into its own jar, which is
        # what fills ``response.cookies`` and the session jar. The extra jar
        # ``absorb_set_cookie`` would build and return is a copy of the same
        # lines that nothing here reads -- measured 47 us on a plain jar and
        # 270-500 us with a write-through sink attached, i.e. the whole cost of
        # a Set-Cookie response. The public method still builds it by default,
        # because its documented contract is to return it.
        # Everything the sink needs to know about "this write is part of an
        # absorption" is scoped here and owned by this thread: a store rejection
        # while a response is being absorbed is one the response survives (the
        # server offered a cookie Chromium will not store), while the same
        # rejection arriving from a caller assignment is the caller's to see.
        # Both reach the same sink method, and the sink cannot ask who called.
        # The block below never yields to other code on this thread, so a depth
        # above zero on this thread means the write came from inside it.
        #
        # ``slots`` is the per-absorption slot cache. One response has one
        # source URL per hop, so the slot a write goes to does not change
        # between its ``Set-Cookie`` lines, and resolving it per line cost a
        # full ``_store_slot`` walk each time (see ``_SessionJarSink._slot``).
        depth = getattr(self._absorb_state, "depth", 0)
        self._absorb_state.depth = depth + 1
        if depth == 0:
            self._absorb_state.slots = {}
        try:
            with self._cookie_lock:
                # Snapshot under the same lock as the absorption: a concurrent
                # response that finished between the two would otherwise be
                # mistaken for this response's new scope and rolled back.
                triples_before = ({(cookie.domain, cookie.path, cookie.name)
                                   for cookie in self.cookies}
                                  if single_use else None)
                for url, lines in pending:
                    response.cookies.absorb_set_cookie(url, lines, mirror=False)
                    self.cookies.absorb_set_cookie(url, lines, mirror=False)
                if final_lines:
                    response.cookies.absorb_set_cookie(response.url, final_lines,
                                                       mirror=False)
                    self.cookies.absorb_set_cookie(response.url, final_lines,
                                                   mirror=False)
                if triples_before is not None:
                    new_triples = ({(cookie.domain, cookie.path, cookie.name)
                                    for cookie in self.cookies} - triples_before)
                    if new_triples:
                        # The jar's own clear, not ``cookielib.CookieJar``: the
                        # jar writes the removal through to the session's store,
                        # and a bare cookielib clear left the row in the store
                        # while the jar looked clean. Measured: a request-scoped
                        # response setting ``scoped_A=1`` disappeared from
                        # ``session.cookies`` but the next plain request sent
                        # ``Cookie: scoped_A=1``.
                        for domain, path, name in new_triples:
                            self.cookies.clear(domain, path, name)
        finally:
            self._absorb_state.depth = depth
            if depth == 0:
                self._absorb_state.slots = None

    # -- response assembly --------------------------------------------------
    def _new_response(self, async_mode=False):
        if self.response_class is not None:
            return self.response_class()
        return AsyncResponse() if async_mode else Response()

    def _finalize(self, response, prepared, status_code, raw_headers, hops, started,
                  slot, discard_cookies=False, body=None, http_version=None,
                  header_fields=None, reason_phrase=None, ech_status=None,
                  default_encoding=None):
        if header_fields is not None:
            # The Core already split the block; building Headers from it is a
            # copy, not a parse. That is the point of the ABI change: Chromium
            # owns the grammar once, for every binding.  The fields are strings
            # by construction, so the fast constructor applies.
            headers = Headers._from_pairs(header_fields)
            status_line = compose_status_line(status_code, reason_phrase)
        else:
            # Only for a hop the Core never saw: a redirect assembled from the
            # redirect callback, which carries the raw block and nothing else.
            status_line, headers = parse_raw_headers(raw_headers)
        if body is not None:
            response.content = body
        response.status_code = status_code
        response.headers = headers
        response.status_line = status_line
        response.reason = (reason_phrase if reason_phrase is not None
                           else reason_from_status_line(status_line, status_code))
        response.ech_status = ech_status
        # ABI v9 reports the negotiated protocol, so this is the Core's answer
        # whenever the caller supplied one. Chromium normalizes an HTTP/2
        # response onto "HTTP/1.1 200" (net/spdy/spdy_http_utils.cc), so the
        # status line cannot stand in for it: parsing that reported HTTP/1.1
        # for every h2 and h3 connection.
        #
        # The fallback stays for the paths that have no live Core response to
        # ask -- a redirect hop assembled from the redirect callback, and a
        # cache hit where the Core itself answers UNKNOWN. Both are cases where
        # the status line is all there is, and it reports None unless it can
        # prove the protocol.
        if http_version is not None:
            response.http_version = http_version
        else:
            response.http_version = _negotiated_http_version(status_line)
        response.request = prepared
        response.elapsed = _elapsed(started)
        response.default_encoding = (self.default_encoding if default_encoding is None
                                     else default_encoding)
        response.redirect_count = len(hops)
        response.history_headers = []
        url = prepared.url
        history = []
        # Every hop gets its own request, because requests' Response.history is a
        # list of responses each describing the request that produced it: the
        # first entry is the request the caller made, the second the one the
        # first Location produced. Sharing one PreparedRequest across the chain
        # made hop[1..].request.url point at the ORIGINAL url -- measured, a
        # 3-hop chain reported request.url == "redirect?n=3" on all three hops --
        # so a caller reconstructing the chain from request.url saw the same URL
        # three times and could not tell which hop set which cookie.
        hop_request = prepared
        for hop_status, hop_raw, hop_url, _hop_method, hop_fields in hops:
            # ABI 12 hands the parsed fields over with the hop, so the raw block
            # only has to be split on a build that predates it. The status line
            # still comes from the raw block: the ABI carries the fields and the
            # reason phrase separately, and a hop has no reason phrase of its own.
            if hop_fields is not None:
                hop_headers = _headers_from_fields(hop_fields)
                hop_line = None
            else:
                hop_line, hop_headers = parse_raw_headers(hop_raw)
            hop = Response()
            hop.status_code = hop_status
            hop.headers = hop_headers
            hop.status_line = hop_line
            hop.reason = reason_from_status_line(hop_line, hop_status)
            hop.http_version = _negotiated_http_version(hop_line)
            hop.url = url
            hop.request = hop_request
            hop.content = b""
            response.history_headers.append((url, hop_headers))
            history.append(hop)
            # The next hop's request is this hop's URL with the Location applied.
            # It is a copy rather than a mutation so history stays a record of
            # what was sent, not a view of what will be sent. The method and
            # body have to follow Chromium's rewrite too: a 302 POST is a GET on
            # the wire, and a history entry that still says POST is not the
            # request that produced the next response.
            following = _redirect_request(
                hop_request, hop_status, _hop_method,
                urljoin(url, hop_headers.get("location", hop_url)))
            hop_request = following
            url = hop_url
        response.history = history
        # Only complete, successful responses teach the ceiling, and they teach
        # it about the endpoint that actually served the body: on a redirect
        # chain that is the last hop, not the URL the caller typed. Recording
        # it against the entry point capped the redirector and left the large
        # target uncapped -- the opposite of what the ceiling is for. A hop
        # assembled from the redirect callback carries an empty body and is not
        # recorded at all, which is right: "empty" is not "small".
        if self.cache_max_bytes is not None and 200 <= status_code < 300:
            reader = (getattr(response, "_body_reader", None)
                      or getattr(response, "_async_body_reader", None))
            if reader is not None:
                # A content property read would drain a sync stream or raise
                # on an async one. Only successful EOF teaches a size hint.
                reader._size_hint = (weakref.ref(self), url)
            else:
                content = getattr(response, "content", None)
                if isinstance(content, (bytes, bytearray)) and content:
                    self._note_body_size(url, len(content))
        response.url = url
        response.redirect_url = url if history else None
        self._absorb_cookies(slot, response, discard_cookies)
        # No store cleanup here. A discard request ran on its own engine
        # (_throwaway_slot), whose store no other request can reach, and that
        # engine goes away when this frame drops its last reference -- the Core
        # request holds its own reference for as long as the transfer runs.
        # There used to be a slot.clear_cookies() at this point, back when the
        # request shared the session's engine; it is what deleted other requests'
        # cookies.
        if response.is_redirect:
            following = _redirect_request(
                prepared, response.status_code,
                _redirect_method(response.status_code, prepared.method),
                urljoin(response.url, response.headers["location"]))
            response._next = following
        return response

    @staticmethod
    def _uses_core_adapter(adapter):
        """Whether *adapter* is the marker, not a custom implementation.

        ``isinstance(adapter, HTTPAdapter)`` also matches a subclass that
        overrides ``send``; treating that as the marker silently discarded the
        override and sent through the Core instead.  The binding contract is
        "whose send is not HTTPAdapter's", so compare the method, not the type.
        """
        from .adapters import HTTPAdapter
        return (isinstance(adapter, HTTPAdapter)
                and type(adapter).send is HTTPAdapter.send)

    def _absorb_adapter_cookies(self, response, options):
        """Persists ``Set-Cookie`` from a custom adapter response.

        A custom adapter returns straight to the Session, so without this the
        session jar never saw the cookies the Core path absorbs.  Only this
        package's ``Response`` carries the ``Headers``/``history_headers`` shape
        ``_absorb_cookies`` expects; a foreign response object is left alone.
        """
        if not isinstance(response, Response):
            return
        discard = options.get("discard_cookies")
        self._absorb_cookies(None, response, bool(discard))

    def _adapter_send_options(self, options):
        """Builds the kwargs a requests-style adapter expects.

        A mounted adapter is called by the Session, so it must receive the
        session-level transport defaults when the call did not override them.
        Adapter-specific extension keywords are forwarded unchanged, as they
        are by requests.Session.send.
        """
        verify = options.get("verify")
        if verify is None:
            verify = self.verify
        cert = options.get("cert")
        if cert is None:
            cert = self.cert
        proxies = options.get("proxies")
        if proxies is None:
            proxies = self.proxies
        standard = {"stream": bool(options.get("stream")),
                    "timeout": options.get("timeout"), "verify": verify,
                    "cert": cert, "proxies": proxies}
        extensions = {name: value for name, value in options.items()
                      if name not in _SEND_OPTION_KEYS}
        return dict(extensions, **standard)

    @staticmethod
    def _same_adapter_origin(first, second):
        """Whether two URLs share a scheme, host and effective port.

        Used to decide whether a redirect may keep the caller's
        ``Authorization`` header. Comparing host names alone missed a port or
        scheme change, and comparing netloc strings missed the default-port
        spellings (``example.com`` vs ``example.com:80``).
        """
        left = _http_origin(urlsplit(first))
        return left is not None and left == _http_origin(urlsplit(second))

    def _adapter_prepare_request(self, request):
        """Returns *request* with the Cookie header this session would send.

        A custom adapter never reaches the Core's CookieMonster, so the header
        has to be materialised here, as ``PreparedRequest.prepare_cookies``
        does in requests. The caller's request is copied rather than mutated:
        ``send()`` promises not to rewrite an object it was handed.
        """
        if request.headers is None or request._cookies is None and not self.cookies:
            return request
        jar = RequestsCookieJar()
        if request._cookies is not None:
            merge_cookies(jar, request._cookies)
        merge_cookies(jar, self.cookies)
        header = jar.cookie_header(request.url)
        if header is None or request.headers.get("Cookie") == header:
            return request
        prepared = request.copy()
        prepared.headers["Cookie"] = header
        return prepared

    def _send_through_adapter(self, request, options):
        """Calls a mounted adapter, following redirects as requests does.

        The adapter branch used to return the first response whatever
        ``allow_redirects`` said: a mounted adapter answering 302 with a
        ``Location`` gave the caller the 302, while requests sent the next
        request and returned the final 200. Chromium follows redirects inside
        one URLRequest; a custom adapter is another transport, so the Session
        has to drive the chain itself.
        """
        request = self._adapter_prepare_request(request)
        adapter = self.get_adapter(request.url)
        response = adapter.send(request, **self._adapter_send_options(options))
        self._absorb_adapter_cookies(response, options)
        if options.get("allow_redirects") and response.is_redirect:
            response = self._follow_adapter_redirects(response, request, options)
        return response

    def _follow_adapter_redirects(self, response, request, options):
        """Follows the redirect chain of a mounted adapter.

        Mirrors requests' rules: 303 and 302 switch to GET (HEAD stays HEAD),
        301 switches a POST to GET, and 307/308 keep the method and body.
        Bodies are purged for every other status. Authorization is dropped
        when the origin changes. Each hop is closed after its headers are
        recorded, and the responses before the final one become its history.
        """
        history = []
        while response.is_redirect:
            location = response.headers.get("location")
            if not location:
                break
            if len(history) >= DEFAULT_REDIRECT_LIMIT:
                raise TooManyRedirects(
                    "Exceeded %d redirects." % DEFAULT_REDIRECT_LIMIT,
                    response=response)
            url = urljoin(response.url, location)
            following = request.copy()
            following.url = url
            status = response.status_code
            method = following.method
            if status == 303 and method != "HEAD":
                method = "GET"
            elif status == 302 and method != "HEAD":
                method = "GET"
            elif status == 301 and method == "POST":
                method = "GET"
            following.method = method
            if status not in (307, 308):
                for name in ("Content-Length", "Content-Type", "Transfer-Encoding"):
                    if name in following.headers:
                        del following.headers[name]
                following.body = None
                following.stream_body = False
            if not self._same_adapter_origin(response.url, url):
                following.headers.pop("Authorization", None)
            # requests drops the previous hop's Cookie header and rebuilds it
            # from the jar, so a cross-origin redirect cannot carry the old
            # origin's cookies to the new one.
            if "Cookie" in following.headers:
                del following.headers["Cookie"]
            response.close()
            response.history = list(history)
            history.append(response)
            request = self._adapter_prepare_request(following)
            adapter = self.get_adapter(url)
            response = adapter.send(request, **self._adapter_send_options(options))
            self._absorb_adapter_cookies(response, options)
        if history:
            response.history = history
        return response

    def _finish_response(self, response, prepared, options):
        """Applies the Session-level response hooks and raise policy.

        A custom adapter returns before the Core path's post-processing, so
        without this shared tail its response skipped both the ``response``
        hook and ``raise_for_status=True``.
        """
        try:
            response = self._dispatch_hooks(response, prepared)
        except BaseException:
            if options.get("stream") and isinstance(response, Response):
                response.close()
            raise
        raise_flag = options.get("raise_for_status")
        if self.raise_for_status if raise_flag is None else raise_flag:
            response.raise_for_status()
        return response

    @staticmethod
    def _as_async_response(response):
        """Adapts a synchronous adapter response for ``AsyncSession``.

        ``BaseAdapter.send`` is synchronous (that is the requests contract), so
        a custom adapter mounted on ``AsyncSession`` returns a ``Response``.
        The async caller still gets an ``AsyncResponse``; a fully buffered body
        and all metadata carry over unchanged.
        """
        if isinstance(response, AsyncResponse) or not isinstance(response, Response):
            return response
        converted = AsyncResponse()
        converted.__dict__.update(response.__dict__)
        return converted

    def _dispatch_hooks(self, response, prepared):
        for hook in prepared.hooks.get("response", ()):
            result = hook(response)
            if result is not None:
                response = result
        return response

    def _native_request(self, slot, prepared, timeout, allow_redirects, cache_mode,
                        priority):
        body = prepared.body if not prepared.stream_body else None
        if body is not None and isinstance(body, (bytearray, memoryview, list, tuple)):
            # A caller can replace a prepared payload with mutable bytes.
            body = bytes(body)
        # The learned ceiling applies only when the caller named no mode: an
        # explicit cache_mode is a decision this session must not overrule.
        cache_mode = self._effective_cache_mode(prepared.url, cache_mode)
        # ``take_body_buffers`` is passed by keyword, not positionally: the
        # eleven positional slots are the ones the two extensions have shared
        # since v8, and inserting a twelfth would shift every one after it.
        # It was accepted by the constructor and then never forwarded, so the
        # documented zero-copy option did nothing -- the copy it is supposed to
        # avoid still happened, and no gate could see it because both behaviours
        # return identical bytes.
        return slot.engine.request(
            prepared.method, prepared.url, prepared.wire_headers(), body,
            _split_timeout(timeout), bool(allow_redirects), None, cache_mode,
            priority, bool(prepared.stream_body), self.strip_authorization,
            take_body_buffers=self.take_body_buffers,
            # The Core does the removing (mn_request_create, ABI 15); the facade
            # only reports the policy name and counts what the Core dropped.
            header_policy="drop" if self.header_policy == "drop" else "reject",
            request_context=getattr(prepared, "_core_request_context", None),
            suppressed_headers=getattr(prepared, "_core_suppressed_headers", ()),
        )


    # -- call normalisation -------------------------------------------------
    def _prepare_call(self, values):
        """Splits a ``request()`` call into a ``Request`` plus transport options.

        Reads the caller's ``locals()`` snapshot so the sync and async signatures
        stay identical without repeating 40 argument names three times. The
        mapping is neither copied nor modified. Values are loaded once here:
        this is a per-request prefix shared by both drivers, and repeatedly
        calling ``dict.get`` for the same arguments showed up as a measurable
        GIL cost under a burst of asyncio tasks.
        """
        method = values["method"]
        url = values["url"]
        try:
            (request_context, extra_fp, headers_arg, data, files, content,
             json_body, params, auth, cookies, hooks, allow_redirects_value,
             stream, limit, impersonate, priority, retry, proxy, proxies, verify,
             cert, http_version, timeout, cache_mode, default_encoding,
             content_callback, raise_for_status, discard_cookies) = \
                _PREPARE_CALL_GET(values)
        except KeyError:
            # A few compatibility tests call this internal helper with a
            # deliberately partial mapping. Keep their historical None defaults
            # without making the complete request path pay for 28 get() calls.
            get = values.get
            (request_context, extra_fp, headers_arg, data, files, content,
             json_body, params, auth, cookies, hooks, allow_redirects_value,
             stream, limit, impersonate, priority, retry, proxy, proxies, verify,
             cert, http_version, timeout, cache_mode, default_encoding,
             content_callback, raise_for_status, discard_cookies) = \
                (get(name) for name in _PREPARE_CALL_FIELDS)

        header_order, form_boundary = self.header_order, self.form_boundary
        if extra_fp is not None:
            header_order, form_boundary = validate_extra_fp(extra_fp)

        headers = Headers(headers_arg) if headers_arg is not None else None
        if content is not None:
            conflicts = [name for name, value in (
                ("data", data), ("json", json_body), ("files", files))
                         if value is not None]
            if conflicts:
                raise ValueError(
                    "content= cannot be combined with %s=" %
                    ", ".join(conflicts))
            data = content
        elif files and form_boundary:
            body, content_type = _multipart.encode_multipart(data, files,
                                                             boundary=form_boundary)
            data, files = body, None
            headers = headers if headers is not None else Headers()
            headers.setdefault("Content-Type", content_type)

        request = Request(
            method=method, url=url, headers=headers, files=files, data=data,
            json=json_body, params=params, auth=auth, cookies=cookies,
            hooks=hooks,
        )
        request.header_order = header_order
        request.request_context = request_context
        if request.headers is not None:
            _reject_core_owned_removals(request.headers)
            self._check_header_policy(request.headers)
        # Resolve the per-call profile here, once, for the priority default.
        # The engine accepts spellings like ``chrome-158`` and ``CHROME_158``;
        # passing the raw string to default_priority() made the second spelling
        # miss the 124+ boundary, so the same profile sent a different H2
        # priority depending on how the caller wrote its name.
        priority_profile = normalize_impersonate(
            self.impersonate if impersonate is None else impersonate)
        # Bind the header plan, priority and engine to one snapshot. An auth
        # hook can change the session between preparation and admission.
        request._resolved_profile = priority_profile or ""
        options = {
            "impersonate": request._resolved_profile,
            "proxy": proxy,
            "proxies": proxies,
            "verify": verify,
            # A per-call cert= used to be accepted by request() and then
            # dropped here: _effective_client_cert() reads options["cert"], so
            # only the constructor form and a direct send() could authenticate
            # an mTLS connection. Keep the value on the options path.
            "cert": cert,
            "http_version": http_version,
            "timeout": timeout,
            "stream": stream,
            "max_response_bytes": limit,
            "cache_mode": cache_mode,
            # A caller-supplied priority always wins. When it does not, a
            # Chrome 124+ facade hint requests "highest". Earlier profiles
            # pass DEFAULT; Core independently selects captured H2 weight 256.
            # The HTTP Priority header is controlled by the Core profile.
            "priority": priority if priority is not None
            else default_priority(priority_profile),
            "allow_redirects": allow_redirects_value,
            "retry": RetryStrategy.coerce(retry)
            if retry is not None else None,
            "default_encoding": default_encoding,
            "content_callback": content_callback,
            "raise_for_status": raise_for_status,
            "discard_cookies": discard_cookies,
        }
        if impersonate is not None:
            request.impersonate = priority_profile
        return request, self._apply_session_defaults(options)

    def _open_websocket(self, url, origin, headers, timeout, proxy, proxies,
                        impersonate, protocols, verify,
                        max_send_queue_bytes=None, close_timeout=None):
        """Opens a WebSocket on the session's engine.

        The handshake and an HTTP request now resolve cookies the same way --
        through the Core's own store -- because the jar writes through to it.
        That is what removed the old disagreement this method used to work
        around: a caller who cleared ``session.cookies`` saw the Core's old
        value on the wire, and the fix was to build a throwaway engine.
        """
        slot = self._slot(url, impersonate, proxy, proxies, verify, None)
        # A wss:// server may demand a client certificate on the handshake too,
        # and the handshake is a normal TLS connection from the Core's point of
        # view, so the same per-(host, port) registration applies.
        self._register_client_cert(slot, url)
        merged = self.headers.copy() if isinstance(self.headers, Headers) else Headers(self.headers)
        if headers is not None:
            merged.update(headers)
        forbidden = _forbidden_ws_headers(merged)
        if forbidden:
            raise UnsupportedFeature(
                "%s cannot be set on a WebSocket handshake: Chromium derives "
                "these fields itself, so mn_websocket_create refuses them as "
                "extra headers. Set the User-Agent for the whole session with "
                "Session(user_agent=...) or pick an impersonate profile; Host, "
                "Origin and the Sec-WebSocket-* headers come from the URL and "
                "the handshake."
                % (", ".join(forbidden),))
        deadline = _split_timeout(timeout if timeout is not None else self.timeout)
        socket = slot.engine.websocket(
            url, origin or _default_websocket_origin(url), merged.multi_items(),
            deadline, list(protocols or ()), max_send_queue_bytes=max_send_queue_bytes,
            close_timeout=close_timeout)
        return socket, deadline

    def _apply_session_defaults(self, resolved):
        """Fills session defaults into an options mapping in place."""
        limit = resolved.get("max_response_bytes")
        if limit is None:
            resolved["max_response_bytes"] = self.max_response_bytes
        else:
            resolved["max_response_bytes"] = _validate_max_response_bytes(limit)
        if resolved.get("timeout") is None:
            resolved["timeout"] = self.timeout
        if resolved.get("stream") is None:
            resolved["stream"] = self.stream
        if resolved.get("discard_cookies") is None:
            resolved["discard_cookies"] = self.discard_cookies
        if resolved.get("retry") is None:
            resolved["retry"] = self.retry
        if resolved.get("allow_redirects") is None:
            resolved["allow_redirects"] = self.allow_redirects
        return resolved

    def _with_session_defaults(self, options, request=None):
        """Fills in the session-level defaults a direct ``send()`` bypasses.

        ``request()`` resolves these in :meth:``_prepare_call``, but the
        requests contract also lets a caller build a ``PreparedRequest`` and
        call ``send()`` directly, where ``options`` is whatever they passed.
        Every default the session holds has to be re-applied here or it
        silently does nothing on that path: ``max_response_bytes``, ``timeout``,
        the stream flag, ``discard_cookies``, ``retry``, and the whole redirect
        policy.

        It lives on ``BaseSession`` because :meth:``AsyncSession.send`` never
        called it. ``AsyncSession(timeout=0.05).send(prep)`` waited for the
        server instead of timing out, and
        ``AsyncSession(max_response_bytes=1024).send(prep)`` returned a 5000-byte
        body, while the synchronous twin raised ``Timeout`` and
        ``ResponseTooLarge`` for the same input. One definition, two callers.
        """
        resolved = self._apply_session_defaults(dict(options))
        profile = getattr(request, "_prepared_profile", None)
        override = resolved.get("impersonate")
        if override is not None:
            override = normalize_impersonate(override) or ""
            if getattr(request, "_prepared_platform", None) is not None and override != profile:
                raise ImpersonateError(
                    "impersonate conflicts with the prepared headers. "
                    "Prepare a new request for the selected profile")
            profile = override
        if profile is None:
            profile = normalize_impersonate(self.impersonate) or ""
        resolved["impersonate"] = profile
        if resolved.get("priority") is None:
            resolved["priority"] = default_priority(profile or None)
        return resolved

    @staticmethod
    def _validate_send_options(options):
        """Rejects send keywords that the Core does not consume."""
        if not options.keys() <= _SEND_OPTION_KEYS:
            name = min(options.keys() - _SEND_OPTION_KEYS)
            raise TypeError("send() got an unexpected keyword argument %r" % name)


    def _should_retry_status(self, retry, status_code, prepared, attempt):
        """True when a status-code retry is both configured and safe here.

        ``RetryStrategy.should_retry_status`` alone was the whole test, so
        ``Session(retry=1).post(url, data=b"payload")`` against a 500 re-sent
        the request: the server saw two POSTs with the same 7-byte body. A
        transport failure never reached the origin, but a 500 is a response
        from it, which means the first attempt was already delivered. Only a
        replayable request -- an idempotent method with no streamed body, see
        :func:``_request_is_replayable`` -- may be sent twice.

        The default code list (429, 500, 502, 503, 504) is kept as configured:
        the guard is on the request, not on the status, so a caller who wants
        429 or 503 retried on a GET still gets it, and a POST still gets none of
        them by default. A caller who explicitly asks for a non-idempotent
        retry can pass ``method``-appropriate data or accept that the
        facade will not replay it -- silently duplicating a POST is the worse
        failure.
        """
        if attempt > retry.count:
            return False
        if not retry.should_retry_status(status_code):
            return False
        return _request_is_replayable(prepared)



def _warn_if_blocking_the_loop():
    """Warns when a blocking call is made from inside a running event loop.

    ``Session`` is the synchronous API: it blocks the calling thread until the
    response completes, which is what callers of a sync API expect. Inside a
    coroutine that same blocking call stalls every other task on the loop, and
    nothing about the call site makes that visible.

    Measured: three sequential ``Session.get()`` calls inside a coroutine took
    0.69 s and the loop ticked zero times during them, so a concurrent
    ``AsyncSession`` workload sharing that loop made no progress at all.

    This cannot be prevented -- the sync API must block -- so it is surfaced
    once per call rather than silently degrading the whole loop.
    """
    # `asyncio.get_running_loop` is 3.7+; the package still installs on 3.6,
    # where the attribute does not exist at all.
    try:
        running = getattr(asyncio, "get_running_loop", None)
        if running is None:
            return
        running()
    except RuntimeError:
        return
    warnings.warn(
        "a synchronous Session call is running inside an event loop and will "
        "block it; use AsyncSession for concurrent work",
        RuntimeWarning,
        stacklevel=3,
    )

class Session(BaseSession):
    """Synchronous session.

    Safe to share across threads: every blocking Core call releases the GIL, and
    the engine cache is locked.  One session per thread still performs better,
    because Chromium serialises requests that share an HTTP cache key inside one
    engine.
    """

    def request(self, method, url, params=None, data=None, headers=None, cookies=None,
                files=None, auth=None, timeout=None, allow_redirects=None, proxies=None,
                hooks=None, stream=None, verify=None, cert=None, json=None,
                content=None, impersonate=None, proxy=None,
                http_version=None, max_response_bytes=None,
                default_encoding=None,
                discard_cookies=None, retry=None, cache_mode=None, priority=None,
                extra_fp=None, content_callback=None,
                raise_for_status=None, request_context=None):
        """Sends one request and returns a :class:`Response`.

        Session defaults are used when an option is ``None``. ``params`` appends
        query fields. ``data`` and ``files`` may be combined for multipart;
        raw ``content`` cannot be combined with ``data``, ``json`` or ``files``.
        ``headers`` and ``cookies`` merge with session state. Transport overrides
        include ``timeout``, redirects, proxy, certificate verification, profile,
        HTTP version, response-size limit, cache mode and request priority.

        ``request_context`` optionally names the measured Chrome context
        (``"navigation_document"``, ``"image"``, ``"fetch_cors"``,
        ``"fetch_cors_post"``, ``"signed_fetch"``, ``"media_video"``,
        ``"media_audio"``, ``"navigation_click"`` or ``"form_navigation"``).
        It is normally inferred from the URL suffix, method, JSON body and
        signature headers; use it only to resolve an ambiguity.
        """
        request, options = self._prepare_call(locals())
        prepared = self.prepare_request(request)
        # _prepare_call already resolved every Session default.  Mark this
        # private handoff so send() does not copy and resolve the same mapping
        # a second time; a direct send(PreparedRequest) still takes the normal
        # default-merging path.  The marker is consumed by send() so reusing a
        # prepared object later cannot skip caller-supplied defaults.
        prepared._session_defaults_resolved = True
        return self.send(prepared, **options)

    def send(self, request, **options):
        """Sends a ``PreparedRequest``, as ``requests.Session.send`` does."""
        _warn_if_blocking_the_loop()
        self._ensure_open()
        if not isinstance(request, PreparedRequest):
            raise ValueError("You can only send PreparedRequests")
        if getattr(request, "_session_defaults_resolved", False):
            # request() already passed through _prepare_call, which fills every
            # send option from the session. Consume the one-shot marker before
            # doing any work so a later direct send() on the same PreparedRequest
            # cannot inherit the shortcut.
            request._session_defaults_resolved = False
        else:
            options = self._with_session_defaults(options, request)
        adapter = self.get_adapter(request.url)
        if not self._uses_core_adapter(adapter):
            # A custom adapter is another transport, but it is still reached
            # through this Session.  requests fills stream/verify/cert/proxies
            # from the session before calling adapter.send(); passing only the
            # raw per-call values made a session-level verify=False, cert= or
            # proxies= silently disappear on every mounted adapter.
            response = self._send_through_adapter(request, options)
            return self._finish_response(response, request, options)
        self._validate_send_options(options)
        self._check_header_policy(request.headers)
        # Apply the policy to a COPY -- but only when the policy removes
        # something. ``send()`` takes a PreparedRequest the caller owns and
        # may reuse, and assigning the filtered set back onto it rewrote that
        # object: measured, a caller who prepared once and sent twice lost X-Sig
        # from their own request after the first send, and the second send went
        # out without it. ``requests`` never mutates a request it sends.
        # ``_discard_config`` already works on a copy for the same reason; this
        # is the same rule applied to the header policy.
        #
        # The copy is the exception, not the rule: both policy functions return
        # the very object they were given when nothing is dropped, which is the
        # default ``compat`` answer for a header set with no hop-by-hop field
        # in it, so identity answers "did anything change?" without a second
        # decision about which names the policy removes. Copying unconditionally
        # paid a full PreparedRequest copy -- headers included -- on every
        # request.
        if self.header_policy == "profile":
            # The allowed set is per request: impersonate= may be a per-call
            # override, and a hand-built PreparedRequest carries nothing.
            headers = self._apply_profile_policy(
                request.headers, self._request_profile(request, options))
        else:
            headers = self._apply_header_policy(request.headers)
        if headers is not request.headers:
            effective = request.copy()
            effective.headers = headers
            request = effective
        retry = options.get("retry") or self.retry
        attempt = 0
        proxy_attempt = 0
        while True:
            attempt += 1
            try:
                response = self._send_once(request, options)
            except ResponseTooLarge:
                raise
            except RequestException as error:
                # A configured retry policy used to re-send anything that
                # failed, including a body that had already been consumed from
                # the caller's one-shot iterator. Measured: a two-chunk upload
                # retried after a -130 reached the origin as the single
                # fragment ``PART2``. A body that cannot be produced again is
                # not replayable, whatever the method or the policy.
                if attempt <= retry.count and _body_can_be_resent(request):
                    time.sleep(retry.sleep_for(attempt))
                    continue
                # A pool endpoint that is briefly unreachable is the common case
                # behind ERR_PROXY_CONNECTION_FAILED / ERR_TUNNEL_CONNECTION_FAILED,
                # and those never reached the origin, so one retry costs nothing
                # but a second connection attempt.
                if (retry.count == 0
                        and proxy_attempt < DEFAULT_PROXY_RETRY_COUNT
                        and _is_retriable_proxy_failure(error)
                        and _request_is_replayable(request)):
                    proxy_attempt += 1
                    continue
                raise
            if self._should_retry_status(retry, response.status_code, request,
                                         attempt):
                response.close()
                time.sleep(retry.sleep_for(attempt))
                continue
            break
        return self._finish_response(response, request, options)

    def _send_once(self, prepared, options):
        """Sends one prepared request on the engine its binding selects.

        The engine is held through :meth:`_lease` for the whole call, so the
        in-flight count describes what is really running and an eviction cannot
        look free while a request is using the slot.

        Args:
            prepared: The prepared request.
            options: The resolved call options.

        Returns:
            The assembled :class:`Response`.
        """
        discard = options.get("discard_cookies")
        discard = self.discard_cookies if discard is None else discard
        check_discard_cache_mode(discard, options.get("cache_mode"))
        check_discard_explicit_cookies(discard, prepared)
        lease = self._lease(prepared.url, options.get("impersonate"),
                            options.get("proxy"), options.get("proxies"),
                            options.get("verify"), options.get("http_version"))
        with lease:
            return self._send_on_slot(lease, prepared, options, discard)

    def _send_on_slot(self, lease, prepared, options, discard):
        """Performs the transfer on the pinned slot, rebuilding its store if needed.

        Args:
            lease: The pinned :class:`_SlotLease`.
            prepared: The prepared request.
            options: The resolved call options.
            discard: Whether cookies must be neither sent nor recorded.

        Returns:
            The assembled :class:`Response`.
        """
        execution = _RequestExecution(self, lease, prepared, options, discard)
        try:
            execution.prepare()
            execution.begin()
            return self._transfer_on_slot(execution)
        finally:
            # Before the throwaway engine is retired: a per-request cookie
            # belongs to this request, and the store it landed in is this one.
            execution.retire()

    def _transfer_on_slot(self, execution):
        """Performs the transfer. Split out so the slot can be retired on every exit.

        Args:
            execution: The :class:`_RequestExecution` that owns the resolved
                slot, request and cookie bookkeeping.

        Returns:
            The assembled :class:`Response`.
        """
        slot = execution.slot
        prepared = execution.prepared
        options = execution.options
        limit = execution.limit
        stream = execution.stream
        follow = execution.follow
        lease = execution.lease
        native = None
        body = None
        try:
            native = execution.native_request()
            if prepared.stream_body:
                native.start()
                for chunk in _multipart.iter_body(prepared.body):
                    native.upload_write(chunk, False)
                native.upload_finish()
                head = native.await_response() if follow else None
            elif follow:
                if stream or limit is not None:
                    # A body the caller reads incrementally, or one that must be
                    # capped, needs the stream to outlive this frame.
                    head = native.start_stream()
                else:
                    # One detached section for headers and body: the second
                    # Python->native call and its park are what this removes.
                    head, body = native.start_and_read()
            else:
                native.start()
                head = None
            if follow:
                status_code, raw_headers = head.status_code, head.headers
            else:
                hop, head = native.wait_manual(_split_timeout(options.get("timeout")))
                if hop is None and head is None:
                    _cancel_quietly(native)
                    raise Timeout("request timed out")
                if hop is not None:
                    # Chromium holds the hop open waiting for `follow_redirect`;
                    # the caller asked not to follow, so the 3xx is the response.
                    _cancel_quietly(native)
                    return execution.finalize(
                        execution.new_response(), hop[0], hop[1], [], body=b"")
                status_code, raw_headers = (head if isinstance(head, tuple)
                                            else (head.status_code, head.headers))
        except BaseException as error:
            # A failure here leaves a live Core request behind. Only
            # ``RuntimeError`` was caught, so an ``OSError`` from the caller's
            # body iterator -- or anything else raised mid-upload -- escaped
            # with the URLRequest still registered. Measured over ten failed
            # chunked uploads: client descriptors grew 5 -> 23 and the server
            # held six connections that never closed. Cancel first, then
            # re-raise unchanged; the original exception is the one that
            # explains what went wrong.
            if native is not None:
                _cancel_quietly(native)
            # Only a bare RuntimeError is a Core error string. UnsupportedFeature
            # derives from NotImplementedError, which is a RuntimeError, so a
            # facade-raised UnsupportedFeature used to be fed back through
            # map_native_error and re-classified by its own wording -- measured:
            # the max_redirects and timeout=(connect, read) refusals came out as
            # Timeout because their messages contain the word.
            if isinstance(error, RuntimeError) and not isinstance(error, RequestException):
                raise map_native_error(error, request=prepared)
            raise
        reader = None
        try:
            hops = native.take_redirects()
            response = execution.new_response()
            if stream:
                reader = _SyncBodyReader(native, limit, lease)
                execution.transfer_stream()
                response._body_reader = reader
            else:
                try:
                    if limit is None:
                        # `start_and_read` already drained it; `body` stays None on the
                        # streaming and capped paths, which do not reach this branch.
                        response.content = body if body is not None else native.read_body()
                        native.detach_callback()
                    else:
                        response.content = b"".join(_SyncBodyReader(native, limit))
                except RuntimeError as error:
                    native.detach_callback()
                    raise map_native_error(error, request=prepared)
            callback = options.get("content_callback")
            if callback is not None and not stream:
                callback(response.content)
            # `head` is the Core's own response object; it carries the protocol the
            # connection actually used. It is None only on the paths that never got
            # a header block, where _finalize falls back to the status line.
            negotiated = getattr(head, "http_version", None) if head is not None else None
            fields = getattr(head, "header_fields", None) if head is not None else None
            reason = getattr(head, "reason_phrase", None) if head is not None else None
            return execution.finalize(
                response, status_code, raw_headers, hops,
                http_version=negotiated, header_fields=fields,
                reason_phrase=reason, ech_status=ech_of(head))
        except BaseException:
            # A traceback can keep an unreturned response alive indefinitely.
            if reader is not None:
                reader.release()
            elif stream or body is None:
                _cancel_quietly(native)
            raise

    # -- verbs --------------------------------------------------------------
    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def options(self, url, **kwargs):
        return self.request("OPTIONS", url, **kwargs)

    def head(self, url, **kwargs):
        kwargs.setdefault("allow_redirects", False)
        return self.request("HEAD", url, **kwargs)

    def post(self, url, data=None, json=None, **kwargs):
        return self.request("POST", url, data=data, json=json, **kwargs)

    def put(self, url, data=None, **kwargs):
        return self.request("PUT", url, data=data, **kwargs)

    def patch(self, url, data=None, **kwargs):
        return self.request("PATCH", url, data=data, **kwargs)

    def delete(self, url, **kwargs):
        return self.request("DELETE", url, **kwargs)

    def trace(self, url, **kwargs):
        return self.request("TRACE", url, **kwargs)

    def query(self, url, **kwargs):
        return self.request("QUERY", url, **kwargs)

    def resolve_redirects(self, response, request, stream=False, timeout=None,
                          verify=True, cert=None, proxies=None, yield_requests=False,
                          **kwargs):
        """Yields each response in a redirect chain, as requests does.

        The hops are driven by Chromium, not by this generator: the request is
        held in the Core's manual redirect mode, and each step asks the Core
        for the redirect it computed (``new_url``, ``new_method``, referrer
        policy, the previous hop's cookies, dropped credentials) and then
        releases it with ``follow_redirect``. Nothing here decides what the next
        URL or method is, which is what keeps this method a thin wrapper instead
        of a second redirect implementation.

        The Core caps the chain at ``CHROMIUM_MAX_REDIRECTS``; a longer chain
        surfaces as :class:`TooManyRedirects` from the Core itself.

        Args:
            response: The redirect response to continue from.
            request: The ``PreparedRequest`` that produced *response*.
            stream: Passed through to each hop's ``send``.
            timeout: Passed through to each hop's ``send``.
            verify: Passed through to each hop's ``send``.
            cert: Accepted for requests parity; the Core owns TLS.
            proxies: Passed through to each hop's ``send``.
            yield_requests: Yield ``PreparedRequest`` hops instead of responses.

        Yields:
            Each :class:`Response` in the chain, or each ``PreparedRequest`` when
            ``yield_requests`` is true.

        Raises:
            TooManyRedirects: The chain exceeded Chromium's ceiling.
        """
        url = response.url
        slot = self._slot(url, kwargs.get("impersonate"),
                          kwargs.get("proxy"), proxies, verify,
                          kwargs.get("http_version"))
        # Manual mode: Chromium computes each hop and hands it to us, then waits
        # for `follow_redirect` before issuing it. That is the only path where
        # the binding can observe a hop without deciding what it is: `new_url`,
        # the method, the referrer policy and the cookie snapshot all come from
        # RedirectInfo, not from urljoin() and a copy of requests' rules.
        native = self._native_request(slot, request, timeout or self.timeout,
                                      False, kwargs.get("cache_mode"),
                                      kwargs.get("priority"))
        deadline = _split_timeout(timeout or self.timeout)
        try:
            native.start()
            while True:
                hop, head = native.wait_manual(deadline)
                if hop is not None:
                    status_code, raw_headers, url, _new_method, hop_fields = hop
                    if yield_requests:
                        following = _redirect_request(
                            request, status_code, _new_method, url)
                        request = following
                        yield following
                    else:
                        # A redirect hop carries no body of its own: Chromium
                        # has the 3xx headers and nothing else to read here.
                        hop_response = self._finalize(
                            self._new_response(), request, status_code,
                            raw_headers, [], _now(), slot, False, body=b"")
                        hop_response.url = url
                        yield hop_response
                    native.follow_redirect()
                    continue
                if head is not None:
                    if yield_requests:
                        # The chain is exhausted; requests' spelling yields one
                        # PreparedRequest per hop and stops before the final
                        # response, which the caller already holds.
                        return
                    status_code, raw_headers = (head if isinstance(head, tuple)
                                                else (head.status_code, head.headers))
                    body = b"" if stream else native.read_body()
                    # `head` is the Core's own response object, so it carries the
                    # parsed fields and the reason just like the non-streaming
                    # path does. Dropping them here sent this route back through
                    # the status-line parser for no reason.
                    final = self._finalize(
                        self._new_response(), request, status_code,
                        raw_headers, [], _now(), slot, False, body=body,
                        http_version=getattr(head, "http_version", None),
                        header_fields=getattr(head, "header_fields", None),
                        reason_phrase=getattr(head, "reason_phrase", None),
                        ech_status=ech_of(head))
                    final.url = url
                    yield final
                    return
                raise Timeout("request timed out")
        finally:
            _cancel_quietly(native)

    def _stream_context(self, method, url, **kwargs):
        """Backs ``session.stream("GET", url)``, curl_cffi's streaming helper."""
        kwargs["stream"] = True
        return _StreamContext(self.request(method, url, **kwargs))

    def websocket(self, url, origin="", headers=None, timeout=None, proxy=None,
                  proxies=None, impersonate=None, protocols=None, verify=None,
                  max_send_queue_bytes=None, close_timeout=None):
        """Opens a WebSocket and waits for the handshake to complete.

        Waiting matters: the Core rejects `close()` and `send()` before the
        socket is open, so returning early would hand back an object that cannot
        be used yet.

        Args:
            max_send_queue_bytes: Cap on bytes queued for sending but not yet
                written. `None` leaves it unbounded, which is what this library
                did before ABI 18. Chromium appends every frame sent while a
                write is in flight with no ceiling, so an endpoint that stops
                reading makes `send()` grow the process without limit: measured,
                8000 x 256 KiB queued 2 GiB of resident memory and every
                `send()` returned normally. With a bound, the frame that would
                cross it raises `WebSocketBackpressure` and is not queued; the
                socket stays open and the caller retries once the queue drains.
            close_timeout: Seconds to wait for the peer to answer the closing
                handshake before the connection is torn down. `None` keeps
                Chromium own 60 s. `close()` returns immediately either way --
                this is how long the TCP connection survives after it.
        """
        from .websockets import WebSocket
        try:
            socket, deadline = self._open_websocket(
                url, origin, headers, timeout, proxy, proxies, impersonate,
                protocols, verify, max_send_queue_bytes=max_send_queue_bytes,
                close_timeout=close_timeout)
            socket.connect()
        except RequestException:
            raise
        except RuntimeError as error:
            raise map_native_error(error)
        return WebSocket(socket, await_open=True, timeout=deadline)

    ws_connect = websocket

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()


class _StreamContext(object):
    def __init__(self, response):
        self._response = response

    def __enter__(self):
        return self._response

    def __exit__(self, *_exc):
        self._response.close()


class AsyncSession(BaseSession):
    """Asyncio session.

    No worker thread or thread pool is involved: the Core wakes the running loop
    directly and each wakeup drains a batch of events, so thousands of in-flight
    requests cost one Future and one small state object each.

    It shares everything :class:`BaseSession` owns -- the transport binding, the
    engine cache, the cookie lock and ``stats`` -- so the two sessions differ only
    in how a response is awaited, never in what the wire looks like.  A request
    sent through either one lands on the same engine for the same binding, which
    is why mixing them against one endpoint is safe.

    ``max_clients`` bounds how many requests are in flight at once.  Leaving it
    unset is fine for a few thousand; setting it is how a caller keeps a burst
    from opening more sockets than the far end tolerates.  It is not a
    connection limit: one HTTP/2 engine multiplexes every request it is given
    over a single connection, so ``max_clients`` is backpressure for the far end
    while the engine is where the sockets actually live.

    ``max_active_streams`` is a separate, opt-in budget for streaming bodies.
    A stream gives its ``max_clients`` slot back as soon as the response head
    arrives, but its body can still hold a Python buffer, a Rust buffer and an
    engine lease.  A permit from this budget is held until the body reaches EOF
    or is closed/cancelled, so ``max_clients=32`` cannot silently allow hundreds
    of unread bodies.  It is per session; if several sessions share an engine
    pool, a process-wide limit needs a shared limiter.
    """

    def __init__(self, impersonate=None, proxy=None, proxies=None, proxy_auth=None,
                 verify=True, timeout=None, headers=None, cookies=None, params=None,
                 auth=None, cert=None, stream=False, hooks=None,
                 trust_env=True,
                 allow_redirects=True, max_response_bytes=None,
                 strip_authorization=False, take_body_buffers=False,
                 base_url=None,
                 http_version=None, extra_fp=None,
                 default_headers=True, default_encoding="utf-8",
                 discard_cookies=False, raise_for_status=False, retry=0, cache=True,
                 user_agent=None, accept_language=None,
                 max_engines=DEFAULT_MAX_ENGINES,
                 response_class=None, max_clients=None,
                 # Everything below was appended AFTER max_clients on purpose:
                 # this constructor has no keyword-only marker, so a parameter
                 # inserted before an existing one silently changes what an
                 # existing positional call means. Measured: with these eleven
                 # placed before max_clients, AsyncSession(*([None]*37 + [8]))
                 # -- a working call -- started binding 8 to host_mapping and
                 # raised "host_mapping accepts a rule string ... not 8".
                 host_mapping=None, dns_nameservers=None,
                 doh_template=None, dns_secure_mode=None,
                 dns_rotate=False, hsts_bypass=None,
                 proxy_chain=None, platform=None, max_sockets_per_group=0,
                 header_policy=None, header_allow=None,
                 max_active_streams=None, cache_max_bytes=None):
        if max_clients is not None and (
                not isinstance(max_clients, int)
                or isinstance(max_clients, bool) or max_clients < 0):
            raise ValueError(
                "max_clients must be a non-negative integer or None")
        if max_active_streams is not None:
            if (not isinstance(max_active_streams, int)
                    or isinstance(max_active_streams, bool)
                    or max_active_streams < 1):
                raise ValueError("max_active_streams must be a positive integer "
                                 "or None")
        BaseSession.__init__(
            self, impersonate=impersonate, proxy=proxy, proxies=proxies,
            proxy_auth=proxy_auth, verify=verify, timeout=timeout, headers=headers,
            cookies=cookies, params=params, auth=auth, cert=cert, stream=stream,
            hooks=hooks, trust_env=trust_env,
            allow_redirects=allow_redirects, max_response_bytes=max_response_bytes,
            base_url=base_url, http_version=http_version, extra_fp=extra_fp,
            default_headers=default_headers, default_encoding=default_encoding,
            discard_cookies=discard_cookies, raise_for_status=raise_for_status,
            retry=retry, cache=cache, user_agent=user_agent,
            accept_language=accept_language,
            max_engines=max_engines, response_class=response_class,
            host_mapping=host_mapping, dns_nameservers=dns_nameservers,
            doh_template=doh_template, dns_secure_mode=dns_secure_mode,
            dns_rotate=dns_rotate, hsts_bypass=hsts_bypass,
            proxy_chain=proxy_chain, platform=platform,
            max_sockets_per_group=max_sockets_per_group,
            header_policy=header_policy,
            header_allow=header_allow,
            strip_authorization=strip_authorization,
            take_body_buffers=take_body_buffers,
            cache_max_bytes=cache_max_bytes,
        )
        # Admission budgets determine the lifetime contract of their gates.
        # Keep the public values read-only so a later assignment cannot make
        # the displayed limit diverge from the already-created gate.
        self._max_clients = max_clients
        self._gate = None
        self._max_active_streams = max_active_streams
        self._stream_gate = None
        self._gate_lock = threading.Lock()

    @property
    def max_clients(self):
        """Configured request admission ceiling (0 or None is unbounded)."""
        return self._max_clients

    @property
    def max_active_streams(self):
        """Configured body-lifetime stream ceiling, or None if unbounded."""
        return self._max_active_streams

    def _init_gate(self, name, limit):
        with self._gate_lock:
            gate = getattr(self, name)
            if gate is None:
                gate = _SessionGate(limit)
                setattr(self, name, gate)
            return gate

    async def request(self, method, url, params=None, data=None, headers=None,
                      cookies=None, files=None, auth=None, timeout=None,
                      allow_redirects=None, proxies=None, hooks=None, stream=None,
                      verify=None, cert=None, json=None, content=None,
                      impersonate=None, proxy=None, http_version=None,
                      max_response_bytes=None,
                      default_encoding=None,
                      discard_cookies=None, retry=None, cache_mode=None, priority=None,
                      extra_fp=None,
                      content_callback=None, raise_for_status=None,
                      request_context=None):
        request, options = self._prepare_call(locals())
        prepared = self.prepare_request(request)
        # See Session.request: the marker avoids a second defaults merge in the
        # common request() -> send() path and is consumed by send().
        prepared._session_defaults_resolved = True
        return await self.send(prepared, **options)

    async def send(self, request, **options):
        """Sends a ``PreparedRequest``, as ``requests.Session.send`` does.

        ``_with_session_defaults`` is applied first, exactly as the
        synchronous path does. Without it every session default was dead on
        this entry point: ``AsyncSession(timeout=0.05).send(prep)`` returned after
        1.01s with no timeout, and
        ``AsyncSession(max_response_bytes=1024).send(prep)`` returned a 5000-byte
        body. Both raise on the synchronous twin.
        """
        self._ensure_open()
        if not isinstance(request, PreparedRequest):
            raise ValueError("You can only send PreparedRequests")
        if getattr(request, "_session_defaults_resolved", False):
            # request() already resolved these values; consume the one-shot
            # marker so a later direct send() cannot bypass session defaults.
            request._session_defaults_resolved = False
        else:
            options = self._with_session_defaults(options, request)
        adapter = self.get_adapter(request.url)
        if not self._uses_core_adapter(adapter):
            response = self._send_through_adapter(request, options)
            response = self._as_async_response(response)
            return self._finish_response(response, request, options)
        self._validate_send_options(options)
        self._check_header_policy(request.headers)
        # Apply the policy to a COPY -- but only when the policy removes
        # something. ``send()`` takes a PreparedRequest the caller owns and
        # may reuse, and assigning the filtered set back onto it rewrote that
        # object: measured, a caller who prepared once and sent twice lost X-Sig
        # from their own request after the first send, and the second send went
        # out without it. ``requests`` never mutates a request it sends.
        # ``_discard_config`` already works on a copy for the same reason; this
        # is the same rule applied to the header policy.
        #
        # The copy is the exception, not the rule: both policy functions return
        # the very object they were given when nothing is dropped, which is the
        # default ``compat`` answer for a header set with no hop-by-hop field
        # in it, so identity answers "did anything change?" without a second
        # decision about which names the policy removes. Copying unconditionally
        # paid a full PreparedRequest copy -- headers included -- on every
        # request.
        if self.header_policy == "profile":
            # The allowed set is per request: impersonate= may be a per-call
            # override, and a hand-built PreparedRequest carries nothing.
            headers = self._apply_profile_policy(
                request.headers, self._request_profile(request, options))
        else:
            headers = self._apply_header_policy(request.headers)
        if headers is not request.headers:
            effective = request.copy()
            effective.headers = headers
            request = effective
        retry = options.get("retry") or self.retry
        attempt = 0
        proxy_attempt = 0
        while True:
            attempt += 1
            try:
                response = await self._send_once(request, options)
            except ResponseTooLarge:
                raise
            except RequestException as error:
                # Same guard as the synchronous path: a consumed one-shot body
                # cannot be produced again, so re-sending sends a fragment.
                if attempt <= retry.count and _body_can_be_resent(request):
                    await asyncio.sleep(retry.sleep_for(attempt))
                    continue
                if (retry.count == 0
                        and proxy_attempt < DEFAULT_PROXY_RETRY_COUNT
                        and _is_retriable_proxy_failure(error)
                        and _request_is_replayable(request)):
                    proxy_attempt += 1
                    continue
                raise
            if self._should_retry_status(retry, response.status_code, request, attempt):
                await response.aclose()
                await asyncio.sleep(retry.sleep_for(attempt))
                continue
            break
        return self._finish_response(response, request, options)

    async def _send_once(self, prepared, options):
        """Sends one prepared request, bounded by ``max_clients`` when set.

        The client gate bounds requests, and the lease pins the engine.  They are
        different limits on purpose: ``max_clients`` is how many requests may be
        in flight at once, while the engine is where their sockets and HTTP/2
        streams actually live.  A single HTTP/2 engine multiplexes many of them
        over one connection, so the gate is a backpressure knob for the far end,
        not a connection count.

        Args:
            prepared: The prepared request.
            options: The resolved call options.

        Returns:
            The assembled :class:`AsyncResponse`.
        """
        loop = _running_loop()
        stream = bool(options.get("stream"))
        stream_permit = None
        gate = None
        gate_acquired = False
        try:
            # Take the body-lifetime budget before the header gate.  A stream
            # that is waiting for its response head is already an active stream:
            # it holds a lease and a Core request, and it will release the
            # header gate as soon as the head arrives.
            if stream and self.max_active_streams:
                stream_gate = self._stream_gate or self._init_gate(
                    "_stream_gate", self.max_active_streams)
                await stream_gate.acquire(loop)
                stream_permit = _StreamPermit(stream_gate)
            if self.max_clients:
                gate = self._gate or self._init_gate("_gate", self.max_clients)
                await gate.acquire(loop)
                gate_acquired = True
            lease = self._lease(prepared.url, options.get("impersonate"),
                                options.get("proxy"), options.get("proxies"),
                                options.get("verify"), options.get("http_version"))
            with lease:
                return await self._perform(lease, prepared, options, loop,
                                           stream_permit=stream_permit)
        finally:
            if gate_acquired:
                gate.release()
            # If the response was streamed, _perform transferred the permit to
            # its body reader.  Every earlier exit path releases it here.
            if stream_permit is not None and not stream_permit.transferred:
                stream_permit.release()

    async def _perform(self, lease, prepared, options, loop, stream_permit=None):
        """Performs the transfer on the pinned slot.

        Args:
            lease: The pinned :class:`_SlotLease`.
            prepared: The prepared request.
            options: The resolved call options.
            loop: The running event loop.

        Returns:
            The assembled :class:`AsyncResponse`.
        """
        discard = options.get("discard_cookies")
        discard = self.discard_cookies if discard is None else discard
        check_discard_cache_mode(discard, options.get("cache_mode"))
        check_discard_explicit_cookies(discard, prepared)
        # ``_discard_config`` returns the request to send as well as the config:
        # it drops the caller's Cookie header from a COPY, because the caller
        # owns the PreparedRequest and may send it again.
        execution = _RequestExecution(self, lease, prepared, options, discard)
        try:
            if discard:
                config, prepared = self._discard_config(lease.slot, prepared)
                # The build posts to the Core's network thread and waits there
                # (mn_engine_create -> Engine::Start, core/source/engine.cc:517-538),
                # 3.4 ms measured. Inline that is 3.4 ms of loop stall per discard
                # request; in an executor it is 3.4 ms of a worker thread.
                slot = await loop.run_in_executor(
                    None, self._throwaway_slot, config)
                execution.adopt(slot, prepared)
            elif getattr(prepared, "_cookie_additions", None):
                # A request-scoped ``cookies=`` mapping builds a throwaway engine
                # too, for the same reason ``discard_cookies`` does (one store cannot
                # be shared by two requests that borrow the same cookie name), and
                # it pays the same build. Inline that build is loop stall for
                # every task on the loop, not only for this one: measured with 32
                # concurrent requests to a loopback server, ticker max stall --
                # plain 9.9 ms, ``discard_cookies`` 25.1 ms, ``cookies=`` 212.3 ms.
                # Same executor, same one build, and the slot is adopted exactly
                # as the discard arm adopts its own so the reference is retired
                # once by ``_RequestExecution.retire``.
                #
                # The condition repeats the branch ``_resolve_cookies`` takes, on
                # purpose: this driver has to know whether the resolution it is
                # about to perform blocks, and that is what decides the thread.
                slot = await loop.run_in_executor(
                    None, self._request_scoped_slot, lease.slot, prepared)
                execution.adopt(slot, prepared)
            else:
                execution.prepare()
            execution.begin()
            return await self._perform_on_slot(
                execution, loop, stream_permit=stream_permit)
        finally:
            execution.retire()

    async def _perform_on_slot(self, execution, loop, stream_permit=None):
        """Performs the transfer on the execution's pinned slot.

        Args:
            execution: The :class:`_RequestExecution` that owns the resolved
                slot, request and cookie bookkeeping.
            loop: The running event loop.
            stream_permit: The body-lifetime permit, when this is a stream.

        Returns:
            The assembled :class:`AsyncResponse`.
        """
        slot = execution.slot
        prepared = execution.prepared
        options = execution.options
        lease = execution.lease
        stream = execution.stream
        limit = execution.limit
        timeout = _split_timeout(options.get("timeout"))
        follow = execution.follow
        native = execution.native_request()
        batch = (not stream and not prepared.stream_body and not _WAKEUP_BATCH_DISABLED
                 and slot.use_wakeup_batch(loop, _batch_drain))
        state = _AsyncState(native, loop, stream, limit, timeout, follow)
        try:
            if prepared.stream_body:
                # Streaming uploads own their wake path (the body feed loop), so
                # they keep per-request wakeups.
                native.attach_async(loop, state.notify, False)
                native.start()
                await self._feed_upload(native, prepared.body)
            else:
                # A streaming response throttles inside notify() when its buffer
                # hits the ceiling; a batch would consume the token while the
                # reader is paused and no further Core event would arrive, which
                # deadlocks the reader. Measured: with batching on, the async
                # streaming-body test never completes. So a stream keeps the
                # per-request wakeup.
                native.start_async(loop, state.notify, batch)
        except BaseException as error:
            # Only ``RuntimeError`` was caught here, so an ``OSError`` from the
            # caller's async body iterator -- and ``CancelledError``, which is
            # a BaseException -- escaped with the Core request still running.
            # ``state.finish(cancel=True)`` cancels it and detaches the
            # callback; the exception is then re-raised unchanged.
            state.finish(cancel=True)
            # Same guard as the synchronous path: a facade-raised
            # UnsupportedFeature is a RuntimeError by inheritance, not a Core
            # error string, and must keep its own class.
            if isinstance(error, RuntimeError) and not isinstance(error, RequestException):
                raise map_native_error(error, request=prepared)
            raise
        reader = None
        try:
            if stream:
                await self._await_headers(state)
            else:
                await state.future
            response = execution.new_response(async_mode=True)
            if stream:
                reader = _AsyncBodyReader(state, limit, lease, stream_permit=stream_permit)
                execution.transfer_stream()
                if stream_permit is not None:
                    stream_permit.transfer()
                response._async_body_reader = reader
            else:
                response.content = b"".join(state.body) if state.body is not None else b""
                # The joined bytes now own the response body; release all per-chunk
                # objects before callbacks run or the response is returned.
                if state.body is not None:
                    state.body.clear()
                state.finish()
                callback = options.get("content_callback")
                if callback is not None:
                    callback(response.content)
            return execution.finalize(
                response, state.status, state.raw_headers, state.hops,
                http_version=state.http_version, header_fields=state.header_fields,
                reason_phrase=state.reason_phrase, ech_status=state.ech_status)
        except BaseException:
            if reader is None:
                state.finish(cancel=True)
            else:
                reader.release_without_loop(cancel=True)
            raise

    @staticmethod
    async def _await_headers(state):
        """Waits for the response head, for a streaming request.

        A body-size violation must not be raised here. The caller asked for a
        stream, so the contract is that ``max_response_bytes`` fails while the
        body is being consumed -- the same place the synchronous path fails.
        The limit is detected in :meth:`_AsyncState._on_body`, which runs on
        the event loop between wakeups, so a small response can trip it before
        the response event is even seen. Re-raising it here turned a lazy
        stream into an eager failure at ``get()``, which is what made
        ``test_streaming_and_response_limit`` fail: the test then never got a
        response to iterate.
        """
        while not state.status:
            if state.error is not None and not state.error_is_lazy():
                raise state.error
            if state.done:
                break
            await state.wait()
        if state.error is not None and not state.error_is_lazy():
            raise state.error

    @staticmethod
    async def _feed_upload(native, body):
        if hasattr(body, "__aiter__"):
            async for chunk in body:
                native.upload_write(_multipart._bytes(chunk), False)
        else:
            for chunk in _multipart.iter_body(body):
                native.upload_write(chunk, False)
                await asyncio.sleep(0)
        native.upload_finish()

    # -- verbs --------------------------------------------------------------
    async def get(self, url, **kwargs):
        return await self.request("GET", url, **kwargs)

    async def options(self, url, **kwargs):
        return await self.request("OPTIONS", url, **kwargs)

    async def head(self, url, **kwargs):
        kwargs.setdefault("allow_redirects", False)
        return await self.request("HEAD", url, **kwargs)

    async def post(self, url, data=None, json=None, **kwargs):
        return await self.request("POST", url, data=data, json=json, **kwargs)

    async def put(self, url, data=None, **kwargs):
        return await self.request("PUT", url, data=data, **kwargs)

    async def patch(self, url, data=None, **kwargs):
        return await self.request("PATCH", url, data=data, **kwargs)

    async def delete(self, url, **kwargs):
        return await self.request("DELETE", url, **kwargs)

    async def trace(self, url, **kwargs):
        return await self.request("TRACE", url, **kwargs)

    async def query(self, url, **kwargs):
        return await self.request("QUERY", url, **kwargs)

    def _stream_context(self, method, url, **kwargs):
        kwargs["stream"] = True
        return _AsyncStreamContext(self.request(method, url, **kwargs))

    def websocket(self, url, origin="", headers=None, timeout=None, proxy=None,
                  proxies=None, impersonate=None, protocols=None, verify=None,
                  max_queue_events=None, max_queue_bytes=None,
                  max_send_queue_bytes=None, close_timeout=None):
        """Returns a lazy connector that is both awaitable and async-with-able.

        Both spellings connect on first use::

            socket = await session.websocket(url)
            async with session.websocket(url) as socket:

        The engine is not created until that first await / ``__aenter__``.
        """
        from .websockets import (AsyncWebSocket, AsyncWebSocketConnector,
                                 MAX_QUEUED_EVENTS, MAX_QUEUED_BYTES)
        events = MAX_QUEUED_EVENTS if max_queue_events is None else max_queue_events
        bytes_ = MAX_QUEUED_BYTES if max_queue_bytes is None else max_queue_bytes

        async def _open():
            try:
                return await AsyncWebSocket._from_session(
                    self, url, origin, headers, timeout, proxy, proxies,
                    impersonate, protocols, verify, events, bytes_,
                    max_send_queue_bytes=max_send_queue_bytes,
                    close_timeout=close_timeout)
            except RequestException:
                raise
            except RuntimeError as error:
                raise map_native_error(error)

        return AsyncWebSocketConnector(_open)

    ws_connect = websocket

    async def upkeep(self):
        return 0

    async def aclose(self):
        self.close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        await self.aclose()


class _AsyncStreamContext(object):
    def __init__(self, awaitable):
        self._awaitable = awaitable
        self._response = None

    async def __aenter__(self):
        self._response = await self._awaitable
        return self._response

    async def __aexit__(self, *_exc):
        if self._response is not None:
            await self._response.aclose()


def _running_loop():
    if hasattr(asyncio, "get_running_loop"):
        return asyncio.get_running_loop()
    return asyncio.get_event_loop()


# Historical names kept as aliases so existing imports keep working.
Client = Session
AsyncClient = AsyncSession
