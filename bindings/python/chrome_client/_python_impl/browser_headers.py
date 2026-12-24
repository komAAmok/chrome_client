"""The request header set Chrome sends, as a function of the profile.

``impersonate=`` used to change only the ``User-Agent`` version string, so a
``chrome_155`` session announced itself as Chrome 155 and then sent four headers
where real Chrome sends twelve.  Any detector comparing ``sec-ch-ua`` against
``User-Agent`` caught that immediately, and it was the largest remaining
fingerprint gap (``docs/NEXT_STEPS.md``).

This module closes it from the *evidence*: ``client_hints.CAPTURED_HEADERS`` is
generated from the six h1 captures each Chrome profile already carries, and this
file turns one entry into the ordered header list a request should carry.
Capture-derived Chromium families such as Edge are emitted by the Core from
their own compiled table; the binding deliberately returns no duplicate family
headers.

Two deliberate choices, both of which the evidence cannot settle on its own:

* **Windows is the default platform.**  The captures came from a Windows
  desktop, so a caller that names no platform gets them without a single
  substitution: that is the only choice which reproduces the evidence exactly.
  Naming another platform is an explicit claim, and then every field that
  describes the platform is rewritten to match it -- the ``User-Agent`` group
  and version, ``sec-ch-ua``, ``sec-ch-ua-platform`` and ``Accept-Language``.
  On Linux those four come from ``LINUX_IDENTITIES``, the same release's headful
  Linux capture; every other header is shared.  The Windows and macOS strings,
  and the platform ``"auto"`` resolves to, are read out of the Core rather than
  guessed from ``sys.platform``, so the facade and the Core cannot disagree
  about which platform a connection is claiming.
* **``Sec-Fetch-*`` describe a top-level navigation.**  Every capture is a
  navigation, because that is what a browser does when a person opens a URL, and
  ``session.get(url)`` is the same act.  A subresource fetch wants
  ``Sec-Fetch-Site: same-origin`` and no ``Sec-Fetch-User``; a caller doing that
  passes its own headers, which override these field by field.

``CAPTURED_HEADERS`` is the only source of the values: the field list, the values
and the release boundaries all come from it, so a constant here that restated
one of them would be a second copy waiting to disagree with the first.  The
boundary worth naming is ``Accept-Encoding``: it is ``gzip, deflate, br`` for
86..122 and gains ``zstd`` from 123 on, and the table -- not a constant in this
module -- is what answers where that line falls.

Nothing here runs when ``impersonate`` is ``None``: a session with no profile is
not claiming to be a browser, and injecting browser headers into it would make
every non-impersonating caller look like Chrome.
"""


import re

from .client_hints import CAPTURED_HEADERS, LINUX_IDENTITIES
from .exceptions import UnsupportedFeature

#: Header names no capture can contain, with the position they must occupy.
#:
#: A capture is a navigation with a cold cache: Chrome never sends
#: ``Cache-Control`` or ``Pragma`` there, so the evidence cannot say where they
#: go. Chromium source can, and does -- URLRequestHttpJob adds them before
#: merging the caller's extra headers
#: (net/http/http_network_transaction.cc:1483-1487):
#:
#:     if (load_flags & LOAD_BYPASS_CACHE) {
#:       SetHeader(kPragma, "no-cache");
#:       SetHeader(kCacheControl, "no-cache");
#:     } else if (load_flags & LOAD_VALIDATE_CACHE) {
#:       SetHeader(kCacheControl, "max-age=0");
#:     }
#:     ...
#:     request_headers_.MergeFrom(request_->extra_headers);
#:
#: Order, from the same source and not from taste:
#:
#:   Host, Connection            (BuildRequestHeaders, 1451-1459)
#:   Pragma, Cache-Control       (BuildRequestHeaders, 1483-1487)
#:   MergeFrom(request_->extra_headers)   (1497)
#:
#: The whole captured block is extra_headers (core/source/request.cc:290 calls
#: SetExtraRequestHeaders), so Pragma and Cache-Control belong BEFORE the first
#: captured field -- not before Accept-Language, which is itself a captured
#: field. The frozen baseline confirms the frame: request_head.txt carries Host,
#: Connection, then sec-ch-ua ... with nothing in between.
#:
#: SetHeaderInternal rewrites an existing key in place, so seeding the slot here
#: is what makes a caller's Cache-Control land in Chromium's position instead of
#: being appended after the last captured field.
#:
#: ``Referer`` is deliberately absent. Chromium routes it out of the header
#: block entirely (core/source/request.cc:244-248 calls SetReferrer), so it has
#: no position among these; the referrer machinery emits it.
SEEDED_HEADERS = (
    ("Pragma", "no-cache"),
    ("Cache-Control", "no-cache"),
)

