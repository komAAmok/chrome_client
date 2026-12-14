"""Chromium 158/Windows request-header plans (H1 wire order; shared by H2).

The browser emits a different header set for a document navigation, an image
subresource, a CORS fetch, a media element and a signed XHR.  The differences
are not cosmetic: ``Accept``, the three ``Sec-Fetch-*`` fields, ``Origin``,
``Range`` and the position of ``Referer`` all change, and the order of the
fields changes with the set.  A single navigation capture cannot describe any
of the other four.

This module carries the plans measured from real Chrome 158.0.8127.37 on
Windows; the source checkout used for the line references is the later
158.0.8127.108 tag.  The evidence is the raw request line plus headers from
``header_evidence/chrome158_windows_requests.jsonl``; the values below are the
ones that file recorded.  The plans are deliberately tables rather than a
reimplementation of Blink's hash table: the hash iteration order depends on the
complete set of keys that was inserted, including keys the final wire no longer
carries, and that set is not observable from a capture.  The measured order is.

The click plan is the ``/hotlink.pdf`` capture.  The ``form_navigation`` entry
is explicit-only: no form POST was captured in the 158 evidence, so it is not
used by automatic context inference and is not a Chrome golden.  It remains in
the table so a caller who explicitly asks for that context gets a deterministic
shape instead of the navigation set.

A plan is only used for a pinned Chrome 158 session.  Older profiles keep the
navigation set they already had; changing those without a capture from the same
release would replace one guess with another.

The same pair order is consumed by HTTP/2.  H2 adds its four pseudo-headers,
lower-cases the names, drops H1 transport fields and appends ``priority``; those
are net-layer steps (``CreateSpdyHeadersFromHttpRequest``), not a second plan.
"""


from .client_hints import CAPTURED_HEADERS


#: The order Chrome 158 used for a top-level document navigation.  The capture
#: carried these twelve fields after Host and Connection; the prefix is added
#: by net/http/http_network_transaction.cc and never belongs in extra headers.
#:
#: Derived, not re-typed: the unique source is the capture table, which
#: tools/audit-client-hints.py pins against the six h1 captures of each profile.
#: The two sequences were equal and nothing kept them so -- editing the table
#: alone would have left this plan describing an order no capture contains.
NAVIGATION_DOCUMENT_ORDER = tuple(
    name.lower() for name, _value in CAPTURED_HEADERS[158]
)

#: A navigation that came from a link on the same origin.  The measured
#: example is ``/hotlink.pdf`` in
#: ``header_evidence/chrome158_windows_requests.jsonl``: it keeps
#: ``Upgrade-Insecure-Requests``, has ``Sec-Fetch-Site: same-origin``, and has
#: no ``Sec-Fetch-User``.  The missing ``Sec-Fetch-User`` is what separates it
#: from a document navigation; the earlier comment that also claimed Upgrade
#: was absent was contradicted by the capture itself.
NAVIGATION_CLICK_ORDER = (
    "sec-ch-ua",
    "sec-ch-ua-mobile",
    "sec-ch-ua-platform",
    "upgrade-insecure-requests",
    "user-agent",
    "accept",
    "sec-fetch-site",
    "sec-fetch-mode",
    "sec-fetch-dest",
    "accept-encoding",
    "accept-language",
)

#: Image and favicon subresources.  The platform hint moved in front of the
#: User-Agent, and ``Upgrade-Insecure-Requests`` is gone.
IMAGE_ORDER = (
    "sec-ch-ua-platform",
    "user-agent",
    "sec-ch-ua",
    "sec-ch-ua-mobile",
    "accept",
    "sec-fetch-site",
    "sec-fetch-mode",
    "sec-fetch-dest",
    "referer",
    "accept-encoding",
    "accept-language",
)

#: A CORS ``fetch`` with no body.  Same field order as an image, different
#: values: ``Accept: */*``, ``Sec-Fetch-Mode: cors`` and ``Sec-Fetch-Dest: empty``.
FETCH_CORS_ORDER = (
    "sec-ch-ua-platform",
    "user-agent",
    "sec-ch-ua",
    "sec-ch-ua-mobile",
    "accept",
    "sec-fetch-site",
    "sec-fetch-mode",
    "sec-fetch-dest",
    "referer",
    "accept-encoding",
    "accept-language",
)

