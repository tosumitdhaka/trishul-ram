"""Connectivity-target classification and SSRF protection helpers (GH #44 / W0.3).

Classifies loopback, unspecified, RFC1918 private, IPv6 unique-local, and
link-local/cloud-metadata ranges (including IPv6 unspecified ``::/128`` and
IPv4-mapped IPv6 addresses), and resolves DNS hostnames so domains pointing
to internal/metadata IPs are rejected before outbound HTTP/TCP calls.

CGNAT (100.64.0.0/10) is deliberately NOT classified as local — it is routable
infrastructure, not the daemon's own network position.
"""

from __future__ import annotations

import ipaddress
import os
import socket
from urllib.parse import urlsplit

# Loopback + unspecified + RFC1918 private + IPv6 unique-local + link-local (IPv4/IPv6).
_FORBIDDEN_NETS = (
    ipaddress.ip_network("0.0.0.0/8"),      # "this network" — not a valid target
    ipaddress.ip_network("127.0.0.0/8"),    # IPv4 loopback
    ipaddress.ip_network("10.0.0.0/8"),     # RFC1918
    ipaddress.ip_network("172.16.0.0/12"),  # RFC1918
    ipaddress.ip_network("192.168.0.0/16"), # RFC1918
    ipaddress.ip_network("169.254.0.0/16"), # IPv4 link-local (cloud metadata)
    ipaddress.ip_network("::/128"),         # IPv6 unspecified
    ipaddress.ip_network("::1/128"),        # IPv6 loopback
    ipaddress.ip_network("fc00::/7"),       # IPv6 unique-local
    ipaddress.ip_network("fe80::/10"),      # IPv6 link-local
)


def _private_targets_allowed() -> bool:
    """Return True when the operator explicitly opted into private targets."""
    return os.environ.get("TRAM_ALLOW_PRIVATE_TARGETS", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def _check_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address, host: str) -> str | None:
    """Return a rejection reason if *addr* falls in any forbidden network."""
    # IPv4-mapped IPv6 (e.g. ::ffff:127.0.0.1) resolves to the embedded IPv4.
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    for net in _FORBIDDEN_NETS:
        if addr in net:
            return (
                f"target {host!r} resolves to {addr} which is a "
                "private/link-local/loopback/unspecified address"
            )
    return None


def forbidden_target_reason(host: str, *, allow_private: bool | None = None) -> str | None:
    """Return a human-readable rejection reason for *host*, or None when a
    connection attempt to it is acceptable.

    Loopback/private/link-local/unspecified IP literals, ``*.localhost`` names,
    and DNS hostnames resolving to any forbidden IP range are rejected unless
    *allow_private* (or ``TRAM_ALLOW_PRIVATE_TARGETS=true``) is set.
    Unresolvable DNS names pass — they may legitimately refer to external hosts
    in offline or split-DNS test environments.
    """
    if allow_private is None:
        allow_private = _private_targets_allowed()
    if allow_private:
        return None

    host = host.strip().strip("[]").rstrip(".").lower()  # strip brackets and trailing dots
    if not host:
        return None
    if host == "localhost" or host.endswith(".localhost"):
        return f"target {host!r} is a loopback host"

    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        # Not an IP literal — resolve DNS and check every returned address.
        try:
            infos = socket.getaddrinfo(host, None)
        except OSError:
            return None
        for info in infos:
            sockaddr = info[4]
            if not sockaddr:
                continue
            raw_ip = sockaddr[0]
            # Strip IPv6 zone index (e.g. fe80::1%eth0)
            if isinstance(raw_ip, str) and "%" in raw_ip:
                raw_ip = raw_ip.split("%", 1)[0]
            try:
                resolved = ipaddress.ip_address(raw_ip)
            except ValueError:
                continue
            reason = _check_ip(resolved, host)
            if reason:
                return reason
        return None

    return _check_ip(addr, host)


def forbidden_url_reason(url: str, *, allow_private: bool | None = None) -> str | None:
    """Validate an outbound HTTP(S) URL against SSRF rules."""
    url = url.strip()
    if not url:
        return "target URL is empty"
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        return f"target URL must use http or https scheme, got {scheme!r}"
    host = parts.hostname or ""
    if not host:
        return "target URL is missing a hostname"
    return forbidden_target_reason(host, allow_private=allow_private)
