"""Type surface of :mod:`chrome_client._python_impl.client_hints`.

Generated from the h1 captures by ``tools/generate-client-hints.py``; do not
edit by hand.

``CAPTURED_HEADERS`` is the exact ordered header list each release sent, minus
``Host`` and ``Connection`` (transport level, never extra headers). It was
captured on a Windows desktop, which is also the default platform.

``LINUX_IDENTITIES`` is the same release built for Linux: the six values that
differ, taken from the headful Linux captures in ``MoreProfiles/profiles/linux``.
Consumed by ``browser_headers``, which overlays them for ``platform="linux"``.
"""

from typing import Dict, Optional, Tuple

#: Ordered header list per pinned profile major, as captured.
CAPTURED_HEADERS: Dict[int, Tuple[Tuple[str, str], ...]]

#: Linux identity per pinned profile major, in this order:
#: ``(user_agent_group, user_agent_version, sec_ch_ua, accept_language,
#: send_http2_enable_push_setting)``. ``sec_ch_ua`` is ``None`` before 90,
#: where neither build sends the header.
LINUX_IDENTITIES: Dict[int, Tuple[str, str, Optional[str], str, bool]]