"""kami_flask.db for the move to Postgres: URL, engine options, upserts, Alembic on startup and the SQLite copy.

The Postgres cases need KAMI_TEST_PG_URL (an empty scratch database; CI runs a postgres:17 service).
"""

import json
import shutil
import sys
import uuid
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    create_engine,
    inspect,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB

from kami_flask.db import (
    ALEMBIC_TEMPLATE,
    database_url,
    engine_options,
    insert,
    upgrade_or_stamp,
)
from kami_flask.db.copy import Refused, copy_sqlite_to_pg, main

# ---- database_url / engine_options / insert -----------------------------------------------------------------


def test_database_url_defaults_to_the_sqlite_file(monkeypatch, tmp_path):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert database_url(tmp_path / "app.db") == "sqlite:///" + (tmp_path / "app.db").as_posix()
    monkeypatch.setenv("DATABASE_URL", "  ")
    assert database_url("/data/app.db") == "sqlite:////data/app.db"


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("postgres://a:b@kami-postgres/a", "postgresql+psycopg://a:b@kami-postgres/a"),
        ("postgresql://a:b@kami-postgres/a", "postgresql+psycopg://a:b@kami-postgres/a"),
        ("postgresql+psycopg://a:b@h/a", "postgresql+psycopg://a:b@h/a"),
        ("sqlite:////data/app.db", "sqlite:////data/app.db"),
    ],
)
def test_database_url_reads_the_environment_and_picks_psycopg(monkeypatch, given, expected):
    monkeypatch.setenv("DATABASE_URL", given)
    assert database_url("/unused.db") == expected


def test_engine_options_pool_on_postgres_defaults_on_sqlite():
    assert engine_options("postgresql+psycopg://a@h/a") == {
        "pool_size": 5,
        "max_overflow": 5,
        "pool_pre_ping": True,
        "pool_recycle": 1800,
    }
    assert engine_options("sqlite:////data/app.db") == {}


def test_insert_refuses_a_dialect_without_upserts():
    class Fake:
        class dialect:  # noqa: N801
            name = "mysql"

    with pytest.raises(NotImplementedError):
        insert(Fake(), Table("t", MetaData(), Column("id", Integer, primary_key=True)))


def test_insert_upserts_on_both_dialects(database_url):
    meta = MetaData()
    table = Table("kami_upsert", meta, Column("k", String(10), primary_key=True), Column("v", Integer))
    engine = create_engine(database_url)
    meta.drop_all(engine)
    meta.create_all(engine)
    try:
        with engine.begin() as conn:
            conn.execute(insert(conn, table).values(k="a", v=1).on_conflict_do_nothing(index_elements=["k"]))
            conn.execute(insert(conn, table).values(k="a", v=2).on_conflict_do_nothing(index_elements=["k"]))
            assert conn.execute(select(table.c.v)).scalar_one() == 1
            stmt = insert(conn, table).values(k="a", v=3)
            conn.execute(stmt.on_conflict_do_update(index_elements=["k"], set_={"v": stmt.excluded.v}))
            assert conn.execute(select(table.c.v)).scalar_one() == 3
    finally:
        meta.drop_all(engine)
        engine.dispose()


# ---- upgrade_or_stamp -------------------------------------------------------------------------------------------

BASELINE = '''
revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

import sqlalchemy as sa
from alembic import op


def upgrade():
    op.create_table("things", sa.Column("id", sa.Integer, primary_key=True), sa.Column("name", sa.String(50)))


def downgrade():
    op.drop_table("things")
'''

ADD_NOTE = '''
revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

import sqlalchemy as sa
from alembic import op


def upgrade():
    with op.batch_alter_table("things") as batch:
        batch.add_column(sa.Column("note", sa.String(50)))


def downgrade():
    with op.batch_alter_table("things") as batch:
        batch.drop_column("note")
'''


