"""Connection settings for an app's SQLite database; nothing to do on any other dialect.

Needs SQLAlchemy in the app (every app with a database has it); kami-flask itself does not depend on it.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine

BUSY_TIMEOUT_MS = 30_000

log = logging.getLogger("kami.db")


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
