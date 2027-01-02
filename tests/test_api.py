from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from eyetable.api import create_app
from eyetable.engine import Engine

TOKEN = "test-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CSV = b"name,qty\nbolt,4\nnut,10\n"
PAGES = Path(__file__).resolve().parents[1] / "docs"


@pytest.fixture
def client(store):
    app = create_app(Engine(store), TOKEN, cors_origins=["https://tootallted.github.io"], max_upload_bytes=1024)
    return TestClient(app)


def post_csv(client, name, content=CSV, filename="parts.csv", **form):
    return client.post(
        f"/api/sources/{name}/uploads", headers=AUTH, files={"file": (filename, content, "text/csv")}, data=form
    )


def test_health_is_open_but_everything_else_needs_the_token(client):
    assert client.get("/api/health").json()["ok"] is True
    assert client.get("/api/sources").status_code == 401
    assert client.get("/api/sources", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/api/sources", headers=AUTH).json() == []


def test_drop_create_then_replace_and_append(client):
    r = post_csv(client, "parts", create="true")
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["rows"], body["table"], body["source"]["rows"]) == (2, "parts__data", 2)

    assert post_csv(client, "parts", filename="parts_v2.csv", mode="append").json()["source"]["rows"] == 4
    assert post_csv(client, "parts", filename="parts_v3.csv", mode="replace").json()["source"]["rows"] == 2

    [summary] = client.get("/api/sources", headers=AUTH).json()
    assert summary["name"] == "parts" and summary["type"] == "file"
    assert summary["last_upload"]["filename"] == "parts_v3.csv"

    detail = client.get("/api/sources/parts", headers=AUTH).json()
    assert [u["filename"] for u in detail["uploads"]] == ["parts_v3.csv", "parts_v2.csv", "parts.csv"]
    assert all(r["status"] == "succeeded" for r in detail["runs"])

    preview = client.get("/api/sources/parts/preview", headers=AUTH).json()
    assert preview["columns"][0] == "ET_id" and preview["columns"][-4:] == ["ET_timestamp", "ET_source", "ET_run_id", "ET_TOMBSTONE"]
    assert [row[0] for row in preview["rows"]] == [1, 2]
    assert preview["rows"][0][preview["columns"].index("ET_source")] == "parts - parts_v3.csv"


def test_upload_errors(client):
    assert post_csv(client, "Parts", create="true").status_code == 422
    assert post_csv(client, "parts", filename="parts.xlsx", create="true").status_code == 415
    assert post_csv(client, "parts", content=b"x" * 2048, create="true").status_code == 413
    assert post_csv(client, "parts", content=b"", create="true").status_code == 400
    assert post_csv(client, "missing").status_code == 404
    assert post_csv(client, "parts", create="true").status_code == 200
    assert post_csv(client, "parts", create="true").status_code == 409
    assert post_csv(client, "parts", mode="merge").status_code == 400


def test_cors_preflight_from_github_pages(client):
    r = client.options(
        "/api/sources",
        headers={
            "Origin": "https://tootallted.github.io",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
            "Access-Control-Request-Private-Network": "true",
        },
    )
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "https://tootallted.github.io"
    assert r.headers["access-control-allow-private-network"] == "true"

    other = client.options(
        "/api/sources", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"}
    )
    assert "access-control-allow-origin" not in other.headers


def test_serves_the_page_locally(store):
    app = create_app(Engine(store), TOKEN, pages_dir=PAGES)
    client = TestClient(app)
    r = client.get("/source_management/")
    assert r.status_code == 200 and "Source management" in r.text
    assert client.get("/", follow_redirects=False).headers["location"] == "/source_management/"


def test_token_is_required():
    with pytest.raises(ValueError):
        create_app(None, "")


def test_rate_limits_and_lockout(store):
    app = create_app(Engine(store), TOKEN, requests_per_minute=5, auth_failures_per_15_minutes=2)
    client = TestClient(app)
    bad = {"Authorization": "Bearer nope"}
    assert client.get("/api/sources", headers=bad).status_code == 401
    assert client.get("/api/sources", headers=bad).status_code == 401
    locked = client.get("/api/sources", headers=AUTH)  # even the right token waits out the lockout
    assert locked.status_code == 429 and int(locked.headers["retry-after"]) > 0

    # a different client (as seen through the tunnel) is unaffected, until it sends too much
    other = {**AUTH, "CF-Connecting-IP": "203.0.113.9"}
    assert [client.get("/api/sources", headers=other).status_code for _ in range(6)] == [200] * 5 + [429]


def test_upload_limit(store):
    client = TestClient(create_app(Engine(store), TOKEN, uploads_per_hour=1))
    assert post_csv(client, "parts", create="true").status_code == 200
    assert post_csv(client, "parts").status_code == 429


def test_security_headers(client):
    r = client.get("/api/health")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "no-store"


