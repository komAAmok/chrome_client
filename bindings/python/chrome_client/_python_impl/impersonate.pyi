"""Type surface of :mod:`chrome_client.impersonate`.

The Core pins Chrome profiles (``chrome_86`` .. ``chrome_159``) and exposes
capture-derived Windows Edge, Brave and Opera cells. Opera ids use the product
major; H3 is unavailable for ``opera_76`` .. ``opera_85`` and ``opera_136`` ..
``opera_142``.
Everything about the TLS ClientHello, the HTTP/2 SETTINGS and priority frames,
and the HTTP/3 transport parameters comes from that profile; there is no knob
that bends one profile into another.

Chrome profiles own the default request header set: each pinned major carries the
exact ordered list its own Chrome build sent, captured in
``profiles/chrome_<major>/h1/captures.json``.  ``Sec-Fetch-*`` and
``sec-ch-ua*`` are part of that set because the ``services/network`` URLLoader
factory layer that generates them in Chrome is above the ``net`` layer this
Core builds on, so the ``net`` layer cannot produce them by itself.

That is why ``ja3``, ``akamai``, ``perk`` and most ``extra_fp`` fields raise
:class:`~chrome_client.exceptions.UnsupportedFeature` instead of being ignored:
accepting a JA3 string and then sending Chromium's own ClientHello would report
a fidelity this build does not have.

The ``Literal`` aliases below are the point of this stub: hovering
``impersonate=`` or ``http_version=`` in an IDE lists every value the runtime
accepts, and completion offers them.
"""

from typing import Any, Dict, List, Mapping, Optional, Tuple, Union

from typing_extensions import Final, Literal, TypeAlias

#: Highest pinned profile; the profile a session uses when ``impersonate`` is
#: omitted.
LATEST_CHROME: Final[int]
#: Lowest pinned profile.
OLDEST_CHROME: Final[int]
#: Bare family names are rejected. Exact family majors are accepted only when
#: their capture-derived platform cell is present in the Core catalog.

#: Canonical profile identifiers, ``chrome_86`` .. ``chrome_159``.
#:
#: This is the spelling to prefer: it names the exact Chromium major whose
#: wire behaviour was captured and verified.
ChromeProfileName: TypeAlias = Literal[
    "chrome_86", "chrome_87", "chrome_88", "chrome_89",
    "chrome_90", "chrome_91", "chrome_92", "chrome_93",
    "chrome_94", "chrome_95", "chrome_96", "chrome_97",
    "chrome_98", "chrome_99", "chrome_100", "chrome_101",
    "chrome_102", "chrome_103", "chrome_104", "chrome_105",
    "chrome_106", "chrome_107", "chrome_108", "chrome_109",
    "chrome_110", "chrome_111", "chrome_112", "chrome_113",
    "chrome_114", "chrome_115", "chrome_116", "chrome_117",
    "chrome_118", "chrome_119", "chrome_120", "chrome_121",
    "chrome_122", "chrome_123", "chrome_124", "chrome_125",
    "chrome_126", "chrome_127", "chrome_128", "chrome_129",
    "chrome_130", "chrome_131", "chrome_132", "chrome_133",
    "chrome_134", "chrome_135", "chrome_136", "chrome_137",
    "chrome_138", "chrome_139", "chrome_140", "chrome_141",
    "chrome_142", "chrome_143", "chrome_144", "chrome_145",
    "chrome_146", "chrome_147", "chrome_148", "chrome_149",
    "chrome_150", "chrome_151", "chrome_152", "chrome_153",
    "chrome_154", "chrome_155", "chrome_156", "chrome_157",
    "chrome_158", "chrome_159",
]

#: curl-cffi's spelling of the same profiles, without the underscore
#: (``chrome110``). Accepted as an alias so ports of curl_cffi code run
#: unchanged; ``normalize_impersonate()`` maps it onto the canonical name.
ChromeProfileAlias: TypeAlias = Literal[
    "chrome86", "chrome87", "chrome88", "chrome89",
    "chrome90", "chrome91", "chrome92", "chrome93",
    "chrome94", "chrome95", "chrome96", "chrome97",
    "chrome98", "chrome99", "chrome100", "chrome101",
    "chrome102", "chrome103", "chrome104", "chrome105",
    "chrome106", "chrome107", "chrome108", "chrome109",
    "chrome110", "chrome111", "chrome112", "chrome113",
    "chrome114", "chrome115", "chrome116", "chrome117",
    "chrome118", "chrome119", "chrome120", "chrome121",
    "chrome122", "chrome123", "chrome124", "chrome125",
    "chrome126", "chrome127", "chrome128", "chrome129",
    "chrome130", "chrome131", "chrome132", "chrome133",
    "chrome134", "chrome135", "chrome136", "chrome137",
    "chrome138", "chrome139", "chrome140", "chrome141",
    "chrome142", "chrome143", "chrome144", "chrome145",
    "chrome146", "chrome147", "chrome148", "chrome149",
    "chrome150", "chrome151", "chrome152", "chrome153",
    "chrome154", "chrome155", "chrome156", "chrome157",
    "chrome158", "chrome159",
]

