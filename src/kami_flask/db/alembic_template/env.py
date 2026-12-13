"""Alembic environment (from kami-flask's template). Edit only the import of the app's metadata."""

from alembic import context
from app import db  # noqa: I001  the app's Flask-SQLAlchemy db (plain SQLAlchemy: import Base instead)

from kami_flask.db.migrations import run_migrations

run_migrations(context, db.metadata)
