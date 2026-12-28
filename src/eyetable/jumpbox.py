"""Loading database sources through a jump box: an SSH host that can reach them (on a VPN, say).

    eyetable PC --SSH--> jump box --(its network or VPN)--> the database

A jump box is set up once (the Jump boxes card on the page) and any database source can then go
through it: its connection string stays as written (Server=db-host,1433 or postgresql://...@db-host/db),
and eyetable reaches db-host:1433 through an SSH tunnel to the jump box.

  * Keys: eyetable makes each jump box its own Ed25519 key pair. The private key never leaves
    eyetable (kept encrypted with EYETABLE_SECRET_KEY); the public key goes in the jump box user's
    ~/.ssh/authorized_keys. No SSH password is ever stored.
  * Host key: the first test shows the jump box's own key fingerprint; once someone has checked it
    (ssh-keygen -lf on the jump box) and pressed Trust, eyetable refuses any other key, so nothing
    can pose as the jump box.
  * Tunnels: a database connection asks for a local port (forward); eyetable listens on 127.0.0.1
    only, opens the SSH connection when it's needed, keeps it alive, and opens it again after a drop.
    The jump box needs only SSH (TCP forwarding allowed, as it is by default in OpenSSH).
"""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import re
import socket
import threading
from dataclasses import dataclass
from typing import Any

import paramiko
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from eyetable.credentials import decrypt_secrets, encrypt_secret

log = logging.getLogger(__name__)

NAME = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
HOST = re.compile(r"^[A-Za-z0-9.\-:\[\]_]{1,255}$")
USER = re.compile(r"^[A-Za-z0-9._\-\\@$]{1,128}$")
CONNECT_TIMEOUT = 15
KEEPALIVE_S = 30


class JumpError(ValueError):
    def __init__(self, message: str, status: int = 400, info: dict[str, Any] | None = None):
        super().__init__(message)
        self.status = status
        self.info = info or {}


# -- keys ------------------------------------------------------------------------------

def new_key(comment: str) -> tuple[str, str]:
    """A fresh Ed25519 key pair: (private key in OpenSSH form, the public key line for authorized_keys)."""
    key = ed25519.Ed25519PrivateKey.generate()
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                serialization.NoEncryption()).decode()
    public = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
    return private, f"{public} {comment}"


def fingerprint(key: paramiko.PKey) -> str:
    """A host key's fingerprint as OpenSSH shows it: SHA256:base64 (ssh-keygen -lf)."""
    return "SHA256:" + base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip("=")


def key_line(key: paramiko.PKey) -> str:
    return f"{key.get_name()} {key.get_base64()}"


def line_fingerprint(line: str | None) -> str | None:
    if not line:
        return None
    try:
        return "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(line.split()[1])).digest()).decode().rstrip("=")
    except Exception:
        return None


def _private(pem: str) -> paramiko.PKey:
    return paramiko.Ed25519Key.from_private_key(io.StringIO(pem))


# -- connecting ----------------------------------------------------------------------------

@dataclass
class Jump:
    name: str
    host: str
    port: int
    username: str
    private_key: str  # plain, in memory only
    host_key: str | None
    guard: Any = None  # for a tenant: where it may connect (network.Guard)


def _reach(host: str, port: int, timeout: float, guard: Any = None) -> socket.socket:
    if guard is not None:  # a tenant's jump box: only somewhere it may reach (network.py)
        from eyetable.network import BlockedAddress

        try:
            host = guard.check(host, port)[0]
        except BlockedAddress as exc:
            raise JumpError(str(exc)) from None
    try:
        return socket.create_connection((host, port), timeout=timeout)
    except socket.gaierror:
        raise JumpError(f"the jump box's name {host} doesn't resolve from the eyetable server "
                        "(with Tailscale, use its 100.x address or MagicDNS name)") from None
    except OSError as exc:
        reason = "it didn't answer in time" if isinstance(exc, TimeoutError) else (exc.strerror or str(exc))
        raise JumpError(f"can't reach the jump box at {host}:{port}: {reason}. Is it on, and is its SSH server "
                        "running and reachable from the eyetable server?") from None


def server_key(host: str, port: int, timeout: float = CONNECT_TIMEOUT, guard: Any = None) -> paramiko.PKey:
    """The jump box's own host key, as it presents it now."""
    t = paramiko.Transport(_reach(host, port, timeout, guard))
    try:
        t.banner_timeout = timeout
        t.start_client(timeout=timeout)
        return t.get_remote_server_key()
    except paramiko.SSHException as exc:
        raise JumpError(f"{host}:{port} answered, but not as an SSH server ({exc})") from None
    finally:
        t.close()


