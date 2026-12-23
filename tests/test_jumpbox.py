"""Database sources through a jump box (jumpbox.py), against a small SSH server run in the test."""

import io
import os
import socket
import threading

import paramiko
import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from eyetable import dbconnect, jumpbox
from eyetable.api import create_app
from eyetable.engine import Engine
from eyetable.network import Network

TOKEN = "test-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
KEY = Fernet.generate_key().decode()
PG_URL = os.environ.get("EYETABLE_TEST_DATABASE_URL")
MSSQL = os.environ.get("EYETABLE_TEST_MSSQL_SERVER")


def ed25519_key() -> paramiko.PKey:
    return paramiko.Ed25519Key.from_private_key(io.StringIO(jumpbox.new_key("test")[0]))


class SSHServer:
    """An SSH server on 127.0.0.1 that lets one user in with one public key and forwards TCP."""

    def __init__(self, allowed_public: str, user: str = "eyetable", forwarding: bool = True):
        self.host_key = ed25519_key()
        self.allowed = allowed_public.split()[1]
        self.user, self.forwarding = user, forwarding
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.transports: list[paramiko.Transport] = []
        self.logins = 0
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._session, args=(conn,), daemon=True).start()

    def _session(self, conn):
        server = self
        pending: dict[int, socket.socket] = {}

        class Iface(paramiko.ServerInterface):
            def get_allowed_auths(self, username):
                return "publickey"

            def check_auth_publickey(self, username, key):
                if username == server.user and key.get_base64() == server.allowed:
                    server.logins += 1
                    return paramiko.AUTH_SUCCESSFUL
                return paramiko.AUTH_FAILED

            def check_channel_direct_tcpip_request(self, chanid, origin, destination):
                if not server.forwarding:
                    return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED
                try:
                    pending[chanid] = socket.create_connection(destination, timeout=5)
                except OSError:
                    return paramiko.OPEN_FAILED_CONNECT_FAILED
                return paramiko.OPEN_SUCCEEDED

        t = paramiko.Transport(conn)
        t.add_server_key(self.host_key)
        self.transports.append(t)
        try:
            t.start_server(server=Iface())
        except Exception:
            return
        while t.is_active():
            chan = t.accept(1)
            if chan is None:
                continue
            target = pending.pop(chan.get_id(), None)
            if target is None:
                chan.close()
                continue
            target.settimeout(None)
            for a, b in ((chan, target), (target, chan)):
                threading.Thread(target=_pipe, args=(a, b), daemon=True).start()

    def drop_connections(self):
        for t in self.transports:
            t.close()

    def close(self):
        self.sock.close()
        self.drop_connections()


def _pipe(a, b):
    try:
        while True:
            data = a.recv(65536)
            if not data:
                break
            b.sendall(data)
    except Exception:
        pass
    finally:
        for s in (a, b):
            try:
                s.close()
            except Exception:
                pass