#: The ``Chrome/<version>`` token inside a captured User-Agent.  Only the Linux
#: overlay rewrites it, and only that substring: the captured string is the
#: source of the rest of the UA, including the ``AppleWebKit`` and ``Safari``
#: tokens, which are identical in both builds.
_CHROME_VERSION = re.compile(r"Chrome/[\d.]+")



def _platform_identity(platform="auto"):
    """Returns ``(user_agent_group, sec_ch_ua_platform)`` from the Core.

    Both strings are read out of the loaded Core, never derived here. The reason
    is not tidiness: the Core decides them from the flags it was compiled with
    (``BUILDFLAG(IS_WIN/IS_MAC)`` plus ``ARCH_CPU_*``), while Python can only
    observe the host it runs on (``sys.platform``, ``platform.machine()``). On a
    single x86_64 machine serving the 32-bit Core the two answers differ --
    ``"X11; Linux i686"`` against ``"X11; Linux x86_64"`` -- and each side looks
    correct on its own. Reading them means the two agree by construction.

    Args:
        platform: ``"auto"``, ``"windows"``, ``"macos"`` or ``"linux"``.

    Returns:
        A ``(group, hint)`` pair. *group* is the parenthesised User-Agent group
        without parentheses; *hint* is the ``sec-ch-ua-platform`` value with the
        quotes Chrome writes.

    Raises:
        UnsupportedFeature: The Core cannot answer, which means the loaded
            artifact predates ABI v14. Raising beats falling back to a local
            guess: a guess that is right on this host and wrong on the next one
            is the defect this function exists to remove.
    """
    # Imported here rather than at module scope: the gate that reads the captured
    # table (tools/audit-session-parity.py) runs on a machine where the extension
    # has not been built, and a module-level import made the whole facade
    # unimportable there -- measured as an ImportError from CI before any test ran.
    # Only a caller that actually asks for a platform identity needs the Core.
    from ._native import native as _native_module

    try:
        return _native_module.PyEngine.platform_identity(platform or "auto")
    except AttributeError as error:
        # One message used to cover two different failures, and it named the
        # Core -- wrong for the case that actually happened: a wheel whose
        # extension predates this method. The Core refusing (an artifact older
        # than ABI v14) is a NativeError raised by platform_identity itself and
        # never reaches this branch.
        loaded = getattr(_native_module, "__file__", None) or getattr(
            _native_module, "__name__", "the native module")
        raise UnsupportedFeature(
            "the loaded extension (%s) has no PyEngine.platform_identity, so the "
            "User-Agent group and sec-ch-ua-platform cannot be read from it. The "
            "python36 extension (chrome_client_native36) shipped without this "
            "method while the Python facade that calls it is shared by both "
            "wheels; the cp39-abi3 wheel for this interpreter, or any release "
            "that declares the method in both extensions, does not have this "
            "problem." % (loaded,)) from error


def _platform_token(platform="auto"):
    """The User-Agent group, without parentheses, as the Core reports it."""
    return _platform_identity(platform)[0]


def _sec_ch_ua_platform(platform="auto"):
    """The ``sec-ch-ua-platform`` value, quotes included, as the Core reports it."""
    return _platform_identity(platform)[1]


#: The Core's ``sec-ch-ua-platform`` spelling, mapped to the names this facade
#: uses for the same three platforms.
_HINT_TO_PLATFORM = {"Windows": "windows", "macOS": "macos", "Linux": "linux"}


def _effective_platform(platform=None):
    """Returns ``"windows"``, ``"macos"`` or ``"linux"`` for *platform*.

    ``None`` means Windows, not the host: the captures are a Windows desktop, so
    that is the only value which reproduces them without rewriting a field.
    ``"auto"`` still means the host, and it is answered by the Core's own hint
    rather than by ``sys.platform`` -- the Core decides from the flags it was
    built with, and a 32-bit Core on a 64-bit machine must not be described by
    Python's view of the host.

    Args:
        platform: ``None``, ``"auto"``, ``"windows"``, ``"macos"`` or ``"linux"``.

    Returns:
        The platform the header set has to claim.

    Raises:
        UnsupportedFeature: ``"auto"`` was asked for and the loaded Core cannot
            answer, which means it predates ABI v14.
    """
    if platform is None:
        return "windows"
    if platform != "auto":
        return platform
    return _HINT_TO_PLATFORM[_sec_ch_ua_platform("auto").strip('"')]