#: Everything ``impersonate=`` accepts. At the session level ``None`` (i.e. the
#: option omitted) means the newest profile this build ships, and ``""`` means
#: the linked revision's own defaults (no profile).
#:
#: The bare family names ``"chrome"`` and ``"chromium"`` are **not** accepted.
#: They would resolve to whichever profile this build ships last, so a caller's
#: fingerprint would change whenever a profile is added -- silently, and without
#: the caller asking. Name the exact major you audited.
#:
#: Anything else -- ``edge99``, ``safari17_0``, ``firefox133``, ``chrome_200``,
#: ``tor_145`` -- raises :class:`~chrome_client.exceptions.ImpersonateError`
#: rather than being silently downgraded to Chrome.
FamilyProfileName: TypeAlias = Literal[
    "brave_100", "brave_101", "brave_102", "brave_103",
    "brave_104", "brave_105", "brave_106", "brave_107",
    "brave_108", "brave_109", "brave_110", "brave_111",
    "brave_112", "brave_113", "brave_114", "brave_115",
    "brave_116", "brave_117", "brave_118", "brave_119",
    "brave_120", "brave_121", "brave_122", "brave_123",
    "brave_124", "brave_125", "brave_126", "brave_127",
    "brave_128", "brave_129", "brave_130", "brave_131",
    "brave_132", "brave_133", "brave_134", "brave_135",
    "brave_136", "brave_137", "brave_138", "brave_139",
    "brave_140", "brave_141", "brave_142", "brave_143",
    "brave_144", "brave_145", "brave_146", "brave_147",
    "brave_148", "brave_149", "brave_150", "brave_151",
    "brave_152", "brave_153", "brave_154", "brave_155",
    "brave_156", "brave_157", "brave_158", "brave_159",
    "brave_97", "brave_98", "brave_99", "edge_100",
    "edge_101", "edge_102", "edge_103", "edge_104",
    "edge_114", "edge_115", "edge_116", "edge_117",
    "edge_118", "edge_119", "edge_120", "edge_121",
    "edge_122", "edge_123", "edge_124", "edge_125",
    "edge_126", "edge_127", "edge_128", "edge_129",
    "edge_130", "edge_131", "edge_132", "edge_133",
    "edge_134", "edge_135", "edge_136", "edge_137",
    "edge_138", "edge_139", "edge_140", "edge_141",
    "edge_142", "edge_143", "edge_144", "edge_145",
    "edge_146", "edge_147", "edge_148", "edge_149",
    "edge_150", "edge_151", "edge_152", "edge_153",
    "edge_154", "edge_155", "edge_156", "edge_157",
    "edge_158", "edge_159", "edge_95", "edge_96",
    "edge_97", "edge_98", "edge_99", "opera_100",
    "opera_101", "opera_102", "opera_103", "opera_104",
    "opera_105", "opera_106", "opera_107", "opera_108",
    "opera_109", "opera_110", "opera_111", "opera_112",
    "opera_113", "opera_114", "opera_115", "opera_116",
    "opera_117", "opera_118", "opera_119", "opera_120",
    "opera_121", "opera_122", "opera_123", "opera_124",
    "opera_125", "opera_126", "opera_127", "opera_128",
    "opera_129", "opera_130", "opera_131", "opera_132",
    "opera_133", "opera_134", "opera_135", "opera_136",
    "opera_137", "opera_138", "opera_139", "opera_140",
    "opera_141", "opera_142", "opera_76", "opera_77",
    "opera_78", "opera_79", "opera_80", "opera_81",
    "opera_82", "opera_83", "opera_84", "opera_85",
    "opera_86", "opera_87", "opera_88", "opera_89",
    "opera_90", "opera_91", "opera_92", "opera_93",
    "opera_94", "opera_95", "opera_96", "opera_97",
    "opera_98", "opera_99",
]

