"""The platform's one LAN login (ADR 0042) rests on this: apps with the same SECRET_KEY and cookie name accept each
other's session cookie, although each app has its own name."""

from kami_flask import KamiApp, Settings

COOKIE = "kami_lan_session"


def client(name: str, secret_key: str = "x" * 32):
    settings = Settings(auth_username="tester", auth_password="test-password", secret_key=secret_key,
                        session_cookie_name=COOKIE)
    app = KamiApp(name, settings, version="1.2.3").flask
    app.config["TESTING"] = True
    return app.test_client()


def signed_in_cookie() -> str:
    one = client("one")
    login = one.post("/api/auth/login", json={"username": "tester", "password": "test-password"})
    assert login.status_code == 200
    cookie = one.get_cookie(COOKIE)
    assert cookie is not None
    return cookie.value


def test_a_cookie_of_one_app_signs_in_to_another():
    other = client("two")
    assert other.get("/api/auth/me").status_code == 401
    other.set_cookie(COOKIE, signed_in_cookie())
    response = other.get("/api/auth/me")
    assert response.status_code == 200
    assert response.get_json() == {"username": "tester", "auth": "session"}


def test_a_different_secret_key_refuses_the_cookie():
    other = client("two", secret_key="y" * 32)
    other.set_cookie(COOKIE, signed_in_cookie())
    assert other.get("/api/auth/me").status_code == 401
