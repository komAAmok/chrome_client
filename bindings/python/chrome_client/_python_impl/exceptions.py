"""Exception hierarchy.

Shapes match ``requests.exceptions`` so ``except requests.exceptions.Timeout``
style code ports unchanged, with the extra leaves ``curl_cffi`` defines added
alongside. ``RequestException`` derives from ``IOError`` exactly as in requests.
"""

import json as _json
import re


class RequestException(IOError):
    """Base class for every failure raised by this package."""

    def __init__(self, *args, **kwargs):
        response = kwargs.pop("response", None)
        self.response = response
        self.request = kwargs.pop("request", None)
        super(RequestException, self).__init__(*args, **kwargs)
        if response is not None and self.request is None:
            self.request = getattr(response, "request", None)


class InvalidJSONError(RequestException):
    pass


class JSONDecodeError(InvalidJSONError, _json.JSONDecodeError):
    """Raised by ``Response.json()`` when the body is not valid JSON.

    Inherits :class:`json.JSONDecodeError` exactly as requests does, so
    ``except json.JSONDecodeError`` catches it and the parsed position is
    available as ``msg``/``doc``/``pos``/``lineno``/``colno``.  ``ValueError``
    comes in through that base, which keeps ``except ValueError`` working.
    """

    def __init__(self, *args, **kwargs):
        # json.JSONDecodeError.__init__ builds the position suffix and sets the
        # five attributes; InvalidJSONError.__init__ then stores response= and
        # request= and passes the formatted message on to IOError.
        _json.JSONDecodeError.__init__(self, *args)
        InvalidJSONError.__init__(self, *self.args, **kwargs)


class HTTPError(RequestException):
    """Raised by ``Response.raise_for_status()`` for 4xx and 5xx responses."""


class ConnectionError(RequestException):  # noqa: A001 - requests-compatible name
    pass


class ProxyError(ConnectionError):
    pass


class SSLError(ConnectionError):
    pass


class CertificateVerifyError(SSLError):
    pass


class DNSError(ConnectionError):
    pass


class Timeout(RequestException):
    pass


class ConnectTimeout(ConnectionError, Timeout):
    pass


class ReadTimeout(Timeout):
    pass


class URLRequired(RequestException):
    pass


class TooManyRedirects(RequestException):
    pass


class MissingSchema(RequestException, ValueError):
    pass


class InvalidSchema(RequestException, ValueError):
    pass


class InvalidURL(RequestException, ValueError):
    pass


class InvalidHeader(RequestException, ValueError):
    pass


class InvalidProxyURL(InvalidURL):
    pass


class ChunkedEncodingError(RequestException):
    pass


class CacheMiss(RequestException):
    """The request asked for cache-only and the cache had nothing usable.

    Raised for ``cache_mode="only_if_cached"`` when the entry is absent or
    stale, which Chromium reports as ``ERR_CACHE_MISS`` (-400). Before this
    class existed the row mapped to ``None``, so the miss surfaced as a bare
    ``RequestException`` and callers could not single it out.
    """

class ContentDecodingError(RequestException):
    pass


class StreamConsumedError(RequestException, TypeError):
    pass


class RetryError(RequestException):
    pass


class UnrewindableBodyError(RequestException):
    pass


class IncompleteRead(RequestException):
    pass


class InterfaceError(RequestException):
    pass


class SessionClosed(RequestException):
    pass


class ImpersonateError(RequestException, ValueError):
    pass


class CookieConflictError(RequestException, RuntimeError):
    pass


class ResponseTooLarge(RequestException):
    """Raised when a body exceeds ``max_response_bytes``."""


class WebSocketError(RequestException):
    pass

class WebSocketBackpressure(WebSocketError):
    """The send queue bound was reached; the frame was not queued.

    Raised by ``send()`` when the socket was opened with
    ``max_send_queue_bytes=`` and the new frame would push the unwritten bytes
    past it. The socket is still open and healthy -- this is a retry, not a
    failure:

        try:
            socket.send_bytes(chunk)
        except WebSocketBackpressure:
            await asyncio.sleep(0.01)
            # retry the same chunk

    A caller that has to shape its output anyway can instead size the bound at
    what it is willing to spend and never see this. It exists so an endpoint
    that stops reading raises here instead of growing the process without limit.
    """
    pass