#: A CORS POST with a JSON body.  Chromium inserts ``Content-Length`` through
#: net's prefix block; ``Content-Type`` and ``Origin`` are extra headers and
#: sit at the measured positions.
FETCH_CORS_POST_ORDER = (
    "sec-ch-ua-platform",
    "user-agent",
    "sec-ch-ua",
    "content-type",
    "sec-ch-ua-mobile",
    "accept",
    "origin",
    "sec-fetch-site",
    "sec-fetch-mode",
    "sec-fetch-dest",
    "referer",
    "accept-encoding",
    "accept-language",
)

#: The three signature fields were set from JavaScript in the opposite order
#: and still went out in this order, which is why they are anchors in the plan
#: rather than a tail append.
SIGNED_FETCH_ORDER = (
    "sec-ch-ua-mobile",
    "sec-ch-ua-platform",
    "x-signature",
    "user-agent",
    "sec-ch-ua",
    "x-timestamp",
    "x-api-key",
    "accept",
    "sec-fetch-site",
    "sec-fetch-mode",
    "sec-fetch-dest",
    "referer",
    "accept-encoding",
    "accept-language",
)

#: A signed API recorded from OKLink's XHR.  It is the same CORS fetch as
#: ``SIGNED_FETCH_ORDER`` but the page's fourteen custom fields are anchors in
#: the browser's block, not a tail append: the order below is the raw H1 wire
#: order from ``header_evidence/oklink_h1_api_headers.txt``.  Choosing this
#: variant is automatic when any of the OKLink field names is present.
SIGNED_OKLINK_ORDER = (
    "x-id-group",
    "sec-ch-ua-platform",
    "x-sec-token",
    "sec-ch-ua",
    "sec-ch-ua-mobile",
    "ok-verify-sign",
    "x-site-info",
    "accept",
    "x-simulated-trading",
    "x-locale",
    "platform",
    "x-zkdex-env",
    "x-cdn",
    "x-utc",
    "ok-timestamp",
    "devid",
    "x-apikey",
    "user-agent",
    "ok-verify-token",
    "sec-fetch-site",
    "sec-fetch-mode",
    "sec-fetch-dest",
    "referer",
    "accept-encoding",
    "accept-language",
)

_OKLINK_ANCHORS = frozenset((
    "x-id-group", "x-sec-token", "ok-verify-sign", "x-site-info",
    "x-simulated-trading", "x-locale", "platform", "x-zkdex-env",
    "x-cdn", "x-utc", "ok-timestamp", "devid", "x-apikey",
    "ok-verify-token",
))

MEDIA_VIDEO_ORDER = (
    "sec-ch-ua-platform",
    "user-agent",
    "sec-ch-ua",
    "sec-ch-ua-mobile",
    "accept",
    "sec-fetch-site",
    "sec-fetch-mode",
    "sec-fetch-dest",
    "referer",
    "accept-encoding",
    "accept-language",
    "range",
)

MEDIA_AUDIO_ORDER = MEDIA_VIDEO_ORDER

#: A same-origin form navigation.  This is an explicit-only table: the 158
#: evidence contains no form POST, so the order is the navigation frame around
#: the body descriptor and is not claimed as a capture golden.  Automatic
#: inference still classifies ``data=`` POSTs as ``fetch_cors_post``; a caller
#: who wants this context must name it.
FORM_NAVIGATION_ORDER = (
    "sec-ch-ua",
    "sec-ch-ua-mobile",
    "sec-ch-ua-platform",
    "upgrade-insecure-requests",
    "user-agent",
    "accept",
    "content-type",
    "sec-fetch-site",
    "sec-fetch-mode",
    "sec-fetch-dest",
    "referer",
    "accept-encoding",
    "accept-language",
)