FamilyProfileAlias: TypeAlias = Literal[
    "brave100", "brave101", "brave102", "brave103",
    "brave104", "brave105", "brave106", "brave107",
    "brave108", "brave109", "brave110", "brave111",
    "brave112", "brave113", "brave114", "brave115",
    "brave116", "brave117", "brave118", "brave119",
    "brave120", "brave121", "brave122", "brave123",
    "brave124", "brave125", "brave126", "brave127",
    "brave128", "brave129", "brave130", "brave131",
    "brave132", "brave133", "brave134", "brave135",
    "brave136", "brave137", "brave138", "brave139",
    "brave140", "brave141", "brave142", "brave143",
    "brave144", "brave145", "brave146", "brave147",
    "brave148", "brave149", "brave150", "brave151",
    "brave152", "brave153", "brave154", "brave155",
    "brave156", "brave157", "brave158", "brave159",
    "brave97", "brave98", "brave99", "edge100",
    "edge101", "edge102", "edge103", "edge104",
    "edge114", "edge115", "edge116", "edge117",
    "edge118", "edge119", "edge120", "edge121",
    "edge122", "edge123", "edge124", "edge125",
    "edge126", "edge127", "edge128", "edge129",
    "edge130", "edge131", "edge132", "edge133",
    "edge134", "edge135", "edge136", "edge137",
    "edge138", "edge139", "edge140", "edge141",
    "edge142", "edge143", "edge144", "edge145",
    "edge146", "edge147", "edge148", "edge149",
    "edge150", "edge151", "edge152", "edge153",
    "edge154", "edge155", "edge156", "edge157",
    "edge158", "edge159", "edge95", "edge96",
    "edge97", "edge98", "edge99", "opera100",
    "opera101", "opera102", "opera103", "opera104",
    "opera105", "opera106", "opera107", "opera108",
    "opera109", "opera110", "opera111", "opera112",
    "opera113", "opera114", "opera115", "opera116",
    "opera117", "opera118", "opera119", "opera120",
    "opera121", "opera122", "opera123", "opera124",
    "opera125", "opera126", "opera127", "opera128",
    "opera129", "opera130", "opera131", "opera132",
    "opera133", "opera134", "opera135", "opera136",
    "opera137", "opera138", "opera139", "opera140",
    "opera141", "opera142", "opera76", "opera77",
    "opera78", "opera79", "opera80", "opera81",
    "opera82", "opera83", "opera84", "opera85",
    "opera86", "opera87", "opera88", "opera89",
    "opera90", "opera91", "opera92", "opera93",
    "opera94", "opera95", "opera96", "opera97",
    "opera98", "opera99",
]

Impersonate: TypeAlias = Union[ChromeProfileName, ChromeProfileAlias, FamilyProfileName, FamilyProfileAlias]

#: ``http_version=`` pins the protocol instead of letting Chromium negotiate
#: through Alt-Svc and ALPN. ``None``/``""``/``"native"``/``"auto"`` all mean
#: "negotiate"; ``int`` and ``float`` spellings are accepted so
#: ``CurlHttpVersion.V2_0``-style constants and ``2.0`` both work.
HttpVersion: TypeAlias = Literal[
    None,
    "",
    "native",
    "auto",
    "v1",
    "1",
    "1.0",
    "1.1",
    "h1",
    "http/1.1",
    "http1",
    "v2",
    "2",
    "2.0",
    "h2",
    "http/2",
    "http2",
    "v3",
    "3",
    "3.0",
    "h3",
    "http/3",
    "http3",
]

#: What :func:`normalize_http_version` returns, i.e. what
#: :attr:`~chrome_client.sessions.Session.http_version` holds once the accepted
#: spellings above have collapsed. Generated from the ``HTTP_VERSIONS`` values,
#: so it cannot drift from the runtime table.
HttpVersionNormalized: TypeAlias = Literal[
    "v1",
    "v2",
    "v3",
]


class CurlHttpVersion:
    """``curl_cffi.const`` spelling of the protocol pins the Core supports.

    Use these instead of literals when porting curl_cffi code::

        from chrome_client import Session, CurlHttpVersion
        Session(http_version=CurlHttpVersion.V2_0)
    """

    NONE: None
    V1_0: Literal["v1"]
    V1_1: Literal["v1"]
    V2_0: Literal["v2"]
    V2: Literal["v2"]
    V2TLS: Literal["v2"]
    V3: Literal["v3"]
    V3ONLY: Literal["v3"]


#: Every accepted ``http_version`` spelling mapped to the Core's ``v1``/``v2``/
#: ``v3``/``None``. Not part of the documented surface; kept public because the
#: regression suite reads it.
HTTP_VERSIONS: Final[Mapping[Optional[str], Optional[str]]]


def normalize_http_version(value: Optional[Union[str, int]]) -> Optional[str]:
    """Maps any accepted spelling onto ``"v1"``/``"v2"``/``"v3"``/``None``.

    Args:
        value: One of the :data:`HttpVersion` spellings, already-stripped case is
            not required -- ``"V2"``, ``" http/2 "`` and ``2.0`` all work.

    Returns:
        ``"v1"``, ``"v2"``, ``"v3"``, or ``None`` when the caller asked for
        Chromium's own negotiation.

    Raises:
        UnsupportedFeature: ``value`` is a spelling the Core cannot pin, e.g.
            ``"h4"`` or ``"quic"``. The message names the accepted set.

    Example:
        >>> normalize_http_version("HTTP/2")
        'v2'
        >>> normalize_http_version(None) is None
        True
    """
    ...


