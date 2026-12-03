"""Type surface of :mod:`chrome_client._python_impl.header_plan`.

The measured Chrome 158 header plans.  These tables are facade data: the Core
owns the HTTP/TLS implementation, but the Python layer selects the captured
header set and its order for a request whose context is known.
"""

from typing import Any, Iterable, List, Optional, Sequence, Tuple

NAVIGATION_DOCUMENT_ORDER: Tuple[str, ...]
NAVIGATION_CLICK_ORDER: Tuple[str, ...]
IMAGE_ORDER: Tuple[str, ...]
FETCH_CORS_ORDER: Tuple[str, ...]
FETCH_CORS_POST_ORDER: Tuple[str, ...]
SIGNED_FETCH_ORDER: Tuple[str, ...]
SIGNED_OKLINK_ORDER: Tuple[str, ...]
MEDIA_VIDEO_ORDER: Tuple[str, ...]
MEDIA_AUDIO_ORDER: Tuple[str, ...]
FORM_NAVIGATION_ORDER: Tuple[str, ...]
CONTEXTS: Tuple[str, ...]
NAVIGATION_ACCEPT: str
IMAGE_ACCEPT: str
FETCH_ACCEPT: str
FORM_ACCEPT: str


def normalize_context(value: Optional[str]) -> Optional[str]:
    """Maps a caller spelling onto one of :data:`CONTEXTS`.

    Args:
        value: ``None``, or a context name or documented alias.

    Returns:
        The canonical context name, or ``None`` when no override was supplied.

    Raises:
        TypeError: The value is not a string or ``None``.
        ValueError: The spelling is not one of :data:`CONTEXTS` or its aliases.
    """
    ...


def infer_context(method: Optional[str], url: Optional[str],
                  request_context: Optional[str] = None,
                  json_body: bool = False, stream: bool = False,
                  headers: Any = None) -> str:
    """Picks the measured context when the caller did not name one.

    Args:
        method: HTTP method, in any case.
        url: Absolute request URL.
        request_context: Explicit context override, if any.
        json_body: Whether ``json=`` produced the request body.
        stream: Whether the response is requested as a stream.
        headers: Caller headers as a mapping or ``(name, value)`` pairs.

    Returns:
        One of :data:`CONTEXTS`.
    """
    ...


def major_of(profile: Optional[str]) -> Optional[int]:
    """Returns the major for a canonical ``chrome_<major>`` name.

    Args:
        profile: A canonical profile name, or ``None``.

    Returns:
        The major as an int, or ``None`` for an unparsable name.
    """
    ...


def build_plan(profile: Optional[str], context: str, method: str, url: str,
               caller_headers: Iterable[Tuple[str, Any]] = (),
               json_body: bool = False, data_body: bool = False,
               suppressed: Iterable[str] = (),
               accept_language: Optional[str] = None,
               platform: Optional[str] = None
               ) -> Optional[List[Tuple[str, Any]]]:
    """Builds the ordered pairs Chrome 158 would put in its extra-header block.

    Args:
        profile: A canonical ``chrome_<major>`` name.
        context: One of :data:`CONTEXTS`, already normalised.
        method: HTTP method, used only for body and Origin defaults.
        url: Absolute URL, used for Origin.
        caller_headers: Caller pairs, already stripped of Core-owned fields.
        json_body: Whether ``json=`` produced the body.
        data_body: Whether a form-encoded body was produced.
        suppressed: Lower-case names the caller explicitly deleted.
        accept_language: Accept-Language override, or ``None``.
        platform: Platform identity used for client hints, or ``None``.

    Returns:
        The measured ordered pairs, or ``None`` when the profile is not the
        one this table was captured from.
    """
    ...