def profile_major(profile):
    """Parses the major version out of a canonical profile name.

    Args:
        profile: A ``chrome_<major>`` name, already normalised.

    Returns:
        The major as an int, or ``None`` when the name is not one of the pinned
        profiles.
    """
    if not profile or not profile.startswith("chrome_"):
        return None
    digits = profile[len("chrome_"):]
    if not digits.isdigit():
        return None
    major = int(digits)
    return major if major in CAPTURED_HEADERS else None


def default_accept_language(profile, platform=None):
    """Returns the ``Accept-Language`` the profile's build of *platform* sends.

    Both builds ship a different UI locale, so a session that takes its default
    language from here keeps the engine field and the header set saying the same
    thing. Asking per platform is what makes that true; the Windows value is
    also what the capture carries, and Linux ships ``en-US,en;q=0.9`` for every
    release.

    Args:
        profile: A ``chrome_<major>`` name, or ``None``.
        platform: The engine's platform identity; ``None`` is Windows.

    Returns:
        The header value, or ``None`` when *profile* is not a pinned profile.
    """
    if profile and profile.startswith("edge_"):
        # Edge family headers, including Accept-Language, are emitted by Core
        # from the capture-derived table. Returning a second value here would
        # make the facade inject a duplicate header block.
        return None
    major = profile_major(profile)
    if major is None:
        return None
    if _effective_platform(platform) == "linux":
        # LINUX_IDENTITIES entry layout: (group, version, sec_ch_ua, language,
        # send_http2_enable_push_setting).
        return LINUX_IDENTITIES[major][3]
    for name, value in CAPTURED_HEADERS[major]:
        if name == "Accept-Language":
            return value
    return None


#: Memoised results for the two pure functions below.
#:
#: Both are a function of the capture table, which is a module-level constant
#: read from profiles/chrome_<major>/h1/captures.json at import and never
#: mutated afterwards. Each is called once per request (the header set, then the
#: emission order) and rebuilt the same twelve pairs every time: measured 9.4 us
#: of the 113 us prepare_request costs, on a path the async loop charges to every
#: coroutine's synchronous prefix.
#:
#: The cache holds tuples and every call returns a fresh list, so a caller that
#: mutates what it receives cannot corrupt the next request. Both caches are
#: bounded: the key space is profiles x accept-language x platform, and a clear
#: on overflow is cheaper than an LRU that would run on every hit.
_BROWSER_HEADERS_CACHE = {}
_FULL_HEADER_ORDER_CACHE = {}
_CACHE_LIMIT = 256


def _family_headers(profile, platform):
    """Family headers are emitted by Core from its compiled capture table."""
    del profile, platform
    return ()


def browser_headers(profile, accept_language=None, platform=None):
    """Returns the ordered headers Chrome of *profile* would send.

    Args:
        profile: A ``chrome_<major>`` name, or ``None`` for no browser headers.
        accept_language: Overrides the profile's own ``Accept-Language``.  The
            Core sends its own value from the engine field, so passing the same
            string here keeps the two from disagreeing.
        platform: The engine's platform identity.  ``None`` is Windows -- the
            captured values verbatim -- and ``"linux"`` overlays that release's
            Linux identity.  ``"auto"`` asks the Core for the host platform.

    Returns:
        A list of ``(name, value)`` pairs in capture order, or an empty list when
        *profile* is not a pinned profile.
    """
    if profile and profile.startswith("edge_"):
        return list(_family_headers(profile, _effective_platform(platform)))
    major = profile_major(profile)
    if major is None:
        return []
    platform = _effective_platform(platform)
    key = (major, accept_language, platform)
    cached = _BROWSER_HEADERS_CACHE.get(key)
    if cached is None:
        cached = _build_browser_headers(major, accept_language, platform)
        if len(_BROWSER_HEADERS_CACHE) >= _CACHE_LIMIT:
            _BROWSER_HEADERS_CACHE.clear()
        _BROWSER_HEADERS_CACHE[key] = cached
    return list(cached)


def _build_browser_headers(major, accept_language, platform):
    """Builds the pair list behind :func:`browser_headers`.

    Split out so the public entry point can answer from the memo without
    duplicating the field substitutions below.

    Args:
        major: The profile major, already known to be a captured one.
        accept_language: Overrides the profile's own Accept-Language.
        platform: An already resolved platform name, not ``None`` or ``"auto"``.

    Returns:
        A tuple of (name, value) pairs in capture order.
    """
    if platform == "linux":
        return _linux_browser_headers(major, accept_language)
    token = _platform_token(platform)
    platform_hint = _sec_ch_ua_platform(platform)
    pairs = []
    for name, value in CAPTURED_HEADERS[major]:
        if name == "User-Agent":
            # Replace only the parenthesised group: the version string and the
            # rest of the UA come from the profile and must not be rewritten.
            head, _, rest = value.partition("(")
            _group, _, tail = rest.partition(")")
            value = "%s(%s)%s" % (head, token, tail)
        elif name == "sec-ch-ua-platform":
            value = platform_hint
        elif name == "Accept-Language" and accept_language:
            value = accept_language
        pairs.append((name, value))
    return tuple(pairs)


