# kami-flask

The shared Flask backend framework for the Kamigiri apps. One `KamiApp` gives an app:

- **Settings** from the environment, with `APP_ENV=production` refusing default secrets
- **Auth**: single-user session login (`/api/auth/login|logout|me`), optional Bearer
  `API_TOKEN`, login throttle, `X-Requested-With` required for cookie-authed writes
- **Gateway auth** (optional): behind a reverse proxy that authenticates users (Authelia and
  nginx `auth_request`), set `GATEWAY_SECRET`. The guard then trusts `Remote-User` only on
  requests that also carry the same secret in `X-Kami-Gateway` (constant-time compare); the
  proxy must set both headers itself and strip client-sent copies. Order: gateway, Bearer,
  session, so the local login keeps working for clients that bypass the proxy.
  `/api/auth/me` reports `{"auth": "gateway", "logout_url": GATEWAY_LOGOUT_URL}`; writes
  still need `X-Requested-With`. Leave `GATEWAY_SECRET` empty to turn it off.
- **Platform contract**: `/api/health` (liveness), `/api/ready` (DB check), `/api/version`
  (version + git revision from the image)
- **Logs**: one JSON line per request on stdout (`request_id`, route, status, duration, user)
- **Metrics**: Prometheus on `METRICS_PORT` (not proxied by nginx), RED metrics per route,
  `app_info`, errors, and background jobs via `job("name")`
- **Errors** as `{"error": msg}` (short names for werkzeug defaults, e.g. `"Not Found"`), **SPA serving** (WhiteNoise + index.html fallback)
- **Attention**: apps report what needs the owner to a front door on the internal network (below)
- **pytest plugin**: `client` (logged in), `anon_client`, `bearer_client`, `gateway_client`, `internal_client`

```python
from dataclasses import dataclass
from kami_flask import KamiApp, Settings, env, job

@dataclass
class TasksSettings(Settings):
    google_sync_enabled: bool = env("GOOGLE_SYNC_ENABLED", False)

    def flask_config(self):
        return {"GOOGLE_SYNC_ENABLED": self.google_sync_enabled}

def create_app():
    kami = KamiApp("tasks", TasksSettings(), version="2.0.0", import_name=__name__,
                   ready_check=lambda: db.session.execute(text("select 1")))
    app = kami.flask
    app.register_blueprint(routes.bp)
    kami.serve_spa()          # last
    return app

@job("google_sync")
def run_sync(): ...
```

## kami_flask.attention

An app says what needs its owner **right now**; the platform's front door asks and shows it. Items are live state: they
disappear when the cause is resolved.

```python
from datetime import UTC, datetime

from kami_flask import attention

@attention.provider            # one per app, called per request
def items() -> list[attention.Item]:
    return [attention.Item(id="review:month", kind="review", severity="warn", title="7 transactions to review",
                           at=datetime.now(UTC), link="review", count=7)]

@attention.ack_handler         # optional, for event-like items (ackable=True); False = unknown id
def ack(item_id: str) -> bool:
    return mark_seen(item_id)
```

Import the module that declares them in the app factory (any time before the first request).

- `Item`: `id` (stable, app-scoped, no `/`), `kind`, `severity` (`info` | `warn` | `urgent`), `title` (cut at 120),
  `detail` (cut at 200), `link` (path relative to the app root), `at` (UTC; naive is taken as UTC), `ackable`, `count`.
  `title` and `detail` are plain text, never a secret or a URL.
- `GET /api/internal/attention` -> `{"items": [...], "generatedAt": ...}` (camelCase JSON).
- `POST /api/internal/attention/<id>/ack` -> 204; 404 for an unknown id or no ack handler; 400 for a non-ackable item.
- Auth: Bearer `INTERNAL_TOKEN` only (not a session, `API_TOKEN` or the gateway). No token or no provider: 404.
- A provider that raises answers 500 with the usual JSON error and a log line.
- Keep the routes off the public side: the reverse proxy must deny `/<app>/api/internal`.
- Tests: the `internal_client` fixture sends the token; `attention.reset()` forgets the registration (it is per process).

### Your own internal routes

