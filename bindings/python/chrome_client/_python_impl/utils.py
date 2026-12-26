"""Helpers mirroring ``requests.utils``.

Only the functions that make sense on top of a Chromium Core are real; ones
whose behaviour would be a lie (urllib3 pool internals) are absent rather than
stubbed.
"""

import codecs
import os
import re
import socket
import sys
import time
from netrc import NetrcParseError, netrc
from urllib.parse import quote, unquote, urlparse, urlunparse

try:
    from collections.abc import Mapping
except ImportError:  # Python 3.6
    from collections import Mapping

from .exceptions import InvalidHeader, InvalidURL
from .structures import CaseInsensitiveDict

DEFAULT_ACCEPT_ENCODING = "gzip, deflate, br, zstd"
UNRESERVED_SET = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
NETRC_FILES = (".netrc", "_netrc")


def default_headers():
    """Headers this module seeds: none.

    requests seeds ``User-Agent``, ``Accept``, ``Accept-Encoding`` and
    ``Connection`` here, unconditionally.  This module does not, because the
    header set is not a constant: it belongs to the profile, and it lives in
    :mod:`.browser_headers`, applied by
    :meth:`.sessions.BaseSession._browser_headers`.  A session with no profile
    still gets nothing from here -- Chromium's ``net/`` layer supplies ``Host``,
    ``Connection``, ``User-Agent`` and ``Accept-Encoding`` on its own, and that
    is the honest default for a client that is not claiming to be a browser.

    Returns:
        An empty mapping, so ``Session(headers=...)`` starts from nothing.
    """
    return CaseInsensitiveDict()


def to_key_val_list(value):
    if value is None:
        return None
    if isinstance(value, (str, bytes, bool, int)):
        raise ValueError("cannot encode objects that are not 2-tuples")
    if isinstance(value, Mapping):
        return list(value.items())
    return list(value)


def super_len(obj):
    """Returns the bytes left from *obj*'s current position.

    Mirrors ``requests.utils.super_len``: a ``str`` is measured as its UTF-8
    encoding, a file object as the bytes after its current offset (not its
    total size), and a tell/seek pair is probed for the end only after the
    starting offset has been recorded. The result is never negative.

    The previous version returned the first attribute it found -- for a real
    file that was ``os.fstat(fileno).st_size``, the whole file even when the
    caller had already read part of it -- and a plain ``total - current``
    could go negative for an object whose seek-to-end reports an earlier
    position. Both are lengths a caller would put in ``Content-Length``;
    measured: a 6-byte file at offset 1 answered 6, and a stub with
    ``tell() == 3`` answered -3. requests answers 5 and 0 for those.
    """
    if isinstance(obj, str):
        obj = obj.encode("utf-8")
    total = None
    position = 0
    if hasattr(obj, "__len__"):
        total = len(obj)
    elif hasattr(obj, "len"):
        total = obj.len
    elif hasattr(obj, "fileno"):
        try:
            total = os.fstat(obj.fileno()).st_size
            if "b" not in (getattr(obj, "mode", "") or ""):
                # Text streams report an opaque position, not a byte offset;
                # requests divides by four as the same approximation.
                total //= 4
        except (OSError, TypeError, AttributeError):
            pass
    if hasattr(obj, "tell"):
        try:
            position = obj.tell()
        except (OSError, ValueError):
            position = 0
        else:
            if hasattr(obj, "seek"):
                try:
                    obj.seek(0, 2)
                    total = obj.tell()
                    obj.seek(position)
                except (OSError, ValueError):
                    pass
    if total is None:
        return 0
    return max(0, total - position)