def _linux_browser_headers(major, accept_language):
    """Builds the pair list for the Linux build of *major*.

    The Linux build of a release is not the Windows build with one string
    swapped: the User-Agent carries a different version (86..104 replace the
    patch number with ``.0``, so ``86.0.4240.0`` against ``86.0.4240.198``) and
    ``sec-ch-ua`` lists two brands instead of three. Both values are taken
    from the release's own Linux capture, and the ``sec-ch-ua`` one cannot be
    computed by deleting the ``Google Chrome`` brand -- the brand order and the
    GREASE position differ per release, so the stored string is the only correct
    answer.

    The HTTP/2 ``SETTINGS_ENABLE_PUSH`` flag from the same table is applied in
    the Core (``core/source/engine.cc``): the SETTINGS frame is sent before the
    first request, so a header-level fix could not reach it.

    Args:
        major: The profile major, already known to be a captured one.
        accept_language: Overrides the profile's own Accept-Language.

    Returns:
        A tuple of (name, value) pairs in capture order.
    """
    # LINUX_IDENTITIES entry layout: (group, version, sec_ch_ua, language,
    # send_http2_enable_push_setting).
    group, version, sec_ch_ua, language, _send_push = LINUX_IDENTITIES[major]
    platform_hint = _sec_ch_ua_platform("linux")
    pairs = []
    for name, value in CAPTURED_HEADERS[major]:
        if name == "User-Agent":
            head, _, rest = value.partition("(")
            _group, _, tail = rest.partition(")")
            tail = _CHROME_VERSION.sub("Chrome/" + version, tail, count=1)
            value = "%s(%s)%s" % (head, group, tail)
        elif name == "sec-ch-ua" and sec_ch_ua is not None:
            value = sec_ch_ua
        elif name == "sec-ch-ua-platform":
            value = platform_hint
        elif name == "Accept-Language":
            value = accept_language or language
        pairs.append((name, value))
    return tuple(pairs)


def full_header_order(profile):
    """Returns the emission order a request to *profile* should use.

    ``header_order`` is the capture, and the capture is a cold-cache
    navigation: it has no ``Pragma``/``Cache-Control`` and no trailing
    credentials. This function is that order with the slots Chromium reserves
    for them seeded in, so a caller header the capture cannot contain still
    lands where the browser would put it rather than after the last captured
    field.

    Slot placement, all from Chromium rather than from taste:

    * ``Pragma`` before ``Cache-Control``, both before the caller block
      (http_network_transaction.cc:1483-1487).
    * Everything else after the capture, because that is where
      ``MergeFrom(extra_headers)`` appends and nothing in the source orders it
      relative to the captured fields.

    Args:
        profile: A ``chrome_<major>`` name, or ``None``.

    Returns:
        A list of lower-case header names. The capture's own order, with the
        seeded slots inserted; empty for an unknown profile, matching
        :func:`header_order`.
    """
    cached = _FULL_HEADER_ORDER_CACHE.get(profile)
    if cached is not None:
        return list(cached)
    order = header_order(profile)
    if not order:
        return order
    lowered = [name.lower() for name in order]
    # Prepended, because BuildRequestHeaders sets these before MergeFrom and the
    # captured block is that MergeFrom's argument. Host and Connection precede
    # even these, but Chromium emits those from BuildRequestHeaders directly and
    # they never appear in extra_headers, so this list cannot express them.
    seeded = [name for name, _value in SEEDED_HEADERS if name.lower() not in lowered]
    built = tuple([name.lower() for name in seeded] + lowered)
    if len(_FULL_HEADER_ORDER_CACHE) >= _CACHE_LIMIT:
        _FULL_HEADER_ORDER_CACHE.clear()
    _FULL_HEADER_ORDER_CACHE[profile] = built
    return list(built)


def header_order(profile):
    """Returns the order the profile browser emits its headers in.

    Args:
        profile: A ``chrome_<major>`` name, or ``None``.

    Returns:
        A list of header names, or an empty list for an unknown profile.
    """
    return [name for name, _value in browser_headers(profile)]