#: Contexts accepted by ``request_context=``.  The names are lower-case on
#: purpose: the public API compares them after ``str.lower()``.
CONTEXTS = (
    "navigation_document",
    "navigation_click",
    "image",
    "fetch_cors",
    "fetch_cors_post",
    "signed_fetch",
    "media_video",
    "media_audio",
    "form_navigation",
)

_ORDERS = {
    "navigation_document": NAVIGATION_DOCUMENT_ORDER,
    "navigation_click": NAVIGATION_CLICK_ORDER,
    "image": IMAGE_ORDER,
    "fetch_cors": FETCH_CORS_ORDER,
    "fetch_cors_post": FETCH_CORS_POST_ORDER,
    "signed_fetch": SIGNED_FETCH_ORDER,
    "media_video": MEDIA_VIDEO_ORDER,
    "media_audio": MEDIA_AUDIO_ORDER,
    "form_navigation": FORM_NAVIGATION_ORDER,
}

#: The exact ``Accept`` values Chrome 158 used.  These are not derived from the
#: navigation value by string replacement; the image list has different
#: members and the fetch value is the bare wildcard.
NAVIGATION_ACCEPT = (
    "text/html,application/xhtml+xml,application/xml;q=0.9,image/jxl,"
    "image/avif,image/webp,image/apng,*/*;q=0.8,"
    "application/signed-exchange;v=b3;q=0.7"
)
IMAGE_ACCEPT = (
    "image/jxl,image/avif,image/webp,image/apng,image/svg+xml,image/*,"
    "*/*;q=0.8"
)
FETCH_ACCEPT = "*/*"
#: A form navigation keeps the document ``Accept``: measured equal to
#: ``NAVIGATION_ACCEPT`` on Chrome 158, all 145 characters of it.  An
#: alias rather than a second literal, because two copies of one string is how
#: they stop being the same string.
FORM_ACCEPT = NAVIGATION_ACCEPT

_MEDIA_SUFFIXES = (
    ".webm", ".mp4", ".m4v", ".m4a", ".mp3", ".wav", ".ogg", ".ogv",
    ".oga", ".opus", ".flac", ".aac", ".mov",
)
#: The audio half of ``_MEDIA_SUFFIXES``: the eight suffixes that
#: decide between ``media_audio`` and ``media_video``.  One
#: tuple, because the same eight were written out at both infer_context
#: branches.
_AUDIO_SUFFIXES = (
    ".wav", ".mp3", ".m4a", ".ogg", ".oga", ".opus", ".flac", ".aac",
)
_IMAGE_SUFFIXES = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".jxl", ".svg",
    ".ico", ".bmp",
)
_DOCUMENT_SUFFIXES = (".pdf", ".xlsx", ".xls", ".docx", ".doc", ".pptx")


