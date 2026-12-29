"""The whole of test_sync.py once more with a table prefix, and an app that already has its own `sync_state`."""

import importlib.util
import warnings
from datetime import timedelta
from pathlib import Path

import pytest
from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import inspect, select

from kami_flask.sync import Entity, SyncSpec, models_for, register, register_sqlalchemy, utcnow

# ---- the sync suite with a prefix -----------------------------------------------------------------------------

_spec = importlib.util.spec_from_file_location("sync_prefixed", Path(__file__).with_name("test_sync.py"))
_suite = importlib.util.module_from_spec(_spec)
_suite.PREFIX = "training_"
_spec.loader.exec_module(_suite)

# Its functions keep their own module's globals, so they run against the prefixed tables.
globals().update({name: value for name, value in vars(_suite).items() if name.startswith("test_") or name == "app"})


def test_a_prefixed_app_has_only_prefixed_bookkeeping_tables(app):
    names = set(inspect(_suite.db.engine).get_table_names())
    assert {"training_sync_state", "training_tombstones", "training_applied_ops"} <= names
    assert not {"sync_state", "tombstones", "applied_ops"} & names


# ---- an app that already has a `sync_state` table and a `SyncState` class (Vitals) ----------------------------

own_db = SQLAlchemy()


class SyncState(own_db.Model):
    __tablename__ = "sync_state"
    data_type = own_db.Column(own_db.String(32), primary_key=True)
    source = own_db.Column(own_db.String(32), primary_key=True)


class Note(own_db.Model):
    __tablename__ = "notes"
    id = own_db.Column(own_db.String(32), primary_key=True)
    title = own_db.Column(own_db.String(100), nullable=False)
    change_seq = own_db.Column(own_db.Integer, nullable=False, default=0, index=True)


NOTE_ID = "a" * 32


def _handle_note(ctx, op, note_id, fields):
    note = own_db.session.get(Note, note_id)
    if note is None:
        own_db.session.add(Note(id=note_id, title=fields["title"]))
    elif op == "delete":
        own_db.session.delete(note)
        return False
    return True


OWN_SPEC = SyncSpec(
    entities=(
        Entity("note", Note, ("title",), "notes", lambda n: {"id": n.id, "title": n.title}, handler=_handle_note),
    ),
    table_prefix="training_",
)


@pytest.fixture()
def own_app(database_url):
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # e.g. SQLAlchemy's "already contains a class with the same class name"
        own_sync = register(own_db, OWN_SPEC)
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI=database_url, TESTING=True)
    own_db.init_app(app)
    with app.app_context():
        own_db.drop_all()
        own_db.create_all()
        yield own_sync
        own_db.session.remove()
        own_db.drop_all()
        own_db.engine.dispose()


def test_an_app_with_its_own_sync_state_keeps_it(own_app):
    models = models_for(own_db, "training_")
    assert own_db.Model.registry._class_registry["SyncState"] is SyncState
    assert models.SyncState is not SyncState
    assert models.SyncState.__name__ != "SyncState"
    own_db.session.add(SyncState(data_type="steps", source="phone"))
    own_db.session.commit()

    def mutate(op_id, op, title="t"):
        body = {"mutations": [{"opId": op_id * 32, "entity": "note", "op": op, "id": NOTE_ID, "fields": {"title": title}}]}
        return own_app.apply_mutations(body)

    assert mutate("1", "create")["cursor"] == 2  # stamped by the flush, then restamped
    assert mutate("2", "delete")["cursor"] == 3
    assert own_app.changes("0", None)["tombstones"] == [{"entity": "note", "id": NOTE_ID}]
    own_db.session.get(models.Tombstone, ("note", NOTE_ID)).deleted_at = utcnow() - timedelta(days=91)
    own_db.session.commit()
    assert own_app.prune()["tombstones"] == 1
    assert own_app.force_resync() > 3
    rows = own_db.session.execute(select(SyncState.data_type, SyncState.source)).all()
    assert [tuple(row) for row in rows] == [("steps", "phone")]


def test_one_db_has_separate_models_per_prefix():
    db = SQLAlchemy()
    plain, prefixed = models_for(db), models_for(db, "a_")
    assert models_for(db) is plain and models_for(db, "a_") is prefixed
    assert [m.__name__ for m in plain] == ["SyncState", "Tombstone", "AppliedOp"]
    assert [m.__tablename__ for m in prefixed] == ["a_sync_state", "a_tombstones", "a_applied_ops"]


@pytest.mark.parametrize("prefix", ["Training_", "1_", "_x", "a-b", "a b", "a;drop", "a\n", "a" * 31])
def test_a_prefix_that_is_no_safe_identifier_is_refused(prefix):
    with pytest.raises(ValueError, match="table_prefix"):
        SyncSpec(entities=(), table_prefix=prefix)


def test_plain_sqlalchemy_refuses_a_prefix():
    with pytest.raises(ValueError, match="table_prefix"):
        register_sqlalchemy(object(), lambda: None, SyncSpec(entities=(), table_prefix="x_"), bind=None)
