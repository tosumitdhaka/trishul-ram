"""Connectivity-target classification and SSRF protection helpers (GH #44 / W0.3 / Q17).

Classifies loopback, unspecified, RFC1918 private, IPv6 unique-local, and
link-local/cloud-metadata ranges (including IPv6 unspecified ``::/128`` and
IPv4-mapped IPv6 addresses), resolves DNS hostnames fail-closed so domains
pointing to internal/metadata IPs (or failing DNS resolution) are rejected
before outbound HTTP/TCP calls, and provides SNI-preserving IP-pinning
helpers to prevent DNS rebinding.

CGNAT (100.64.0.0/10) is deliberately NOT classified as local — it is routable
infrastructure, not the daemon's own network position.
"""

from __future__ import annotations

import ipaddress
import os
import socket
from urllib.parse import urlsplit, urlunsplit

import httpx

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


class SSRFBlockedError(RuntimeError):
    """Raised when an outbound target violates SSRF policy or fails DNS resolution."""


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


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def resolve_target_ips(
    host: str,
    *,
    allow_private: bool | None = None,
) -> tuple[list[str], str | None]:
    """Resolve *host* to validated IP strings, failing closed on DNS errors.

    Returns ``(ips, None)`` when acceptable, or ``([], reason)`` when rejected.
    When *allow_private* (or ``TRAM_ALLOW_PRIVATE_TARGETS``) is True, private
    addresses are permitted and DNS errors do not block the caller.
    """
    if allow_private is None:
        allow_private = _private_targets_allowed()

    norm_host = host.strip().strip("[]").rstrip(".").lower()
    if not norm_host:
        return [], None

    if allow_private:
        try:
            addr = ipaddress.ip_address(norm_host)
            return [str(addr)], None
        except ValueError:
            pass
        try:
            infos = socket.getaddrinfo(norm_host, None)
        except OSError:
            return [], None
        ips: list[str] = []
        for info in infos:
            sockaddr = info[4]
            if not sockaddr:
                continue
            raw_ip = sockaddr[0]
            if isinstance(raw_ip, str) and "%" in raw_ip:
                raw_ip = raw_ip.split("%", 1)[0]
            try:
                resolved = ipaddress.ip_address(raw_ip)
            except ValueError:
                continue
            ip_str = str(resolved)
            if ip_str not in ips:
                ips.append(ip_str)
        return ips, None

    if norm_host == "localhost" or norm_host.endswith(".localhost"):
        return [], f"target {norm_host!r} is a loopback host"

    try:
        addr = ipaddress.ip_address(norm_host)
    except ValueError:
        # Not an IP literal — resolve DNS and check every returned address.
        try:
            infos = socket.getaddrinfo(norm_host, None)
        except OSError:
            return [], f"target {norm_host!r} could not be resolved"

        ips = []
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
            reason = _check_ip(resolved, norm_host)
            if reason:
                return [], reason
            ip_str = str(resolved)
            if ip_str not in ips:
                ips.append(ip_str)

        if not ips:
            return [], f"target {norm_host!r} resolved to no IP addresses"
        return ips, None

    reason = _check_ip(addr, norm_host)
    if reason:
        return [], reason
    return [str(addr)], None


def forbidden_target_reason(host: str, *, allow_private: bool | None = None) -> str | None:
    """Return a human-readable rejection reason for *host*, or None when a
    connection attempt to it is acceptable.

    Loopback/private/link-local/unspecified IP literals, ``*.localhost`` names,
    unresolvable DNS names, and DNS hostnames resolving to any forbidden IP
    range are rejected unless *allow_private* (or ``TRAM_ALLOW_PRIVATE_TARGETS=true``)
    is set.
    """
    _, reason = resolve_target_ips(host, allow_private=allow_private)
    return reason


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


def resolve_and_pin_url(
    url: str,
    *,
    allow_private: bool | None = None,
) -> tuple[str, dict[str, str], str]:
    """Validate *url* and return ``(pinned_url, headers, sni_hostname)``.

    Replaces the hostname in *url* with the first validated resolved IP so
    callers connect directly to the vetted IP without a second DNS lookup,
    while preserving the original ``Host`` header and TLS SNI hostname.
    Raises :class:`SSRFBlockedError` if the target is disallowed or unresolvable.
    """
    url = url.strip()
    if not url:
        raise SSRFBlockedError("target URL is empty")
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise SSRFBlockedError(f"target URL must use http or https scheme, got {scheme!r}")
    orig_host = parts.hostname or ""
    if not orig_host:
        raise SSRFBlockedError("target URL is missing a hostname")

    ips, reason = resolve_target_ips(orig_host, allow_private=allow_private)
    if reason:
        raise SSRFBlockedError(reason)

    try:
        port = parts.port
    except ValueError as exc:
        raise SSRFBlockedError(f"target URL has invalid port: {exc}") from exc

    default_port = 443 if scheme == "https" else 80
    host_for_hdr = f"[{orig_host}]" if ":" in orig_host else orig_host
    host_header = (
        f"{host_for_hdr}:{port}"
        if port is not None and port != default_port
        else host_for_hdr
    )

    if not ips:
        return url, {"Host": host_header}, orig_host

    pinned_ip = ips[0]
    ip_netloc = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    if port is not None:
        ip_netloc = f"{ip_netloc}:{port}"
    if parts.username is not None:
        userinfo = parts.username
        if parts.password is not None:
            userinfo = f"{userinfo}:{parts.password}"
        ip_netloc = f"{userinfo}@{ip_netloc}"

    pinned_url = urlunsplit((scheme, ip_netloc, parts.path, parts.query, parts.fragment))
    return pinned_url, {"Host": host_header}, orig_host


class PinnedIPTransport(httpx.HTTPTransport):
    """``httpx.HTTPTransport`` that validates DNS and pins outbound connections
    to a vetted IP while preserving ``Host`` and HTTPS TLS ``sni_hostname``.
    """

    def __init__(self, *, allow_private: bool | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self._allow_private = allow_private

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        orig_host = request.url.host or ""
        scheme = (request.url.scheme or "").lower()
        ips, reason = resolve_target_ips(orig_host, allow_private=self._allow_private)
        if reason:
            raise SSRFBlockedError(reason)

        if not ips:
            return super().handle_request(request)

        pinned_ip = ips[0]
        port = request.url.port
        default_port = 443 if scheme == "https" else 80
        host_for_hdr = f"[{orig_host}]" if ":" in orig_host else orig_host
        host_header = (
            f"{host_for_hdr}:{port}"
            if port is not None and port != default_port
            else host_for_hdr
        )

        headers = request.headers.copy()
        headers["host"] = host_header

        pinned_url = request.url.copy_with(host=pinned_ip)
        extensions = dict(request.extensions)
        if scheme == "https" and not _is_ip_literal(orig_host):
            extensions["sni_hostname"] = orig_host

        pinned_request = httpx.Request(
            request.method,
            pinned_url,
            headers=headers,
            stream=request.stream,
            extensions=extensions,
        )
        return super().handle_request(pinned_request)
