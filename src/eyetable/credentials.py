"""`${NAME}` references in source configs, resolved from the environment at run time.

Source configs are stored in the core database with the references intact, so a
password or API key only ever lives in the environment (or a .env file).

A source can only use the settings approved for sources (CoreStore.approved_env), and
never eyetable's own (OWN_SETTINGS): a source sends what it holds to wherever it
points, so one that could name EYETABLE_SECRET_KEY could give it away.
"""

import os
import re
from collections.abc import Collection, Mapping
from typing import Any

_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


KEY_SETTING = "EYETABLE_SECRET_KEY"
OLD_KEY_SETTING = "EYETABLE_SECRET_KEY_OLD"  # keys used before it, comma-separated: they still open stored secrets

# eyetable's own settings: no source may use them, approved or not. Every setting the code reads
# must be here (tests/test_vault.py checks).
OWN_SETTINGS = frozenset({
    KEY_SETTING, OLD_KEY_SETTING, "EYETABLE_DATABASE_URL", "EYETABLE_META_SCHEMA", "EYETABLE_DATA_SCHEMA",
    "EYETABLE_QUERY_DATABASE_URL", "EYETABLE_QUERY_TIMEOUT_S", "EYETABLE_LIMITED_DATABASE_URL",
    "EYETABLE_AUTHOR_DATABASE_URL", "EYETABLE_VIEWS_SCHEMA", "EYETABLE_CONTROL_DATABASE_URL",
    "EYETABLE_PROVISION_DATABASE_URL",
    "EYETABLE_API_TOKEN", "EYETABLE_CORS_ORIGINS", "EYETABLE_HOOK_KEY", "EYETABLE_ALLOWED_USERS",
    "EYETABLE_GOOGLE_SIGNIN_CLIENT_ID", "EYETABLE_MS_CLIENT_ID", "EYETABLE_MS_TENANT_ID", "EYETABLE_ENTRA_CLIENT_ID",
    "EYETABLE_SESSION_HOURS", "EYETABLE_MAX_UPLOAD_MB", "EYETABLE_FILE_FOLDERS", "EYETABLE_SMTP_HOST",
    "EYETABLE_SMTP_PORT", "EYETABLE_SMTP_USER", "EYETABLE_SMTP_PASSWORD", "EYETABLE_SMTP_FROM",
    "EYETABLE_SMTP_SECURITY", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
})


def own_setting(name: str) -> bool:
    return name.upper() in OWN_SETTINGS  # Windows doesn't tell EYETABLE_x from eyetable_x


class SecretNotAllowedError(ValueError):
    """A source names a setting it may not use."""


class MissingSecretError(KeyError):
    def __init__(self, names: list[str]):
        self.names = names
        super().__init__(f"environment variable(s) not set: {', '.join(names)}")

    def __str__(self) -> str:
        return self.args[0]


def env_ref(name: str) -> str:
    return "${" + name + "}"


def env_refs(value: Any) -> set[str]:
    """Every NAME that `value` refers to as `${NAME}`."""
    if isinstance(value, str):
        return set(_ENV_REF.findall(value))
    if isinstance(value, dict):
        return set().union(*(env_refs(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(env_refs(v) for v in value))
    return set()


def resolve_env(value: Any, environ: Mapping[str, str] | None = None, allowed: Collection[str] = ()) -> Any:
    """Return a copy of `value` with every `${NAME}` replaced from `environ`. Each name must be in
    `allowed` (the settings approved for sources), and not one of eyetable's own."""
    environ = os.environ if environ is None else environ
    names = env_refs(value)
    own = sorted(n for n in names if own_setting(n))
    if own:
        raise SecretNotAllowedError(f"{', '.join(own)} {'is' if len(own) == 1 else 'are'} eyetable's own, so a source can't use "
                                    f"{'it' if len(own) == 1 else 'them'}")
    refused = sorted(n for n in names if n not in allowed)
    if refused:
        raise SecretNotAllowedError(f"{', '.join(refused)} {'is' if len(refused) == 1 else 'are'}n't approved for sources to use; "
                                    f"on the eyetable server, run: eyetable secrets allow {' '.join(refused)}")
    missing: set[str] = set()

    def sub(match: re.Match) -> str:
        name = match.group(1)
        if name in environ:
            return environ[name]
        missing.add(name)
        return match.group(0)

    def walk(v: Any) -> Any:
        if isinstance(v, str):
            return _ENV_REF.sub(sub, v)
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        return v

    resolved = walk(value)
    if missing:
        raise MissingSecretError(sorted(missing))
    return resolved


# -- secrets stored encrypted in a source config ------------------------------
# Values captured from a pasted command (a bearer token, an API key) are kept in
# the source config as "eyetable-enc:<Fernet token>", encrypted with
# EYETABLE_SECRET_KEY, and decrypted only when a connector is opened.

ENC_PREFIX = "eyetable-enc:"


class SecretKeyError(ValueError):
    pass


def key_ring(environ: Mapping[str, str] | None = None) -> str | None:
    """The key secrets are encrypted with, then any older ones that still open them: "new,old"."""
    environ = os.environ if environ is None else environ
    key = (environ.get(KEY_SETTING) or "").strip()
    old = [k.strip() for k in (environ.get(OLD_KEY_SETTING) or "").split(",") if k.strip()]
    return ",".join([key, *(k for k in old if k != key)]) if key else None


def fernet(keys: str | None):
    """Encrypts with the first of `keys` (see key_ring), and opens what any of them encrypted."""
    from cryptography.fernet import Fernet, MultiFernet

    if not keys:
        raise SecretKeyError("EYETABLE_SECRET_KEY is not set (.env), so secrets can't be encrypted or read")
    return MultiFernet([Fernet(k.strip().encode()) for k in keys.split(",")])


def encrypt_secret(value: str, key: str | None) -> str:
    return ENC_PREFIX + fernet(key).encrypt(value.encode()).decode()


def decrypt_secrets(value: Any, key: str | None) -> Any:
    """A copy of `value` with every encrypted string decrypted."""
    from cryptography.fernet import InvalidToken

    opener = None

    def walk(v: Any) -> Any:
        nonlocal opener
        if isinstance(v, str) and v.startswith(ENC_PREFIX):
            opener = opener or fernet(key)
            try:
                return opener.decrypt(v[len(ENC_PREFIX):].encode()).decode()
            except InvalidToken:
                raise SecretKeyError("a stored secret can't be decrypted (EYETABLE_SECRET_KEY changed?)") from None
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        return v

    return walk(value)