class WebSocketClosed(WebSocketError):
    """The peer closed the socket, or it closed during the handshake.

    ``code`` and ``reason`` mirror ``websockets.ConnectionClosed``; they are
    copied onto the live socket as well, so a caller that catches this can keep
    using :attr:`WebSocket.close_code` / ``close_reason``.
    """

    def __init__(self, message="", code=None, reason=None):
        super(WebSocketClosed, self).__init__(message)
        self.code = code
        self.reason = reason


class WebSocketTimeout(WebSocketError, Timeout):
    pass


# curl_cffi spells these differently; keep both names bound to one class so
# ``except`` clauses written against either library work.
CookieConflict = CookieConflictError
RequestsError = RequestException


class UnsupportedFeature(RequestException, NotImplementedError):
    """Raised for options the Chromium Core cannot honour.

    Failing closed is deliberate: silently ignoring a fingerprint or TLS option
    would report a fidelity this build does not have.
    """


#: Chromium net error codes worth naming.  The Core reports the numeric code and
#: a coarse category; the code is what actually tells a caller whether to retry,
#: fix a URL, or trust a certificate, so it drives both the exception class and
#: the message.
_NET_ERRORS = {
    -2: ("ERR_FAILED", None),
    # ERR_ABORTED means the caller cancelled. It used to be what a rejected
    # certificate reported too, because the Core did not override
    # OnSSLCertificateError; ABI v8 with the current Core reports the ERR_CERT_*
    # code instead.
    -3: ("ERR_ABORTED", None),
    -7: ("ERR_TIMED_OUT", Timeout),
    -15: ("ERR_SOCKET_NOT_CONNECTED", None),
    -21: ("ERR_NETWORK_CHANGED", None),
    -100: ("ERR_CONNECTION_CLOSED", None),
    -101: ("ERR_CONNECTION_RESET", None),
    -102: ("ERR_CONNECTION_REFUSED", None),
    -103: ("ERR_CONNECTION_ABORTED", None),
    -104: ("ERR_CONNECTION_FAILED", None),
    -105: ("ERR_NAME_NOT_RESOLVED", DNSError),
    -106: ("ERR_INTERNET_DISCONNECTED", None),
    -107: ("ERR_SSL_PROTOCOL_ERROR", SSLError),
    # Chromium reports this when a literal address is not usable (0.0.0.0, a
    # broadcast address), and core/source/minicronet/error_mapping.h routes it to
    # MN_ERROR_NETWORK -- it is not a malformed URL. InvalidURL is not a
    # ConnectionError subclass, so `except ConnectionError` missed it entirely;
    # requests raises ConnectionError for http://0.0.0.0:1/ as well.
    -108: ("ERR_ADDRESS_INVALID", ConnectionError),
    -109: ("ERR_ADDRESS_UNREACHABLE", None),
    -110: ("ERR_SSL_CLIENT_AUTH_CERT_NEEDED", SSLError),
    -113: ("ERR_SSL_VERSION_OR_CIPHER_MISMATCH", SSLError),
    -118: ("ERR_CONNECTION_TIMED_OUT", ConnectTimeout),
    -121: ("ERR_SOCKS_CONNECTION_HOST_UNREACHABLE", ProxyError),
    -130: ("ERR_PROXY_CONNECTION_FAILED", ProxyError),
    -137: ("ERR_NAME_RESOLUTION_FAILED", DNSError),
    -200: ("ERR_CERT_COMMON_NAME_INVALID", CertificateVerifyError),
    -201: ("ERR_CERT_DATE_INVALID", CertificateVerifyError),
    -202: ("ERR_CERT_AUTHORITY_INVALID", CertificateVerifyError),
    -203: ("ERR_CERT_CONTAINS_ERRORS", CertificateVerifyError),
    -204: ("ERR_CERT_NO_REVOCATION_MECHANISM", CertificateVerifyError),
    -206: ("ERR_CERT_REVOKED", CertificateVerifyError),
    -207: ("ERR_CERT_INVALID", CertificateVerifyError),
    -208: ("ERR_CERT_WEAK_SIGNATURE_ALGORITHM", CertificateVerifyError),
    -210: ("ERR_CERT_NON_UNIQUE_NAME", CertificateVerifyError),
    -211: ("ERR_CERT_WEAK_KEY", CertificateVerifyError),
    -212: ("ERR_CERT_NAME_CONSTRAINT_VIOLATION", CertificateVerifyError),
    -213: ("ERR_CERT_VALIDITY_TOO_LONG", CertificateVerifyError),
    -214: ("ERR_CERTIFICATE_TRANSPARENCY_REQUIRED", CertificateVerifyError),
    # -215 ERR_CERT_SYMANTEC_LEGACY was removed upstream; net_error_list.h now
    # says "Error -215 was removed". Keeping a row for it would name an error
    # Chromium can no longer report, so tools/audit-net-error-names.py rejects it.
    -217: ("ERR_CERT_KNOWN_INTERCEPTION_BLOCKED", CertificateVerifyError),
    -300: ("ERR_INVALID_URL", InvalidURL),
    -301: ("ERR_DISALLOWED_URL_SCHEME", InvalidSchema),
    -302: ("ERR_UNKNOWN_URL_SCHEME", InvalidSchema),
    -310: ("ERR_TOO_MANY_REDIRECTS", TooManyRedirects),
    -311: ("ERR_UNSAFE_REDIRECT", TooManyRedirects),
    -312: ("ERR_UNSAFE_PORT", InvalidURL),
    # A malformed or absent response is requests' ConnectionError (urllib3
    # ProtocolError); only genuinely chunked framing faults are
    # ChunkedEncodingError there.
    -320: ("ERR_INVALID_RESPONSE", ConnectionError),
    -321: ("ERR_INVALID_CHUNKED_ENCODING", ChunkedEncodingError),
    -324: ("ERR_EMPTY_RESPONSE", ConnectionError),
    -325: ("ERR_RESPONSE_HEADERS_TOO_BIG", InvalidHeader),
    -336: ("ERR_NO_SUPPORTED_PROXIES", ProxyError),
    # An HTTP/2 protocol error is a transport failure, not a TLS one: the
    # handshake already succeeded. It was mapped to SSLError, which sent callers
    # looking at certificates for a stream-level problem.
    -337: ("ERR_HTTP2_PROTOCOL_ERROR", ConnectionError),
    -348: ("ERR_PAC_NOT_IN_DHCP", ProxyError),
    # -330 is what GzipSourceStream actually returns when inflate fails
    # (gzip_source_stream.cc:155,228); -371 only fires when the decoder itself
    # cannot be created. Without this row every gzip/br/zstd failure surfaced as
    # ConnectionError and `except ContentDecodingError` never matched.
    -330: ("ERR_CONTENT_DECODING_FAILED", ContentDecodingError),
    # Multiple Location headers is a redirect fault, not a decoding one.
    -350: ("ERR_RESPONSE_HEADERS_MULTIPLE_LOCATION", TooManyRedirects),
    -354: ("ERR_CONTENT_LENGTH_MISMATCH", IncompleteRead),
    # QUIC is a transport: a failed handshake or a broken QUIC session is a
    # connection error. ChunkedEncodingError (what these used to raise) names a
    # framing fault in HTTP/1.1, which is a different protocol entirely.
    -358: ("ERR_QUIC_HANDSHAKE_FAILED", ConnectionError),
    -371: ("ERR_CONTENT_DECODING_INIT_FAILED", ContentDecodingError),
    -400: ("ERR_CACHE_MISS", CacheMiss),
    -111: ("ERR_TUNNEL_CONNECTION_FAILED", ProxyError),
    -115: ("ERR_PROXY_AUTH_UNSUPPORTED", ProxyError),
    -120: ("ERR_SOCKS_CONNECTION_FAILED", ProxyError),
    -127: ("ERR_PROXY_AUTH_REQUESTED", ProxyError),
    -131: ("ERR_MANDATORY_PROXY_CONFIGURATION_FAILED", ProxyError),
    -136: ("ERR_PROXY_CERTIFICATE_INVALID", ProxyError),
    # The Core maps these onto the same MN_ERROR_PROXY category as -130,
    # so naming them here keeps the class independent of that category.
    -170: ("ERR_UNABLE_TO_REUSE_CONNECTION_FOR_PROXY_AUTH", ProxyError),
    -323: ("ERR_UNEXPECTED_PROXY_AUTH", ProxyError),
    -364: ("ERR_PROXY_AUTH_REQUESTED_WITH_NO_CONNECTION", ProxyError),
    -366: ("ERR_PROXY_HTTP_1_1_REQUIRED", ProxyError),
    # A proxy that keeps answering 407 raises this rather than the 407 itself:
    # Chromium retries an auth challenge up to kMaxRestarts (32) inside one
    # URLRequest and then fails the request. Rejected credentials therefore
    # surface as a proxy error, which is what the caller has to fix.
    -375: ("ERR_TOO_MANY_RETRIES", ProxyError),
    # The remaining proxy-class errors Chromium can report. Unmapped, each of
    # these degraded to a bare RequestException carrying only "net error -N":
    # the caller could not catch ProxyError and could not see the name, so a
    # PAC failure looked like an unrelated request fault.
    -186: ("ERR_PROXY_UNABLE_TO_CONNECT_TO_DESTINATION", ProxyError),
    -187: ("ERR_PROXY_DELEGATE_CANCELED_CONNECT_REQUEST", ProxyError),
    -188: ("ERR_PROXY_DELEGATE_CANCELED_CONNECT_RESPONSE", ProxyError),
    -327: ("ERR_PAC_SCRIPT_FAILED", ProxyError),
    -367: ("ERR_PAC_SCRIPT_TERMINATED", ProxyError),
}

