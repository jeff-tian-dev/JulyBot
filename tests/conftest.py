"""Pytest setup, shared by every test file.

1. Tests never read `.env`. `config.settings` calls `load_dotenv()`, which would
   fill in every value set below only as a default — so real credentials not
   listed here (X cookies via the legacy `TWITTER_COOKIES`, the Stripe key, …)
   would leak into tests, and a missing mock would use them for real.
2. Required env vars are stubbed before any project import, because
   `config.settings` raises on a missing one at import time.
3. Any connection off this machine fails the test (`_block_network`).
4. `db_pool` gives a test its own empty Postgres database with the real schema
   (see `tests/db.py`). Those tests are marked `db` and skip without pgserver.
"""
from __future__ import annotations

import os
import socket

import dotenv

dotenv.load_dotenv = lambda *args, **kwargs: False  # must run before config.settings is imported

os.environ.setdefault("DISCORD_TOKEN", "test-discord-token")
os.environ.setdefault("DISCORD_GUILD_ID", "0")
os.environ.setdefault("COC_API_TOKEN", "test-coc-token")
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:5432/test")
os.environ.setdefault("BASE_IMAGE_DIR", "./data/bases")
os.environ.setdefault("BASE_CACHE_SIZE", "750")
os.environ.setdefault("YOUTUBE_CHANNEL_IDS", "")
os.environ.setdefault("X_COOKIES", "")
os.environ.setdefault("X_SESSION_NAME", "blossom_x")
os.environ.setdefault("X_POLL_INTERVAL_MINUTES", "10")
os.environ.setdefault("X_PING_ROLE_ID", "0")
os.environ.setdefault("YOUTUBE_FEED_POLL_INTERVAL_MINUTES", "10")
os.environ.setdefault("YOUTUBE_PING_ROLE_ID", "0")
os.environ.setdefault("MOD_LOG_CHANNEL_ID", "1514111681222148219")
os.environ.setdefault("COC_CLAN_TAG", "#2PP")

import pytest  # noqa: E402

from tests.db import db_pool, db_uri, pg_template  # noqa: E402,F401  (fixtures, found by name)

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "db: runs against a real temporary Postgres (needs pgserver, see requirements-dev.txt)"
    )


def _is_local(address) -> bool:
    if isinstance(address, (str, bytes)):  # AF_UNIX path
        return True
    host = address[0] if isinstance(address, tuple) and address else None
    return host in _LOCAL_HOSTS


@pytest.fixture(autouse=True)
def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any test that tries to reach the internet.

    A test that forgets to mock an HTTP call (CoC, Stripe, X, YouTube, Discord)
    would otherwise make the real call — slowly, flakily, and possibly with
    real credentials. Unix sockets and localhost stay allowed (the `db` tests).
    """
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo

    def _refuse(target) -> None:
        raise RuntimeError(f"Test tried to reach the network ({target!r}); mock the call instead.")

    def connect(self, address):
        if not _is_local(address):
            _refuse(address)
        return real_connect(self, address)

    def connect_ex(self, address):
        if not _is_local(address):
            _refuse(address)
        return real_connect_ex(self, address)

    def getaddrinfo(host, *args, **kwargs):
        if isinstance(host, bytes):
            host = host.decode()
        if host is not None and host not in _LOCAL_HOSTS:
            _refuse(host)
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