def normalize_context(value):
    """Maps a caller spelling onto one of :data:`CONTEXTS`.

    ``None`` is not an error here: it means "let the request entry point infer
    the context", which is the common case.  An unknown spelling raises
    ``ValueError`` rather than falling back, because a typo that silently
    selects a navigation is exactly the class of bug this module removes.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("request_context must be a string or None, not %r" % (value,))
    context = value.strip().lower().replace("-", "_")
    aliases = {
        "navigation": "navigation_document",
        "document": "navigation_document",
        "navigate": "navigation_document",
        "click": "navigation_click",
        "fetch": "fetch_cors",
        "fetch_post": "fetch_cors_post",
        "json": "fetch_cors_post",
        "signed": "signed_fetch",
        "signature": "signed_fetch",
        "video": "media_video",
        "audio": "media_audio",
        "media": "media_video",
        "form": "form_navigation",
    }
    context = aliases.get(context, context)
    if context not in CONTEXTS:
        raise ValueError(
            "request_context must be one of %s, not %r"
            % (", ".join(CONTEXTS), value))
    return context


def infer_context(method, url, request_context=None, json_body=False,
                  stream=False, headers=None):
    """Picks the measured context when the caller did not name one.

    A URL suffix is enough for the cases where the resource type is part of the
    URL (an image, a video, a PDF).  A JSON POST is identified by its body.
    Everything else is a document navigation: that is what a browser does when
    a person opens a URL, and it is the behaviour this facade had for
    ``Session.get()`` before the context split.
    """
    explicit = normalize_context(request_context)
    if explicit is not None:
        return explicit
    method = (method or "").upper()
    path = ""
    try:
        path = url.split("?", 1)[0].split("#", 1)[0].lower()
    except AttributeError:
        path = ""
    if hasattr(headers, "items"):
        header_items = tuple(headers.items())
    else:
        header_items = tuple(headers or ())
    has_referer = any(str(name).lower() == "referer"
                      for name, _value in header_items)
    if method in ("POST", "PUT", "PATCH") and json_body:
        return "fetch_cors_post"
    read_method = method in ("GET", "HEAD")
    if read_method and stream and path.endswith(_MEDIA_SUFFIXES):
        return "media_audio" if path.endswith(_AUDIO_SUFFIXES) else "media_video"
    if read_method and path.endswith(_IMAGE_SUFFIXES):
        return "image"
    if read_method and path.endswith(_MEDIA_SUFFIXES):
        return "media_audio" if path.endswith(_AUDIO_SUFFIXES) else "media_video"
    if read_method and path.endswith(_DOCUMENT_SUFFIXES):
        # The 158 evidence has both shapes: /sample.pdf is a top-level
        # navigation (no Referer, Sec-Fetch-User present), while /hotlink.pdf
        # is the same-origin click (Referer present, no Sec-Fetch-User).
        return "navigation_click" if has_referer else "navigation_document"
    lowered = {str(name).lower() for name, _value in header_items}
    accept = ""
    for name, value in header_items:
        if str(name).lower() == "accept":
            accept = str(value).lower()
            break
    if ({"x-signature", "x-api-key"} & lowered
            or {"x-id-group", "x-sec-token", "ok-verify-sign", "x-apikey",
                "ok-verify-token"} & lowered):
        return "signed_fetch"
    if method in ("POST", "PUT", "PATCH"):
        return "fetch_cors_post"
    if ("application/json" in accept or "/api/" in path
            or path.endswith(".json")):
        return "fetch_cors"
    return "navigation_document"


def major_of(profile):
    """Returns the major for a canonical ``chrome_<major>`` name, else None."""
    if not profile or not profile.startswith("chrome_"):
        return None
    digits = profile[len("chrome_"):]
    if not digits.isdigit():
        return None
    return int(digits)


def build_plan(profile, context, method, url, caller_headers=(),
               json_body=False, data_body=False, suppressed=(),
               accept_language=None, platform=None):
    """Builds the ordered pairs Chrome 158 would put in its extra-header block.

    Args:
        profile: A canonical ``chrome_<major>`` name.
        context: One of :data:`CONTEXTS`; already normalised by the caller.
        method: The HTTP method, used only to choose defaults for Origin.
        url: The absolute request URL, used for Origin.
        caller_headers: The caller's ``(name, value)`` pairs, already stripped
            of fields the Core owns.
        json_body: True when ``json=`` produced the body.
        data_body: True when a form-encoded body was produced.
        suppressed: Lower-cased names the caller explicitly deleted; a plan
            default must not put them back.

    Returns:
        A list of ``(name, value)`` pairs, or ``None`` when the profile is not
        Chrome 158.  The caller treats ``None`` as "keep the old navigation
        path", which is what every other release still uses.
    """
    if major_of(profile) != 158:
        return None
    context = normalize_context(context) or "navigation_document"
    order = _ORDERS[context]
    caller_names = [name.lower() for name, _value in caller_headers]
    if context == "signed_fetch" and any(
            name in _OKLINK_ANCHORS for name in caller_names):
        order = SIGNED_OKLINK_ORDER
    suppressed = {name.lower() for name in suppressed}

    # Values come from the same captured navigation table the rest of the
    # facade uses, so User-Agent, sec-ch-ua, sec-ch-ua-platform and
    # Accept-Language are resolved against the platform the engine presents in
    # one place rather than duplicated here.
    from .browser_headers import browser_headers
    base = {}
    for name, value in browser_headers(profile, accept_language, platform):
        base[name.lower()] = (name, value)
    # ``base`` already maps lower-case name -> (name, value).  Copying it
    # directly keeps that shape; rebuilding the pairs here used to wrap each
    # value a second time, and any field the context did not overwrite (the
    # form plan's Upgrade-Insecure-Requests was one) reached the wire as the
    # repr of a tuple.
    values = dict(base)

    def set_value(name, value):
        lower = name.lower()
        if lower in suppressed:
            return
        values[lower] = (name, value)

    def default(name, value):
        """Sets a measured default only when the caller did not supply one."""
        lower = name.lower()
        if lower in suppressed or lower in caller_names:
            return
        values[lower] = (name, value)

    # Caller values win, including a caller-supplied Accept or Sec-Fetch-*.
    for name, value in caller_headers:
        set_value(name, value)

    user_agent = base.get("user-agent", ("User-Agent", ""))[1]
    platform_hint = base.get("sec-ch-ua-platform",
                             ("sec-ch-ua-platform", '"Windows"'))[1]
    language = base.get("accept-language", ("Accept-Language", "zh-CN,zh;q=0.9"))[1]
    encoding = base.get("accept-encoding",
                        ("Accept-Encoding", "gzip, deflate, br, zstd"))[1]

    if "user-agent" not in caller_names:
        set_value("User-Agent", user_agent)
    if "sec-ch-ua-platform" not in caller_names:
        set_value("sec-ch-ua-platform", platform_hint)
    if "sec-ch-ua" not in caller_names and "sec-ch-ua" in base:
        set_value(base["sec-ch-ua"][0], base["sec-ch-ua"][1])
    if "sec-ch-ua-mobile" not in caller_names and "sec-ch-ua-mobile" in base:
        set_value(base["sec-ch-ua-mobile"][0], base["sec-ch-ua-mobile"][1])

    wants_referer = any(name == "referer" for name in caller_names)
    if context in ("navigation_document", "navigation_click", "form_navigation"):
        default("Accept", NAVIGATION_ACCEPT if context != "form_navigation"
                        else FORM_ACCEPT)
        if context == "navigation_document":
            default("Upgrade-Insecure-Requests", "1")
            default("Sec-Fetch-Site", "none")
            default("Sec-Fetch-User", "?1")
        else:
            default("Sec-Fetch-Site", "same-origin")
        default("Sec-Fetch-Mode", "navigate")
        default("Sec-Fetch-Dest", "document")
    elif context == "image":
        default("Accept", IMAGE_ACCEPT)
        default("Sec-Fetch-Site", "same-origin")
        default("Sec-Fetch-Mode", "no-cors")
        default("Sec-Fetch-Dest", "image")
    elif context in ("fetch_cors", "fetch_cors_post"):
        default("Accept", FETCH_ACCEPT)
        default("Sec-Fetch-Site", "same-origin")
        default("Sec-Fetch-Mode", "cors")
        default("Sec-Fetch-Dest", "empty")
    elif context == "signed_fetch":
        default("Accept", FETCH_ACCEPT)
        default("Sec-Fetch-Site", "same-origin")
        default("Sec-Fetch-Mode", "cors")
        default("Sec-Fetch-Dest", "empty")
    elif context in ("media_video", "media_audio"):
        default("Accept", FETCH_ACCEPT)
        default("Sec-Fetch-Site", "same-origin")
        default("Sec-Fetch-Mode", "no-cors")
        default("Sec-Fetch-Dest", "video" if context == "media_video" else "audio")
        if "accept-encoding" not in caller_names:
            set_value("Accept-Encoding", "identity")
        default("Range", "bytes=0-")

    if context == "fetch_cors_post":
        if "content-type" not in caller_names:
            if json_body:
                default("Content-Type", "application/json")
            elif data_body:
                default("Content-Type", "application/x-www-form-urlencoded")
        if "origin" not in caller_names:
            origin = _origin_of(url)
            if origin:
                default("Origin", origin)

    # A form navigation's body descriptor is part of the plan's own order, so
    # it has to be present before PreparedRequest.prepare_body runs.  Leaving
    # it to prepare_body appended it after Accept-Language, one slot away from
    # the position FORM_NAVIGATION_ORDER names.
    if context == "form_navigation" and data_body:
        if "content-type" not in caller_names:
            default("Content-Type", "application/x-www-form-urlencoded")

    if "accept-language" not in caller_names:
        default("Accept-Language", language)
    if "accept-encoding" not in caller_names and context not in (
            "media_video", "media_audio"):
        default("Accept-Encoding", encoding)

    # ``Referer`` is deliberately left at its measured slot.  The Core routes
    # it through URLRequest::SetReferrer, which strips it from extra headers and
    # re-adds it after them; the plan's slot is the order a caller inspecting
    # PreparedRequest.headers sees, not a promise about the final wire order.
    # The wire position is still correct for image/fetch when the caller sets
    # it, because Chromium appends it before Accept-Encoding/Accept-Language.

    # Referer is stripped from extra headers by URLRequest::SetReferrer and
    # re-added before the two fields below.  Keeping them in extra would put
    # Referer after them, which is the opposite of the capture.  Media is the
    # exception: Accept-Encoding must be identity there, so it stays and the
    # Core's Referer lands after it -- the field values still match, and the
    # alternative would send a compressed media request Chrome never sends.
    if wants_referer and context not in ("media_video", "media_audio"):
        values.pop("accept-encoding", None)
        values.pop("accept-language", None)

    pairs = []
    seen = set()
    for lower in order:
        item = values.get(lower)
        if item is not None and lower not in seen:
            pairs.append(item)
            seen.add(lower)

    # Any caller header the plan does not name is a custom field (an API key,
    # a trace id, a signature).  The 158 evidence has no unknown custom field,
    # so this slot is a conservative choice, not a captured anchor: put it after
    # Connection and before sec-ch-ua-platform, preserving the caller's order.
    # A real custom-header capture is still needed before claiming Chrome's
    # exact bucket position for every unknown name.  The three signature names
    # have explicit anchors above, so this branch only sees the remainder.
    unknown = []
    for name, value in caller_headers:
        lower = name.lower()
        if lower in seen or lower in suppressed:
            continue
        if lower in ("host", "connection", "content-length",
                     "transfer-encoding"):
            continue
        unknown.append((name, value))
        seen.add(lower)
    if unknown:
        # net's prefix block owns Pragma/Cache-Control and Authorization.  A
        # caller value for one of them has to stay in front of every extra
        # field, not in the custom-header slot below.
        prefix_names = ("cache-control", "pragma", "authorization")
        prefix = [item for item in unknown if item[0].lower() in prefix_names]
        unknown = [item for item in unknown if item[0].lower() not in prefix_names]
        pairs = prefix + pairs
        insert_at = 0
        for index, (name, _value) in enumerate(pairs):
            if name.lower() == "sec-ch-ua-platform":
                insert_at = index
                break
            if name.lower() == "user-agent" and "sec-ch-ua-platform" not in values:
                insert_at = index
                break
        pairs[insert_at:insert_at] = unknown

    return pairs


def _origin_of(url):
    """Returns the serialized origin for an absolute URL, or None.

    Origin serialization drops a default port: ``https://example.com:443`` is
    ``https://example.com``, and ``http://example.com:80`` is
    ``http://example.com``.  The previous string split kept the authority
    verbatim, so a caller that named the default port sent an Origin value
    Chrome never sends.  Non-default ports stay, because they are part of the
    origin.
    """
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
    except (TypeError, ValueError):
        return None
    scheme = (parts.scheme or "").lower()
    host = parts.hostname
    if not scheme or not host:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    if ":" in host:
        host = "[%s]" % host
    default_port = {"http": 80, "https": 443}.get(scheme)
    if port is not None and port != default_port:
        host = "%s:%d" % (host, port)
    return "%s://%s" % (scheme, host)
