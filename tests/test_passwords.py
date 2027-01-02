"""Signing in with an email address and password (passwords.py), beside Google and Microsoft."""

import datetime as dt
import re

import pytest
from fastapi.testclient import TestClient

from eyetable import passwords as pw
from eyetable.api import create_app
from eyetable.engine import Engine
from eyetable.signin import SignIn

TOKEN = "test-token-0123456789"
ADMIN = {"Authorization": f"Bearer {TOKEN}"}
PAGE = "https://tootallted.github.io/eyetable/source_management/"


class FakeMailer:
    host, port = "smtp.test", 587

    def __init__(self):
        self.sent = []

    def send(self, to, subject, text, html_body=None):
        self.sent.append((to, subject, text))


@pytest.fixture
def app(store):
    signin = SignIn(TOKEN, allowed=None)
    app = create_app(Engine(store), TOKEN, signin=signin, cors_origins=["https://tootallted.github.io"])
    app.state.group_runner.mailer = FakeMailer()
    signin.directory.save_user("boss@example.com", "admin")
    return app


def mail(app):
    return app.state.group_runner.mailer.sent


def temp_from(text):
    return text.split("temporary password:\n\n")[1].split("\n")[0]


def test_hashes_and_rules():
    h = pw.hash_password("correct horse battery")
    assert h.startswith("scrypt$") and "correct" not in h
    assert pw.check_password("correct horse battery", h) and not pw.check_password("wrong", h)
    assert pw.hash_password("same") != pw.hash_password("same")  # salted
    with pytest.raises(pw.PasswordError, match="at least 10"):
        pw.check_rules("short", "a@b.com")
    with pytest.raises(pw.PasswordError, match="email address"):
        pw.check_rules("ann@example.com", "ann@example.com")
    pw.check_rules("long enough pass", "a@b.com")


def test_links_point_only_at_our_own_page():
    allowed, own = ["https://tootallted.github.io"], "http://127.0.0.1:8765"
    assert pw.safe_page_url(PAGE + "?x=1#y", allowed, own) == PAGE
    assert pw.safe_page_url("https://evil.example/eyetable/", allowed, own) == "http://127.0.0.1:8765/source_management/"
    assert pw.safe_page_url("javascript:alert(1)", allowed, own) == "http://127.0.0.1:8765/source_management/"
    assert pw.safe_page_url(None, allowed, own) == "http://127.0.0.1:8765/source_management/"


def test_a_new_user_gets_a_temporary_password_and_chooses_their_own(app):
    c = TestClient(app)
    r = c.put("/api/admin/users/ann@example.com", headers=ADMIN, json={"role": "operator", "page_url": PAGE})
    assert r.status_code == 200 and r.json()["invitation"] == {"emailed": True} and r.json()["password"] == "temporary"
    [(to, subject, text)] = mail(app)
    assert to == ["ann@example.com"] and subject == "You've been added to eyetable" and PAGE in text
    temp = temp_from(text)
    assert "password_hash" not in str(c.get("/api/admin/users", headers=ADMIN).json())  # never sent out

    bad = c.post("/api/session", json={"provider": "password", "email": "ann@example.com", "password": "nope"})
    assert bad.status_code == 401 and bad.json()["detail"] == "wrong email address or password"
    first = c.post("/api/session", json={"provider": "password", "email": "ann@example.com", "password": temp})
    assert first.status_code == 409 and "choose your own password" in first.json()["detail"]
    weak = c.post("/api/session", json={"provider": "password", "email": "ann@example.com", "password": temp, "new_password": "short"})
    assert weak.status_code == 400
    ok = c.post("/api/session", json={"provider": "password", "email": "Ann@Example.com", "password": temp,
                                      "new_password": "a much better one"})
    assert ok.status_code == 200 and ok.json()["role"] == "operator" and ok.json()["provider"] == "password"
    session = {"Authorization": f"Bearer {ok.json()['session']}"}
    assert c.get("/api/session", headers=session).json()["email"] == "ann@example.com"
    assert c.post("/api/session", json={"provider": "password", "email": "ann@example.com", "password": temp}).status_code == 401
    again = c.post("/api/session", json={"provider": "password", "email": "ann@example.com", "password": "a much better one"})
    assert again.status_code == 200  # now an ordinary password