@pytest.fixture()
def migrations(tmp_path, monkeypatch):
    """The app's migrations folder, copied from the template, with a models module standing in for `app`."""
    module = f"kami_models_{uuid.uuid4().hex[:8]}"
    (tmp_path / f"{module}.py").write_text(
        "from sqlalchemy import MetaData\nmetadata = MetaData()\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    folder = tmp_path / "migrations"
    shutil.copytree(ALEMBIC_TEMPLATE, folder)
    env = (folder / "env.py").read_text(encoding="utf-8")
    assert "from app import db" in env and "run_migrations(context, db.metadata)" in env
    (folder / "env.py").write_text(
        env.replace("from app import db", f"import {module} as db"), encoding="utf-8"
    )
    (folder / "versions" / "0001_baseline.py").write_text(BASELINE, encoding="utf-8")
    (folder / "versions" / "0002_note.py").write_text(ADD_NOTE, encoding="utf-8")
    yield folder
    sys.modules.pop(module, None)


@pytest.fixture(params=["sqlite", "postgresql"])
def scratch_engine(request, tmp_path):
    if request.param == "sqlite":
        engine = create_engine("sqlite:///" + (tmp_path / "app.db").as_posix())
    else:
        engine = create_engine(request.getfixturevalue("pg_url"))
    _drop(engine, "things", "alembic_version")
    yield engine
    _drop(engine, "things", "alembic_version")
    engine.dispose()


def _drop(engine, *tables):
    with engine.begin() as conn:
        for table in tables:
            conn.execute(text(f"DROP TABLE IF EXISTS {table}"))


def _columns(engine, table):
    return {c["name"] for c in inspect(engine).get_columns(table)}


def _version(engine):
    with engine.connect() as conn:
        return conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def test_an_empty_database_runs_every_revision(scratch_engine, migrations):
    assert upgrade_or_stamp(scratch_engine, "0001", migrations) == "upgrade"
    assert _columns(scratch_engine, "things") == {"id", "name", "note"}
    assert _version(scratch_engine) == "0002"


def test_existing_tables_without_alembic_are_stamped_at_the_baseline(scratch_engine, migrations):
    with scratch_engine.begin() as conn:  # what create_all or the old ALTER code left behind
        conn.execute(text("CREATE TABLE things (id INTEGER PRIMARY KEY, name VARCHAR(50))"))
        conn.execute(text("INSERT INTO things (id, name) VALUES (1, 'kept')"))
    assert upgrade_or_stamp(scratch_engine, "0001", migrations) == "stamp 0001, upgrade"
    assert _columns(scratch_engine, "things") == {"id", "name", "note"}
    assert _version(scratch_engine) == "0002"
    with scratch_engine.connect() as conn:
        assert conn.execute(text("SELECT name FROM things")).scalar_one() == "kept"
    assert upgrade_or_stamp(scratch_engine, "0001", migrations) == "upgrade"  # the next start: nothing to do
    assert _version(scratch_engine) == "0002"


def _existing_app_database(engine):
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE things (id INTEGER PRIMARY KEY, name VARCHAR(50))"))
        conn.execute(text("INSERT INTO things (id, name) VALUES (1, 'kept')"))


def _fail_after(source, marker):
    """The revision `source`, raising right after the line(s) `marker`."""
    assert marker in source
    return source.replace(marker, marker + '\n    raise RuntimeError("broken revision")')


NOTE_ADDED = 'batch.add_column(sa.Column("note", sa.String(50)))'
THINGS_CREATED = 'op.create_table("things", sa.Column("id", sa.Integer, primary_key=True), sa.Column("name", sa.String(50)))'


def test_a_failed_first_upgrade_of_an_existing_database_can_be_repeated(scratch_engine, migrations):
    _existing_app_database(scratch_engine)
    revision = migrations / "versions" / "0002_note.py"
    revision.write_text(_fail_after(ADD_NOTE, NOTE_ADDED), encoding="utf-8")
    for _ in range(2):  # the same error on every start, never "table things already exists"
        with pytest.raises(RuntimeError, match="broken revision"):
            upgrade_or_stamp(scratch_engine, "0001", migrations)
        assert _columns(scratch_engine, "things") == {"id", "name"}

    revision.write_text(ADD_NOTE, encoding="utf-8")
    assert upgrade_or_stamp(scratch_engine, "0001", migrations) == "stamp 0001, upgrade"
    assert _columns(scratch_engine, "things") == {"id", "name", "note"}
    assert _version(scratch_engine) == "0002"
    with scratch_engine.connect() as conn:
        assert conn.execute(text("SELECT id, name FROM things")).all() == [(1, "kept")]


@pytest.mark.parametrize("app_tables", [True, False])
def test_an_empty_version_table_counts_as_not_stamped(scratch_engine, migrations, app_tables):
    if app_tables:
        _existing_app_database(scratch_engine)
    with scratch_engine.begin() as conn:  # what 0.8.0 left behind on SQLite
        conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)"))
    expected = "stamp 0001, upgrade" if app_tables else "upgrade"  # no tables: every revision runs
    assert upgrade_or_stamp(scratch_engine, "0001", migrations) == expected
    assert _columns(scratch_engine, "things") == {"id", "name", "note"}
    assert _version(scratch_engine) == "0002"


