"""Rejecting a registration tells the organisation, with the reason."""
from app.extensions import db
from app.models import Client, EmailMessage

from .test_tenancy import csrf, login, register


def test_reject_notifies_with_reason(app):
    pub = app.test_client()
    register(pub, "Kara Microfinance", "esso@kara.tg")
    org = db.session.query(Client).filter_by(name="Kara Microfinance").one()
    c = app.test_client()
    login(c, "admin@test.local", "password1234")
    page = c.get(f"/organisations/{org.id}")
    assert b"Reject registration" in page.data
    r = c.post(f"/organisations/{org.id}/reject", data={"_csrf": csrf(c, f"/organisations/{org.id}"),
                                                         "reason": "The registration certificate is unreadable.",
                                                         "notify": ["off", "on"]}, follow_redirects=True)
    assert b"Notified: esso@kara.tg" in r.data
    db.session.refresh(org)
    assert org.status == "rejected"
    m = db.session.query(EmailMessage).filter_by(kind="org_rejected", to_email="esso@kara.tg").one()
    assert "not approved" in m.subject and "certificate is unreadable" in m.body_text and "admin@test.local" in m.body_text


def test_reject_without_notification(app):
    pub = app.test_client()
    register(pub, "Spam Org", "x@spam.tg")
    org = db.session.query(Client).filter_by(name="Spam Org").one()
    c = app.test_client()
    login(c, "admin@test.local", "password1234")
    c.post(f"/organisations/{org.id}/reject", data={"_csrf": csrf(c, f"/organisations/{org.id}"), "notify": "off"})
    assert db.session.query(EmailMessage).filter_by(kind="org_rejected").count() == 0
