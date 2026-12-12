import logging
import sqlite3
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from kami_flask.db import configure_engine


def pragma(connection, name):
    return connection.exec_driver_sql(f"PRAGMA {name}").scalar()


@pytest.fixture
def make_engine(tmp_path):
    engines = []

    def make(**options):
        engine = create_engine(f"sqlite:///{(tmp_path / 'app.db').as_posix()}")
        engines.append(engine)
        configure_engine(engine, **options)
        return engine

    yield make
    for engine in engines:
        engine.dispose()


def test_every_connection_gets_the_pragmas(make_engine):
    engine = make_engine()
    with engine.connect() as first, engine.connect() as second:  # two pooled connections, not one reused
        for connection in (first, second):
            assert pragma(connection, "journal_mode") == "wal"
            assert pragma(connection, "busy_timeout") == 30000
            assert pragma(connection, "foreign_keys") == 1
            assert pragma(connection, "synchronous") == 1  # NORMAL


def test_foreign_keys_are_enforced_unless_opted_out(make_engine):
    def insert_orphan(engine):
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE IF NOT EXISTS parent (id INTEGER PRIMARY KEY)"))
            connection.execute(text("CREATE TABLE IF NOT EXISTS child (parent_id INTEGER REFERENCES parent (id))"))
            connection.execute(text("INSERT INTO child VALUES (99)"))

    with pytest.raises(IntegrityError):
        insert_orphan(make_engine())
    off = make_engine(foreign_keys=False)
    insert_orphan(off)
    with off.connect() as connection:
        assert pragma(connection, "foreign_keys") == 0
        assert pragma(connection, "journal_mode") == "wal"


def test_a_reader_does_not_block_the_writer(make_engine):
    engine = make_engine()
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE t (n INTEGER)"))
        connection.execute(text("INSERT INTO t VALUES (1)"))
    with engine.connect() as reader, engine.connect() as writer:
        reader.exec_driver_sql("BEGIN")
        assert reader.execute(text("SELECT count(*) FROM t")).scalar() == 1
        writer.exec_driver_sql("PRAGMA busy_timeout=0")  # fail at once if it had to wait
        writer.execute(text("INSERT INTO t VALUES (2)"))
        writer.commit()
        assert reader.execute(text("SELECT count(*) FROM t")).scalar() == 1  # still its own snapshot


def test_in_memory_database_works(caplog):
    caplog.set_level(logging.INFO, logger="kami.db")
    engine = create_engine("sqlite://")
    configure_engine(engine)
    with engine.connect() as connection:
        assert pragma(connection, "journal_mode") == "memory"
        assert pragma(connection, "foreign_keys") == 1
        assert pragma(connection, "synchronous") == 2  # FULL stays without WAL


def test_the_settings_are_logged_once(make_engine, caplog):
    caplog.set_level(logging.INFO, logger="kami.db")
    engine = make_engine()
    with engine.connect(), engine.connect():
        pass
    assert [r.getMessage() for r in caplog.records] == ["sqlite: journal_mode=wal busy_timeout=30000 foreign_keys=on"]


def test_a_failed_switch_keeps_the_connection(tmp_path, caplog):
    path = tmp_path / "ro.db"
    sqlite3.connect(path).execute("CREATE TABLE t (n INTEGER)").connection.close()
    engine = create_engine(f"sqlite:///file:{path.as_posix()}?mode=ro&uri=true")
    configure_engine(engine)
    with engine.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM t")).scalar() == 0
        assert pragma(connection, "journal_mode") == "delete"
        assert pragma(connection, "synchronous") == 2
    assert "cannot switch to WAL" in caplog.text
    engine.dispose()


def test_other_dialects_are_left_alone():
    configure_engine(SimpleNamespace(dialect=SimpleNamespace(name="postgresql")))  # event.listen would reject this object
