"""Shared URL checks. Error text does not echo the value."""

import ipaddress
import socket
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from alertify.notifications.errors import DeliveryError

_INVALID = "Invalid channel config"
_LOCAL_APPRISE = frozenset(
    {
        "file",
        "dbus",
        "kde",
        "gnome",
        "macosx",
        "windows",
        "glib",
        "qt",
        "darwin",
    }
)

Resolver = Callable[[str], list[str]]


def _system_resolve(host: str) -> list[str]:
    """Addresses from ``socket.getaddrinfo``. A lookup failure is a rejection."""
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise DeliveryError(_INVALID, retryable=False) from None
    found: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr:
            found.append(str(sockaddr[0]))
    if not found:
        raise DeliveryError(_INVALID, retryable=False)
    return found


# Tests replace this so a public hostname does not need a real lookup.
resolver: Resolver = _system_resolve


@dataclass(frozen=True)
class CheckedHttpUrl:
    """A URL whose public addresses were accepted by one lookup.

    ``addresses`` is that lookup, in order. A later connect must use these
    values and must not resolve the hostname again.
    """

    url: str
    addresses: tuple[str, ...]


def require_http_url(
    value: object,
    *,
    https_only: bool,
    resolve: Resolver | None = None,
) -> str:
    """Return the stripped URL when it is an allowed public http(s) address.

    ``resolve`` maps a hostname to addresses. The default uses
    ``socket.getaddrinfo``. The error text does not include the URL.
    """
    return check_http_url(value, https_only=https_only, resolve=resolve).url


def check_http_url(
    value: object,
    *,
    https_only: bool,
    resolve: Resolver | None = None,
) -> CheckedHttpUrl:
    """Return the URL and the public addresses this check accepted.

    The address list is the lookup this function already made, in that order.
    A literal address is that literal. The error text does not include the URL.
    """
    if not isinstance(value, str) or not value.strip():
        raise DeliveryError(_INVALID, retryable=False)
    raw = value.strip()
    try:
        parsed = urlsplit(raw)
    except ValueError:
        raise DeliveryError(_INVALID, retryable=False) from None
    allowed = ("https",) if https_only else ("http", "https")
    if parsed.scheme not in allowed or not parsed.hostname:
        raise DeliveryError(_INVALID, retryable=False)
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise DeliveryError(_INVALID, retryable=False)
    addresses = _public_addresses(parsed.hostname, resolve=resolve)
    return CheckedHttpUrl(url=raw, addresses=addresses)


def require_apprise_url(url: str, *, resolve: Resolver | None = None) -> None:
    """Reject a local Apprise scheme and a host that is not public.

    ``syslog`` with no host is local. ``syslog`` with a host is checked
    like any other embedded host. The error text does not include the URL.
    """
    try:
        parsed = urlsplit(url)
    except ValueError:
        raise DeliveryError(_INVALID, retryable=False) from None
    scheme = parsed.scheme.lower()
    host = parsed.hostname
    if scheme in _LOCAL_APPRISE:
        raise DeliveryError(_INVALID, retryable=False)
    if scheme == "syslog" and not host:
        raise DeliveryError(_INVALID, retryable=False)
    if host:
        _require_public_host(host, resolve=resolve)


def _require_public_host(host: str, *, resolve: Resolver | None) -> None:
    _public_addresses(host, resolve=resolve)


def _public_addresses(host: str, *, resolve: Resolver | None) -> tuple[str, ...]:
    """Public addresses for ``host``, in lookup order.

    One private address rejects the host. A literal that is public is returned
    as that address. The error text does not include the host.
    """
    name = host.rstrip(".").lower()
    if not name or name == "localhost":
        raise DeliveryError(_INVALID, retryable=False)
    try:
        literal = ipaddress.ip_address(name)
    except ValueError:
        literal = None
    if literal is not None:
        if _blocked(literal):
            raise DeliveryError(_INVALID, retryable=False)
        return (str(literal),)
    accepted: list[str] = []
    for address in _lookup(name, resolve):
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            raise DeliveryError(_INVALID, retryable=False) from None
        if _blocked(parsed):
            raise DeliveryError(_INVALID, retryable=False)
        accepted.append(address)
    if not accepted:
        raise DeliveryError(_INVALID, retryable=False)
    return tuple(accepted)


def _lookup(host: str, resolve: Resolver | None) -> list[str]:
    fn = resolver if resolve is None else resolve
    try:
        found = [str(item) for item in fn(host)]
    except DeliveryError:
        raise
    except Exception:
        raise DeliveryError(_INVALID, retryable=False) from None
    if not found:
        raise DeliveryError(_INVALID, retryable=False)
    return found


def _blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )
