# Project Status: kami-flask

> Last updated: 2026-12-29

## Now

- **v0.9.0** (2026-12-29): the sync tables can carry a prefix (`SyncSpec(table_prefix=...)`), for Vitals, KAMI-377.
- **v0.8.2** (2026-12-25): a paged pull from 0 no longer loops on 410 after a prune or `force_resync`.
- **v0.8.1** (2026-12-20): `upgrade_or_stamp` recovers after a failed first upgrade on SQLite.
- **v0.8.0** (2026-12-13): Postgres foundations, KAMI-178.
- **v0.7.0** (2026-12-13): `kami_flask.db.configure_engine` (SQLite pragmas: WAL, busy timeout, foreign keys), KAMI-177.
- History: [`../CHANGELOG.md`](../CHANGELOG.md).

## Open

- None known. Finance switched to `configure_engine` and runs on 0.7.0.

## Next

- Ideas, not scheduled: a migration runner, scoped service tokens.