def unquote_unreserved(uri):
    parts = uri.split("%")
    for index in range(1, len(parts)):
        chunk = parts[index][0:2]
        # Only an alphanumeric two-character escape can be a hex pair; anything
        # else ("%-1", "%%") is not an escape at all and stays literal. Testing
        # just the length let "%-1" through to int("-1", 16) == -1 and then
        # chr(-1), which raised a bare ValueError that no caller of get() can
        # catch: measured, session.get("http://host/%-1") leaked
        # "chr() arg not in range(0x110000)" instead of raising InvalidURL.
        if len(chunk) == 2 and chunk.isalnum():
            try:
                codepoint = int(chunk, 16)
            except ValueError:
                raise InvalidURL("Invalid percent-escape sequence: '%s'" % chunk)
            character = chr(codepoint)
            if character in UNRESERVED_SET:
                parts[index] = character + parts[index][2:]
            else:
                parts[index] = "%" + parts[index]
        else:
            parts[index] = "%" + parts[index]
    return "".join(parts)


_SAFE_WITHOUT_PERCENT = "!#$&'()*+,/:;=?@[]~"
_NEEDS_REQUOTE = re.compile(
    "[^" + re.escape("".join(sorted(UNRESERVED_SET)) + _SAFE_WITHOUT_PERCENT) + "]").search


def requote_uri(uri):
    # Percent escapes still take the full validation and unquoting path.
    if type(uri) is str and _NEEDS_REQUOTE(uri) is None:
        return uri
    try:
        return quote(unquote_unreserved(uri), safe=_SAFE_WITHOUT_PERCENT + "%")
    except InvalidURL:
        return quote(uri, safe=_SAFE_WITHOUT_PERCENT)


def get_encoding_from_headers(headers):
    content_type = headers.get("content-type")
    if not content_type:
        return None
    content_type, params = _parse_content_type_header(content_type)
    if "charset" in params:
        return params["charset"].strip("'\"")
    if "text" in content_type:
        # RFC 2616 section 3.7.1's default for text/* with no charset, and what
        # requests answers. Returning None instead sent ``.text`` and
        # ``iter_content(decode_unicode=True)`` down different fallbacks, so one
        # body decoded two ways (measured: U+FFFD where the accents were).
        return "ISO-8859-1"
    if "application/json" in content_type:
        return "utf-8"
    return None


def _parse_content_type_header(header):
    tokens = header.split(";")
    content_type = tokens[0].strip()
    params = {}
    for token in tokens[1:]:
        if "=" in token:
            name, value = token.split("=", 1)
            params[name.strip().lower()] = value.strip()
        elif token.strip():
            params[token.strip().lower()] = True
    return content_type, params


_CHARSET_RE = re.compile(r'<meta.*?charset=["\']*(.+?)["\'>]', flags=re.I)
_PRAGMA_RE = re.compile(r'<meta.*?content=["\']*;?charset=(.+?)["\'>]', flags=re.I)
_XML_RE = re.compile(r'^<\?xml.*?encoding=["\']*(.+?)["\'>]')


def get_encodings_from_content(content):
    if isinstance(content, bytes):
        content = content.decode("ascii", "replace")
    return (_CHARSET_RE.findall(content)
            + _PRAGMA_RE.findall(content)
            + _XML_RE.findall(content))


