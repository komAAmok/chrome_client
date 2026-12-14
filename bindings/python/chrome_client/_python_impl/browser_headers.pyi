"""Type surface of :mod:`chrome_client._python_impl.browser_headers`.

Builds the ordered header list one pinned profile would send, from the captures
in :mod:`chrome_client._python_impl.client_hints`. ``CAPTURED_HEADERS`` was
captured on a Windows desktop and is also the default platform, so a caller that
names no platform gets it byte for byte. Naming ``"linux"`` overlays the same
release's Linux identity (``LINUX_IDENTITIES``); the Windows and macOS identity
strings are read out of the Core, never derived here.
"""

from typing import List, Optional, Sequence, Tuple


def _platform_identity(
    platform: str = ...,
) -> Tuple[str, str]:
    """The User-Agent group and sec-ch-ua-platform, read out of the Core.

    Both strings come from ``mn_platform_user_agent_group`` and
    ``mn_platform_hint`` rather than from a local derivation: the Core decides
    them from the flags it was compiled with, so reading them is what keeps the
    two sides from disagreeing on a host whose architecture differs from the
    loaded artifact.

    Args:
        platform: ``"auto"``, ``"windows"``, ``"macos"`` or ``"linux"``.

    Returns:
        A ``(group, hint)`` pair; *hint* includes the quotes Chrome writes.

    Raises:
        UnsupportedFeature: The loaded Core predates ABI v14.
    """
    ...


def _platform_token(platform: str = ...) -> str:
    """The parenthesised platform group a host-native UA carries."""
    ...


def _sec_ch_ua_platform(platform: str = ...) -> str:
    """The quoted ``sec-ch-ua-platform`` value for this host."""
    ...


def _effective_platform(platform: Optional[str] = None) -> str:
    """Resolves the platform a header set has to claim.

    Args:
        platform: ``None`` (Windows, the captured platform), ``"auto"`` (the
            host, answered by the Core), ``"windows"``, ``"macos"`` or
            ``"linux"``.

    Returns:
        ``"windows"``, ``"macos"`` or ``"linux"``.

    Raises:
        UnsupportedFeature: ``"auto"`` was asked for and the Core cannot answer.
    """
    ...


def profile_major(profile: Optional[str]) -> Optional[int]:
    """Parses the major version out of a canonical profile name.

    Args:
        profile: A ``chrome_<major>`` name, already normalised.

    Returns:
        The major as an int, or ``None`` when the name is not one of the pinned
        profiles.
    """
    ...


def default_accept_language(profile: Optional[str],
                            platform: Optional[str] = None) -> Optional[str]:
    """Returns the ``Accept-Language`` the profile's build of *platform* sends.

    Args:
        profile: A ``chrome_<major>`` name, or ``None``.
        platform: The engine's platform identity; ``None`` is Windows.

    Returns:
        The header value, or ``None`` when *profile* is not a pinned profile.
    """
    ...


def browser_headers(profile: Optional[str],
                    accept_language: Optional[str] = None,
                    platform: Optional[str] = None) -> List[Tuple[str, str]]:
    """Returns the ordered headers Chrome of *profile* would send.

    Args:
        profile: A ``chrome_<major>`` name, or ``None`` for no browser headers.
        accept_language: Overrides the profile's own ``Accept-Language``.
        platform: ``None`` for the captured Windows values, ``"linux"`` for that
            release's Linux identity, ``"auto"`` for the host platform.

    Returns:
        A list of ``(name, value)`` pairs in capture order, or an empty list when
        *profile* is not a pinned profile.
    """
    ...


SEEDED_HEADERS: Tuple[Tuple[str, str], ...]


def full_header_order(profile: Optional[str]) -> Sequence[str]:
    """Emission order with slots for headers no capture can contain.

    Pragma and Cache-Control precede the captured block, because Chromium sets
    them before merging extra headers (the captured block is those extra
    headers).

    Args:
        profile: A ``chrome_<major>`` name, or ``None``.

    Returns:
        The captured order with the seeded slots prepended, or an empty
        sequence for an unknown profile (matching :func:`header_order`).
    """
    ...


def header_order(profile: Optional[str]) -> Sequence[str]:
    """Returns the order the profile browser emits its headers in.

    Args:
        profile: A ``chrome_<major>`` name, or ``None``.

    Returns:
        The header names in capture order, or an empty sequence when *profile* is
        not a pinned profile.
    """
    ...