def open_transport(jump: Jump, timeout: float = CONNECT_TIMEOUT) -> paramiko.Transport:
    """An authenticated SSH connection to the jump box, after checking it is the one trusted."""
    t = paramiko.Transport(_reach(jump.host, jump.port, timeout, jump.guard))
    try:
        t.banner_timeout = timeout
        t.auth_timeout = timeout
        t.start_client(timeout=timeout)
        key = t.get_remote_server_key()
        if not jump.host_key:
            raise JumpError(f"the jump box {jump.name}'s host key isn't trusted yet: test it on the Jump boxes card, "
                            "check its fingerprint and press Trust", 409,
                            {"fingerprint": fingerprint(key), "key_type": key.get_name()})
        if key_line(key) != jump.host_key:
            raise JumpError(
                f"the jump box {jump.name} ({jump.host}) presented a different host key than the one trusted "
                f"({fingerprint(key)}, not {line_fingerprint(jump.host_key)}). If it was reinstalled, check the new "
                "fingerprint and trust it again; otherwise something may be posing as it, so nothing was sent.", 409,
                {"fingerprint": fingerprint(key), "key_type": key.get_name(), "changed": True})
        t.auth_publickey(jump.username, _private(jump.private_key))
    except paramiko.AuthenticationException:
        t.close()
        raise JumpError(f"the jump box refused eyetable's key for {jump.username}: add eyetable's public key "
                        f"(Jump boxes card) to ~{jump.username}/.ssh/authorized_keys on {jump.host}") from None
    except paramiko.SSHException as exc:
        t.close()
        raise JumpError(f"SSH to the jump box {jump.host}:{jump.port} failed: {exc}") from None
    except BaseException:
        t.close()
        raise
    t.set_keepalive(KEEPALIVE_S)
    return t


def _channel_error(exc: Exception, host: str, port: int) -> JumpError:
    reason = getattr(exc, "text", None) or str(exc) or type(exc).__name__
    if getattr(exc, "code", None) == 1:
        reason = "the jump box doesn't allow TCP forwarding (AllowTcpForwarding in its sshd_config)"
    return JumpError(f"the jump box couldn't reach {host}:{port}: {reason}. Check the jump box is on the VPN, "
                     "and that the server name and port are right as seen from there.", 502)


class Forwarder:
    """127.0.0.1:<port> on the eyetable server, carried through the jump box to host:port."""

    def __init__(self, hosts: "JumpHosts", name: str, host: str, port: int):
        self.hosts, self.name, self.target = hosts, name, (host, port)
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(32)
        self.port = self.listener.getsockname()[1]
        self.closed = False
        self._transport: paramiko.Transport | None = None
        self._lock = threading.Lock()
        threading.Thread(target=self._accept, name=f"jump-{name}-{port}", daemon=True).start()

    def transport(self) -> paramiko.Transport:
        with self._lock:
            if self._transport is None or not self._transport.is_active():
                if self._transport is not None:
                    self._transport.close()
                self._transport = open_transport(self.hosts.jump(self.name))
            return self._transport

    def channel(self, origin: tuple[str, int] = ("127.0.0.1", 0)) -> paramiko.Channel:
        try:
            return self.transport().open_channel("direct-tcpip", self.target, origin, timeout=CONNECT_TIMEOUT)
        except JumpError:
            raise
        except (paramiko.SSHException, OSError, EOFError) as exc:
            raise _channel_error(exc, *self.target) from None

    def check(self) -> None:
        """Make sure the jump box can reach the target now (a readable error beats a driver's)."""
        self.channel().close()

    def _accept(self) -> None:
        while not self.closed:
            try:
                client, addr = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(client, addr), daemon=True).start()

    def _serve(self, client: socket.socket, addr) -> None:
        try:
            chan = self.channel(addr)
        except Exception as exc:  # the driver sees the connection close; the log says why
            log.warning("jump box %s: %s", self.name, exc)
            client.close()
            return
        done = threading.Event()

        def copy(recv, send):
            try:
                while True:
                    data = recv(65536)
                    if not data:
                        break
                    send(data)
            except Exception:
                pass
            finally:
                if not done.is_set():
                    done.set()
                    for end in (chan, client):
                        try:
                            end.close()
                        except Exception:
                            pass

        threading.Thread(target=copy, args=(client.recv, chan.sendall), daemon=True).start()
        copy(chan.recv, client.sendall)

    def close(self) -> None:
        self.closed = True
        try:
            self.listener.close()
        except OSError:
            pass
        with self._lock:
            if self._transport is not None:
                self._transport.close()
                self._transport = None


# -- the jump boxes eyetable knows ----------------------------------------------------------