An app's other `/api/internal/<name>` routes stay behind the login guard unless the app exempts them and checks the
token itself:

```python
from kami_flask import auth, internal

bp = Blueprint("hub_internal", __name__, url_prefix="/api/internal/notifications")
bp.before_request(internal.require_internal_token)   # 404 without INTERNAL_TOKEN, 401 for a wrong Bearer
app.register_blueprint(bp)
auth.exempt(app, "/api/internal/notifications")      # per app, before the first request
```

## kami_flask.claude_runner

Client for the platform's internal Claude runner: one service that runs headless Claude Code **without tools** and returns
output matching a JSON schema. Standard library only.

```python
from kami_flask.claude_runner import FakeRunner, RunnerClient, image_block, text_block

runner = RunnerClient(env_url, env_token, client="tasks")    # CLAUDE_RUNNER_URL, CLAUDE_RUNNER_TOKEN
result = runner.run(model="claude-sonnet-5-5", system=PROMPT, schema=SCHEMA,
                    content=[image_block(jpeg, "image/jpeg"), text_block("...")], timeout_s=180)
result.ok, result.output, result.error, result.retryable, result.limits
```

- `run()` does not raise for expected failures. `error` is `refused`, `invalid_output`, `limit`, `auth`, `timeout`, `cli`
  or `runner` (unreachable, busy, or the request was rejected).
- It blocks (up to `timeout_s` plus the runner's queue): call it from a background job, not from a request handler.
- `client` must be the name the token was issued for. `output` is model output: validate it again before using it.
- Tests: `FakeRunner(RunResult(...), ...)` answers in order (the last one repeats) and records `calls`.

## kami_flask.db

```python
from kami_flask.db import configure_engine

db.init_app(app)                  # or: engine = create_engine(...)
with app.app_context():
    configure_engine(db.engine)   # once, before the first connection; foreign_keys=False to opt out
```

On SQLite every connection gets WAL, a 30 s busy timeout, enforced foreign keys and `synchronous=NORMAL`; on any other
dialect nothing happens. The first connection logs `sqlite: journal_mode=wal ...`. WAL keeps `<db>-wal` and `<db>-shm` next to
the file: back it up with SQLite's backup API, never with a plain copy. A power cut can lose the last commits (a process
crash cannot), so an app with `kami_flask.sync` then needs `sync.force_resync()`, as after a restore.

### Postgres: URL, pool, Alembic (`kami-flask[db,postgres]`)

```python
from kami_flask.db import configure_engine, database_url, engine_options, upgrade_or_stamp

url = database_url(basedir / "data" / "app.db")       # DATABASE_URL, else the SQLite file; postgres:// -> psycopg 3
app.config["SQLALCHEMY_DATABASE_URI"] = url
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = engine_options(url)   # Postgres: pool 5 + 5, pre_ping, recycle 30 min
db.init_app(app)
with app.app_context():
    configure_engine(db.engine)
    upgrade_or_stamp(db.engine, "0001", basedir / "migrations")  # in place of create_all / ALTER code
```