def guess_json_utf(data):
    sample = data[:4]
    if sample in (codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE):
        return "utf-32"
    if sample[:3] == codecs.BOM_UTF8:
        return "utf-8-sig"
    if sample[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
        return "utf-16"
    null_count = sample.count(b"\x00")
    if null_count == 0:
        return "utf-8"
    if null_count == 2:
        # Only the two shapes that really are UTF-16 ASCII characters identify
        # anything; claiming one for the rest decoded garbage as text.
        if sample[::2] == b"\x00\x00":
            return "utf-16-be"
        if sample[1::2] == b"\x00\x00":
            return "utf-16-le"
        return None
    if null_count == 3:
        if sample[:3] == b"\x00\x00\x00":
            return "utf-32-be"
        if sample[1:] == b"\x00\x00\x00":
            return "utf-32-le"
        return None
    return None


def parse_header_links(value):
    links = []
    replace_chars = " '\""
    value = value.strip(replace_chars)
    if not value:
        return links
    for entry in re.split(r', *<', value):
        try:
            url, params = entry.split(";", 1)
        except ValueError:
            url, params = entry, ""
        link = {"url": url.strip("<> '\"")}
        for param in params.split(";"):
            try:
                key, item = param.split("=")
            except ValueError:
                break
            link[key.strip(replace_chars)] = item.strip(replace_chars)
        links.append(link)
    return links


def guess_filename(obj):
    name = getattr(obj, "name", None)
    if name and isinstance(name, (str, bytes)) and name[0] != "<" and name[-1] != ">":
        return os.path.basename(name)
    return None


def get_auth_from_url(url):
    parsed = urlparse(url)
    try:
        return unquote(parsed.username or ""), unquote(parsed.password or "")
    except (AttributeError, TypeError):
        return "", ""


def urldefragauth(url):
    """Strips credentials and the fragment, as requests does before logging."""
    scheme, netloc, path, params, query, _fragment = _urlparse6(url)
    if not netloc:
        netloc, path = path, netloc
    netloc = netloc.rsplit("@", 1)[-1]
    return urlunparse((scheme, netloc, path, params, query, ""))


def _urlparse6(url):
    parsed = urlparse(url)
    return (parsed.scheme, parsed.netloc, parsed.path,
            getattr(parsed, "params", ""), parsed.query, parsed.fragment)


def prepend_scheme_if_needed(url, new_scheme):
    """Adds *new_scheme* to a URL that has none, keeping one it already has.

    ``urlparse`` reads a bare ``host:port/...`` as a scheme named after the host.
    Swapping netloc and path on that reading produced ``example.com://8080/x``,
    which no client can fetch; a scheme is never followed by a port number.

    Args:
        url: The URL, which may or may not carry a scheme.
        new_scheme: The scheme to add when there is none.

    Returns:
        The absolute URL.

    Example:
        >>> prepend_scheme_if_needed("example.com:8080/x", "http")
        'http://example.com:8080/x'
    """
    parsed = urlparse(url, scheme=new_scheme)
    if not parsed.netloc:
        _head, colon, tail = url.partition(":")
        if colon and tail[:1].isdigit():
            parsed = urlparse("%s://%s" % (new_scheme, url))
        else:
            parsed = parsed._replace(netloc=parsed.path, path="")
    return parsed.geturl()


def is_ipv4_address(value):
    """Reports whether the address parser accepts the value as IPv4.

    The dotted-quad test this used to add is not requests' rule and it changes
    the NO_PROXY answer: ``inet_aton`` also takes the short forms ``1.2.3`` and
    ``127.1``, which resolve as addresses, so both branches must agree on them.

    Args:
        value: The candidate string.

    Returns:
        ``True`` when the address parser accepts it.
    """
    try:
        socket.inet_aton(value)
    except OSError:
        return False
    return True


def address_in_network(address, network):
    try:
        ip_int = int.from_bytes(socket.inet_aton(address), "big")
        network_address, bits = network.split("/")
        netmask = (0xFFFFFFFF << (32 - int(bits))) & 0xFFFFFFFF
        network_int = int.from_bytes(socket.inet_aton(network_address), "big")
    except (OSError, ValueError):
        return False
    return (ip_int & netmask) == (network_int & netmask)


def should_bypass_proxies(url, no_proxy=None):
    """Applies ``NO_PROXY`` semantics, including CIDR and suffix matching.

    Two spellings both used to fail OPEN, routing through the proxy the caller
    had excluded: ``*`` (never proxy) matched no suffix, and a leading dot
    (``.example.com``) stayed in the comparison so the bare host never matched.

    Args:
        url: The target URL.
        no_proxy: The NO_PROXY value, or ``None`` to read the environment.

    Returns:
        ``True`` when no proxy may be used for *url*.
    """
    if no_proxy is None:
        no_proxy = os.environ.get("no_proxy") or os.environ.get("NO_PROXY")
    parsed = urlparse(url)
    if parsed.hostname is None:
        return True
    if no_proxy:
        # The wildcard answers before any matching: it excludes everything.
        if no_proxy.strip() == "*":
            return True
        entries = (host for host in no_proxy.replace(" ", "").split(",") if host)
        # A leading dot is a suffix marker. A bare "." keeps its dots rather than
        # becoming an empty entry that would match every host.
        entries = (entry.lstrip(".") if entry.strip(".") else entry
                   for entry in entries)
        if is_ipv4_address(parsed.hostname):
            for entry in entries:
                if "/" in entry:
                    if address_in_network(parsed.hostname, entry):
                        return True
                elif parsed.hostname == entry:
                    return True
        else:
            host_with_port = parsed.hostname
            if parsed.port:
                host_with_port = "%s:%d" % (parsed.hostname, parsed.port)
            for entry in entries:
                if parsed.hostname == entry or host_with_port == entry:
                    return True
                # A suffix has to start at a label boundary: ``example.com``
                # excludes ``sub.example.com`` but not ``notexample.com``.
                # Plain ``endswith(entry)`` matched the latter and sent a host
                # the caller had NOT excluded straight to the origin, bypassing
                # the proxy. requests requires the dot, so this does too.
                suffix = "." + entry
                if parsed.hostname.endswith(suffix) or host_with_port.endswith(suffix):
                    return True
    return bool(proxy_bypass(parsed.hostname))


def proxy_bypass(host):
    """Platform proxy-bypass hook; the Core does not read platform settings."""
    return False


def get_environ_proxies(url, no_proxy=None):
    if should_bypass_proxies(url, no_proxy=no_proxy):
        return {}
    proxies = {}
    for name, value in os.environ.items():
        name = name.lower()
        if name.endswith("_proxy") and value:
            proxies[name[:-6]] = value
    return proxies


#: ``(stamp, map)``, replaced as one tuple: a reader that loaded the module
#: global cannot observe a new stamp beside an old map.
_proxy_map_cache = None
_ENVIRONMENT_UNSET = object()
_NO_PROXY_UNSET = object()


def _proxy_stamp():
    """Returns the current values of the eight proxy variables.

    Both spellings are read because the mapping is case-insensitive on Windows
    but not on POSIX, where ``requests`` honours either case.
    """
    environ = os.environ
    get = environ.get
    return (get("http_proxy"), get("https_proxy"), get("all_proxy"),
            get("no_proxy"), get("HTTP_PROXY"), get("HTTPS_PROXY"),
            get("ALL_PROXY"), get("NO_PROXY"))


def environ_proxy_map():
    """Every ``*_proxy`` environment variable, keyed by scheme.

    One scan serves both callers. The guard and the lookup used to be separate
    functions that each walked the environment, so a request with a proxy set
    paid for two scans of the same four-to-forty variables. Returning ``None``
    rather than ``{}`` keeps "no proxy configured" distinguishable from "a proxy
    variable is set to the empty string", which the old guard already treated as
    absent.

    Keys are the scheme (``http``, ``https``, ``all``); a name like
    ``HTTP_PROXY`` becomes ``http`` because the suffix is stripped after
    lower-casing, exactly as ``requests`` does it.

    The result is cached and invalidated by reading the eight proxy variables:
    a process that never touches them pays eight lookups instead of a scan.
    ``os.environ`` is the only source, so an assignment through it -- the only
    spelling that updates it -- is seen.  Callers must treat the returned dict
    as read-only; :func:`resolve_proxies` already does.

    Returns:
        ``{scheme: url}``, or ``None`` when no proxy variable carries a value.

    Example:
        >>> environ_proxy_map()      # doctest: +SKIP
        {'http': 'http://127.0.0.1:8080'}
    """
    global _proxy_map_cache
    stamp = _proxy_stamp()
    cached = _proxy_map_cache
    if cached is not None and cached[0] == stamp:
        return cached[1]
    found = _environ_proxy_map_uncached()
    _proxy_map_cache = (stamp, found)
    return found


def _environ_proxy_map_uncached():
    """Scans the environment once.  Called only when the stamp changed."""
    found = None
    # os.environ is a live view over a dict of encoded keys, and its iterator
    # decodes every one of them to build each name: 78 bytes.decode calls per
    # scan on this host, measured 13.2 us against 4.4 us for reading the same
    # data as bytes. The keys are already bytes, so the match costs a six-byte
    # slice and only the matches are decoded.
    #
    # _data is private, so anything unexpected -- absent, empty, or holding
    # something that is not bytes -- falls through to the public iterator
    # instead of assuming CPython's layout. os.environb is deliberately NOT the
    # shortcut here: it is a second snapshot built at import, and an assignment
    # to os.environ does not reach it (measured: environb missed a proxy set
    # through os.environ, so the map came back None).
    data = getattr(os.environ, "_data", None)
    if type(data) is dict:
        decoding = getattr(os.environ, "decodekey", None)
        complete = True
        for raw in data:
            if not isinstance(raw, bytes):
                complete = False
                found = None
                break
            if raw[-6:].lower() != b"_proxy":
                continue
            name = (decoding(raw) if decoding is not None
                    else raw.decode(sys.getfilesystemencoding(), "surrogateescape"))
            value = os.environ.get(name)
            if not value:
                continue
            if found is None:
                found = {}
            found[name.lower()[:-6]] = value
        if complete:
            return found
    for name in os.environ:
        # Keys-only iteration: os.environ.items() materialises every pair, which
        # measured 2.1 us against 1.1 us for the keys alone. This path runs on a
        # platform without os.environb (Windows), where iteration yields str.
        if os.name == "nt":
            # Windows' _Environ normalises every key to upper-case on insert
            # and lookup. Avoid allocating a lowercase copy for every unrelated
            # process variable on this per-request path; lowercase only a
            # matching proxy key when constructing the public result.
            if not name.endswith("_PROXY"):
                continue
            scheme = name[:-6].lower()
        else:
            lowered = name.lower()
            if not lowered.endswith("_proxy"):
                continue
            scheme = lowered[:-6]
        value = os.environ.get(name)
        if not value:
            continue
        if found is None:
            found = {}
        found[scheme] = value
    return found



def resolve_proxies(request, proxies, trust_env=True):
    """Merges caller proxies with the environment, honouring ``NO_PROXY``.

    The public helper keeps its historical dynamic environment lookup. Session
    request paths use :func:`_resolve_proxies_with_environment` after taking a
    session-lifetime snapshot, so they do not rescan the process environment.
    """
    return _resolve_proxies_with_environment(request, proxies, trust_env)


def _resolve_proxies_with_environment(request, proxies, trust_env=True,
                                      environment=_ENVIRONMENT_UNSET,
                                      environment_no_proxy=_NO_PROXY_UNSET):
    """Merges caller proxies with the environment, honouring ``NO_PROXY``.

    ``environment`` and ``environment_no_proxy`` are private fast-path inputs
    used by a Session that has already captured its process environment. When
    omitted, this function keeps the historical dynamic lookup semantics.
    """
    proxies = dict(proxies) if proxies is not None else {}
    if not trust_env:
        return proxies
    if environment is _ENVIRONMENT_UNSET:
        environment = environ_proxy_map()
    if environment is None:
        return proxies
    url = getattr(request, "url", request)
    scheme = urlparse(url).scheme
    no_proxy = proxies.get("no_proxy")
    if no_proxy is None and environment_no_proxy is not _NO_PROXY_UNSET:
        no_proxy = environment_no_proxy
    if not should_bypass_proxies(url, no_proxy=no_proxy):
        # Not delegating to get_environ_proxies: that helper starts with the
        # identical should_bypass_proxies call this branch just answered, so
        # using it ran the NO_PROXY match twice per request. Measured 2 calls of
        # that function where 1 suffices. get_environ_proxies keeps its own check
        # because it is public and may be called on its own.
        proxy = environment.get(scheme, environment.get("all"))
        if proxy:
            proxies.setdefault(scheme, proxy)
    return proxies


def _environment_proxy_for_url(url, environment, environment_no_proxy=None):
    """Returns the selected environment proxy without allocating a mapping."""
    if not environment or should_bypass_proxies(
            url, no_proxy=environment_no_proxy):
        return None
    scheme = str(url).partition(":")[0].lower()
    proxy = environment.get(scheme)
    if proxy is None:
        proxy_scheme = {"ws": "http", "wss": "https"}.get(scheme, scheme)
        proxy = environment.get(proxy_scheme)
    return proxy or environment.get("all")


#: Sentinel for "nothing cached yet". ``None`` is a real value in the cache below,
#: so "empty" and "not computed" need different markers.
_UNSET = object()

#: How long a "no ``.netrc``" answer is reused before the candidates are stat'ed
#: again.
#:
#: A miss is the common case -- no ``.netrc`` at all -- and it costs two
#: ``ENOENT`` stats on every request unless it is remembered. On an ordinary
#: filesystem that is a few microseconds against a ~20 us ``prepare_request``.
#: On a filesystem where one stat costs 1.58 ms (measured on ``hpvs_fs``, the
#: ``/home/user`` mount) it was 3.09 ms per call against the 80 us budget the
#: async synchronous prefix is held to -- 39x over, with no regression anywhere
#: in this code.
#:
#: So the miss is cached for this window. A ``.netrc`` created while the process
#: runs is picked up within a second, where requests would pick it up on the next
#: request. Deletion is not delayed: a hit is still stat'ed on every request.
#: An edit is noticed by that stat too -- the parse is reused only while mtime
#: and size match (:func:`_netrc_file`) -- so changing credentials does not wait
#: for a restart, only for the next request.
_NETRC_MISS_RECHECK_SECONDS = 1.0

#: ``(paths, expires)`` of the last miss, or ``_UNSET``. One tuple in one slot, so
#: a thread cannot pair one candidate set with another set's deadline.
_netrc_miss_cache = {"entry": _UNSET}

#: ``(key, parsed)`` of the last successfully parsed ``.netrc``.
#:
#: Parsing the file on every request measured 18.8 us of a 199 us
#: ``prepare_request`` -- the largest single line in that budget.  The key is
#: the file's mtime and size, so an edit is noticed on the next request and a
#: deletion is noticed because the stat fails first.  What is given up is
#: "re-parse unconditionally": a file rewritten to the same size with its mtime
#: forced back to the old value would go unnoticed, and a filesystem with
#: one-second mtime granularity can hide a same-second rewrite.
_netrc_file_cache = {"key": _UNSET, "parsed": None}


def _netrc_file(path):
    """Returns the parsed ``.netrc`` at *path*, or ``None`` when unreadable.

    The parse is reused while the file's mtime and size are unchanged.  A
    failure is not cached: the caller re-parses, so ``raise_errors`` keeps
    reporting the same error on every call instead of a cached "no credentials".

    Args:
        path: The resolved ``.netrc`` path.

    Returns:
        A :class:`netrc.netrc`, or ``None``.
    """
    try:
        info = os.stat(path)
    except OSError:
        return None
    key = (path, info.st_mtime_ns, info.st_size)
    cached = _netrc_file_cache
    if cached["key"] == key:
        return cached["parsed"]
    try:
        parsed = netrc(path)
    except (NetrcParseError, OSError):
        return None
    cached["key"] = key
    cached["parsed"] = parsed
    return parsed

#: Clock for the miss cache. A module attribute rather than a direct
#: ``time.monotonic`` call so a test can advance it without sleeping a second.
_netrc_now = time.monotonic

#: Expanded ``.netrc`` candidate paths, keyed by what ``expanduser`` depends on.
#:
#: ``expanduser`` is the expensive half: with ``HOME`` unset -- the normal case in
#: a container or a CI job -- it falls back to ``pwd.getpwuid``, which costs
#: 0.11 ms per call, twice per lookup. Measured on a 2.08 ms request that was
#: 0.15 ms per request, i.e. 7% of the whole request and 0.92 ms per coroutine of
#: the async synchronous prefix.
#:
#: Only the EXPANSION is cached here; whether the file exists is decided by
#: :func:`_netrc_path`, which remembers a miss for
#: :data:`_NETRC_MISS_RECHECK_SECONDS` and re-checks a hit on every call.
_netrc_candidates_cache = {"key": _UNSET, "paths": None}


def _netrc_candidates():
    """The expanded ``.netrc`` candidate paths, in lookup order.

    Cached because ``expanduser`` consults the password database on every call
    when ``HOME`` is unset. The key is everything ``expanduser`` reads: the
    ``NETRC`` value and ``HOME``.

    Returns:
        A tuple of absolute paths, possibly empty.
    """
    netrc_file = os.environ.get("NETRC")
    key = (netrc_file, os.environ.get("HOME"))
    cached = _netrc_candidates_cache
    if cached["key"] == key:
        return cached["paths"]
    if netrc_file:
        paths = (os.path.expanduser(netrc_file),)
    else:
        paths = tuple(os.path.expanduser(os.path.join("~", name))
                      for name in NETRC_FILES)
    cached["key"] = key
    cached["paths"] = paths
    return paths


def _netrc_path():
    """Resolves the ``.netrc`` path, or ``None`` when there is no file.

    A miss is remembered for :data:`_NETRC_MISS_RECHECK_SECONDS`; a hit is
    stat'ed again on every call, so a deleted file is noticed at once.

    Returns:
        The first existing candidate, or ``None``.
    """
    paths = _netrc_candidates()
    entry = _netrc_miss_cache["entry"]
    now = _netrc_now()
    if entry is not _UNSET and entry[0] == paths and now < entry[1]:
        return None
    for path in paths:
        if os.path.exists(path):
            if entry is not _UNSET:
                _netrc_miss_cache["entry"] = _UNSET
            return path
    _netrc_miss_cache["entry"] = (paths, now + _NETRC_MISS_RECHECK_SECONDS)
    return None

def get_netrc_auth(url, raise_errors=False):
    """Returns ``(login, password)`` from ``.netrc`` for *url*, or ``None``."""
    path = _netrc_path()
    if path is None:
        return None
    try:
        parsed = urlparse(url)
        if parsed.hostname is None:
            return None
        source = _netrc_file(path)
        if source is None:
            # Re-parse rather than cache the failure: this is the path that lets
            # raise_errors report a broken file instead of "no credentials".
            source = netrc(path)
        entry = source.authenticators(parsed.hostname)
        if entry:
            login_index = 0 if entry[0] else 1
            return entry[login_index], entry[2]
    except (NetrcParseError, OSError):
        if raise_errors:
            raise
    return None


def check_header_validity(header):
    """Rejects a header block requests would refuse.

    The rules are requests' own: a name may not start with whitespace or
    contain a colon, a value may not start with whitespace, and neither may
    carry CR, LF or NUL. The Core trims a leading space instead of failing, so
    without this a caller asking for ``" value"`` silently sent ``"value"``.

    Plain string tests, not the compiled patterns requests uses: the session
    validates its caller headers here, and the captured profile's ~15 pairs are
    trusted once at merge time rather than re-checked on every request.
    """
    name, value = header
    for part, kind in ((name, "name"), (value, "value")):
        if part is None:
            raise InvalidHeader("Header %s must not be None" % kind)
        text = part.decode("ascii", "replace") if isinstance(part, bytes) else str(part)
        if kind == "name":
            invalid = (not text or text[0].isspace() or ":" in text
                       or "\r" in text or "\n" in text or "\x00" in text)
        else:
            invalid = bool(text) and (text[0].isspace() or "\r" in text
                                      or "\n" in text or "\x00" in text)
        if invalid:
            raise InvalidHeader(
                "Invalid leading whitespace, reserved character(s), or return "
                "character(s) in header %s: %r" % (kind, part))
    return None


def default_user_agent(name="chrome_client"):
    """Kept for source compatibility; the profile owns the real User-Agent."""
    return name
