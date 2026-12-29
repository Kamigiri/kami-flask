# Changelog — kami-flask

Apps pin a tag: `kami-flask @ https://github.com/Kamigiri/kami-flask/archive/refs/tags/vX.Y.Z.tar.gz`.
Release: move **Unreleased** to a dated version, bump `pyproject.toml` and
`src/kami_flask/__init__.py`, commit, tag `vX.Y.Z`, push the tag.

## Unreleased

## 0.9.0 (2026-12-29)

- `SyncSpec(table_prefix="")`: an app that already has a `sync_state`, `tombstones` or `applied_ops` table gives the
  sync tables a prefix. The models get their own class names then, and `models_for(db, prefix)` is cached per `db` and
  prefix. The default is empty: apps that sync today need no migration and no change. `register_sqlalchemy` keeps the
  fixed names and raises `ValueError` for a prefix (KAMI-377).

## 0.8.2 (2026-12-25)

- Sync feed: a pull from 0 that needed a second page never ended when the first page stopped below `pruned_below` (after
  a restore, `force_resync` or a tombstone prune, with more rows than one page): the second page was 410 and the client
  started over. The first page now reaches past `pruned_below` and can therefore be longer than `limit`, up to the whole dataset.

## 0.8.1 (2026-12-20)

- `upgrade_or_stamp`: an existing SQLite database whose first upgrade failed starts again once the cause is fixed. The
  failure left an empty `alembic_version` table behind, and every later start ran the baseline and stopped with "table …
  already exists". An empty version table next to app tables now counts as not stamped, which also repairs databases that
  0.8.0 left in that state.
- `upgrade_or_stamp`: the first run on an empty SQLite database is one transaction, so a baseline that fails halfway leaves
  no tables behind.

## 0.8.0 (2026-12-13)

Foundations for moving the apps to Postgres (`kami-postgres`, one database per app). No behaviour change for an app that
stays on SQLite.

- `kami_flask.db` is a package now (`from kami_flask.db import configure_engine` is unchanged):
  - `database_url(default_sqlite_path)`: `DATABASE_URL`, else SQLite at the given path; `postgres://` and
    `postgresql://` become `postgresql+psycopg://`.
  - `engine_options(url)`: Postgres gets a pool of 5 (+5 overflow), `pool_pre_ping` and a 30-minute recycle; SQLite `{}`.
  - `insert(bind, table)`: the dialect's `insert()` with `on_conflict_*` (SQLite and Postgres).
  - `upgrade_or_stamp(engine, baseline_rev, script_location)`: Alembic to `head` on startup; a database with tables but
    no `alembic_version` is stamped at the baseline first. Advisory lock on Postgres.
  - `ALEMBIC_TEMPLATE` (`env.py`, `alembic.ini`, `script.py.mako`) and `kami_flask.db.migrations.run_migrations`.
  - `python -m kami_flask.db.copy`: SQLite to Postgres copy in foreign-key order with type conversion, sequence reset
    and row-count check; sync state, `change_seq`, `uid` and tombstones are kept.
- `kami_flask.sync` runs on Postgres: the tombstone upsert and the applied-ops insert go through `kami_flask.db.insert`,
  `prune` uses `CASE` instead of SQLite's two-argument `MAX`. Same `change_seq` semantics and flush stamping.
- New extras: `kami-flask[db]` (Alembic), `kami-flask[postgres]` (psycopg 3). CI runs the database and sync tests on
  SQLite and on a `postgres:17` service.

## 0.7.0 (2026-12-13)

- `kami_flask.db.configure_engine(engine, foreign_keys=True)`: on SQLite every new connection gets `journal_mode=WAL`,
  `busy_timeout=30000`, `foreign_keys=ON` (opt-out: `foreign_keys=False`) and, once in WAL mode, `synchronous=NORMAL`; a
  no-op on other dialects. The first connection logs the result (`kami.db`). Needs SQLAlchemy in the app.
  Before you turn it on: WAL keeps `<db>-wal` and `<db>-shm` next to the database (copy it with SQLite's backup API,
  remove both files before you put a restored copy in place), and enforced foreign keys reject deletes that used to
  leave dangling ids behind. `synchronous=NORMAL` can lose the last commits in a power cut (not in a process crash): an
  app with `kami_flask.sync` then needs a `force_resync()`, as after a restore.

## 0.6.0 (2026-12-04)

- `auth.exempt(app, prefix)`: an app registers its own login-exempt subtree under `/api/internal/<name>` (Pulse's
  `/api/internal/notifications`). The list is per app (`KamiApp.exempt_prefixes`), `/api/internal/attention` is
  pre-registered, the guard matches the prefix or `prefix + "/"`, a prefix outside `/api/internal/<name>` raises
  `ValueError`, a repeat is a no-op, and a call after the first request raises `RuntimeError`. The module tuple
  `auth.EXEMPT_PREFIXES` is now only the default.