def test_forgot_password_emails_a_one_time_link(app):
    c = TestClient(app)
    c.put("/api/admin/users/ann@example.com", headers=ADMIN, json={"role": "reader"})
    mail(app).clear()
    r = c.post("/api/password/forgot", json={"email": "ann@example.com", "page_url": PAGE})
    assert r.status_code == 200 and r.json()["sent"] is True
    [(to, subject, text)] = mail(app)
    token = re.search(r"#reset=([^&\s]+)&email=", text).group(1)
    assert text.count(PAGE + "#reset=") == 1

    nobody = c.post("/api/password/forgot", json={"email": "stranger@example.com"})
    assert nobody.json()["sent"] is True and len(mail(app)) == 1  # the same answer; nothing sent

    done = c.post("/api/password/reset", json={"token": token, "new_password": "brand new password"})
    assert done.status_code == 200 and done.json()["email"] == "ann@example.com" and done.json()["session"]
    assert c.post("/api/password/reset", json={"token": token, "new_password": "another one again"}).status_code == 400  # once
    assert c.post("/api/session", json={"provider": "password", "email": "ann@example.com",
                                        "password": "brand new password"}).status_code == 200


def test_an_admin_resets_a_password(app):
    c = TestClient(app)
    c.put("/api/admin/users/ann@example.com", headers=ADMIN, json={"role": "reader"})
    r = c.post("/api/admin/users/ann@example.com/reset-password", headers=ADMIN, json={"page_url": PAGE})
    assert r.json() == {"email": "ann@example.com", "emailed": True}
    assert mail(app)[-1][1] == "Your eyetable password was reset"
    temp = temp_from(mail(app)[-1][2])
    assert c.post("/api/session", json={"provider": "password", "email": "ann@example.com", "password": temp}).status_code == 409
    # without email, the admin is given the temporary password to pass on
    app.state.group_runner.mailer = None
    r = c.post("/api/admin/users/ann@example.com/reset-password", headers=ADMIN, json={}).json()
    assert r["emailed"] is False and "isn't set up" in r["why"] and len(r["temporary_password"]) >= 12


def test_disabled_users_and_expired_temporary_passwords_are_refused(app, store):
    c = TestClient(app)
    c.put("/api/admin/users/ann@example.com", headers=ADMIN, json={"role": "reader"})
    store.set_password("ann@example.com", pw.hash_password("good password one"), False)
    c.put("/api/admin/users/ann@example.com/disabled", headers=ADMIN, json={"disabled": True})
    r = c.post("/api/session", json={"provider": "password", "email": "ann@example.com", "password": "good password one"})
    assert r.status_code == 401  # the same answer as a wrong password
    c.put("/api/admin/users/ann@example.com/disabled", headers=ADMIN, json={"disabled": False})
    store.set_password("ann@example.com", pw.hash_password("temporary pass"), True)
    with store.db.begin() as conn:
        conn.execute(store.users.update().values(password_set_at=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=8)))
    r = c.post("/api/session", json={"provider": "password", "email": "ann@example.com", "password": "temporary pass"})
    assert r.status_code == 401 and "expired" in r.json()["detail"]


def test_google_microsoft_and_password_are_one_profile(app):
    from eyetable.signin import Person

    signin = SignIn(TOKEN)
    c = TestClient(app)
    c.put("/api/admin/users/ann@example.com", headers=ADMIN, json={"role": "operator"})
    users = {u["email"]: u for u in c.get("/api/admin/users", headers=ADMIN).json()["users"]}
    assert users["ann@example.com"]["password"] == "temporary"
    s = signin.session_for(Person("ann@example.com", "google", None))["session"]
    assert c.get("/api/session", headers={"Authorization": f"Bearer {s}"}).json()["role"] == "operator"


def sign_in(c, email, password, caller, **more):
    """A password sign-in from an address of its own, so only the limit for the email address counts."""
    return c.post("/api/session", headers={"X-Forwarded-For": caller},
                  json={"provider": "password", "email": email, "password": password, **more})


def add_ann(c, app):
    c.put("/api/admin/users/ann@example.com", headers=ADMIN, json={"role": "reader"})
    app.state.load_queue.engine.store.set_password("ann@example.com", pw.hash_password("good password one"), False)


def guess(c, email, start=1, n=10):
    return [sign_in(c, email, f"guess {i}", f"198.51.100.{i}").status_code for i in range(start, start + n)]


