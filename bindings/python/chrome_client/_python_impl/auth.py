"""Authentication handlers, matching ``requests.auth``."""

import base64
import hashlib
import os
import re
import threading
import time
from urllib.parse import urlparse

from .exceptions import StreamConsumedError, UnrewindableBodyError, UnsupportedFeature


def _basic_auth_str(username, password):
    if isinstance(username, str):
        username = username.encode("latin1")
    if isinstance(password, str):
        password = password.encode("latin1")
    token = base64.b64encode(b":".join((username, password))).strip()
    return "Basic " + token.decode("ascii")


class AuthBase(object):
    """Base class for authentication handlers."""

    def __call__(self, request):
        raise NotImplementedError("Auth hooks must be callable")


class HTTPBasicAuth(AuthBase):
    def __init__(self, username, password):
        self.username = username
        self.password = password

    def __eq__(self, other):
        return (self.username == getattr(other, "username", None)
                and self.password == getattr(other, "password", None))

    def __ne__(self, other):
        return not self == other

    def __call__(self, request):
        request.headers["Authorization"] = _basic_auth_str(self.username, self.password)
        return request


class HTTPProxyAuth(HTTPBasicAuth):
    def __call__(self, request):
        request.headers["Proxy-Authorization"] = _basic_auth_str(self.username,
                                                                 self.password)
        return request


#: Effective ports, so that ``https://host`` and ``https://host:443`` are one
#: protection space.
_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}


def _origin(url):
    """Scheme, host and effective port of ``url``: the part of a protection
    space (RFC 7235 §2.2) a client knows before a challenge names its realm."""
    parts = urlparse(url)
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is None:
        port = _DEFAULT_PORTS.get(parts.scheme.lower())
    return (parts.scheme.lower(), (parts.hostname or "").lower(), port)