def test_a_baseline_that_fails_halfway_leaves_nothing_to_stamp(scratch_engine, migrations):
    baseline = migrations / "versions" / "0001_baseline.py"
    baseline.write_text(_fail_after(BASELINE, THINGS_CREATED), encoding="utf-8")
    with pytest.raises(RuntimeError, match="broken revision"):
        upgrade_or_stamp(scratch_engine, "0001", migrations)
    assert inspect(scratch_engine).get_table_names() == []  # else the next start would stamp half a schema

    baseline.write_text(BASELINE, encoding="utf-8")
    assert upgrade_or_stamp(scratch_engine, "0001", migrations) == "upgrade"
    assert _version(scratch_engine) == "0002"


# ---- copy_sqlite_to_pg ------------------------------------------------------------------------------------------


def _source_schema():
    """The SQLite side as an older app made it: integer flags, text timestamps, JSON as text."""
    meta = MetaData()
    Table(
        "lists",
        meta,
        Column("id", Integer, primary_key=True),
        Column("name", String(50), nullable=False),
        Column("archived", Integer, nullable=False),  # 0/1
        Column("created_at", String(40)),  # ISO text
        Column("meta", Text),  # JSON text
    )
    Table(
        "entries",
        meta,
        Column("id", Integer, primary_key=True),
        Column("uid", String(32), unique=True),
        Column("list_id", Integer, ForeignKey("lists.id"), nullable=False),
        Column("done", Boolean, nullable=False),
        Column("due", Date),
        Column("change_seq", Integer, nullable=False),
    )
    Table("sync_state", meta, Column("id", Integer, primary_key=True), Column("last_seq", Integer),
          Column("pruned_below", Integer))
    Table("tombstones", meta, Column("entity", String(16), primary_key=True), Column("id", String(128),
          primary_key=True), Column("change_seq", Integer), Column("deleted_at", DateTime))
    Table("applied_ops", meta, Column("op_id", String(64), primary_key=True), Column("applied_at", DateTime))
    Table("folders", meta, Column("id", Integer, primary_key=True), Column("parent_id", Integer,
          ForeignKey("folders.id")), Column("seen_at", String(40)))
    Table("notes", meta, Column("id", Integer, primary_key=True), Column("body", Text))
    return meta


def _target_schema():
    """The Postgres side as Alembic would make it: real booleans, timestamps and JSONB."""
    meta = MetaData()
    Table(
        "lists",
        meta,
        Column("id", Integer, primary_key=True),
        Column("name", String(50), nullable=False),
        Column("archived", Boolean, nullable=False),
        Column("created_at", DateTime),
        Column("meta", JSONB),
    )
    Table(
        "entries",
        meta,
        Column("id", Integer, primary_key=True),
        Column("uid", String(32), unique=True),
        Column("list_id", Integer, ForeignKey("lists.id"), nullable=False),
        Column("done", Boolean, nullable=False),
        Column("due", Date),
        Column("change_seq", Integer, nullable=False),
    )
    Table("sync_state", meta, Column("id", Integer, primary_key=True), Column("last_seq", Integer),
          Column("pruned_below", Integer))
    Table("tombstones", meta, Column("entity", String(16), primary_key=True), Column("id", String(128),
          primary_key=True), Column("change_seq", Integer), Column("deleted_at", DateTime))
    Table("applied_ops", meta, Column("op_id", String(64), primary_key=True), Column("applied_at", DateTime))
    Table("folders", meta, Column("id", Integer, primary_key=True), Column("parent_id", Integer,
          ForeignKey("folders.id")), Column("seen_at", DateTime(timezone=True)))
    Table("notes", meta, Column("id", Integer, primary_key=True), Column("body", Text))  # stays empty
    Table("alembic_version", meta, Column("version_num", String(32), primary_key=True))
    return meta


