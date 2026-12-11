"""Module-level API.

``requests`` creates a throwaway ``Session`` for every module-level call.  That
is not viable here: one session owns a Chromium ``URLRequestContext`` with its own
threads, socket pools, and caches, so a per-call session would cost megabytes and
a thread spin-up per request.

So ``chrome_client.get(...)`` and friends share one process-wide session.  The
deliberate consequence is that module-level calls also share a connection pool
and a cookie store, unlike requests.  Use an explicit ``Session`` when isolation
matters, and ``close_shared_session()`` to drop the shared one.

The shared session is built with ``cache=False``.  A module-level call is the
one-shot shape requests offers, and requests does not cache: the cache
transaction costs about 0.20 ms per response that nothing will read unless the
same URL is fetched again.  When it is, a hit saves about 0.35 ms -- so a
caller that repeats URLs should hold a ``Session(cache=True)``, which is the
default for a session built by hand.  Measured on a 4 KB keep-alive fixture,
200 requests per cell, in-memory cache.
"""

import os
import threading

from .sessions import AsyncSession, Session

#: Constructor-only options; passing one of these builds a private session for
#: that call rather than reconfiguring the shared one.
#:
#: ``max_clients`` and ``max_active_streams`` are deliberately absent: they are
#: ``AsyncSession`` options and ``Session`` does not accept them. Listing them
#: here forwarded them to ``Session(**constructor)``, so
#: ``chrome_client.get(url, max_clients=2)`` raised TypeError instead of being
#: accepted for curl_cffi parity.
#:
#: ``impersonate`` is deliberately absent too. It has a per-call form
#: (``Session.request(..., impersonate=)``), so routing it through the
#: constructor built a private session -- and a fresh Chromium context -- per
#: call: measured 8.60 ms/req against 2.66 ms/req for the same profile on the
#: shared session. It used to be listed here because the per-call path did not
#: inject the captured header set (four bare headers on Chrome TLS); that is
#: fixed where it belonged, in ``_prepare_call``, and the wire test is in
#: tests/test_per_call_impersonate.py. ``platform`` has no per-call form and
#: stays.
_SESSION_ONLY = ("base_url", "default_headers", "trust_env", "max_engines",
                 "user_agent", "accept_language", "cache", "response_class",
                 # header_policy configures the session, not one call: the strict
                 # refusal for a hop-by-hop field is what the caller is opting out
                 # of, and the refusal message recommends exactly this spelling.
                 # Without it here, chrome_client.requests.post(...,
                 # header_policy="drop") raised TypeError from Session.request,
                 # so the advice in the message was unreachable from the
                 # module-level API (measured on the 0.2.18 wheel).
                 "proxy_auth", "platform", "header_policy")

#: Options curl_cffi accepts that the synchronous path has no equivalent for.
#: Dropped rather than forwarded: ``Session`` would reject the keyword.
_IGNORED_ON_SYNC_PATH = ("max_clients", "max_active_streams")

_lock = threading.Lock()
_shared = {"session": None, "pid": None}


def shared_session():
    """Returns the process-wide session, creating it on first use.

    Built with ``cache=False``: see the module docstring. A caller that wants
    the HTTP cache at module level builds ``session(cache=True)``, or holds a
    ``Session`` of its own.

    The pid check makes a forked child build its own: Chromium's threads do not
    survive ``fork()``.
    """
    with _lock:
        current = os.getpid()
        if _shared["session"] is None or _shared["pid"] != current:
            _shared["session"] = Session(cache=False)
            _shared["pid"] = current
        return _shared["session"]


def close_shared_session():
    with _lock:
        session = _shared["session"]
        _shared["session"] = None
        _shared["pid"] = None
    if session is not None:
        session.close()


def session(**kwargs):
    """Creates a synchronous :class:`Session` with the supplied defaults."""
    return Session(**kwargs)


def async_session(**kwargs):
    """Creates an :class:`AsyncSession`; accepts the async concurrency limits."""
    return AsyncSession(**kwargs)


def request(method, url, **kwargs):
    """Sends one request; keyword options match :meth:`Session.request`.

    Constructor-only options such as ``base_url`` and ``max_engines`` create a
    private session for this call. Other calls reuse the process-wide session.
    """
    # Only a value actually supplied builds a private session; `params=None` from
    # the `get()` shim must not cost a whole Chromium context. The test is
    # presence, not truthiness: `trust_env=False` and `cache=False` are
    # meaningful values, and dropping them silently fell back to the shared
    # session's defaults -- the one thing this facade promises never to do.
    constructor = {name: kwargs.pop(name) for name in _SESSION_ONLY
                   if name in kwargs and kwargs[name] is not None}
    # curl_cffi accepts these on every verb, but there is no synchronous
    # equivalent, so they are accepted and dropped rather than raising.
    for name in _IGNORED_ON_SYNC_PATH:
        kwargs.pop(name, None)
    if constructor:
        with Session(**constructor) as private:
            return private.request(method, url, **kwargs)
    return shared_session().request(method, url, **kwargs)


def get(url, params=None, **kwargs):
    return request("GET", url, params=params, **kwargs)


def options(url, **kwargs):
    return request("OPTIONS", url, **kwargs)


def head(url, **kwargs):
    kwargs.setdefault("allow_redirects", False)
    return request("HEAD", url, **kwargs)


def post(url, data=None, json=None, **kwargs):
    return request("POST", url, data=data, json=json, **kwargs)


def put(url, data=None, **kwargs):
    return request("PUT", url, data=data, **kwargs)


def patch(url, data=None, **kwargs):
    return request("PATCH", url, data=data, **kwargs)


def delete(url, **kwargs):
    return request("DELETE", url, **kwargs)


def trace(url, **kwargs):
    return request("TRACE", url, **kwargs)


def query(url, **kwargs):
    return request("QUERY", url, **kwargs)
