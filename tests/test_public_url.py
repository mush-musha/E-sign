"""Links follow the domain in use; a fixed address can be set; forged hosts are ignored."""
import re

from app.extensions import db
from app.models import EmailMessage, Setting
from app.services import urls

from .test_tenancy import csrf, login


def visit(c, base):
    """Sign in on that address (cookies belong to a domain) and open the dashboard."""
    tok = re.search(rb'name="_csrf" value="([^"]+)"', c.get("/login", base_url=base).data)
    if tok:
        c.post("/login", base_url=base, data={"_csrf": tok.group(1).decode(), "email": "admin@test.local",
                                               "password": "password1234"})
    return c.get("/", base_url=base)


def test_follows_domain_used_by_signed_in_users(app):
    app.config["PUBLIC_BASE_URL"] = "http://localhost:8000"
    assert urls.base_url() == "http://localhost:8000"

    # a stranger with a forged Host header changes nothing
    anon = app.test_client()
    anon.get("/login", base_url="https://evil.example")
    anon.post("/password/forgot", base_url="https://evil.example", data={"_csrf": "x", "email": "a@b.c"})
    assert urls.base_url() == "http://localhost:8000"

    c = app.test_client()
    login(c, "admin@test.local", "password1234")
    visit(c, "https://sign.catics.tg")
    assert urls.base_url() == "https://sign.catics.tg"
    assert "detected" in urls.source()

    # an IP address or localhost does not replace a real domain
    visit(c, "http://10.0.0.5:8000")
    visit(c, "http://localhost")
    assert urls.base_url() == "https://sign.catics.tg"

    # the domain changes in Dokploy: the next visit on the new one switches the links
    visit(c, "https://esign.catics.com")
    assert urls.base_url() == "https://esign.catics.com"



def test_password_reset_mail_uses_detected_domain(app):
    c = app.test_client()
    visit(c, "https://sign.catics.tg")
    other = app.test_client()
    other.post("/password/forgot", data={"_csrf": csrf(other, "/password/forgot"), "email": "admin@test.local"})
    m = db.session.query(EmailMessage).filter_by(kind="password_reset").one()
    assert re.search(r"https://sign\.catics\.tg/password/reset/", m.body_text)


def test_fixed_address_in_settings(app):
    c = app.test_client()
    login(c, "admin@test.local", "password1234")
    tok = csrf(c, "/platform/settings")
    r = c.post("/platform/settings", data={"_csrf": tok, "action": "public_url", "public_url": "javascript:alert(1)"},
               follow_redirects=True)
    assert b"Enter an address like" in r.data
    c.post("/platform/settings", data={"_csrf": tok, "action": "public_url", "public_url": "sign.catics.tg/"})
    assert urls.base_url() == "https://sign.catics.tg" and urls.source() == "set in Settings"
    visit(c, "https://other.catics.tg")           # fixed: visits don't change it
    assert urls.base_url() == "https://sign.catics.tg"
    page = c.get("/platform/settings").data
    assert b"Public web address" in page and b"https://sign.catics.tg" in page
    c.post("/platform/settings", data={"_csrf": tok, "action": "public_url", "public_url": ""})
    assert Setting.get(urls.OVERRIDE) == ""
