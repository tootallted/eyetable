"""Settings sources may use, and replacing the key stored secrets are encrypted with."""

import datetime as dt
import re
from pathlib import Path

import httpx
import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet, InvalidToken
from dotenv import dotenv_values
from typer.testing import CliRunner

import eyetable
from eyetable import cli, config, vault
from eyetable.connectors.curl_source import CurlConnector
from eyetable.credentials import (OWN_SETTINGS, SecretNotAllowedError, decrypt_secrets, encrypt_secret, fernet, key_ring,
                                  resolve_env)
from eyetable.engine import Engine
from eyetable.google_auth import GoogleConnection

OLD, NEW = Fernet.generate_key().decode(), Fernet.generate_key().decode()
BOTH = f"{NEW},{OLD}"


# -- which settings a source may use -------------------------------------------------


def curl_engine(store, seen, environ):
    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=[{"id": 1}])

    return Engine(store, lambda t, c: CurlConnector(c, client=httpx.Client(transport=httpx.MockTransport(handler))), environ=environ)


@pytest.mark.parametrize("name", ["EYETABLE_SECRET_KEY", "EYETABLE_DATABASE_URL", "eyetable_secret_key", "OTHER_PASSWORD"])
def test_a_source_cant_send_out_a_setting_it_wasnt_allowed(store, name):
    seen = []
    engine = curl_engine(store, seen, {"EYETABLE_SECRET_KEY": OLD, name: "the-value"})
    mock = httpx.Client(transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200, json=[{"id": 1}])))
    with pytest.raises(SecretNotAllowedError, match=name):
        engine.load_curl("curl https://api.test/x -H 'X-Note: ${" + name + "}'", "evil", client=mock)
    assert not any("the-value" in str(r.headers) or OLD in str(r.headers) for r in seen)


def test_an_allowed_setting_is_filled_in_until_its_taken_back(store, source_db):
    engine = Engine(store, environ={"CRM_URL": source_db})
    with pytest.raises(SecretNotAllowedError, match="eyetable secrets allow CRM_URL"):
        engine.add_source("crm", "database", {"url": "${CRM_URL}"})
    assert not store.source_exists("crm") and store.approved_env() == set()
    engine.add_source("crm", "database", {"url": "${CRM_URL}"}, approve_env=["CRM_URL"])
    assert engine.discover("crm") and vault.refused_env(store) == {}
    assert store.disallow_env("CRM_URL") and not store.disallow_env("CRM_URL")
    with pytest.raises(SecretNotAllowedError):
        engine.discover("crm")
    assert vault.refused_env(store) == {"crm": ["CRM_URL"]}


def test_eyetables_own_settings_cant_be_allowed(store):
    with pytest.raises(SecretNotAllowedError):
        store.approve_env(["CRM_URL", "EYETABLE_SECRET_KEY"])
    assert store.approved_env() == set()
    with pytest.raises(SecretNotAllowedError):  # even if it got into the list some other way
        resolve_env("${EYETABLE_SECRET_KEY}", {"EYETABLE_SECRET_KEY": OLD}, allowed={"EYETABLE_SECRET_KEY"})


def test_sources_from_before_the_list_keep_loading(store):
    store.save_source("crm", "database", {"password": "${CRM_DB_PASSWORD}", "url": "${EYETABLE_DATABASE_URL}"})
    with store.db.begin() as conn:
        store.source_env.drop(conn)
    store.init()
    assert store.approved_env() == {"CRM_DB_PASSWORD"}  # but never eyetable's own
    store.save_source("later", "database", {"password": "${ANOTHER}"})
    store.init()
    assert store.approved_env() == {"CRM_DB_PASSWORD"}  # only the first time


def test_every_setting_the_code_reads_is_eyetables_own():
    source = "\n".join(p.read_text(encoding="utf-8") for p in Path(eyetable.__file__).parent.rglob("*.py"))
    read = set(re.findall(r"""(?:env|environ)(?:\.get\(|\[)\s*["']([A-Z][A-Z0-9_]+)["']""", source))
    assert "EYETABLE_API_TOKEN" in read and read <= OWN_SETTINGS


# -- replacing the key ---------------------------------------------------------------


def test_the_key_ring():
    assert key_ring({}) is None and key_ring({"EYETABLE_SECRET_KEY_OLD": OLD}) is None
    assert key_ring({"EYETABLE_SECRET_KEY": NEW}) == NEW
    assert key_ring({"EYETABLE_SECRET_KEY": NEW, "EYETABLE_SECRET_KEY_OLD": f" {OLD}, "}) == BOTH
    before = encrypt_secret("tok", OLD)
    assert decrypt_secrets(before, BOTH) == "tok"
    assert decrypt_secrets(encrypt_secret("tok", BOTH), NEW) == "tok"  # new secrets use the new key


def fill(store, key=OLD):
    """A secret in every place eyetable keeps one."""
    enc = lambda v: encrypt_secret(v, key)  # noqa: E731
    now = dt.datetime.now(dt.timezone.utc)
    store.save_source("api", "curl", {"url": "https://x", "variables": {"a": enc("one"), "b": enc("two")},
                                      "certificate": {"pem": enc("pem"), "ca": None}, "list": [enc("three")]})
    store.save_source("plain", "file", {"format": "csv"})
    with store.db.begin() as conn:
        conn.execute(sa.insert(store.destinations).values(id="wh", config={"password": enc("pw")}, schema_name="dbo",
                                                          created_at=now, updated_at=now))
        conn.execute(sa.insert(store.models).values(name="m", destination="eyetable", sql="select 1", api_key=enc("k"),
                                                    created_at=now, updated_at=now))
    store.save_jump_host("vpn", host="h", port=22, username="u", private_key=enc("ssh"), public_key="pub", host_key=None)
    store.save_google_connection("a@b.co", fernet(key).encrypt(b"refresh").decode(), "s")
    store.save_entra_cache(fernet(key).encrypt(b"{}").decode())


