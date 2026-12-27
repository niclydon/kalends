"""Tests for PostgresStore connection-level guards (OB-71148):
application_name, statement_timeout, lock_timeout, and
idle_in_transaction_session_timeout on every connection.
"""

from __future__ import annotations

import os
import sys
import types

import pytest

from kalends.store import (
    DEFAULT_APPLICATION_NAME,
    DEFAULT_IDLE_IN_TRANSACTION_SESSION_TIMEOUT_MS,
    DEFAULT_LOCK_TIMEOUT_MS,
    DEFAULT_STATEMENT_TIMEOUT_MS,
    KalendsError,
    PostgresStore,
    _build_connect_kwargs,
)


def _install_fake_psycopg(monkeypatch, calls: list):
    """Install a minimal fake psycopg module so PostgresStore._connect can be
    unit-tested without a live database or psycopg installed."""
    fake_psycopg = types.ModuleType("psycopg")
    fake_rows = types.ModuleType("psycopg.rows")
    fake_conninfo = types.ModuleType("psycopg.conninfo")

    sentinel_dict_row = object()
    fake_rows.dict_row = sentinel_dict_row

    def fake_conninfo_to_dict(dsn: str) -> dict:
        out: dict = {}
        if "options=" in dsn:
            # Handle simple test DSNs of the form "dbname=x options='...'"
            after = dsn.split("options=", 1)[1]
            if after.startswith("'"):
                out["options"] = after[1:].split("'", 1)[0]
            else:
                out["options"] = after.split(" ", 1)[0]
        return out

    fake_conninfo.conninfo_to_dict = fake_conninfo_to_dict

    def fake_connect(dsn, **kwargs):
        calls.append((dsn, kwargs))
        return object()

    fake_psycopg.connect = fake_connect
    fake_psycopg.rows = fake_rows
    fake_psycopg.conninfo = fake_conninfo

    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
    monkeypatch.setitem(sys.modules, "psycopg.rows", fake_rows)
    monkeypatch.setitem(sys.modules, "psycopg.conninfo", fake_conninfo)
    return sentinel_dict_row


def test_build_connect_kwargs_defaults():
    kwargs = _build_connect_kwargs(
        "postgresql:///nexus",
        application_name=DEFAULT_APPLICATION_NAME,
        statement_timeout_ms=DEFAULT_STATEMENT_TIMEOUT_MS,
        lock_timeout_ms=DEFAULT_LOCK_TIMEOUT_MS,
        idle_in_transaction_session_timeout_ms=(
            DEFAULT_IDLE_IN_TRANSACTION_SESSION_TIMEOUT_MS
        ),
    )
    assert kwargs["application_name"] == "kalends-mcp"
    assert kwargs["options"] == (
        "-c statement_timeout=60000 "
        "-c lock_timeout=10000 "
        "-c idle_in_transaction_session_timeout=60000"
    )


def test_build_connect_kwargs_preserves_existing_dsn_options():
    def fake_parse(dsn):
        return {"dbname": "nexus", "options": "-c search_path=custom -c statement_timeout=0"}

    kwargs = _build_connect_kwargs(
        "dbname=nexus options='-c search_path=custom -c statement_timeout=0'",
        application_name="kalends-mcp",
        statement_timeout_ms=60_000,
        lock_timeout_ms=10_000,
        idle_in_transaction_session_timeout_ms=60_000,
        conninfo_to_dict=fake_parse,
    )
    # Existing options are kept first; guard flags are appended after so they win.
    assert kwargs["options"].startswith("-c search_path=custom -c statement_timeout=0 ")
    assert kwargs["options"].endswith(
        "-c statement_timeout=60000 "
        "-c lock_timeout=10000 "
        "-c idle_in_transaction_session_timeout=60000"
    )


def test_postgres_store_connect_passes_guards(monkeypatch):
    calls: list = []
    sentinel_dict_row = _install_fake_psycopg(monkeypatch, calls)

    store = PostgresStore("postgresql:///nexus")
    store._connect()

    assert len(calls) == 1
    dsn, kwargs = calls[0]
    assert dsn == "postgresql:///nexus"
    assert kwargs["row_factory"] is sentinel_dict_row
    assert kwargs["application_name"] == "kalends-mcp"
    assert kwargs["options"] == (
        "-c statement_timeout=60000 "
        "-c lock_timeout=10000 "
        "-c idle_in_transaction_session_timeout=60000"
    )


def test_postgres_store_connect_merges_dsn_options_and_custom_overrides(monkeypatch):
    calls: list = []
    _install_fake_psycopg(monkeypatch, calls)

    store = PostgresStore(
        "dbname=nexus options='-c work_mem=16MB'",
        application_name="kalends-worker",
        statement_timeout_ms=15_000,
        lock_timeout_ms=2_500,
        idle_in_transaction_session_timeout_ms=30_000,
    )
    store._connect()

    _, kwargs = calls[0]
    assert kwargs["application_name"] == "kalends-worker"
    assert kwargs["options"] == (
        "-c work_mem=16MB "
        "-c statement_timeout=15000 "
        "-c lock_timeout=2500 "
        "-c idle_in_transaction_session_timeout=30000"
    )


