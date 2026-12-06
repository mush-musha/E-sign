"""Inviting users by e-mail, and changing one's own sign-in e-mail."""
import re

from app.extensions import db
from app.models import EmailMessage, Role, User

from .test_tenancy import csrf, login


def _invite_link(email):
    m = db.session.query(EmailMessage).filter_by(to_email=email, kind="user_invite").order_by(EmailMessage.id.desc()).first()
    return re.search(r"(/invite/\S+)", m.body_text).group(1) if m else None


def _org():
    from app.cli import make_client

    org, _ = make_client("Acme", "ACME")
    return org


def test_invite_accept_resend_cancel(app):
    org = _org()
    c = app.test_client()
    login(c, "admin@test.local", "password1234")
    r = c.post("/users", data={"_csrf": csrf(c, "/users"), "name": "Kofi", "email": "Kofi@Acme.tg",
                               "role": Role.SENDER, "org": org.id, "mode": "invite"}, follow_redirects=True)
    assert b"Invitation sent to kofi@acme.tg" in r.data and b"Invited" in r.data
    u = db.session.query(User).filter_by(email="kofi@acme.tg").one()
    assert u.invite_pending and u.client_id == org.id and not u.check_password("")
    first = _invite_link("kofi@acme.tg")
    assert first

    # resend: the old link stops working
    c.post(f"/users/{u.id}/invite/resend", data={"_csrf": csrf(c, "/users")})
    second = _invite_link("kofi@acme.tg")
    assert second != first
    v = app.test_client()
    assert b"has expired, was replaced" in v.get(first, follow_redirects=True).data

    page = v.get(second)
    assert b"Welcome to Acme" in page.data and b"kofi@acme.tg" in page.data
    r = v.post(second, data={"_csrf": csrf(v, second), "name": "Kofi Mensah", "password": "kofi-secret-1",
                             "password2": "kofi-secret-1"}, follow_redirects=True)
    assert b"Your account is ready" in r.data and b'value="kofi@acme.tg"' in r.data
    db.session.expire_all()
    u = db.session.get(User, u.id)
    assert not u.invite_pending and u.name == "Kofi Mensah"
    assert b"has expired, was replaced" in v.get(second, follow_redirects=True).data  # used once
    assert login(v, "kofi@acme.tg", "kofi-secret-1").status_code == 302

    # cancel a pending invitation
    c.post("/users", data={"_csrf": csrf(c, "/users"), "name": "Ama", "email": "ama@acme.tg",
                           "role": Role.ANALYST, "org": org.id})
    ama = db.session.query(User).filter_by(email="ama@acme.tg").one()
    c.post(f"/users/{ama.id}/invite/cancel", data={"_csrf": csrf(c, "/users")})
    assert db.session.query(User).filter_by(email="ama@acme.tg").count() == 0
    # an accepted invitation can't be cancelled
    r = c.post(f"/users/{u.id}/invite/cancel", data={"_csrf": csrf(c, "/users")}, follow_redirects=True)
    assert b"already accepted" in r.data and db.session.get(User, u.id)


def test_password_option_still_works(app):
    org = _org()
    c = app.test_client()
    login(c, "admin@test.local", "password1234")
    c.post("/users", data={"_csrf": csrf(c, "/users"), "name": "Esi", "email": "esi@acme.tg", "role": Role.SENDER,
                           "org": org.id, "mode": "password", "password": "esi-password-1"})
    u = db.session.query(User).filter_by(email="esi@acme.tg").one()
    assert u.check_password("esi-password-1") and not u.invite_pending
    assert db.session.query(EmailMessage).filter_by(to_email="esi@acme.tg").count() == 0


def test_change_own_email_and_default_banner(app):
    admin = db.session.query(User).filter_by(email="admin@test.local").one()
    admin.email = "admin@catics.local"
    db.session.commit()
    c = app.test_client()
    login(c, "admin@catics.local", "password1234")
    assert b"default administrator account" in c.get("/users").data
    tok = csrf(c, "/account")
    r = c.post("/account", data={"_csrf": tok, "action": "email", "email": "me@catics.tg", "current": "wrong"},
               follow_redirects=True)
    assert b"current password is not correct" in r.data
    r = c.post("/account", data={"_csrf": tok, "action": "email", "email": "Me@Catics.tg", "current": "password1234"},
               follow_redirects=True)
    assert b"Your sign-in e-mail is now me@catics.tg" in r.data
    assert db.session.query(EmailMessage).filter_by(kind="email_changed").count() == 2
    assert b"default administrator account" not in c.get("/users").data
    assert login(app.test_client(), "me@catics.tg", "password1234").status_code == 302


def test_init_db_does_not_recreate_default_admin(app):
    from app.cli import ensure_main_org  # noqa: F401 – init-db imports cleanly

    admin = db.session.query(User).filter_by(role=Role.SUPERADMIN).one()
    admin.email = "boss@catics.tg"
    db.session.commit()
    app.config["ADMIN_EMAIL"] = "admin@catics.local"
    app.config["ADMIN_PASSWORD"] = "changeme-please"
    res = app.test_cli_runner().invoke(args=["init-db"])
    assert res.exit_code == 0, res.output
    assert db.session.query(User).filter_by(email="admin@catics.local").count() == 0