def normalize_impersonate(value: Optional[Any]) -> Optional[str]:
    """Maps curl_cffi-style targets onto Core profile identifiers.

    Args:
        value: An :data:`Impersonate` string (``"chrome_155"``, ``"chrome155"``,
            ``"chrome"``), ``None``, or any object exposing a ``profile`` or
            ``impersonate`` attribute -- the shape curl_cffi's own enums have.
            Names are stripped and matched case-insensitively.

    Returns:
        The canonical ``chrome_<major>`` name, or ``None`` when nothing was
        requested.

    Raises:
        ImpersonateError: The value names an unregistered family (Safari,
            Firefox, Tor, Chrome Android, Safari iOS, OkHttp), or an unsupported
            Chrome or registered-family major. Nothing is silently downgraded.
        ValueError: The value is neither a string nor an object carrying a
            profile name.

    Example:
        >>> normalize_impersonate("chrome152")
        'chrome_152'
        >>> normalize_impersonate("")
        >>> normalize_impersonate("chrome")
        Traceback (most recent call last):
        ...
        ImpersonateError: ...
    """
    ...


def default_impersonate() -> str:
    """Returns the profile a session uses when ``impersonate`` is omitted.

    Returns:
        The newest pinned major, e.g. ``"chrome_158"``.
    """
    ...


def validate_extra_fp(
    extra_fp: Optional[Union["ExtraFingerprints", Mapping[str, Any]]],
) -> Tuple[Optional[List[str]], Optional[str]]:
    """Accepts the ``extra_fp`` fields the facade can honour, rejects the rest.

    Only ``header_order`` (emission order of caller-supplied headers) and
    ``form_boundary`` (the multipart boundary) can be applied without touching
    the Core. Fields that ask for a different TLS or HTTP/2 fingerprint are
    rejected, because the pinned profile owns them.

    Args:
        extra_fp: An :class:`ExtraFingerprints` instance, a plain mapping with
            the same keys, or ``None``.

    Returns:
        ``(header_order, form_boundary)``; either element is ``None`` when the
        caller did not pin it.

    Raises:
        UnsupportedFeature: At least one field asked for a value the profile
            cannot produce. The message lists the offending field names.

    Example:
        >>> validate_extra_fp({"header_order": ["accept", "cookie"]})
        (['accept', 'cookie'], None)
    """
    ...


def available_profiles() -> List[str]:
    """Lists every profile identifier this build ships.

    Returns:
        The canonical names in ascending major order, e.g.
        ``["chrome_86", "chrome_87", ..., "chrome_159"]``. The aliases are not
        repeated here; they are accepted by :func:`normalize_impersonate`.

    Example:
        >>> available_profiles()[0], available_profiles()[-1]
        ('chrome_86', 'edge_159')
    """
    ...


def default_priority(profile: Optional[str]) -> Optional[str]:
    """The facade's explicit priority hint, or delegation to the Core default.

    Args:
        profile: A canonical Chrome or family profile name, or ``None``.

    Returns:
        ``"highest"`` for Chrome 124+ or a family whose Core catalog marks
        the HTTP Priority header present. ``None`` otherwise. Core still uses
        captured navigation H2 weight 256 when the facade delegates; header
        presence and stream weight are independent.

    Example:
        >>> default_priority("chrome_155"), default_priority("chrome_86")
        ('highest', None)
    """
    ...


class ExtraFingerprints:
    """The two fingerprint knobs this facade can still honour.

    curl_cffi carries fifteen. Thirteen of them describe a TLS or HTTP/2 degree
    of freedom that belongs to the pinned Chromium profile, so they were removed
    instead of being accepted and refused: passing one is a TypeError on the
    constructor and an AttributeError on the object.

    Honoured: `header_order` (the facade emits headers in that order),
    `form_boundary` (the multipart boundary is generated in Python).
    """

    header_order: Optional[List[str]]
    form_boundary: Optional[str]

    def __init__(
        self,
        header_order: Optional[List[str]] = ...,
        form_boundary: Optional[str] = ...,
    ) -> None:
        """Records the requested overrides; validation happens in the session.

        Args:
            header_order: Order to emit the caller's own headers in. The
                captured profile order is used when this is unset.
            form_boundary: Multipart boundary string. Generated when unset.
        """
        ...

    def as_dict(self) -> Dict[str, Any]:
        """Returns the fields this object was constructed with.

        Returns:
            A mapping from field name to the value it holds.
        """
        ...