@pytest.fixture()
def source(tmp_path):
    engine = create_engine("sqlite:///" + (tmp_path / "app.db").as_posix())
    meta = _source_schema()
    meta.create_all(engine)
    t = meta.tables
    with engine.begin() as conn:
        conn.execute(t["lists"].insert(), [
            {"id": 3, "name": "Home", "archived": 0, "created_at": "2026-12-01 08:30:00.123456",
             "meta": json.dumps({"color": "olive", "tags": ["a", "b"]})},
            {"id": 7, "name": "Work", "archived": 1, "created_at": "2026-12-02T09:00:00", "meta": None},
        ])
        conn.execute(t["entries"].insert(), [
            {"id": 1, "uid": "a" * 32, "list_id": 3, "done": False, "due": date(2026, 12, 24), "change_seq": 41},
            {"id": 9, "uid": "b" * 32, "list_id": 7, "done": True, "due": None, "change_seq": 42},
        ])
        conn.execute(t["sync_state"].insert(), {"id": 1, "last_seq": 43, "pruned_below": 5})
        conn.execute(t["tombstones"].insert(), {"entity": "entry", "id": "c" * 32, "change_seq": 43,
                                                "deleted_at": datetime(2026, 12, 3, 10, 0)})
        conn.execute(t["applied_ops"].insert(), {"op_id": "d" * 32, "applied_at": datetime(2026, 12, 3, 10, 0)})
        conn.execute(t["folders"].insert(), [  # children with lower ids than their parents
            {"id": 1, "parent_id": 5, "seen_at": "2026-12-05 10:00:00"},
            {"id": 2, "parent_id": 1, "seen_at": None},
            {"id": 5, "parent_id": None, "seen_at": "2026-12-05T11:00:00+01:00"},
        ])
        conn.execute(text("CREATE VIRTUAL TABLE entry_fts USING fts5(label)"))  # never copied
        conn.execute(text("INSERT INTO entry_fts (label) VALUES ('x')"))
    yield engine
    engine.dispose()


@pytest.fixture()
def target(pg_url):
    engine = create_engine(pg_url)
    meta = _target_schema()
    meta.drop_all(engine)
    meta.create_all(engine)
    with engine.begin() as conn:
        conn.execute(meta.tables["alembic_version"].insert(), {"version_num": "0001"})
    yield engine
    meta.drop_all(engine)
    engine.dispose()


def test_copy_round_trip_keeps_rows_ids_and_sync_state(source, target):
    report = copy_sqlite_to_pg(source, target, batch=1)  # every row its own batch
    assert report.ok
    assert report.copied == {
        "lists": 2, "entries": 2, "sync_state": 1, "tombstones": 1, "applied_ops": 1, "folders": 3, "notes": 0,
    }
    assert report.skipped == []

    with target.connect() as conn:
        lists = conn.execute(text("SELECT id, name, archived, created_at, meta FROM lists ORDER BY id")).all()
        assert lists == [
            (3, "Home", False, datetime(2026, 12, 1, 8, 30, 0, 123456), {"color": "olive", "tags": ["a", "b"]}),
            (7, "Work", True, datetime(2026, 12, 2, 9, 0), None),
        ]
        entries = conn.execute(text("SELECT id, uid, list_id, done, due, change_seq FROM entries ORDER BY id")).all()
        assert entries == [(1, "a" * 32, 3, False, date(2026, 12, 24), 41), (9, "b" * 32, 7, True, None, 42)]
        assert conn.execute(text("SELECT id, last_seq, pruned_below FROM sync_state")).one() == (1, 43, 5)
        assert conn.execute(text("SELECT entity, id, change_seq FROM tombstones")).one() == ("entry", "c" * 32, 43)
        assert conn.execute(text("SELECT op_id FROM applied_ops")).scalar_one() == "d" * 32
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "0001"  # untouched
        conn.execute(text("SET TIME ZONE 'Europe/Berlin'"))  # naive source values were UTC, whatever the session says
        folders = conn.execute(text("SELECT id, parent_id, seen_at FROM folders ORDER BY id")).all()
        assert [(f.id, f.parent_id) for f in folders] == [(1, 5), (2, 1), (5, None)]
        assert folders[0].seen_at == datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
        assert folders[1].seen_at is None
        assert folders[2].seen_at == datetime(2026, 12, 5, 10, 0, tzinfo=UTC)  # 11:00+01:00

    with target.begin() as conn:  # sequences continue after the copied ids
        new = conn.execute(text("INSERT INTO lists (name, archived) VALUES ('New', false) RETURNING id")).scalar()
        assert new == 8
        new = conn.execute(
            text("INSERT INTO entries (list_id, done, change_seq) VALUES (3, false, 44) RETURNING id")
        ).scalar()
        assert new == 10
        assert conn.execute(text("INSERT INTO notes (body) VALUES ('x') RETURNING id")).scalar() == 1  # empty table