def test_wrong_passwords_from_many_addresses_pause_the_account(app):
    c = TestClient(app)
    add_ann(c, app)
    c.put("/api/admin/users/bob@example.com", headers=ADMIN, json={"role": "reader"})
    bob = temp_from(mail(app)[-1][2])
    assert guess(c, "ann@example.com", n=12) == [401] * 10 + [429] * 2
    right = sign_in(c, " ANN@example.com ", "good password one", "203.0.113.1")  # however it's typed, and from anywhere
    assert right.status_code == 429 and 0 < int(right.headers["retry-after"]) <= 901
    assert "Forgot password" in right.json()["detail"]
    assert sign_in(c, "bob@example.com", bob, "203.0.113.1").status_code == 409  # no one else is paused
    actions = [e["action"] for e in c.get("/api/audit?text=paused", headers=ADMIN).json()["entries"]]
    assert actions == ["Sign-in with a password was refused, and is paused after too many wrong ones"]


def test_the_pause_does_not_tell_who_is_a_user(app):
    c = TestClient(app)
    add_ann(c, app)
    answers = {}
    for email in ("ann@example.com", "stranger@example.com"):
        answers[email] = [(r.status_code, r.json()) for r in (sign_in(c, email, "nope", f"198.51.100.{i}") for i in range(12))]
    assert answers["ann@example.com"] == answers["stranger@example.com"]


def test_the_right_password_starts_the_count_again(app):
    c = TestClient(app)
    add_ann(c, app)
    assert guess(c, "ann@example.com", n=9) == [401] * 9
    assert sign_in(c, "ann@example.com", "good password one", "203.0.113.1").status_code == 200
    assert guess(c, "ann@example.com", start=20, n=10) == [401] * 10


def test_a_new_password_ends_the_pause(app):
    c = TestClient(app)
    add_ann(c, app)
    guess(c, "ann@example.com")
    c.post("/api/password/forgot", json={"email": "ann@example.com", "page_url": PAGE})
    token = re.search(r"#reset=([^&\s]+)&email=", mail(app)[-1][2]).group(1)
    done = c.post("/api/password/reset", json={"token": token, "new_password": "brand new password"})
    assert done.status_code == 200 and done.json()["session"]
    guess(c, "ann@example.com", start=20)
    assert sign_in(c, "ann@example.com", "brand new password", "203.0.113.1").status_code == 429
    c.post("/api/admin/users/ann@example.com/reset-password", headers=ADMIN, json={"page_url": PAGE})
    temp = temp_from(mail(app)[-1][2])
    assert sign_in(c, "ann@example.com", temp, "203.0.113.1", new_password="my own password").status_code == 200


def test_google_still_signs_in_while_passwords_are_paused(app, monkeypatch):
    from eyetable.signin import Person

    c = TestClient(app)
    add_ann(c, app)
    guess(c, "ann@example.com")
    monkeypatch.setattr(SignIn, "verify_google", lambda self, token: Person("ann@example.com", "google", "Ann"))
    assert c.post("/api/session", json={"provider": "google", "token": "a-google-token"}).status_code == 200


def test_the_pause_ends_by_itself_and_guesses_at_once_cannot_slip_past(app, store):
    from concurrent.futures import ThreadPoolExecutor

    from eyetable.ratelimit import SlidingWindow
    from eyetable.signin import SignInError, TooManyPasswords
    from eyetable.users import Directory

    now = [0.0]
    signin = SignIn(TOKEN)
    signin.directory = Directory(store)
    signin.password_failures = SlidingWindow(10, 900, clock=lambda: now[0])

    def attempt(_):
        try:
            signin.sign_in_password("nobody@example.com", "guess")
        except SignInError as exc:
            return exc.status

    with ThreadPoolExecutor(8) as pool:
        assert sorted(pool.map(attempt, range(24))) == [401] * 10 + [429] * 14
    now[0] = 899
    with pytest.raises(TooManyPasswords, match="in 1 minute,"):
        signin.sign_in_password("nobody@example.com", "guess")
    now[0] = 900
    assert attempt(0) == 401


def test_addresses_tried_long_ago_are_forgotten():
    from eyetable.ratelimit import SlidingWindow

    now = [0.0]
    window = SlidingWindow(10, 900, clock=lambda: now[0])
    for i in range(10_000):
        window.hit(f"{i}@example.com")
    now[0] = 1000
    window.hit("new@example.com")
    assert list(window._events) == ["new@example.com"]
