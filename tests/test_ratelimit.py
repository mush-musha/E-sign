"""Rate limits: per organisation on the API, per IP on public pages."""
from app.extensions import db
from app.models import RateCounter

from .conftest import sign_payload
from .test_tenancy import csrf


def test_api_limit_per_organisation(app, client, api_client):
    _, h = api_client
    app.config["RATE_LIMIT_API"] = 3
    codes = [client.get("/api/v1/stats/summary", headers=h).status_code for _ in range(5)]
    assert codes[:3] == [200, 200, 200] and codes[3] == 429
    r = client.get("/api/v1/stats/summary", headers=h)
    assert r.json["error"]["code"] == "RATE_LIMITED" and int(r.headers["Retry-After"]) > 0


def test_signing_calls_have_their_own_limit(app, client, api_client):
    _, h = api_client
    app.config["RATE_LIMIT_API_SIGN"] = 1
    assert client.post("/api/v1/documents/sign", json=sign_payload(ref="R1"),
                       headers={**h, "Idempotency-Key": "rl1"}).status_code == 201
    assert client.post("/api/v1/documents/sign", json=sign_payload(ref="R2"),
                       headers={**h, "Idempotency-Key": "rl2"}).status_code == 429
    assert client.get("/api/v1/stats/summary", headers=h).status_code == 200  # reads still work


def test_public_pages_limited_per_ip(app):
    app.config["RATE_LIMIT_PUBLIC"] = 2
    c = app.test_client()
    tok = csrf(c, "/password/forgot")
    codes = [c.post("/password/forgot", data={"_csrf": tok, "email": f"x{i}@x.tg"}).status_code for i in range(3)]
    assert codes[:2] == [302, 302] and codes[2] == 429
    assert c.get("/verify").status_code == 200  # viewing pages is not limited


def test_disabled_and_cleanup(app, client, api_client):
    from app.services import ratelimit

    _, h = api_client
    app.config.update(RATE_LIMIT_API=1, RATE_LIMITS_ENABLED=False)
    assert all(client.get("/api/v1/stats/summary", headers=h).status_code == 200 for _ in range(3))
    db.session.add(RateCounter(key="old", window=1, count=5))
    db.session.commit()
    assert ratelimit.cleanup() >= 1