_NET_ERROR_PATTERN = re.compile(r"net error (-?\d+)")


def describe_net_error(code):
    """Returns ``ERR_NAME`` for a Chromium net error code, or ``None``."""
    entry = _NET_ERRORS.get(code)
    return entry[0] if entry else None


def name_net_error(message):
    """Rewrites a Core failure string to name its net error code.

    Used where the exception class is fixed by the API shape -- a WebSocket
    failure is a ``WebSocketError`` whatever the cause -- but the message should
    still say ``ERR_UNSAFE_PORT`` rather than ``Network``.
    """
    text = str(message)
    match = _NET_ERROR_PATTERN.search(text)
    if match is None:
        return text
    code = int(match.group(1))
    named = _NET_ERRORS.get(code)
    return "%s (net error %d)" % (named[0], code) if named else text


def map_native_error(error, request=None):
    """Maps a native error string onto the public hierarchy.

    The Core reports ``minicronet::Error`` variant names, so the mapping is a
    lookup rather than a heuristic; only the redirect and timeout wordings need
    a substring test.
    """
    message = str(error)
    match = _NET_ERROR_PATTERN.search(message)
    code = int(match.group(1)) if match else None
    if code == 0:
        # net_error 0 is not a code: the Core writes it when it has no
        # errno to report. Naming it would claim a meaning Chromium never
        # assigned, so the bare category is left in place.
        code = None
    named = _NET_ERRORS.get(code) if code is not None else None
    if named is not None:
        # Replace the coarse category with the net error name: "ERR_CERT_DATE_
        # INVALID" tells the caller what to do, "Tls" does not.
        message = "%s (net error %d)" % (named[0], code)
    for needle, kind in _NATIVE_ERRORS:
        if needle in str(error):
            if named is not None and named[1] is not None:
                kind = named[1]
            return kind(message, request=request)
    if named is not None and named[1] is not None:
        return named[1](message, request=request)
    lowered = message.lower()
    if "timeout" in lowered or "timed out" in lowered:
        return Timeout(message, request=request)
    return RequestException(message, request=request)


_NATIVE_ERRORS = (
    # ABI 18. First, because the table is scanned in order and this name must
    # not be shadowed by a broader needle further down.
    ("Backpressure", WebSocketBackpressure),
    ("ProfileUnsupported", ImpersonateError),
    ("ProfileConflict", ImpersonateError),
    ("InvalidArgument", InvalidURL),
    ("UnsupportedAbi", RequestException),
    ("OutOfMemory", RequestException),
    ("InitializationFailed", RequestException),
    ("InvalidState", RequestException),
    ("Timeout", Timeout),
    ("Canceled", RequestException),
    ("Tls", SSLError),
    ("Proxy", ProxyError),
    # The Core maps every HTTP/2 and QUIC protocol error onto this one category
    # (core/source/minicronet/error_mapping.h), so the class must cover "the
    # transport broke mid-response" rather than HTTP/1.1 chunked framing. The
    # specific code above still wins when the table knows it.
    ("Protocol", ConnectionError),
    ("Redirect", TooManyRedirects),
    ("CacheMiss", RequestException),
    ("CallbackPanic", RequestException),
    ("BufferLimit", RequestException),
    ("Network", ConnectionError),
)
