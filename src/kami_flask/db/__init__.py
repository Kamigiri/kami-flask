"""An app's database: the URL, the engine options, SQLite's pragmas, Alembic on startup, dialect-neutral upserts.

The same code runs on SQLite (dev, tests, the apps until they move) and PostgreSQL (`kami-postgres`). Needs SQLAlchemy
in the app (every app with a database has it); `upgrade_or_stamp` also needs Alembic (`kami-flask[db]`), and
Postgres needs psycopg 3 (`kami-flask[postgres]`). kami-flask itself depends on neither.

The SQLite to Postgres copy is `python -m kami_flask.db.copy` (`kami_flask.db.copy`).
"""

from __future__ import annotations

import logging
import os
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sqlalchemy import Table
    from sqlalchemy.engine import Connection, Engine

BUSY_TIMEOUT_MS = 30_000
POOL_SIZE = 5
MAX_OVERFLOW = 5
POOL_RECYCLE_S = 1800
ALEMBIC_TEMPLATE = Path(__file__).with_name("alembic_template")

log = logging.getLogger("kami.db")


def database_url(default_sqlite_path: str | os.PathLike[str]) -> str:
    """The app's database URL: `DATABASE_URL`, else SQLite at `default_sqlite_path` (dev and tests).

    `postgres://` and `postgresql://` (what most tools write) become `postgresql+psycopg://`, the psycopg 3 driver.
    """
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        return "sqlite:///" + Path(default_sqlite_path).as_posix()
    return with_psycopg(url)


def with_psycopg(url: str) -> str:
    """`postgres://` / `postgresql://` to `postgresql+psycopg://`; any other URL unchanged."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def engine_options(url: str) -> dict[str, Any]:
    """`create_engine` keyword arguments (Flask-SQLAlchemy: `SQLALCHEMY_ENGINE_OPTIONS`) for `url`.

    Postgres: a pool of 5 plus 5 overflow per app (one gunicorn worker with a few threads; about 60 connections for
    the whole Pi), `pool_pre_ping` so a restarted `kami-postgres` costs no failed request, connections recycled after
    30 minutes. SQLite keeps SQLAlchemy's defaults (`configure_engine` does the rest).
    """
    if url.startswith("postgresql"):
        return {
            "pool_size": POOL_SIZE,
            "max_overflow": MAX_OVERFLOW,
            "pool_pre_ping": True,
            "pool_recycle": POOL_RECYCLE_S,
        }
    return {}


def insert(bind: Engine | Connection | Any, table: Table):
    """`INSERT` for `table` with `on_conflict_do_nothing` / `on_conflict_do_update`, from the dialect of `bind` (an
    engine, a connection or a session's connection). SQLite and Postgres only: both spell upserts the same way."""
    name = bind.dialect.name
    if name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as dialect_insert
    elif name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as dialect_insert
    else:
        raise NotImplementedError(f"kami_flask.db.insert: no upsert for {name}")
    return dialect_insert(table)


def upgrade_or_stamp(engine: Engine, baseline_rev: str, script_location: str | os.PathLike[str]) -> str:
    """Bring the database to Alembic's `head` on startup, in place of an app's own ALTER code. Returns what it did.

    - A database with the app's tables but no `alembic_version` (one made by `create_all` or older ALTER code) is
      stamped at `baseline_rev` first, so it joins Alembic without a rebuild; the revisions after the baseline run.
      An empty `alembic_version` counts as none: on SQLite a failed first upgrade can leave one behind.
    - An empty database runs every revision from the start; one Alembic already knows runs what is missing.

    Call it once `db` exists and the models are imported (the app's `env.py` imports them), e.g. at the end of
    `create_app`. The baseline revision must seed no rows (the copy refuses tables with rows) and describe exactly the schema the app had before Alembic. On Postgres an advisory lock
    keeps two starting processes from migrating at once (SQLite has no such lock: one worker per app). `script_location` is the app's migrations folder (the one
    copied from `ALEMBIC_TEMPLATE`).
    """
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect, text

    config = Config()
    config.set_main_option("script_location", str(script_location))
    with engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('kami_flask.upgrade_or_stamp'))"))
        config.attributes["connection"] = conn
        names = set(inspect(conn).get_table_names())
        tables = names - {"alembic_version"}
        known = "alembic_version" in names and conn.scalar(text("SELECT count(*) FROM alembic_version")) > 0
        if not tables and conn.dialect.name == "sqlite":
            # sqlite3 commits DDL at once unless a transaction is open. Open one, so a baseline that fails halfway leaves
            # no tables that the next start would stamp as complete.
            conn.exec_driver_sql("BEGIN")
        action = "upgrade"
        if tables and not known:
            command.stamp(config, baseline_rev)
            action = f"stamp {baseline_rev}, upgrade"
        command.upgrade(config, "head")
    log.info("alembic: %s head", action)
    return action


def configure_engine(engine: Engine, *, foreign_keys: bool = True) -> None:
    """Set the SQLite pragmas on every new connection of `engine`. Call it once, before the engine's first connection.

    - `journal_mode=WAL`: readers and the one writer no longer block each other. It is stored in the database file.
    - `busy_timeout`: a second writer waits up to 30 s instead of failing with "database is locked".
    - `foreign_keys`: SQLite enforces them only when each connection asks for it; `foreign_keys=False` leaves them off.
    - `synchronous=NORMAL`: one fsync per checkpoint instead of per commit. Safe with WAL only (a power cut can lose the
      last commits, never the file), so it is set only when the database really is in WAL mode.

    The first connection logs the resulting settings. When the switch to WAL fails (another process holds the file, or it
    is read-only) the connection still works in the old mode, a warning is logged and the next connection tries again.
    """
    if engine.dialect.name != "sqlite":
        return
    from sqlalchemy import event

    logged: set[str] = set()  # journal modes already logged for this engine

    def set_pragmas(connection, _record) -> None:
        cursor = connection.cursor()
        try:
            cursor.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")  # first: the switch to WAL may have to wait
            cursor.execute(f"PRAGMA foreign_keys={'ON' if foreign_keys else 'OFF'}")
            try:
                mode = cursor.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            except sqlite3.OperationalError as error:
                log.warning("sqlite: cannot switch to WAL: %s", error)
                return
            if mode == "wal":
                cursor.execute("PRAGMA synchronous=NORMAL")
            if mode not in logged:
                logged.add(mode)
                log.info("sqlite: journal_mode=%s busy_timeout=%d foreign_keys=%s", mode, BUSY_TIMEOUT_MS,
                         "on" if foreign_keys else "off")
        finally:
            cursor.close()

    event.listen(engine, "connect", set_pragmas)
