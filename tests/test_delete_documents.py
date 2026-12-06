"""Super admins can delete documents: one, a selection, or all of them."""
from app import storage
from app.extensions import db
from app.models import AuditLog, Document, Recipient
from app.services import agreements

from .conftest import make_pdf
from .test_features_v3 import _org_admin, _tok
from .test_tenancy import csrf, login


def _docs(org, n):
    return [agreements.create(org, pdf=make_pdf(1), title=f"Doc {i}", recipients=[{"name": "Ama Doe", "email": f"a{i}@x.tg"}])
            for i in range(n)]


def test_super_admin_deletes_one_selected_and_all(app, api_client):
    oa, _, org = _org_admin(app, api_client)
    docs = _docs(org, 5)
    key = docs[0].original_key
    pids = [d.public_id for d in docs]
    first_id = docs[0].id
    su = app.test_client()
    login(su, "admin@test.local", "password1234")
    assert b"Delete selected" in su.get("/documents").data

    su.post(f"/documents/{pids[0]}/delete", data={"_csrf": csrf(su, f"/documents/{pids[0]}")})
    assert db.session.query(Document).count() == 4
    assert db.session.query(Recipient).filter_by(document_id=first_id).count() == 0
    try:
        storage.load(key)
        assert False, "file should be gone"
    except Exception:
        pass
    assert db.session.query(AuditLog).filter_by(action="document.deleted", object_id=pids[0]).count() == 1

    su.post("/documents/delete", data={"_csrf": csrf(su, "/documents"), "doc": [pids[1], pids[2]]})
    assert db.session.query(Document).count() == 2

    r = su.post("/platform/delete-documents", data={"_csrf": csrf(su, "/platform/settings"), "org": str(org.id),
                                                     "confirm_text": "nope"}, follow_redirects=True)
    assert b"Type DELETE" in r.data and db.session.query(Document).count() == 2
    su.post("/platform/delete-documents", data={"_csrf": csrf(su, "/platform/settings"), "org": "",
                                                 "confirm_text": "DELETE"})
    assert db.session.query(Document).count() == 0


def test_org_admin_cannot_delete(app, api_client):
    oa, _, org = _org_admin(app, api_client)
    d = _docs(org, 1)[0]
    assert b"Delete selected" not in oa.get("/documents").data
    r = oa.post(f"/documents/{d.public_id}/delete", data={"_csrf": _tok(oa, f"/documents/{d.public_id}")})
    assert r.status_code in (302, 403) and db.session.get(Document, d.id) is not None
