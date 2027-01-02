"""Transport adapters.

``requests`` exposes adapters as the mount point for third-party transports
(``requests_mock``, retry policies, test doubles).  That extension point is kept:
``Session.send`` and ``AsyncSession.send`` delegate to a mounted adapter whose
``send`` is not ``HTTPAdapter``'s, so code that mounts a custom adapter keeps
working.  An adapter is synchronous even under ``AsyncSession``; its response is
adapted to ``AsyncResponse`` for the async caller.

``HTTPAdapter`` itself is a marker.  Its urllib3 pool arguments are recorded but
cannot be honoured: Chromium owns the socket pools, and reporting otherwise would
be a lie.
"""


class BaseAdapter(object):
    def __init__(self):
        super(BaseAdapter, self).__init__()

    def send(self, request, stream=False, timeout=None, verify=True, cert=None,
             proxies=None):
        raise NotImplementedError

    def close(self):
        raise NotImplementedError


class HTTPAdapter(BaseAdapter):
    """Default adapter; a marker that the Core should handle the request.

    Chromium owns connection limits. Set the Session's ``max_engines`` option
    to bound the number of contexts.
    """

    __attrs__ = ["config"]

    def __init__(self):
        super(HTTPAdapter, self).__init__()
        self.config = {}
        self.proxy_manager = {}

    def __repr__(self):
        return "<%s>" % type(self).__name__

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        return None

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        return self.proxy_manager.setdefault(proxy, {})

    def cert_verify(self, conn, url, verify, cert):
        return None

    def build_response(self, request, response):
        return response

    def send(self, request, stream=False, timeout=None, verify=True, cert=None,
             proxies=None):
        # Never called: `Session.send` recognises this class and uses the Core.
        raise NotImplementedError(
            "HTTPAdapter is a marker; the Chromium Core performs the transfer")

    def close(self):
        self.proxy_manager.clear()
