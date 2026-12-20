# Project Status: kami-flask

> Last updated: 2026-12-20

## Now

- **v0.8.1** (2026-12-20, prepared, tag not set yet): `upgrade_or_stamp` recovers after a failed first upgrade on SQLite.
- **v0.8.0** (2026-12-13): Postgres foundations, KAMI-178.
- **v0.7.0** (2026-12-13): `kami_flask.db.configure_engine` (SQLite pragmas: WAL, busy timeout, foreign keys), KAMI-177.
- History: [`../CHANGELOG.md`](../CHANGELOG.md).

## Open

- Finance still sets the pragmas itself and is on 0.5.0: switch it to the helper once KAMI-187 is merged.

## Next

- Ideas, not scheduled: a migration runner, scoped service tokens (needed by the contracts tracker).