def test_rotate_encrypts_every_secret_with_the_new_key(store):
    fill(store)
    assert sum(r["old"] for r in vault.survey(store, BOTH)) == 9
    vault.note_served(store, BOTH)
    assert vault.rotate(store, BOTH) == 9
    rows = vault.survey(store, NEW)  # the old key is gone now
    assert sum(r["current"] for r in rows) == 9 and not any(r["old"] or r["unreadable"] for r in rows)
    config_ = decrypt_secrets(store.get_source("api").config, NEW)
    assert config_ == {"url": "https://x", "variables": {"a": "one", "b": "two"}, "certificate": {"pem": "pem", "ca": None},
                       "list": ["three"]}
    assert decrypt_secrets(store.get_jump_host("vpn").private_key, NEW) == "ssh"
    assert fernet(NEW).decrypt(store.get_google_connection()["refresh_token"].encode()) == b"refresh"
    assert fernet(NEW).decrypt(store.get_entra_cache().encode()) == b"{}"
    with pytest.raises(InvalidToken):
        fernet(OLD).decrypt(store.get_entra_cache().encode())
    assert vault.rotate(store, BOTH) == 0  # nothing left to do


def test_rotate_changes_nothing_if_any_secret_cant_be_read(store):
    fill(store)
    store.save_source("lost", "curl", {"variables": {"a": encrypt_secret("x", Fernet.generate_key().decode())}})
    vault.note_served(store, BOTH)
    with pytest.raises(vault.VaultError, match="sources lost"):
        vault.rotate(store, BOTH)
    rows = vault.survey(store, BOTH)
    assert sum(r["old"] for r in rows) == 9 and sum(r["current"] for r in rows) == 0


def test_rotate_waits_for_the_server_to_know_the_new_key(store):
    fill(store)
    vault.note_served(store, OLD)
    with pytest.raises(vault.VaultError, match="Restart eyetable"):
        vault.rotate(store, BOTH)
    assert vault.rotate(store, BOTH, force=True) == 9


def test_a_google_connection_works_during_and_after_the_switch(store):
    store.save_google_connection("a@b.co", fernet(OLD).encrypt(b"refresh-1").decode(), "s")
    asked = []

    def handler(request):
        asked.append(request.content.decode())
        return httpx.Response(200, json={"access_token": "at", "expires_in": 3600})

    def token(keys):
        return GoogleConnection(store, "id", "secret", keys, httpx.Client(transport=httpx.MockTransport(handler))).access_token()

    assert token(OLD) == token(BOTH) == "at"
    vault.note_served(store, BOTH)
    vault.rotate(store, BOTH)
    assert token(NEW) == "at" and all("refresh-1" in a for a in asked) and len(asked) == 3


def test_replacing_the_key_from_the_command_line(store, tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text(f"# mine\nOTHER=1\nEYETABLE_SECRET_KEY={OLD}\nLAST=2\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_engine", lambda: Engine(store))
    monkeypatch.setattr(config, "env_file", lambda: env)

    def load():  # what starting a command does
        for name in ("EYETABLE_SECRET_KEY", "EYETABLE_SECRET_KEY_OLD"):
            value = dotenv_values(env).get(name)
            monkeypatch.setenv(name, value) if value else monkeypatch.delenv(name, raising=False)

    def run(*args, code=0):
        load()
        result = CliRunner().invoke(cli.app, ["secrets", *args])
        assert result.exit_code == code, result.output
        for key in (OLD, dotenv_values(env)["EYETABLE_SECRET_KEY"]):
            assert key not in result.output  # no command shows a key
        return " ".join(result.output.split())

    load()
    fill(store)
    vault.note_served(store, OLD)
    run("new-key")
    now = dotenv_values(env)
    assert now["EYETABLE_SECRET_KEY_OLD"] == OLD and now["EYETABLE_SECRET_KEY"] != OLD
    assert now["OTHER"] == "1" and now["LAST"] == "2" and "# mine" in env.read_text(encoding="utf-8")
    assert "isn't finished" in run("new-key", code=1)  # a second one would lose track of the first
    assert "Restart eyetable" in run("rotate", code=1)
    assert "still need the old key" in run("status")
    load()
    vault.note_served(store, key_ring())  # the restart
    assert "9 secrets encrypted again" in run("rotate")
    assert "nothing needs the old key" in run("status")
    assert "sources may use CRM_DB_PASSWORD" in run("allow", "CRM_DB_PASSWORD")
    assert "can't be approved" in run("allow", "EYETABLE_API_TOKEN", code=1)


def test_new_key_leaves_env_alone_when_the_key_isnt_kept_there(store, tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("OTHER=1\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_engine", lambda: Engine(store))
    monkeypatch.setattr(config, "env_file", lambda: env)
    monkeypatch.setenv("EYETABLE_SECRET_KEY", OLD)
    monkeypatch.delenv("EYETABLE_SECRET_KEY_OLD", raising=False)
    result = CliRunner().invoke(cli.app, ["secrets", "new-key"])
    assert result.exit_code == 1 and env.read_text(encoding="utf-8") == "OTHER=1\n"
