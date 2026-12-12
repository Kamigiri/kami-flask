# Project Status: kami-flask

> Last updated: 2026-12-13

## Now

- **v0.7.0** (2026-12-13): `kami_flask.db.configure_engine` (SQLite pragmas: WAL, busy timeout, foreign keys), KAMI-177.
- History: [`../CHANGELOG.md`](../CHANGELOG.md).

## Open

- Finance still sets the pragmas itself and is on 0.5.0: switch it to the helper once KAMI-187 is merged.

## Next

- Ideas, not scheduled: a migration runner, scoped service tokens (needed by the contracts tracker).