@pytest.fixture
def echo():
    """A TCP server that echoes in upper case: the database behind the VPN."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)

    def serve(conn):
        with conn:
            while data := conn.recv(1024):
                conn.sendall(data.upper())

    def accept():
        while True:
            try:
                conn, _ = sock.accept()
            except OSError:
                return
            threading.Thread(target=serve, args=(conn,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    yield sock.getsockname()[1]
    sock.close()


@pytest.fixture
def app(store):
    app = create_app(Engine(store, environ={"EYETABLE_SECRET_KEY": KEY}), TOKEN)
    yield app
    store.network.jumps.close()


@pytest.fixture
def jump(app):
    """A jump box added through the API, its SSH server running, and its host key trusted."""
    c = TestClient(app)
    r = c.post("/api/jumps", headers=AUTH, json={"name": "corp", "host": "127.0.0.1", "port": 22, "username": "eyetable"})
    assert r.status_code == 200, r.text
    server = SSHServer(r.json()["public_key"])
    c.put("/api/jumps/corp", headers=AUTH, json={"host": "127.0.0.1", "port": server.port, "username": "eyetable"})
    seen = c.post("/api/jumps/corp/test", headers=AUTH).json()
    assert c.post("/api/jumps/corp/trust", headers=AUTH, json={"fingerprint": seen["fingerprint"]}).status_code == 200
    yield c, server
    server.close()


def test_keys_and_fingerprints():
    private, public = jumpbox.new_key("eyetable-corp")
    assert private.startswith("-----BEGIN OPENSSH PRIVATE KEY-----") and public.startswith("ssh-ed25519 ") and public.endswith(" eyetable-corp")
    key = paramiko.Ed25519Key.from_private_key(io.StringIO(private))
    assert jumpbox.fingerprint(key).startswith("SHA256:") and "=" not in jumpbox.fingerprint(key)
    assert jumpbox.line_fingerprint(jumpbox.key_line(key)) == jumpbox.fingerprint(key)


def test_setting_up_a_jump_box(app):
    c = TestClient(app)
    r = c.post("/api/jumps", headers=AUTH, json={"name": "corp", "host": "127.0.0.1", "port": 22, "username": "eyetable"})
    j = r.json()
    assert j["trusted"] is False and j["public_key"].startswith("ssh-ed25519 ")
    assert j["authorized_keys_line"] == "restrict,port-forwarding " + j["public_key"]
    listed = c.get("/api/jumps", headers=AUTH).text
    assert "BEGIN OPENSSH" not in listed and "private_key" not in listed  # the private key is never sent
    assert c.post("/api/jumps", headers=AUTH, json={"name": "corp", "host": "x", "username": "u"}).status_code == 409
    assert c.post("/api/jumps", headers=AUTH, json={"name": "Bad Name", "host": "x", "username": "u"}).status_code == 400
    assert c.post("/api/jumps", headers=AUTH, json={"name": "x2", "host": "bad host!", "username": "u"}).status_code == 400

    server = SSHServer(j["public_key"])
    try:
        c.put("/api/jumps/corp", headers=AUTH, json={"host": "127.0.0.1", "port": server.port, "username": "eyetable"})
        # first: the host key, to check against the jump box's own (ssh-keygen -lf)
        seen = c.post("/api/jumps/corp/test", headers=AUTH).json()
        assert seen["ok"] is False and seen["step"] == "host_key"
        assert seen["fingerprint"] == jumpbox.fingerprint(server.host_key) and seen["key_type"] == "ssh-ed25519"
        wrong = c.post("/api/jumps/corp/trust", headers=AUTH, json={"fingerprint": "SHA256:nope"})
        assert wrong.status_code == 409
        trusted = c.post("/api/jumps/corp/trust", headers=AUTH, json={"fingerprint": seen["fingerprint"]}).json()
        assert trusted["trusted"] and trusted["host_key_fingerprint"] == seen["fingerprint"]
        ok = c.post("/api/jumps/corp/test", headers=AUTH).json()
        assert ok["ok"] and "Signed in to 127.0.0.1 as eyetable" in ok["message"]
        # reaching a database from there
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        closed.close()
        far = c.post("/api/jumps/corp/test", headers=AUTH, json={"host": "127.0.0.1", "port": port}).json()
        assert far["ok"] is False and far["step"] == "target" and f"couldn't reach 127.0.0.1:{port}" in far["message"]
        # a new key: the jump box refuses it until it's in authorized_keys
        c.post("/api/jumps/corp/new-key", headers=AUTH)
        refused = c.post("/api/jumps/corp/test", headers=AUTH).json()
        assert refused["ok"] is False and "refused eyetable's key" in refused["message"]
        # moving it to another host or port means checking the host key again
        moved = c.put("/api/jumps/corp", headers=AUTH, json={"host": "127.0.0.1", "port": server.port + 1, "username": "eyetable"}).json()
        assert moved["trusted"] is False
    finally:
        server.close()


def test_a_changed_host_key_is_refused(app, store):
    hosts = store.network.jumps
    hosts.add("corp", "127.0.0.1", 22, "eyetable")
    server = SSHServer(hosts._row("corp").public_key)
    impostor = SSHServer(hosts._row("corp").public_key)
    try:
        hosts.change("corp", "127.0.0.1", server.port, "eyetable")
        hosts.trust("corp", jumpbox.fingerprint(server.host_key))
        hosts.store.save_jump_host("corp", port=impostor.port)  # same name, another machine's key
        with pytest.raises(jumpbox.JumpError, match="different host key") as exc:
            jumpbox.open_transport(hosts.jump("corp"))
        assert exc.value.status == 409 and exc.value.info["changed"] and impostor.logins == 0  # nothing sent
    finally:
        server.close()
        impostor.close()


def test_the_tunnel_carries_a_connection_and_comes_back(jump, echo, store):
    c, server = jump
    hosts = store.network.jumps
    port = store.network.forward("corp", "127.0.0.1", echo)
    assert store.network.forward("corp", "127.0.0.1", echo) == port  # one tunnel, reused
    for word in (b"bolt", b"nut"):
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(word)
            assert s.recv(100) == word.upper()
    server.drop_connections()  # the SSH connection drops (a VPN blip, a reboot)
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:  # it's opened again
        s.sendall(b"washer")
        assert s.recv(100) == b"WASHER"
    with pytest.raises(jumpbox.JumpError, match="couldn't reach"):
        closed = socket.socket()
        closed.bind(("127.0.0.1", 0))
        p = closed.getsockname()[1]
        closed.close()
        hosts.forward("corp", "127.0.0.1", p)
    hosts.forget("corp")
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=2).sendall(b"x")  # closed with the jump box's change


def test_connection_strings_are_rewritten(monkeypatch):
    net = Network()
    monkeypatch.setattr(net, "forward", lambda name, host, port: 40000 + port % 1000)
    pairs = dbconnect.parse_odbc("Driver={ODBC Driver 18 for SQL Server};Server=tcp:db.corp.local,1433;Database=erp;Encrypt=yes;")
    out = dict(dbconnect._odbc_through_jump(pairs, "corp", "ODBC Driver 18 for SQL Server", net))
    assert out["Server"] == "tcp:127.0.0.1,40433" and out["HostNameInCertificate"] == "db.corp.local"
    out17 = dict(dbconnect._odbc_through_jump(dbconnect.parse_odbc("Driver={x};Server=db;"), "corp", "ODBC Driver 17 for SQL Server", net))
    assert out17["Server"] == "tcp:127.0.0.1,40433" and "HostNameInCertificate" not in out17  # default port 1433
    with pytest.raises(dbconnect.ConnectionError_, match="instance name"):
        dbconnect._odbc_through_jump(dbconnect.parse_odbc("Driver={x};Server=db\\SQLEXPRESS;"), "corp", "x", net)
    url = dbconnect._url_through_jump(sa.make_url("postgresql+psycopg://u@db.corp.local/erp"), "corp", net)
    assert url.host == "db.corp.local" and url.port == 40432 and url.query["hostaddr"] == "127.0.0.1"
    url = dbconnect._url_through_jump(sa.make_url("mysql+pymysql://u@db.corp.local:3307/erp"), "corp", net)
    assert (url.host, url.port) == ("127.0.0.1", 40307)


def test_sources_choose_a_jump_box_and_it_cant_go_while_used(jump, store, source_db):
    c, _ = jump
    engine = Engine(store, environ={"EYETABLE_SECRET_KEY": KEY})
    engine.load_db_objects(source_db, [{"schema": "main", "name": "customers", "kind": "table", "source": "crm"}])
    r = c.put("/api/sources/crm/jump", headers=AUTH, json={"jump": "corp"})
    assert r.status_code == 200 and r.json()["source"]["jump"] == "corp"
    assert c.get("/api/jumps", headers=AUTH).json()[0]["used_by"] == ["crm"]
    assert c.delete("/api/jumps/corp", headers=AUTH).status_code == 409
    assert c.put("/api/sources/crm/jump", headers=AUTH, json={"jump": "nope"}).status_code == 404
    assert c.put("/api/sources/crm/jump", headers=AUTH, json={"jump": None}).json()["source"]["jump"] is None
    assert c.delete("/api/jumps/corp", headers=AUTH).json() == {"removed": "corp"}


def test_postgres_through_the_jump_box(jump, store):
    if not PG_URL:
        pytest.skip("set EYETABLE_TEST_DATABASE_URL to run the Postgres tests")
    c, server = jump
    url = sa.make_url(PG_URL)
    prepared = dbconnect.prepare(url.render_as_string(hide_password=False).replace("+psycopg", ""), KEY)
    engine, _ = dbconnect.make_engine({**prepared.config, "jump": "corp"}, prepared.password, network=store.network)
    try:
        with engine.connect() as conn:
            assert conn.execute(sa.text("SELECT 1 + 1")).scalar() == 2
            # it really went through the tunnel: the server sees eyetable's local tunnel, not a direct client
        assert server.logins >= 1
    finally:
        engine.dispose()
    # the Connection string panel, through the jump box
    r = c.post("/api/db/inspect", headers=AUTH, json={"connection": url.render_as_string(hide_password=False), "jump": "corp"})
    assert r.status_code == 200, r.text
    assert c.post("/api/db/inspect", headers=AUTH, json={"connection": "postgresql://u:p@h/db", "jump": "nope"}).status_code == 404


def test_sql_server_through_the_jump_box(jump, store):
    if not MSSQL:
        pytest.skip("set EYETABLE_TEST_MSSQL_SERVER to run the SQL Server tests")
    pairs = [(k, v) for k, v in dbconnect.parse_odbc(MSSQL) if k.lower() != "server"] + [("Server", "127.0.0.1,1433")]
    try:
        with socket.create_connection(("127.0.0.1", 1433), timeout=2):
            pass
    except OSError:
        pytest.skip("SQL Server doesn't take TCP connections on 127.0.0.1,1433 here")
    engine, _ = dbconnect.make_engine({"odbc": dbconnect.build_odbc(pairs), "jump": "corp"}, network=store.network)
    try:
        with engine.connect() as conn:
            assert conn.execute(sa.text("SELECT 40 + 2")).scalar() == 42
    finally:
        engine.dispose()
