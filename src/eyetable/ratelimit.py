"""Small in-process rate limiting for the public API."""

import ipaddress
import threading
import time
from collections import defaultdict, deque

from starlette.requests import Request


def _one_caller(address: str) -> str:
    """What to count `address` under. An IPv6 connection comes with at least a whole /64 to pick addresses
    from, so that block is one caller; otherwise each new address would bring a new set of guesses."""
    ip = ipaddress.ip_address(address)
    if ip.version == 4:
        return str(ip)
    if ip.ipv4_mapped:  # ::ffff:198.51.100.7 is an IPv4 caller, not one of a block
        return str(ip.ipv4_mapped)
    return str(ipaddress.ip_network((ip.packed[:8] + bytes(8), 64)))


def client_ip(request: Request) -> str:
    """The caller's address (for IPv6, its /64 block), as told by whatever carries requests to this machine.

    A tunnel (cloudflared, Tailscale Funnel) runs here, so its requests come from
    loopback and name the real caller in a header. Headers are only read then;
    anyone else could forge them. X-Forwarded-For comes first, and only its last
    entry counts: Cloudflare adds the caller to the end and Tailscale replaces the
    whole header, so what a caller puts there never wins. CF-Connecting-IP is
    only for a tunnel that sends nothing else: Tailscale passes a caller's own
    one straight through, so believing it would let them dodge the lockout.

    uvicorn normally does the X-Forwarded-For part first, and the peer is then
    already the caller; this doesn't depend on it.
    """
    peer = request.client.host if request.client else ""
    try:
        loopback = ipaddress.ip_address(peer).is_loopback
    except ValueError:
        loopback = peer in ("localhost", "testclient")
    if not loopback:
        try:
            return _one_caller(peer)
        except ValueError:
            return peer
    chain = request.headers.getlist("x-forwarded-for")
    told = chain[-1].rpartition(",")[2] if chain else request.headers.get("cf-connecting-ip", "")
    try:
        return _one_caller(told.strip())
    except ValueError:
        return peer


class SlidingWindow:
    """At most `limit` events per `window` seconds for each key."""

    def __init__(self, limit: int, window: float, clock=time.monotonic):
        self.limit = limit
        self.window = window
        self._clock = clock
        self._events: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _trim(self, key: str, now: float) -> deque[float]:
        events = self._events[key]
        while events and events[0] <= now - self.window:
            events.popleft()
        return events

    def blocked(self, key: str) -> float:
        """Seconds until `key` may act again (0 when it may act now)."""
        with self._lock:
            now = self._clock()
            events = self._trim(key, now)
            if len(events) < self.limit:
                return 0.0
            return max(events[0] + self.window - now, 0.0)

    def hit(self, key: str) -> float:
        """Record an event if allowed; return seconds to wait if not (0 = recorded)."""
        with self._lock:
            now = self._clock()
            events = self._trim(key, now)
            if len(events) >= self.limit:
                return max(events[0] + self.window - now, 0.0)
            events.append(now)
            if len(self._events) > 10_000:  # forget idle callers so memory stays bounded
                for k in [k for k, v in self._events.items() if not v or v[-1] <= now - self.window]:
                    del self._events[k]
            return 0.0

    def clear(self, key: str) -> None:
        """Start `key` afresh."""
        with self._lock:
            self._events.pop(key, None)