@pytest.mark.parametrize("bad_kwargs", [
    {"application_name": ""},
    {"application_name": "   "},
    {"application_name": "kalends\nmcp"},
    {"application_name": 123},
    {"statement_timeout_ms": 0},
    {"statement_timeout_ms": -1},
    {"statement_timeout_ms": True},
    {"statement_timeout_ms": "60s"},
    {"lock_timeout_ms": 0},
    {"lock_timeout_ms": False},
    {"idle_in_transaction_session_timeout_ms": 0},
    {"idle_in_transaction_session_timeout_ms": -5},
])
def test_postgres_store_rejects_invalid_guard_args(monkeypatch, bad_kwargs):
    calls: list = []
    _install_fake_psycopg(monkeypatch, calls)
    with pytest.raises(KalendsError):
        PostgresStore("postgresql:///nexus", **bad_kwargs)


@pytest.mark.skipif(not os.environ.get("KALENDS_TEST_DSN"),
                    reason="KALENDS_TEST_DSN not set")
def test_postgres_store_live_connection_guards_and_timeouts():
    """Verify on a real scratch Postgres database that every connection sets
    application_name=kalends-mcp and the 60s/10s/60s timeouts, that
    pg_stat_activity exposes application_name, and that a blocked write or
    slow statement self-terminates within the configured bound."""
    import psycopg

    dsn = os.environ["KALENDS_TEST_DSN"]
    store = PostgresStore(dsn)
    with store._connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT current_setting('application_name') AS app,"
            " current_setting('statement_timeout') AS stmt,"
            " current_setting('lock_timeout') AS lck,"
            " current_setting('idle_in_transaction_session_timeout') AS idle,"
            " pg_backend_pid() AS pid"
        )
        row = cur.fetchone()
        assert row["app"] == "kalends-mcp"
        assert row["stmt"] == "1min"
        assert row["lck"] == "10s"
        assert row["idle"] == "1min"

        # Verify pg_stat_activity shows our application_name from another session.
        with psycopg.connect(dsn) as observer, observer.cursor() as ocur:
            ocur.execute(
                "SELECT application_name FROM pg_stat_activity WHERE pid = %s",
                (row["pid"],),
            )
            assert ocur.fetchone()[0] == "kalends-mcp"

    # Prove statement_timeout cancels a slow statement automatically.
    stmt_store = PostgresStore(
        dsn,
        statement_timeout_ms=200,
        lock_timeout_ms=5_000,
        idle_in_transaction_session_timeout_ms=5_000,
    )
    with pytest.raises(psycopg.errors.QueryCanceled):
        with stmt_store._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT pg_sleep(2)")

    # Prove lock_timeout cancels a lock-blocked write automatically.
    lock_store = PostgresStore(
        dsn,
        statement_timeout_ms=5_000,
        lock_timeout_ms=150,
        idle_in_transaction_session_timeout_ms=5_000,
    )
    with psycopg.connect(dsn) as setup, setup.cursor() as cur:
        cur.execute("CREATE TABLE IF NOT EXISTS _kalends_guard_lock_test (id text PRIMARY KEY)")
        cur.execute(
            "INSERT INTO _kalends_guard_lock_test (id) VALUES ('k1') "
            "ON CONFLICT (id) DO NOTHING"
        )
        setup.commit()

    holder = psycopg.connect(dsn)
    try:
        with holder.cursor() as hcur:
            hcur.execute("SELECT id FROM _kalends_guard_lock_test WHERE id = 'k1' FOR UPDATE")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            with lock_store._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO _kalends_guard_lock_test (id) VALUES ('k1') "
                    "ON CONFLICT (id) DO UPDATE SET id = EXCLUDED.id"
                )
    finally:
        holder.rollback()
        holder.close()
        with psycopg.connect(dsn) as cleanup, cleanup.cursor() as cur:
            cur.execute("DROP TABLE IF EXISTS _kalends_guard_lock_test")
            cleanup.commit()

    # Prove idle_in_transaction_session_timeout terminates an idle-in-tx session.
    import time

    idle_store = PostgresStore(
        dsn,
        statement_timeout_ms=5_000,
        lock_timeout_ms=5_000,
        idle_in_transaction_session_timeout_ms=150,
    )
    conn = idle_store._connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
        time.sleep(0.4)
        with pytest.raises((psycopg.errors.IdleInTransactionSessionTimeout, psycopg.OperationalError)):
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
    finally:
        conn.close()
