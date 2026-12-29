"""Bookkeeping tables: the sequence counter, tombstones and applied ops.

The column names are fixed, and so are the default table names (``sync_state``, ``tombstones``, ``applied_ops``), so
an app that had them before the extraction needs no migration. With Flask-SQLAlchemy the models are built on the app's
own ``db.Model`` the first time they are asked for, and cached per ``db`` and table prefix: an app that already has
one of these names asks for a prefix. Plain-SQLAlchemy apps get models with the fixed names on the library's own
registry and ``MetaData`` (``plain_metadata``), so no class or table of theirs can clash with them.
"""

from __future__ import annotations

import weakref
from datetime import UTC, datetime
from typing import Any, NamedTuple

from sqlalchemy import Column, DateTime, Integer, MetaData, String
from sqlalchemy.orm import registry


def utcnow() -> datetime:
    """Naive UTC, like the app columns."""
    return datetime.now(UTC).replace(tzinfo=None)


class SyncModels(NamedTuple):
    SyncState: type
    Tombstone: type
    AppliedOp: type


_cache: weakref.WeakKeyDictionary[Any, dict[str, SyncModels]] = weakref.WeakKeyDictionary()


def models_for(db: Any, prefix: str = "") -> SyncModels:
    """The bookkeeping models on this Flask-SQLAlchemy ``db``, with their table names behind ``prefix`` (created once
    per ``db`` and prefix)."""
    cached = _cache.setdefault(db, {})
    if prefix in cached:
        return cached[prefix]

    def model(name: str, table: str, doc: str, columns: dict[str, Any]) -> type:
        # With a prefix the class gets its own name too: the app may have a `SyncState` on the same registry, and
        # `relationship("SyncState")` must keep finding the app's.
        class_name = f"_Kami_{prefix}{name}" if prefix else name
        namespace = {"__module__": __name__, "__doc__": doc, "__tablename__": prefix + table, **columns}
        return type(class_name, (db.Model,), namespace)

    cached[prefix] = SyncModels(
        model(
            "SyncState",
            "sync_state",
            "Single row (id=1): the last change_seq handed out, and the oldest cursor still answerable.",
            {
                "id": db.Column(db.Integer, primary_key=True),
                "last_seq": db.Column(db.Integer, nullable=False, default=0),
                # Cursors below this miss pruned tombstones: /changes answers 410 and the client resyncs from 0.
                "pruned_below": db.Column(db.Integer, nullable=False, default=0),
            },
        ),
        model(
            "Tombstone",
            "tombstones",
            "A hard-deleted row, so clients can drop their copy.",
            {
                "entity": db.Column(db.String(16), primary_key=True),
                "id": db.Column(db.String(64), primary_key=True),
                "change_seq": db.Column(db.Integer, nullable=False, index=True),
                "deleted_at": db.Column(db.DateTime, nullable=False, default=utcnow),
            },
        ),
        model(
            "AppliedOp",
            "applied_ops",
            "opIds already applied by the mutation endpoint (replays answer `duplicate`).",
            {
                "op_id": db.Column(db.String(64), primary_key=True),
                "applied_at": db.Column(db.DateTime, nullable=False, default=utcnow),
            },
        ),
    )
    return cached[prefix]


plain_metadata = MetaData()
_plain_registry = registry(metadata=plain_metadata)


# The names stay private: an app may have its own `SyncState` class (the registry is separate either way).
@_plain_registry.mapped
class _KamiSyncState:
    __tablename__ = "sync_state"

    id = Column(Integer, primary_key=True)
    last_seq = Column(Integer, nullable=False, default=0)
    pruned_below = Column(Integer, nullable=False, default=0)


@_plain_registry.mapped
class _KamiTombstone:
    __tablename__ = "tombstones"

    entity = Column(String(16), primary_key=True)
    id = Column(String(128), primary_key=True)  # composite wire ids '<uid>:<uid>' fit
    change_seq = Column(Integer, nullable=False, index=True)
    deleted_at = Column(DateTime, nullable=False, default=utcnow)


@_plain_registry.mapped
class _KamiAppliedOp:
    __tablename__ = "applied_ops"

    op_id = Column(String(64), primary_key=True)
    applied_at = Column(DateTime, nullable=False, default=utcnow)


PLAIN_MODELS = SyncModels(_KamiSyncState, _KamiTombstone, _KamiAppliedOp)
