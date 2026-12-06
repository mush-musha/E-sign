"""Forgotten password flow."""
import re

from app.extensions import db
from app.models import EmailMessage, User

from .test_tenancy import csrf, login


def _link(email):
    m = db.session.query(EmailMessage).filter_by(to_email=email, kind="password_reset").order_by(EmailMessage.id.desc()).first()
    return re.search(r"(/password/reset/\S+)", m.body_text).group(1) if m else None


def test_reset_password(app):
    c = app.test_client()
    page = c.get("/login").data
    assert b"Forgot password?" in page and b"js/app.js" in page
    r = c.post("/password/forgot", data={"_csrf": csrf(c, "/password/forgot"), "email": "ADMIN@test.local"},
               follow_redirects=True)
    assert b"If an account uses this address" in r.data
    link = _link("admin@test.local")
    assert link
    form = c.get(link)
    assert b"Choose a new password" in form.data
    r = c.post(link, data={"_csrf": csrf(c, link), "password": "short", "password2": "short"}, follow_redirects=True)
    assert b"at least 10 characters" in r.data
    r = c.post(link, data={"_csrf": csrf(c, link), "password": "brand-new-pass-1", "password2": "brand-new-pass-1"},
               follow_redirects=True)
    assert b"Your password was changed" in r.data
    assert db.session.query(EmailMessage).filter_by(to_email="admin@test.local", kind="password_changed").count() == 1
    # the link works only once
    r = c.get(link, follow_redirects=True)
    assert b"expired or was already used" in r.data
    u = db.session.query(User).filter_by(email="admin@test.local").one()
    assert u.check_password("brand-new-pass-1")


def test_unknown_address_gets_same_answer_and_no_mail(app):
    c = app.test_client()
    r = c.post("/password/forgot", data={"_csrf": csrf(c, "/password/forgot"), "email": "nobody@x.tg"},
               follow_redirects=True)
    assert b"If an account uses this address" in r.data
    assert db.session.query(EmailMessage).filter_by(kind="password_reset").count() == 0


def test_bad_token(app):
    r = app.test_client().get("/password/reset/not-a-token", follow_redirects=True)
    assert b"expired or was already used" in r.data