- **Alembic:** copy `kami_flask/db/alembic_template/` (`kami_flask.db.ALEMBIC_TEMPLATE`) to `backend/migrations/`, edit the
  one import in `env.py` (the app's `db` or `Base`), then write the baseline: `DATABASE_URL=<empty scratch database>
  alembic -c migrations/alembic.ini revision --autogenerate -m baseline` and review it. `upgrade_or_stamp` stamps a database
  that has the app's tables but no (or an empty) `alembic_version` at the baseline (so it joins without a rebuild) and then upgrades to
  `head`; on Postgres an advisory lock keeps two starting processes apart. SQLite revisions run in batch mode.
- **Upserts:** `kami_flask.db.insert(conn, table)` is the dialect's `insert()` with `on_conflict_do_nothing` /
  `on_conflict_do_update` (SQLite and Postgres). `kami_flask.sync` uses it, so the sync tables work on both.
- **Copy SQLite to Postgres:** with the app stopped and the target migrated (`upgrade head`):

  ```
  python -m kami_flask.db.copy --source sqlite:////data/app.db --target postgresql+psycopg://app:<pw>@kami-postgres/app
  ```

  One transaction, parents before children, batches of 1000. Converts by the target column type (0/1 to booleans, text
  timestamps and dates, JSON text to JSON/JSONB) and copies everything else as it is: ids, `uid`, `change_seq`,
  `sync_state`, tombstones and applied ops, so phones carry on from their cursor. Moves every sequence past the highest
  id and compares row counts (a difference rolls everything back, exit 1). Refuses (exit 2, nothing written) a target
  table with rows, a source table the target lacks (`--skip <table>` to leave one out) and a source column the target
  lacks. `sqlite_*`, FTS5 tables and `alembic_version` are never copied. Run `PRAGMA foreign_key_check` on the source
  first: Postgres rejects rows that point nowhere.

## kami_flask.sync (optional, `kami-flask[sync]`)

The offline-first sync server for apps with an Android client (extracted from tasks in 0.3). SQLite only, and
SQLAlchemy comes in through the extra: `kami-flask[sync] @ https://github.com/Kamigiri/kami-flask/archive/refs/tags/v0.4.0.tar.gz`.

The app describes its synced entities and passes either its own Flask-SQLAlchemy `db` (`register`, the library owns
no metadata) or, for plain SQLAlchemy, its declarative base and a session getter (`register_sqlalchemy`, below).
Every synced model needs an indexed integer `change_seq` column.

```python
from kami_flask.sync import Entity, Rejected, StampsParent, SyncSpec, register

SPEC = SyncSpec(
    entities=(
        Entity("routine", Routine, ("name", "structure"), "routines", RoutineSchema.to_dict,
               handler=handle_routine, validate=check_routine, tombstone_children=None),
        Entity("session", Session, ("local_date", "finished_at"), "sessions", SessionSchema.to_dict,
               handler=handle_session),
        Entity("workoutSet", WorkoutSet, ("reps", "seconds"), "workoutSets", SetSchema.to_dict,
               handler=handle_set, parent=(Session, "session_id")),  # a session delete writes one tombstone
    ),
    stamps_parents=(StampsParent(RoutineStep, "routine", ("title", "position")),),  # optional
    context=lambda: MyServices(),  # built once per /mutations request, handed to every handler
)
sync = register(db, SPEC)   # attaches the flush listener; idempotent per db
sync.init_app(app)          # JSON 400 / 410 for SyncError and StaleCursor

@bp.get("/changes")
def changes():
    return jsonify(sync.changes(request.args.get("since"), request.args.get("limit")))

@bp.post("/mutations")
def mutations():
    return jsonify(sync.apply_mutations(request.get_json(silent=True)))
```

- **Entity**: `name` (wire and tombstones), `model`, `columns` (only these count as a change; bookkeeping writes
  do not wake the phones), `feed_key` and `serialize` for `/changes`. Optional: `handler` (the single mutation
  handler of the entity, a table entry rather than an if-chain; without one the entity is read-only and answers
  `unsupported`), `validate(op, id, fields)`, `ops`, `id_re`/`id_message`/`id_of` (ids that are not the `id`
  column), `parent` (`(ParentModel, fk_attr)`: a child deleted together with its parent gets no tombstone of
  its own), `tombstone_children` (`(table, fk column, entity name)`: the parent's delete tombstones children
  that were never loaded), `collections`, `restamp_where`, `restamp_tombstone`, `id_attr` (below).
- **Handlers** `handler(ctx, op, entity_id, fields) -> bool` run in the request transaction. They need not commit
  or flush: the library flushes, then commits, or rolls back when the op is rejected or fails. Return `True` to
  restamp the row after the op (even a no-op update: the client skipped that row's server version while its op
  was queued). Raise `Rejected(code, message)` to drop the op. An exception with a 4xx `status_code`
  (`spec.rejected_status`: 400, 404, 409) is rejected as well; anything else is `failed`, which stops the
  batch so the client retries (the message is never echoed).
- **Feed**: entities and tombstones merged in `change_seq` order, `limit` (default 500, max 1000), the cursor
  is capped at the `last_seq` read first, `StaleCursor` (410) when the cursor is below `pruned_below` or ahead
  of the server. A pull from 0 is never cut below `pruned_below` (the next page would be 410), so its first page can
  be longer than `limit`.
- **Maintenance**: `sync.prune()` (tombstones after 90 days, applied ops after 30; run it daily from a
  `job()`), `sync.force_resync()` (after a restore: every client resyncs from 0). Both commit; pass a session to
  use another one than the app's.
- **Parent stamping** (`stamps_parents`): adding, changing or deleting the child restamps the parent. A child that
  leaves a `delete-orphan` collection has no parent any more: list that collection in the parent's `collections`.
- **Table names**: `sync_state`, `tombstones`, `applied_ops`. An app that already has a table of one of these names
  passes `SyncSpec(table_prefix="training_")` and gets `training_sync_state`, `training_tombstones` and
  `training_applied_ops`, mapped to classes of their own, so its own `SyncState` class is no problem either
  (`models_for(db, "training_")` returns them). Lower-case letters, digits and `_`. Add them in the app's migration.
  Changing the prefix of an app that already syncs leaves the counter and tombstones in the old tables: move them in
  the same migration. Flask-SQLAlchemy only.
- Bulk `query.update()` / `query.delete()` and
  core `insert` / `update` / `delete` skip the flush listener. Write through the ORM, or call
  `sync.stamp(session, obj)` for each row a bulk update touched (same transaction, the caller commits). Deletes
  have no such helper: they go through the ORM.

### Wire ids (`id_attr`)

`Entity(..., id_attr="uid")` makes `uid` the id on the wire (tombstones, `tombstone_children`, the restamp after an
op) while the primary key stays the identity inside the database: foreign keys and `parent=(Model, fk_attr)` keep
pointing at it. `serialize` must emit the same value as `"id"`, and handlers look rows up by it.

- A column default (`default=lambda: uuid4().hex`) is applied at insert; a client-created row must set the uid it
  was sent.
- Composite ids use `id_of`, `id_re` and `restamp_where` as before. `id_of` is also called for pending objects (that
  is when a re-created row loses its tombstone), so it must cope with only the foreign keys being set.
- `tombstone_children` reads the child entity's `id_attr` column, so it does not work for composite child ids
  (use `parent=`, or let the ORM delete the children).

### Plain SQLAlchemy

```python
from kami_flask.sync import Entity, SyncSpec, register_sqlalchemy

from app.listeners import derive_columns  # the app's own before_flush listener: must be registered first

sync = register_sqlalchemy(
    Base,                 # the app's declarative_base()
    lambda: g.db,         # session getter for changes / mutations / prune (or a scoped_session)
    SPEC,
    bind=engine,          # the bookkeeping tables are created here, now
    run_after=(derive_columns,),
)
```

- **Stamping** is attached to the `Session` class, so every session stamps: request sessions, background threads,
  `Session(bind=connection)`, other `sessionmaker`s. A process only stamps after it has called
  `register_sqlalchemy`, so scripts that write synced tables must call it too.
- **Listener order**: `before_flush` listeners run in registration order. An app listener that changes synced
  columns must be registered on `Session` before `register_sqlalchemy`; name it in `run_after` and registration
  fails with `ValueError` if it is not there yet.
- **No clashes**: the bookkeeping models live on the library's own registry and `MetaData`, so an app class or table
  such as `SyncState` / `sync_states` is no problem. They are created on `bind` and by any later
  `Base.metadata.create_all`. Their table names are fixed; `table_prefix` is refused.
- **Handlers** work on the getter's session and never commit.
- Idempotent per base (`create_app` runs many times in tests); the first spec stays.
- The routes are the same as above. A job without a request passes its session: `sync.prune(session)`.

Install (apps pin a release tag; no git needed in Docker):

```
kami-flask @ https://github.com/Kamigiri/kami-flask/archive/refs/tags/v0.1.0.tar.gz
```

Constraints: one gunicorn worker per app (metrics and the login throttle live in the
process; use threads for concurrency).

Development: `python -m venv .venv && .venv/Scripts/python -m pip install -e ".[dev]"`,
then `python -m pytest` and `ruff check .`. Release steps: `CHANGELOG.md`.
Design notes live in the (private) platform repo.
