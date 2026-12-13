"""Copy an app's SQLite database into its (empty, migrated) Postgres database.

    python -m kami_flask.db.copy --source sqlite:////data/app.db --target postgresql+psycopg://app:...@kami-postgres/app

The target schema comes from Alembic (`upgrade head`) before the copy; the copy only moves rows. It:

- reflects both sides and copies every table the target has, parents before children (foreign-key order), in batches,
  all in one transaction: a failure leaves the target as it was. Tables in a foreign-key cycle (or a skipped parent)
  have no safe order: the copy then fails on the first violation and writes nothing. Inside a table that references
  itself (a parent column), parents are written before their children;
- reads the SQLite values raw and converts them by the target column type: 0/1 to booleans, ISO text (space or `T`,
  with or without an offset) to `datetime`/`date` (naive values are UTC: `timestamptz` gets UTC attached, an offset is
  turned into naive UTC for `timestamp`), JSON text to objects; everything else (ids, `uid`, `change_seq`, the sync bookkeeping and tombstones) is copied as it
  is, so phones carry on from their cursor without a resync;
- refuses a target table that already has rows, a source table the target lacks (unless `--skip <table>`), and a
  source column the target lacks;
- moves each serial or identity sequence past the highest id, then compares the row counts of every table.

The target URL may come from `--target` or the environment variable `KAMI_COPY_TARGET` (keeps the password out of
the process list and the shell history). Exit codes: 0 copied and counts match, 1 failed or a count differs, 2 refused before anything was written.
SQLite's own tables (`sqlite_*`), FTS5 tables and their shadow tables, and `alembic_version` are never copied.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import JSON, Boolean, Date, DateTime, MetaData, Table, create_engine, func, select, text, type_coerce
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.types import NullType

log = logging.getLogger("kami.db.copy")

BATCH = 1000
NEVER_COPIED = {"alembic_version"}


class Refused(Exception):
    """The copy would be wrong or unsafe; nothing was written."""


class _CountsDiffer(Exception):
    """Raised inside the target transaction so it rolls back."""


@dataclass
class Report:
    copied: dict[str, int] = field(default_factory=dict)  # table -> rows written
    skipped: list[str] = field(default_factory=list)  # source tables left out on purpose
    mismatches: dict[str, tuple[int, int]] = field(default_factory=dict)  # table -> (source rows, target rows)
    sequences: dict[str, int] = field(default_factory=dict)  # sequence -> value it was set to

    @property
    def ok(self) -> bool:
        return not self.mismatches


def _sqlite_internal(name: str, fts_tables: set[str]) -> bool:
    if name.startswith("sqlite_"):
        return True
    return any(name == fts or name.startswith(fts + "_") for fts in fts_tables)


def _fts_tables(conn: Connection) -> set[str]:
    rows = conn.execute(
        text("SELECT name FROM sqlite_master WHERE type = 'table' AND sql LIKE 'CREATE VIRTUAL TABLE%'")
    )
    return {row[0] for row in rows}


def _converter(column) -> Any:
    """A function that turns a SQLite value into what the target column takes, or None to copy it as it is."""
    kind = column.type
    if isinstance(kind, Boolean):
        return lambda v: v if v is None or isinstance(v, bool) else bool(int(v))
    if isinstance(kind, DateTime):
        aware = bool(kind.timezone)

        def to_datetime(v):
            if not isinstance(v, str):
                return v
            value = datetime.fromisoformat(v)
            if aware:
                return value if value.tzinfo else value.replace(tzinfo=UTC)
            return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value

        return to_datetime
    if isinstance(kind, Date):
        return lambda v: date.fromisoformat(v[:10]) if isinstance(v, str) else v
    if isinstance(kind, JSON):  # postgresql JSON and JSONB derive from it
        return lambda v: json.loads(v) if isinstance(v, str | bytes) else v
    return None


def _rows(conn: Connection, table: Table, columns: Sequence[str]) -> Iterator[Sequence[Any]]:
    order = list(table.primary_key.columns) or [table.c[columns[0]]]
    # Raw values (NullType: no result processing): SQLAlchemy's SQLite DATETIME would reject `T`-separated text and
    # its JSON type would decode once already. The converters work on what SQLite stores.
    result = conn.execution_options(yield_per=BATCH).execute(
        select(*(type_coerce(table.c[c], NullType()) for c in columns)).order_by(*order)
    )
    yield from result


def _self_reference(table: Table, columns: Sequence[str]) -> tuple[int, int] | None:
    """(index of the parent column, index of the key column) when `table` references its own one-column key."""
    for fk in table.foreign_keys:
        if fk.column.table is table and len(table.primary_key.columns) == 1:
            parent, key = fk.parent.name, fk.column.name
            if parent in columns and key in columns:
                return columns.index(parent), columns.index(key)
    return None


def _parents_first(rows: Iterable[Sequence[Any]], parent: int, key: int) -> list[Sequence[Any]]:
    """Rows ordered so each comes after the row it points to. A dangling or circular reference stays in place
    at the end (the insert then fails on it, which rolls the copy back)."""
    pending = list(rows)
    keys = {row[key] for row in pending}
    done: set[Any] = set()
    out: list[Sequence[Any]] = []
    while pending:
        ready = [r for r in pending if r[parent] is None or r[parent] in done or r[parent] not in keys]
        if not ready:
            return out + pending
        out += ready
        done.update(r[key] for r in ready)
        ready_ids = {id(r) for r in ready}
        pending = [r for r in pending if id(r) not in ready_ids]
    return out


def _batches(rows: Iterable[Sequence[Any]], size: int) -> Iterator[list[Sequence[Any]]]:
    batch: list[Sequence[Any]] = []
    for row in rows:
        batch.append(row)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def _count(conn: Connection, table: Table) -> int:
    return conn.execute(select(func.count()).select_from(table)).scalar_one()


def _reset_sequences(conn: Connection, table: Table) -> dict[str, int]:
    """Move every sequence that feeds a column of `table` past its highest value (serial and identity columns)."""
    done: dict[str, int] = {}
    for column in table.columns:
        seq = conn.execute(
            text("SELECT pg_get_serial_sequence(:t, :c)"), {"t": _qualified(table), "c": column.name}
        ).scalar()
        if not seq:
            continue
        highest = conn.execute(select(func.max(table.c[column.name]))).scalar()
        if highest is None:
            conn.execute(text("SELECT setval(:s, 1, false)"), {"s": seq})
            done[seq] = 1
        else:
            conn.execute(text("SELECT setval(:s, :v, true)"), {"s": seq, "v": int(highest)})
            done[seq] = int(highest)
    return done


def _qualified(table: Table) -> str:
    name = '"' + table.name.replace('"', '""') + '"'
    return f"{table.schema}.{name}" if table.schema else name


def copy_sqlite_to_pg(
    source: Engine, target: Engine, *, skip: Iterable[str] = (), batch: int = BATCH
) -> Report:
    """Copy every row of `source` (SQLite) into `target` (Postgres, schema already migrated). See the module doc."""
    if source.dialect.name != "sqlite":
        raise Refused(f"the source must be SQLite, not {source.dialect.name}")
    if target.dialect.name != "postgresql":
        raise Refused(f"the target must be Postgres, not {target.dialect.name}")
    skip = set(skip)
    report = Report()

    try:
        _copy(source, target, skip, batch, report)
    except _CountsDiffer:
        pass  # rolled back: a partial copy is worse than none
    return report


def _copy(source: Engine, target: Engine, skip: set[str], batch: int, report: Report) -> None:
    with source.connect() as src:
        fts = _fts_tables(src)
        src_meta = MetaData()
        src_meta.reflect(src, only=lambda name, _m: not _sqlite_internal(name, fts))
        with target.begin() as dst:
            dst_meta = MetaData()
            dst_meta.reflect(dst)

            missing = sorted(set(src_meta.tables) - set(dst_meta.tables) - skip - NEVER_COPIED)
            if missing:
                raise Refused(f"the target has no table {', '.join(missing)} (migrate it first, or --skip)")
            plan: list[tuple[Table, Table, list[str]]] = []
            for dst_table in dst_meta.sorted_tables:  # parents first
                name = dst_table.name
                if name in NEVER_COPIED or name not in src_meta.tables:
                    continue
                if name in skip:
                    report.skipped.append(name)
                    continue
                src_table = src_meta.tables[name]
                extra = sorted(set(src_table.c.keys()) - set(dst_table.c.keys()))
                if extra:
                    raise Refused(f"{name}: the target has no column {', '.join(extra)}")
                if _count(dst, dst_table):
                    raise Refused(f"{name}: the target table already has rows")
                plan.append((src_table, dst_table, list(src_table.c.keys())))
            report.skipped += sorted(skip & set(src_meta.tables) - set(report.skipped))

            for src_table, dst_table, columns in plan:
                converters = [_converter(dst_table.c[c]) for c in columns]
                written = 0
                rows: Iterable[Sequence[Any]] = _rows(src, src_table, columns)
                reference = _self_reference(dst_table, columns)
                if reference:
                    rows = _parents_first(rows, *reference)
                for chunk in _batches(rows, batch):
                    values = [
                        {c: (conv(v) if conv else v) for c, conv, v in zip(columns, converters, row, strict=True)}
                        for row in chunk
                    ]
                    dst.execute(dst_table.insert(), values)
                    written += len(values)
                report.copied[dst_table.name] = written
                log.info("copy: %s %d rows", dst_table.name, written)

            for _src_table, dst_table, _columns in plan:
                report.sequences.update(_reset_sequences(dst, dst_table))
            for src_table, dst_table, _columns in plan:
                pair = (_count(src, src_table), _count(dst, dst_table))
                if pair[0] != pair[1]:
                    report.mismatches[dst_table.name] = pair
            if report.mismatches:
                raise _CountsDiffer()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m kami_flask.db.copy", description=__doc__.split("\n\n")[0])
    parser.add_argument("--source", required=True, help="sqlite:////data/<app>.db (a copy, or the stopped app's file)")
    parser.add_argument(
        "--target", default=os.environ.get("KAMI_COPY_TARGET", ""),
        help="postgresql+psycopg://<app>:<password>@kami-postgres/<app> (default: $KAMI_COPY_TARGET)",
    )
    parser.add_argument("--skip", action="append", default=[], help="a source table to leave out (repeatable)")
    parser.add_argument("--batch", type=int, default=BATCH)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if not args.target:
        print("refused: give --target or set KAMI_COPY_TARGET", file=sys.stderr)
        return 2

    from . import with_psycopg

    source, target = create_engine(args.source), create_engine(with_psycopg(args.target))
    try:
        report = copy_sqlite_to_pg(source, target, skip=args.skip, batch=args.batch)
    except Refused as refused:
        print(f"refused: {refused}", file=sys.stderr)
        return 2
    finally:
        source.dispose()
        target.dispose()
    for name, rows in report.copied.items():
        print(f"{name}: {rows}")
    for name in report.skipped:
        print(f"{name}: skipped")
    for name, (want, got) in report.mismatches.items():
        print(f"{name}: source {want} rows, target {got}: rolled back", file=sys.stderr)
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
