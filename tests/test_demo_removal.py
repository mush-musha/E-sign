"""Removing the demo data keeps what the user created."""
from app.cli import seed
from app.extensions import db
from app.models import Client, Document, Setting, Template, User
from app.services import agreements, demo

from .conftest import make_pdf
from .test_tenancy import csrf, login


def test_remove_demo_keeps_own_documents(app):
    seed(6)
    atlb = db.session.query(Client).filter_by(code="ATLB").one()
    me = db.session.query(User).filter_by(email="admin@test.local").one()
    mine = agreements.create(atlb, pdf=make_pdf(1), title="FIS DRY REPORT-1", sender=me,
                             recipients=[{"name": "Mush", "email": "alloymush@gmail.com"}])
    before = demo.preview()
    assert before["documents"] > 0 and before["users"] >= 9 and before["keptDocuments"] == 1

    c = app.test_client()
    login(c, "admin@test.local", "password1234")
    assert b"Remove demo data" in c.get("/platform/settings").data
    r = c.post("/platform/settings", data={"_csrf": csrf(c, "/platform/settings"), "action": "remove_demo",
                                           "confirm": "on"}, follow_redirects=True)
    assert b"Demo data removed" in r.data and b"Atlantic Bank Togo" in r.data
    assert db.session.query(Document).count() == 1 and db.session.get(Document, mine.id) is not None
    assert db.session.query(User).filter(User.email.like("%.example")).count() == 0
    codes = {c.code for c in db.session.query(Client)}
    assert "ATLB" in codes and not codes & {"DEMO", "TELCO", "KARA"}
    assert db.session.query(Template).filter_by(code="SUBSCRIPTION", client_id=None, active=True).count() == 0
    assert Setting.get("demo_removed") == "1"
    seed(6)  # SEED_DEMO=true on the next start does not bring it back
    assert db.session.query(Client).filter_by(code="DEMO").count() == 0
    assert b"Remove demo data" not in c.get("/platform/settings").data