def test_copy_refuses_a_target_with_rows_and_writes_nothing(source, target):
    with target.begin() as conn:
        conn.execute(text("INSERT INTO sync_state (id, last_seq, pruned_below) VALUES (1, 0, 0)"))
    with pytest.raises(Refused, match="sync_state: the target table already has rows"):
        copy_sqlite_to_pg(source, target)
    with target.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM lists")).scalar() == 0


def test_copy_refuses_a_source_table_the_target_lacks_unless_skipped(source, target):
    with source.begin() as conn:
        conn.execute(text("CREATE TABLE legacy_outbox (id INTEGER PRIMARY KEY)"))
    with pytest.raises(Refused, match="no table legacy_outbox"):
        copy_sqlite_to_pg(source, target)
    report = copy_sqlite_to_pg(source, target, skip=["legacy_outbox"])
    assert report.ok and report.skipped == ["legacy_outbox"]


def test_copy_refuses_a_source_column_the_target_lacks(source, target):
    with source.begin() as conn:
        conn.execute(text("ALTER TABLE lists ADD COLUMN stray TEXT"))
    with pytest.raises(Refused, match="lists: the target has no column stray"):
        copy_sqlite_to_pg(source, target)


def test_copy_cli_exit_codes(source, target, pg_url, capsys, monkeypatch):
    url = source.url.render_as_string(hide_password=False)
    monkeypatch.delenv("KAMI_COPY_TARGET", raising=False)
    assert main(["--source", url]) == 2 and "KAMI_COPY_TARGET" in capsys.readouterr().err
    monkeypatch.setenv("KAMI_COPY_TARGET", pg_url.replace("postgresql+psycopg://", "postgres://"))
    assert main(["--source", url]) == 0  # the password stays out of argv
    assert "lists: 2" in capsys.readouterr().out
    assert main(["--source", url, "--target", pg_url]) == 2  # second run: the target has rows now
    assert "refused:" in capsys.readouterr().err


def test_copy_needs_sqlite_to_postgres(tmp_path):
    lite = create_engine("sqlite:///" + (tmp_path / "a.db").as_posix())
    with pytest.raises(Refused, match="target must be Postgres"):
        copy_sqlite_to_pg(lite, lite)


def test_parents_come_first_and_a_cycle_stays_last():
    from kami_flask.db.copy import _parents_first

    rows = [(1, 3), (2, None), (3, 2), (4, 9), (6, 7), (7, 6)]  # 4 dangles, 6 and 7 form a cycle
    ordered = [r[0] for r in _parents_first(rows, parent=1, key=0)]
    assert ordered.index(2) < ordered.index(3) < ordered.index(1)
    assert ordered[-2:] == [6, 7] and 4 in ordered


def test_json_column_types_are_converted_from_text():
    from kami_flask.db.copy import _converter

    assert _converter(Column("j", JSON))('{"a": 1}') == {"a": 1}
    assert _converter(Column("j", JSONB))("[1, 2]") == [1, 2]
    assert _converter(Column("b", Boolean))(0) is False
    assert _converter(Column("d", Date))("2026-12-24 00:00:00") == date(2026, 12, 24)
    assert _converter(Column("t", DateTime))("2026-12-24T10:00:00+01:00") == datetime(2026, 12, 24, 9, 0)
    assert _converter(Column("t", DateTime(timezone=True)))("2026-12-24 10:00:00").tzinfo is UTC
    assert _converter(Column("b", Boolean))(None) is None
    assert _converter(Column("s", String)) is None