class JumpHosts:
    """The jump boxes in eyetable.jump_hosts, and the tunnels open through them."""

    def __init__(self, store, secret_key: str | None, guard: Any = None):
        self.store = store
        self.guard = guard
        self.secret_key = secret_key
        self._forwards: dict[tuple[str, str, int], Forwarder] = {}
        self._lock = threading.Lock()

    # -- tunnels --
    def jump(self, name: str) -> Jump:
        row = self.store.get_jump_host(name)
        if row is None:
            raise JumpError(f"there's no jump box named {name}", 404)
        return Jump(row.name, row.host, row.port, row.username,
                    decrypt_secrets({"k": row.private_key}, self.secret_key)["k"], row.host_key, self.guard)

    def forward(self, name: str, host: str, port: int) -> int:
        """A local port that reaches host:port through the jump box (made, and checked, when first asked)."""
        key = (name, host.lower(), int(port))
        with self._lock:
            f = self._forwards.get(key)
            if f is not None and not f.closed:
                return f.port
            f = Forwarder(self, name, host, int(port))
            try:
                f.check()
            except BaseException:
                f.close()
                raise
            self._forwards[key] = f
            return f.port

    def forget(self, name: str) -> None:
        """Close the tunnels through a jump box (it changed, or went)."""
        with self._lock:
            for key in [k for k in self._forwards if k[0] == name]:
                self._forwards.pop(key).close()

    def close(self) -> None:
        with self._lock:
            for f in self._forwards.values():
                f.close()
            self._forwards.clear()

    # -- managing --
    def describe(self, row, used_by: list[str] | None = None) -> dict[str, Any]:
        return {"name": row.name, "host": row.host, "port": row.port, "username": row.username,
                "public_key": row.public_key, "host_key_fingerprint": line_fingerprint(row.host_key),
                "trusted": bool(row.host_key), "used_by": used_by or [],
                "authorized_keys_line": f'restrict,port-forwarding {row.public_key}',
                "created_at": row.created_at, "updated_at": row.updated_at}

    def _check(self, host: str, port: int, username: str) -> tuple[str, int, str]:
        host, username = (host or "").strip(), (username or "").strip()
        if not HOST.match(host):
            raise JumpError("the jump box's host is a name or IP address, like jumpbox.example.com or 100.101.102.103")
        if not 0 < int(port) < 65536:
            raise JumpError("the SSH port is between 1 and 65535 (usually 22)")
        if not USER.match(username):
            raise JumpError("the SSH user is a login name on the jump box, like eyetable")
        return host, int(port), username

    def add(self, name: str, host: str, port: int, username: str) -> None:
        name = (name or "").strip().lower()
        if not NAME.match(name):
            raise JumpError("a jump box's name is lowercase letters, digits, - and _, starting with a letter")
        if self.store.get_jump_host(name) is not None:
            raise JumpError(f"there's already a jump box named {name}", 409)
        host, port, username = self._check(host, port, username)
        private, public = new_key(f"eyetable-{name}")
        self.store.save_jump_host(name, host=host, port=port, username=username,
                                  private_key=encrypt_secret(private, self.secret_key), public_key=public, host_key=None)

    def change(self, name: str, host: str, port: int, username: str) -> None:
        row = self._row(name)
        host, port, username = self._check(host, port, username)
        moved = (host, port) != (row.host, row.port)
        self.store.save_jump_host(name, host=host, port=port, username=username,
                                  **({"host_key": None} if moved else {}))  # another machine: check its key again
        self.forget(name)

    def rekey(self, name: str) -> None:
        self._row(name)
        private, public = new_key(f"eyetable-{name}")
        self.store.save_jump_host(name, private_key=encrypt_secret(private, self.secret_key), public_key=public)
        self.forget(name)

    def remove(self, name: str, used_by: list[str]) -> None:
        self._row(name)
        if used_by:
            raise JumpError(f"{', '.join(used_by)} still {'goes' if len(used_by) == 1 else 'go'} through {name}; "
                            "change or remove those sources first", 409)
        self.forget(name)
        self.store.delete_jump_host(name)

    def trust(self, name: str, seen: str) -> None:
        """Trust the jump box's host key, if it is still the one whose fingerprint was checked."""
        row = self._row(name)
        key = server_key(row.host, row.port, guard=self.guard)
        if fingerprint(key) != (seen or "").strip():
            raise JumpError(f"the jump box now presents {fingerprint(key)}, not the fingerprint you checked; test it again", 409)
        self.store.save_jump_host(name, host_key=key_line(key))
        self.forget(name)

    def test(self, name: str, host: str | None = None, port: int | None = None) -> dict[str, Any]:
        """Connect and sign in to the jump box; with host and port, also check it can reach them."""
        jump = self.jump(name)
        try:
            t = open_transport(jump)
        except JumpError as exc:
            if exc.status == 409:  # a host key to check first
                return {"ok": False, "step": "host_key", "message": str(exc), **exc.info}
            return {"ok": False, "step": "connect", "message": str(exc)}
        try:
            banner = t.remote_version
            if host and port:
                try:
                    t.open_channel("direct-tcpip", (host, int(port)), ("127.0.0.1", 0), timeout=CONNECT_TIMEOUT).close()
                except (paramiko.SSHException, OSError, EOFError) as exc:
                    return {"ok": False, "step": "target", "message": str(_channel_error(exc, host, int(port)))}
        finally:
            t.close()
        reached = f", and it can reach {host}:{port}" if host and port else ""
        return {"ok": True, "step": "done", "message": f"Signed in to {jump.host} as {jump.username}{reached}.",
                "server": banner}

    def _row(self, name: str):
        row = self.store.get_jump_host(name)
        if row is None:
            raise JumpError(f"there's no jump box named {name}", 404)
        return row
