"""What an app's Alembic `env.py` calls (`ALEMBIC_TEMPLATE/env.py`): one place for the settings every app shares."""

from __future__ import annotations

import os
from typing import Any

from sqlalchemy import MetaData, create_engine, pool


def run_migrations(context: Any, target_metadata: MetaData) -> None:
    """Run Alembic for `target_metadata` (the app's `db.metadata` or `Base.metadata`).

    The connection comes from `upgrade_or_stamp` (`config.attributes["connection"]`) on startup; on the command line
    (`alembic -c migrations/alembic.ini revision --autogenerate -m ...`) from `DATABASE_URL`. SQLite runs in batch mode
    (it cannot ALTER most columns), and column types are compared so autogenerate sees type changes.
    """
    options = {"target_metadata": target_metadata, "compare_type": True}
    if context.is_offline_mode():
        context.configure(url=_cli_url(), literal_binds=True, **options)
        with context.begin_transaction():
            context.run_migrations()
        return

    connection = context.config.attributes.get("connection")
    if connection is not None:
        _run(context, connection, options)
        return
    engine = create_engine(_cli_url(), poolclass=pool.NullPool)
    try:
        with engine.connect() as connection:
            _run(context, connection, options)
    finally:
        engine.dispose()


def _cli_url() -> str:
    from . import database_url

    if not os.environ.get("DATABASE_URL", "").strip():
        raise SystemExit("alembic: set DATABASE_URL (sqlite:///... or postgresql+psycopg://...)")
    return database_url("")


def _run(context: Any, connection: Any, options: dict[str, Any]) -> None:
    context.configure(connection=connection, render_as_batch=connection.dialect.name == "sqlite", **options)
    with context.begin_transaction():
        context.run_migrations()