class HTTPDigestAuth(AuthBase):
    """Digest auth over a single challenge round trip.

    Unlike requests this cannot hook the 401 response transparently, because the
    Core follows and completes the request itself.  Use ``handle_401`` from a
    ``response`` hook, wrapping it so the session is bound::

        auth = HTTPDigestAuth("user", "password")
        session.get(url, auth=auth,
                    hooks={"response": lambda r: auth.handle_401(r, session)})

    Passing ``auth.handle_401`` itself does not work: a hook is called with the
    response alone, so the method's ``session`` parameter would be missing.
    """

    def __init__(self, username, password):
        self.username = username
        self.password = password
        #: Per thread, the way ``requests`` keeps its digest state and its 401
        #: counter: one handler is commonly shared by every request of a
        #: session, and the challenge, its nonce count and the retry guard each
        #: describe one thread's conversation with one server. Kept on the
        #: object, a second thread's first request went out with the first
        #: thread's challenge and counted the same nonce again, and a 401
        #: arriving on another thread while a retry was in flight came back
        #: unanswered (measured: that thread was handed its challenge as the
        #: final answer).
        self._local = threading.local()

    def _init_state(self):
        """Per-thread defaults, set the first time a thread touches the state."""
        if not getattr(self._local, "ready", False):
            self._local.chal = {}
            self._local.nonce_count = 0
            self._local.last_nonce = ""
            self._local.space = None
            #: Body position captured before the request is sent. A retry
            #: (the 401 round trip) copies the PreparedRequest and would
            #: otherwise reuse a consumed file object, sending an empty body.
            self._local.pos = None
            self._local.ready = True

    @property
    def chal(self):
        """The parsed challenge, ``{}`` until :meth:`parse_challenge` runs."""
        self._init_state()
        return self._local.chal

    @chal.setter
    def chal(self, value):
        self._init_state()
        self._local.chal = value

    @property
    def nonce_count(self):
        """How many headers the current nonce has been used for on this thread."""
        self._init_state()
        return self._local.nonce_count

    @nonce_count.setter
    def nonce_count(self, value):
        self._init_state()
        self._local.nonce_count = value

    @property
    def last_nonce(self):
        """The nonce the last header on this thread was built with."""
        self._init_state()
        return self._local.last_nonce

    @last_nonce.setter
    def last_nonce(self, value):
        self._init_state()
        self._local.last_nonce = value

    @property
    def _space(self):
        """The origin the current challenge came from, ``None`` if unknown."""
        self._init_state()
        return self._local.space

    def parse_challenge(self, header, url=None):
        """Parses a ``WWW-Authenticate: Digest ...`` header.

        ``url`` is the request the challenge answered. It fixes the protection
        space the challenge is good for, which is what :meth:`__call__` checks
        before it sends a pre-emptive header; without it none is sent.
        """
        if not header or not header.lower().startswith("digest "):
            return {}
        pattern = re.compile(r'(\w+)=(?:"([^"]*)"|([^,]*))')
        self.chal = {name: (quoted if quoted else bare).strip()
                     for name, quoted, bare in pattern.findall(header[7:])}
        self._init_state()
        self._local.space = _origin(url) if url is not None else None
        return self.chal

    def build_header(self, method, url):
        chal = self.chal
        if not chal:
            raise UnsupportedFeature(
                "HTTPDigestAuth needs the WWW-Authenticate challenge; call "
                "parse_challenge() with the 401 response header first")
        realm = chal.get("realm", "")
        nonce = chal.get("nonce", "")
        qop = chal.get("qop")
        algorithm = (chal.get("algorithm") or "MD5").upper()
        opaque = chal.get("opaque")
        digest_mod = {"MD5": hashlib.md5, "MD5-SESS": hashlib.md5,
                      "SHA": hashlib.sha1, "SHA-256": hashlib.sha256,
                      "SHA-256-SESS": hashlib.sha256,
                      "SHA-512": hashlib.sha512}.get(algorithm)
        if digest_mod is None:
            raise UnsupportedFeature("unsupported digest algorithm %r" % (algorithm,))

        def hash_utf8(value):
            return digest_mod(value.encode("utf-8")).hexdigest()

        path = urlparse(url).path or "/"
        query = urlparse(url).query
        if query:
            path = path + "?" + query
        a1 = "%s:%s:%s" % (self.username, realm, self.password)
        a2 = "%s:%s" % (method.upper(), path)
        ha1 = hash_utf8(a1)
        ha2 = hash_utf8(a2)
        if nonce == self.last_nonce:
            self.nonce_count += 1
        else:
            self.nonce_count = 1
        self.last_nonce = nonce
        ncvalue = "%08x" % self.nonce_count
        cnonce = hashlib.sha1(
            ("%s:%s:%s:%s" % (self.nonce_count, nonce, time.ctime(),
                              os.urandom(8))).encode("utf-8")).hexdigest()[:16]
        if algorithm.endswith("-SESS"):
            ha1 = hash_utf8("%s:%s:%s" % (ha1, nonce, cnonce))
        # ``qop`` is a comma-separated list of what the server accepts, and
        # only "auth" can be computed here: "auth-int" hashes the request body,
        # which this layer does not see. Testing ``qop is None`` treated every
        # non-empty value as "auth", so a server offering only ``qop="auth-int"``
        # received a header labelled qop="auth" and rejected it. Measured:
        # qop="auth-int" produced qop="auth" in the emitted header.
        offered = [item.strip() for item in (qop or "").split(",") if item.strip()]
        if not offered:
            response = hash_utf8("%s:%s:%s" % (ha1, nonce, ha2))
            use_qop = None
        elif "auth" in offered:
            # RFC 7616 §3.4.1: with qop the KD input is
            # HA1:nonce:nc:cnonce:qop:HA2.  Omitting the qop value still
            # produces a well-formed header, so the failure surfaced as a
            # plain 401 from every qop server and looked like bad credentials.
            # Pinned against the RFC 2617 §3.5 vector, which this reproduces
            # only with "auth" in the input (6629fae49393a05397450978507c4ef1).
            response = hash_utf8("%s:%s:%s:%s:%s:%s" % (
                ha1, nonce, ncvalue, cnonce, "auth", ha2))
            use_qop = "auth"
        else:
            raise UnsupportedFeature(
                "the server offers qop=%s only; this client can compute \"auth\" "
                "but not \"auth-int\" (it would need the request body, which the "
                "Core does not expose to this layer)" % (qop,))
        parts = ['username="%s"' % self.username, 'realm="%s"' % realm,
                 'nonce="%s"' % nonce, 'uri="%s"' % path, 'response="%s"' % response]
        if opaque:
            parts.append('opaque="%s"' % opaque)
        if chal.get("algorithm"):
            parts.append("algorithm=%s" % chal["algorithm"])
        if use_qop:
            parts.append('qop="%s", nc=%s, cnonce="%s"' % (use_qop, ncvalue, cnonce))
        return "Digest " + ", ".join(parts)

    def __call__(self, request):
        # Pre-emptive headers only inside the protection space the challenge
        # came from. The realm is known only from a challenge, so the origin
        # decides; another realm on the same origin answers 401 and its
        # challenge replaces this one. Before this check the header went to
        # every URL of the session once any server had asked (measured: a
        # plain 200 endpoint on another port received it).
        self._init_state()
        body = getattr(request, "body", None)
        tell = getattr(body, "tell", None)
        self._local.pos = None
        if callable(tell):
            try:
                self._local.pos = tell()
            except (OSError, ValueError):
                # A non-seekable file-like object has no reusable position.
                # The retry below will refuse to resend it rather than send
                # a silently truncated body.
                pass
        if self.chal and self._space == _origin(request.url):
            request.headers["Authorization"] = self.build_header(request.method,
                                                                 request.url)
        return request

    def handle_401(self, response, session, **kwargs):
        """Retries a 401 with the challenge applied; usable as a response hook.

        Must be bound to the session it retries on -- see the class docstring
        for the wrapper form.
        """
        if response.status_code != 401 or getattr(self._local, "retrying", False):
            # A 401 for the request this handler just retried is the final
            # answer, not a new challenge. Retrying again would re-enter here
            # through ``session.send``'s own hook dispatch, forever.
            return response
        chal = self.parse_challenge(response.headers.get("www-authenticate", ""),
                                    response.url)
        if not chal:
            # Not a Digest challenge, and a challenge kept from another
            # response is not for this server: retrying with it sent that
            # server the other server's realm and nonce, and the digest
            # derived from them.
            return response
        request = response.request
        pos = getattr(self._local, "pos", None)
        if getattr(request, "stream_body", False):
            # ``bytes`` bodies are replayed by value; a stream has to be
            # rewound. A generator has no position at all, so retrying it
            # would silently send an empty or partial body -- the failure the
            # 401 then reports looks like bad credentials.
            body = getattr(request, "body", None)
            seek = getattr(body, "seek", None)
            if pos is None or not callable(seek):
                raise UnrewindableBodyError(
                    "the request body cannot be rewound for the Digest retry")
            try:
                seek(pos)
            except (OSError, ValueError) as error:
                raise UnrewindableBodyError(
                    "the request body cannot be rewound for the Digest retry") from error
        retry = request.copy()
        retry.headers["Authorization"] = self.build_header(retry.method, retry.url)
        # The challenge body belongs to the request being discarded. Drain it so
        # ``history[0].content`` still answers (requests allows that), then close
        # it: a streamed 401 left open would hold its connection for as long as
        # the retried response keeps its history.
        try:
            response.content
        except StreamConsumedError:
            pass
        response.close()
        self._local.retrying = True
        try:
            retried = session.send(retry, **kwargs)
        finally:
            self._local.retrying = False
        retried.history = list(response.history) + [response]
        return retried


def build_auth(auth):
    """Normalises the ``auth=`` argument to a callable, as requests does."""
    if auth is None or callable(auth):
        return auth
    if isinstance(auth, (tuple, list)) and len(auth) == 2:
        return HTTPBasicAuth(auth[0], auth[1])
    raise TypeError("auth must be None, a 2-tuple, or a callable")
