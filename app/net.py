"""Media URL validation for ffprobe/ffmpeg inputs."""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

from .errors import BridgeError

_BLOCKED_HOSTNAMES = frozenset(
    {
        "metadata",
        "metadata.google.internal",
        "instance-data",
        "169.254.169.254",
        "fd00:ec2::254",
    }
)


def validate_media_url(url: str, allow_private: bool) -> str:
    """Return the stripped URL or raise a 422 BridgeError.

    Only http/https URLs are accepted. Link-local, multicast and unspecified
    addresses are always rejected (cloud metadata endpoints). Loopback and
    private addresses are rejected unless ``allow_private`` is true, because a
    co-located TorrServer or LAN media server is a supported deployment.
    """
    if not isinstance(url, str):
        raise BridgeError(422, "invalid_url")
    value = url.strip()
    if not value:
        raise BridgeError(422, "invalid_url")
    parsed = urlsplit(value)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise BridgeError(422, "invalid_url")
    host = parsed.hostname.lower()
    if host in _BLOCKED_HOSTNAMES:
        raise BridgeError(422, "invalid_url")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        if address.is_link_local or address.is_multicast or address.is_unspecified:
            raise BridgeError(422, "invalid_url")
        if not allow_private and (address.is_private or address.is_loopback):
            raise BridgeError(422, "invalid_url")
    elif host == "localhost" and not allow_private:
        raise BridgeError(422, "invalid_url")
    return value