def test_client_ip_trusts_cloudflare_header_only_from_loopback():
    from starlette.requests import Request

    from eyetable.ratelimit import client_ip

    def req(peer, header=None):
        headers = [(b"cf-connecting-ip", header.encode())] if header else []
        return Request({"type": "http", "client": (peer, 1234), "headers": headers})

    assert client_ip(req("127.0.0.1", "198.51.100.7")) == "198.51.100.7"
    assert client_ip(req("::1", "198.51.100.7")) == "198.51.100.7"
    assert client_ip(req("192.0.2.1", "198.51.100.7")) == "192.0.2.1"
    assert client_ip(req("127.0.0.1")) == "127.0.0.1"
    assert client_ip(req("127.0.0.1", "not an address")) == "127.0.0.1"


REAL, FORGED = "198.51.100.7", "203.0.113.50"
TUNNELS = {  # what reaches eyetable when the caller, at REAL, makes up every header they can
    "tailscale": {"X-Forwarded-For": REAL, "CF-Connecting-IP": FORGED},
    "cloudflare": {"X-Forwarded-For": f"{FORGED}, {REAL}", "CF-Connecting-IP": REAL},
}


@pytest.mark.parametrize("tunnel", TUNNELS)
def test_a_made_up_address_does_not_replace_the_tunnels(tunnel):
    from starlette.requests import Request

    from eyetable.ratelimit import client_ip

    headers = [(k.lower().encode(), v.encode()) for k, v in TUNNELS[tunnel].items()]
    assert client_ip(Request({"type": "http", "client": ("127.0.0.1", 1), "headers": headers})) == REAL
    # from anywhere but this machine, no header is believed
    assert client_ip(Request({"type": "http", "client": ("192.0.2.1", 1), "headers": headers})) == "192.0.2.1"


def test_an_address_split_over_two_headers_uses_the_last():
    from starlette.requests import Request

    from eyetable.ratelimit import client_ip

    headers = [(b"x-forwarded-for", FORGED.encode()), (b"x-forwarded-for", REAL.encode())]
    assert client_ip(Request({"type": "http", "client": ("127.0.0.1", 1), "headers": headers})) == REAL


@pytest.mark.parametrize("header", [None, "X-Forwarded-For", "CF-Connecting-IP"])
def test_an_ipv6_block_counts_as_one_caller(header):
    from starlette.requests import Request

    from eyetable.ratelimit import client_ip

    def counted(address):
        headers = [(header.lower().encode(), address.encode())] if header else []
        return client_ip(Request({"type": "http", "client": ("127.0.0.1" if header else address, 1), "headers": headers}))

    assert counted("2001:db8:1:2::1") == counted("2001:db8:1:2:ffff:abcd:9:8") == counted("2001:0DB8:1:2::7")
    assert counted("2001:db8:1:2::1") != counted("2001:db8:1:3::1")  # the next block is someone else
    assert counted("198.51.100.7") == counted("::ffff:198.51.100.7") == "198.51.100.7"  # IPv4: each on its own
    assert counted("198.51.100.8") != counted("198.51.100.7")


def test_hopping_between_ipv6_addresses_does_not_dodge_the_lockout(store):
    client = TestClient(create_app(Engine(store), TOKEN, auth_failures_per_15_minutes=2))

    def call(address, token="nope"):
        return client.get("/api/sources", headers={"Authorization": f"Bearer {token}", "X-Forwarded-For": address}).status_code

    assert [call(f"2001:db8:1:2::{n}") for n in range(1, 5)] == [401, 401, 429, 429]
    assert call("2001:db8:1:3::1", TOKEN) == 200


@pytest.mark.parametrize("server_reads_headers", [True, False])
@pytest.mark.parametrize("tunnel", TUNNELS)
def test_changing_the_made_up_address_does_not_dodge_the_lockout(store, tunnel, server_reads_headers):
    """Through a real server, whether or not it works out the caller's address itself."""
    import threading
    import time

    import httpx
    import uvicorn

    app = create_app(Engine(store), TOKEN, auth_failures_per_15_minutes=2)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error", proxy_headers=server_reads_headers))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 20
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "the server didn't start"
            time.sleep(0.02)
        url = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}/api/sources"

        def call(made_up, token="nope", real=REAL):
            headers = {k: v.replace(FORGED, made_up).replace(REAL, real) for k, v in TUNNELS[tunnel].items()}
            return httpx.get(url, headers={**headers, "Authorization": f"Bearer {token}"}, trust_env=False).status_code

        assert [call(f"203.0.113.{n}") for n in range(1, 5)] == [401, 401, 429, 429]
        assert call("203.0.113.9", TOKEN, real="198.51.100.8") == 200  # someone else isn't locked out with them
    finally:
        server.should_exit = True
        thread.join(10)
