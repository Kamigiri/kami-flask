"""auth.exempt() (per-app login-exempt prefixes) and internal.require_internal_token()."""

import pytest
from flask import Blueprint, jsonify

from kami_flask import KamiApp, Settings, auth, internal
from kami_flask.testing import TEST_INTERNAL_TOKEN

PREFIX = "/api/internal/notifications"


def make_app(**overrides) -> KamiApp:
    settings = Settings(auth_username="tester", auth_password="test-password", secret_key="x" * 32)
    for key, value in overrides.items():
        setattr(settings, key, value)
    return KamiApp("demo", settings)


def _app_with_internal(token: str = TEST_INTERNAL_TOKEN, register: bool = True):
    kami = make_app(internal_token=token)
    bp = Blueprint("hub", __name__, url_prefix=PREFIX)
    bp.before_request(internal.require_internal_token)

    @bp.post("/<slug>")
    def receive(slug: str):
        return jsonify({"slug": slug})

    other = Blueprint("other", __name__, url_prefix="/api/internal/other")

    @other.get("")
    def other_route():
        return jsonify({"ok": True})

    kami.flask.register_blueprint(bp)
    kami.flask.register_blueprint(other)
    if register:
        auth.exempt(kami.flask, PREFIX)
    kami.serve_spa("/nonexistent-dist")
    kami.flask.config["TESTING"] = True
    return kami.flask


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_exempt_prefix_skips_login_and_checks_the_token():
    client = _app_with_internal().test_client()
    assert client.post(f"{PREFIX}/drops", headers=_bearer(TEST_INTERNAL_TOKEN)).get_json() == {"slug": "drops"}


def test_non_exempt_internal_route_still_needs_login():
    client = _app_with_internal().test_client()
    assert client.get("/api/internal/other", headers=_bearer(TEST_INTERNAL_TOKEN)).status_code == 401


def test_without_exempt_the_guard_answers_first():
    client = _app_with_internal(register=False).test_client()
    assert client.post(f"{PREFIX}/drops", headers=_bearer(TEST_INTERNAL_TOKEN)).status_code == 401


def test_prefix_boundary():
    app = _app_with_internal()
    client = app.test_client()
    # Not under the prefix: the login guard answers.
    assert client.post(f"{PREFIX}X/drops", headers=_bearer(TEST_INTERNAL_TOKEN)).status_code == 401
    assert auth.is_exempt(PREFIX, app.extensions["kami"].exempt_prefixes)
    assert auth.is_exempt(f"{PREFIX}/drops", app.extensions["kami"].exempt_prefixes)
    assert not auth.is_exempt(f"{PREFIX}X", app.extensions["kami"].exempt_prefixes)


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "/api/internal",
        "/api/internal/",
        "/api/internalx",
        "/api/internalx/y",
        "/api/other",
        "/api/internal/a/",
        "/api/internal//a",
        "/api/internal/../auth",
        "/api/internal/.",
        "api/internal/a",
        None,
    ],
)
def test_bad_prefixes_raise(bad):
    app = make_app().flask
    with pytest.raises(ValueError):
        auth.exempt(app, bad)


def test_exempt_is_idempotent_and_per_app():
    first = make_app().flask
    second = make_app().flask
    auth.exempt(first, PREFIX)
    auth.exempt(first, PREFIX)
    assert first.extensions["kami"].exempt_prefixes.count(PREFIX) == 1
    assert PREFIX not in second.extensions["kami"].exempt_prefixes
    assert "/api/internal/attention" in second.extensions["kami"].exempt_prefixes


def test_exempt_after_first_request_raises():
    app = make_app().flask
    app.test_client().get("/api/health")
    with pytest.raises(RuntimeError):
        auth.exempt(app, PREFIX)


def test_no_internal_token_is_404():
    client = _app_with_internal(token="").test_client()
    assert client.post(f"{PREFIX}/drops", headers=_bearer("anything")).status_code == 404


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer "},
        _bearer("wrong"),
        {"Authorization": TEST_INTERNAL_TOKEN},
    ],
)
def test_missing_or_wrong_token_is_401(headers):
    client = _app_with_internal().test_client()
    resp = client.post(f"{PREFIX}/drops", headers=headers)
    assert resp.status_code == 401
    assert resp.get_json() == {"error": "Not authenticated"}


def test_session_and_api_token_do_not_open_it():
    app = _app_with_internal()
    app.extensions["kami"].settings.api_token = "a" * 32
    client = app.test_client()
    assert client.post(f"{PREFIX}/drops", headers=_bearer("a" * 32)).status_code == 401
    settings = app.extensions["kami"].settings
    client.post("/api/auth/login", json={"username": settings.auth_username, "password": settings.auth_password})
    assert client.post(f"{PREFIX}/drops", headers={"X-Requested-With": "XMLHttpRequest"}).status_code == 401