- `kami_flask.internal.require_internal_token()`: the Bearer `INTERNAL_TOKEN` check for internal routes, to use in a
  blueprint's `before_request` (JSON 404 without a token, JSON 401 for a missing or wrong one, constant-time). The
  attention routes use it after their provider check, so without a token they now answer that JSON 404 body
  (`{"error": "Not Found"}`) instead of the generic one; the status is unchanged.

## 0.5.0 (2026-11-27)

- `kami_flask.attention`: one `@attention.provider` (and optionally `@attention.ack_handler`) gives an app
  `GET /api/internal/attention` and `POST /api/internal/attention/<id>/ack` (204, 404 unknown id or no handler,
  400 non-ackable id). `attention.Item` is the item type (long `title` / `detail` are cut to 120 / 200 characters).
- New setting `INTERNAL_TOKEN` (empty by default): the Bearer token for those routes, which a session, `API_TOKEN` or
  the gateway do not open. Without a token or a provider they answer 404; in production a provider without a token is
  logged as a warning, never refused.
- The login guard skips `/api/internal/attention` only (`auth.EXEMPT_PREFIXES`); an app's other `/api/internal/*`
  routes are guarded as before.
- pytest plugin: `internal_client` fixture.

## 0.4.0 (2026-11-25)

- `kami_flask.claude_runner`: client for the platform's internal Claude runner (headless Claude Code without tools):
  `RunnerClient(url, token, client)` with `run(...)` -> `RunResult` and `limits()`, `image_block` / `text_block`, and
  `FakeRunner` (same interface) for app tests. Standard library only, no new dependency.
- `kami_flask.sync` works with plain SQLAlchemy (additive; `register(db, spec)` is unchanged):
  `register_sqlalchemy(base, session, spec, bind=..., run_after=...)` stamps on the `Session` class (every session),
  checks that the app's own `before_flush` listeners run first, and keeps its bookkeeping models on a separate
  registry (same table names).
- `Entity.id_attr` (default `id`): a wire-only id such as `uid` on an integer-keyed model, used by the feed's
  tombstones, `tombstone_children` and the restamp. Foreign keys keep using the primary key.
- `Sync.stamp(session, obj)` for writes that skip the flush listener. `prune()` / `force_resync()` may be called
  without a session.
- Handlers need not commit or flush: the library flushes after the handler, so a constraint error counts against
  that op (`failed`) instead of ending the request with a 500.
- Behaviour fix, both ways of registering: a `stamps_parents` child now also restamps its parent when it is deleted,
  and when it is added with only its foreign key set.

## 0.3.0 (2026-11-12)

- `kami_flask.sync` (optional extra `kami-flask[sync]`, SQLAlchemy only there): the offline-first sync server
  extracted from tasks. `register(db, SyncSpec(...))` stamps `change_seq` on every flush, writes tombstones
  (parent-covers-child, `tombstone_children`, `StampsParent`), serves the change feed with the cursor cap and 410
  (`StaleCursor`), applies the mutation queue (statuses applied | duplicate | rejected | failed, 4xx -> rejected,
  restamping of untouched rows, one handler per entity) and offers `prune` and `force_resync`.
- The bookkeeping tables keep the tasks names (`sync_state`, `tombstones`, `applied_ops`, `change_seq`), so
  existing databases need no migration. The library owns no metadata: the models are built on the app's `db`.
- Apps without `[sync]` gain no dependency.

## 0.2.0 (2026-10-16)

- Gateway auth next to the local login: with `GATEWAY_SECRET` set, `Remote-User` is trusted only
  when `X-Kami-Gateway` carries the secret (constant-time compare). Order: gateway, Bearer, session.
  Without a valid secret the header is ignored. Gateway writes still need `X-Requested-With`.
- `/api/auth/me` reports `{"auth": "gateway", "logout_url": GATEWAY_LOGOUT_URL}` for gateway users;
  request logs show the gateway user; a short `GATEWAY_SECRET` is flagged by `unsafe_settings()`.
- pytest plugin: `gateway_client` fixture.

## 0.1.0 (2026-10-16)

- `KamiApp`: settings with production refusal of default secrets, single-user auth
  (session + Bearer token, throttle, XHR header), `/api/health`, `/api/ready`,
  `/api/version`, JSON request logs with request id, Prometheus metrics on
  `METRICS_PORT`, `job()` tracking, `{"error": msg}` errors, SPA serving.
- pytest plugin: `KamiTestClient`, `client`, `anon_client`, `bearer_client`.
- `job(...).mark(result)` for runs that report failure without raising.
- The SPA is only served from a directory that contains `index.html` (an empty `WEB_DIST`
  never exposes the working directory); `/api/ready` never returns error details; a busy
  `METRICS_PORT` logs a warning instead of crashing CLI scripts; short `API_TOKEN`s are refused
  in production; request ids are capped at 64 characters; the login throttle is thread-safe.
