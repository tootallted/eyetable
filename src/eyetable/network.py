"""What one eyetable reaches other systems through: its jump boxes, its Microsoft sign-ins, and, for a
tenant, a guard on where it may connect.

Each tenant has an eyetable of its own (tenants.py) in one server process, so none of this is shared:
a store carries its Network, and every connection it opens is given it. A connection made without one
has no jump boxes and no sign-ins, rather than somebody else's.

The guard. A tenant's power user can make a source of any address, and the server would connect to it
from inside its own network. So a tenant's sources may reach only public addresses, checked each time a
connection is made (not just when it's saved: a name can point somewhere else later), plus any
"host:port" a super admin has allowed for that tenant (the server's end of a tunnel, say). A tenant
can't read the server's folders or its SQLite files, or sign in to a database as the server itself.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpcore
import httpx

if TYPE_CHECKING:
    from eyetable.entra import EntraTokens
    from eyetable.jumpbox import JumpHosts


class BlockedAddress(ValueError):
    """A tenant's connection to somewhere it may not reach."""


# Public by the book, but they carry an IPv4 address inside, which may not be
_CARRIERS = tuple(map(ipaddress.ip_network, ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32", "::/96")))


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif any(ip in net for net in _CARRIERS):
            return False
    return ip.is_global and not ip.is_multicast


class Guard:
    def __init__(self, allow: Collection[str] = ()):
        self.allow = {a.strip().lower() for a in allow}

    def check(self, host: str, port: int) -> list[str]:
        """The addresses to connect to for host:port; BlockedAddress if the tenant may not reach it."""
        host = (host or "").strip().strip("[]").rstrip(".").lower()
        if not host:
            raise BlockedAddress("the connection has no host")
        try:
            found = list(dict.fromkeys(str(i[4][0]) for i in socket.getaddrinfo(host, int(port), type=socket.SOCK_STREAM)))
        except (OSError, UnicodeError):
            raise BlockedAddress(f"couldn't find the address of {host}") from None
        if f"{host}:{int(port)}" not in self.allow and not all(map(is_public, found)):
            raise BlockedAddress(f"{host}:{port} is a private address, which can't be reached from here. Reach it through a jump box, "
                                 "or ask your eyetable administrator to allow it")
        return found


class _GuardedBackend(httpcore.NetworkBackend):
    """Opens a web request's connections (redirects too), each to an address just checked."""

    def __init__(self, guard: Guard):
        self._guard = guard
        self._real = httpcore.SyncBackend()

    def connect_tcp(self, host: str, port: int, timeout: float | None = None, local_address: str | None = None,
                    socket_options: Any = None) -> httpcore.NetworkStream:
        try:
            addresses = self._guard.check(host, port)
        except BlockedAddress as exc:
            raise httpcore.ConnectError(str(exc)) from None
        for i, address in enumerate(addresses):
            try:
                return self._real.connect_tcp(address, port, timeout, local_address, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout):
                if i == len(addresses) - 1:
                    raise
        raise httpcore.ConnectError(f"couldn't connect to {host}")

    def connect_unix_socket(self, *args: Any, **kwargs: Any) -> httpcore.NetworkStream:
        raise httpcore.ConnectError("that kind of connection isn't available here")

    def sleep(self, seconds: float) -> None:
        self._real.sleep(seconds)


@dataclass
class Network:
    jumps: "JumpHosts | None" = None
    entra: "EntraTokens | None" = None
    guard: Guard | None = None

    def forward(self, name: str, host: str, port: int) -> int:
        """A local port that reaches host:port through the jump box."""
        from eyetable.jumpbox import JumpError

        if self.jumps is None:
            raise JumpError("jump boxes aren't available in this eyetable process")
        return self.jumps.forward(name, host, port)

    def sign_ins(self) -> "EntraTokens":
        if self.entra is None:
            raise ValueError("Microsoft sign-in isn't available here; connect through the eyetable API")
        return self.entra

    def http_client(self, mounts: dict[str, httpx.HTTPTransport] | None = None, **options: Any) -> httpx.Client:
        if self.guard is None:
            return httpx.Client(mounts=mounts, **options)
        plain = httpx.HTTPTransport()
        for transport in (plain, *(mounts or {}).values()):
            transport._pool._network_backend = _GuardedBackend(self.guard)  # httpx has no option for it (tests check it)
        # no proxies from the server's settings: they'd connect on the tenant's behalf, unchecked
        return httpx.Client(transport=plain, mounts=mounts, trust_env=False, **options)
