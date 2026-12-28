"""Runtime settings, read from the environment (and a local .env file)."""

import os
from pathlib import Path
from dataclasses import dataclass

from dotenv import dotenv_values, find_dotenv, load_dotenv, set_key

DEFAULT_DATABASE_URL = "postgresql+psycopg://eyetable:eyetable@localhost:5432/eyetable"


@dataclass(frozen=True)
class Settings:
    database_url: str
    meta_schema: str
    data_schema: str


def load_settings() -> Settings:
    load_dotenv()
    return Settings(
        database_url=os.environ.get("EYETABLE_DATABASE_URL", DEFAULT_DATABASE_URL),
        meta_schema=os.environ.get("EYETABLE_META_SCHEMA", "eyetable"),
        data_schema=os.environ.get("EYETABLE_DATA_SCHEMA", "eyetable_raw"),
    )


def env_file() -> Path | None:
    """The .env file load_settings reads, if there is one."""
    found = find_dotenv()
    return Path(found) if found else None


def replace_in_env(path: Path, name: str, expected: str, changes: dict[str, str]) -> None:
    """Write settings into the .env file, once `name` is found there with the value in use."""
    held = dotenv_values(path).get(name)
    if held != expected:
        raise ValueError(f"{name} isn't set in {path}, or a different value is in use")
    for key, value in changes.items():
        set_key(path, key, value, quote_mode="never", encoding="utf-8")


def add_to_env(path: Path, name: str, value: str) -> None:
    """Add a setting to the .env file. Refuses to replace one that's there."""
    if dotenv_values(path).get(name):
        raise ValueError(f"{name} is already set in {path}")
    set_key(path, name, value, quote_mode="never", encoding="utf-8")
