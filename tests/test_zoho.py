"""Zoho Sign-style flows: 4-step wizard with placed fields, guided signing, Sign Myself, drafts,
folders, templates with roles, home page."""
import io
import re

from pypdf import PdfReader

from app import storage
from app.extensions import db
from app.models import Document, EmailMessage, Field, Folder, Recipient, Template

from .conftest import make_pdf
from .test_features_v3 import _org_admin, _tok


def _wizard_upload(c, *pdfs, title="Service agreement", path="/send"):
    files = [(io.BytesIO(p), f"part{i}.pdf") for i, p in enumerate(pdfs)]
    r = c.post(path, data={"_csrf": _tok(c, path), "source": "upload", "title": title, "pdf": files},
               content_type="multipart/form-data")
    assert r.status_code == 302, r.data[:500]
    return db.session.query(Document).filter_by(title=title).one(), r.headers["Location"]


def _save_fields(c, doc, fields):
    return c.post(f"/documents/{doc.public_id}/fields", json={"fields": fields},
                  headers={"X-CSRF-Token": _tok(c, f"/documents/{doc.public_id}/edit/fields")})


def test_wizard_fields_and_guided_signing(app, api_client):
    c, user, org = _org_admin(app, api_client)
    doc, loc = _wizard_upload(c, make_pdf(1, "Part A"), make_pdf(2, "Part B"))
    assert doc.status == "draft" and doc.page_count == 3 and loc.endswith("/edit/recipients")
    assert c.get(f"/documents/{doc.public_id}/page/3.png").mimetype == "image/png"

    r = c.post(f"/documents/{doc.public_id}/edit/recipients", data={
        "_csrf": _tok(c, f"/documents/{doc.public_id}/edit/recipients"), "routing": "sequential",
        "r_id": ["", ""], "r_name": ["Awa Koné", "Yao Mensah"], "r_email": ["awa@example.com", "yao@example.com"],
        "r_role": ["signer", "signer"], "r_auth": ["none", "none"], "r_code": ["", ""], "go": "next"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/edit/fields")
    db.session.refresh(doc)
    awa, yao = doc.recipients
    page = c.get(f"/documents/{doc.public_id}/edit/fields")
    assert b"field-editor" in page.data and b"editor.js" in page.data

    bad = _save_fields(c, doc, [{"type": "signature", "page": 1, "x": .1, "y": .1, "w": .2, "h": .05, "recipient": "999"}])
    assert bad.status_code == 422
    ok = _save_fields(c, doc, [
        {"type": "signature", "page": 3, "x": .1, "y": .8, "w": .25, "h": .06, "recipient": str(awa.id)},
        {"type": "text", "page": 1, "x": .1, "y": .3, "w": .3, "h": .03, "recipient": str(awa.id), "label": "Job title"},
        {"type": "date", "page": 3, "x": .4, "y": .8, "w": .15, "h": .03, "recipient": str(awa.id)},
        {"type": "checkbox", "page": 2, "x": .1, "y": .5, "w": .03, "h": .02, "recipient": str(awa.id), "required": False},
    ])
    assert ok.json == {"ok": True, "saved": 4}
    review = c.get(f"/documents/{doc.public_id}/edit/review")
    assert b"Yao Mensah has no signature field" in review.data
    r = c.post(f"/documents/{doc.public_id}/edit/review", data={"_csrf": _tok(c, f"/documents/{doc.public_id}/edit/review"),
                                                                "when": "now", "expires_days": "10"})
    db.session.refresh(doc)
    assert doc.status == "draft"  # blocked: Yao has no signature field
    _save_fields(c, doc, [
        {"type": "signature", "page": 3, "x": .1, "y": .8, "w": .25, "h": .06, "recipient": str(awa.id)},
        {"type": "text", "page": 1, "x": .1, "y": .3, "w": .3, "h": .03, "recipient": str(awa.id), "label": "Job title"},
        {"type": "date", "page": 3, "x": .4, "y": .8, "w": .15, "h": .03, "recipient": str(awa.id)},
        {"type": "initials", "page": 1, "x": .8, "y": .9, "w": .08, "h": .04, "recipient": str(awa.id)},
        {"type": "signature", "page": 3, "x": .55, "y": .8, "w": .25, "h": .06, "recipient": str(yao.id)},
    ])
    r = c.post(f"/documents/{doc.public_id}/edit/review", data={"_csrf": _tok(c, f"/documents/{doc.public_id}/edit/review"),
                                                                "when": "now", "expires_days": "10"})
    assert r.status_code == 302
    db.session.refresh(doc)
    assert doc.status == "out_for_signature"
    assert db.session.query(EmailMessage).filter_by(document_id=doc.id, kind="sign_request").count() == 1

    pub = app.test_client()
    page = pub.get(f"/s/{awa.token}")
    assert b"gs-field" in page.data and b"Click <strong>Start</strong>" in page.data
    text_field = db.session.query(Field).filter_by(document_id=doc.id, type="text").one()
    tok = _tok(pub, f"/s/{awa.token}")
    r = pub.post(f"/s/{awa.token}/sign", data={"_csrf": tok, "kind": "typed", "typed_name": "Awa Koné",
                                               "consent": "on", "initials": "AK"}, follow_redirects=True)
    assert b"Please complete: Job title" in r.data
    db.session.refresh(awa)
    assert awa.status == "viewed"
    pub.post(f"/s/{awa.token}/sign", data={"_csrf": tok, "kind": "typed", "typed_name": "Awa Koné", "consent": "on",
                                           "initials": "AK", f"f_{text_field.id}": "Head of Sales"})
    db.session.refresh(awa)
    assert awa.status == "signed"
    agreements_sign_yao = app.test_client()
    t2 = _tok(agreements_sign_yao, f"/s/{yao.token}")
    agreements_sign_yao.post(f"/s/{yao.token}/sign", data={"_csrf": t2, "kind": "typed", "typed_name": "Yao Mensah",
                                                          "consent": "on"})
    db.session.refresh(doc)
    assert doc.status in ("signed", "deposited"), doc.error_message
    signed = PdfReader(io.BytesIO(storage.load(doc.signed_key)))
    text = "".join(p.extract_text() for p in signed.pages[:3])
    assert "Head of Sales" in text and "Awa Koné" in text and "AK" in text
    # Signatures were placed on the pages: no separate signature page, only the certificate of completion.
    assert len(signed.pages) == 4
    assert "Certificate of completion" in signed.pages[3].extract_text() or "completion" in signed.pages[3].extract_text().lower()


def test_sign_myself(app, api_client):
    c, user, org = _org_admin(app, api_client)
    doc, loc = _wizard_upload(c, make_pdf(1), title="My declaration", path="/sign-myself")
    assert loc.endswith("/edit/fields") and doc.options["self"]
    me = doc.recipients[0]
    assert me.email == user.email
    _save_fields(c, doc, [{"type": "signature", "page": 1, "x": .5, "y": .8, "w": .25, "h": .06, "recipient": str(me.id)},
                          {"type": "name", "page": 1, "x": .5, "y": .88, "w": .25, "h": .03, "recipient": str(me.id)}])
    r = c.post(f"/documents/{doc.public_id}/edit/review", data={"_csrf": _tok(c, f"/documents/{doc.public_id}/edit/review"),
                                                                "expires_days": "1"})
    assert r.status_code == 302 and f"/s/{me.token}" in r.headers["Location"]
    assert db.session.query(EmailMessage).filter_by(document_id=doc.id, kind="sign_request").count() == 0
    r = c.post(f"/s/{me.token}/sign", data={"_csrf": _tok(c, f"/s/{me.token}"), "kind": "typed",
                                             "typed_name": user.name, "consent": "on"})
    db.session.refresh(doc)
    assert doc.status in ("signed", "deposited")


def test_drafts_folders_tabs_and_home(app, api_client):
    c, user, org = _org_admin(app, api_client)
    doc, _ = _wizard_upload(c, make_pdf(1), title="Unfinished NDA")
    assert b"Unfinished NDA" in c.get("/documents?tab=drafts").data
    assert b"Unfinished NDA" not in c.get("/documents").data
    home = c.get("/home")
    assert home.status_code == 200 and b"Unfinished NDA" in home.data and b"Sign myself" in home.data
    # Save and close with incomplete recipients keeps the draft.
    r = c.post(f"/documents/{doc.public_id}/edit/recipients", data={
        "_csrf": _tok(c, f"/documents/{doc.public_id}/edit/recipients"), "r_id": [""], "r_name": [""],
        "r_email": ["bad"], "r_role": ["signer"], "r_auth": ["none"], "r_code": [""], "go": "close"})
    assert r.status_code == 302 and db.session.get(Document, doc.id).status == "draft"

    c.post("/folders", data={"_csrf": _tok(c, "/documents"), "name": "HR"})
    folder = db.session.query(Folder).filter_by(client_id=org.id, name="HR").one()
    c.post("/documents/move", data={"_csrf": _tok(c, "/documents"), "doc": [doc.public_id], "folder": str(folder.id)})
    assert db.session.get(Document, doc.id).folder_id == folder.id
    assert b"Unfinished NDA" in c.get(f"/documents?folder={folder.id}").data
    c.post(f"/documents/{doc.public_id}/discard", data={"_csrf": _tok(c, "/documents")})
    assert db.session.get(Document, doc.id) is None

    # "Waiting for me" on Home: a document sent to this user.
    from app.services import agreements

    agreements.create(org, pdf=make_pdf(1), title="Board resolution",
                      recipients=[{"name": user.name, "email": user.email}])
    assert b"Board resolution" in c.get("/home").data
    assert b"Board resolution" in c.get("/documents?tab=mine").data


def test_template_with_roles(app, api_client):
    c, user, org = _org_admin(app, api_client)
    c.post("/templates", data={"_csrf": _tok(c, "/templates"), "code": "EMP", "name": "Employment contract",
                               "pdf": (io.BytesIO(make_pdf(2)), "emp.pdf")}, content_type="multipart/form-data")
    tpl = db.session.query(Template).filter_by(code="EMP").one()
    r = c.post(f"/templates/{tpl.id}/edit", data={"_csrf": _tok(c, f"/templates/{tpl.id}/edit"), "name": "Employment contract",
                                                  "role_key": ["", ""], "role_name": ["Employee", "HR manager"],
                                                  "role_kind": ["signer", "signer"], "routing": "sequential",
                                                  "message": "Welcome aboard", "go": "fields"})
    assert r.headers["Location"].endswith(f"/templates/{tpl.id}/fields")
    db.session.refresh(tpl)
    emp, hr = tpl.roles
    assert c.get(f"/templates/{tpl.id}/fields").status_code == 200
    s = c.post(f"/templates/{tpl.id}/fields", json={"fields": [
        {"type": "signature", "page": 2, "x": .1, "y": .8, "w": .25, "h": .06, "role": emp["key"]},
        {"type": "signature", "page": 2, "x": .6, "y": .8, "w": .25, "h": .06, "role": hr["key"]},
        {"type": "text", "page": 1, "x": .1, "y": .2, "w": .3, "h": .03, "role": emp["key"], "label": "Address"}]},
        headers={"X-CSRF-Token": _tok(c, f"/templates/{tpl.id}/fields")})
    assert s.json["saved"] == 3

    r = c.post("/send", data={"_csrf": _tok(c, "/send"), "source": "template", "template": str(tpl.id)},
               content_type="multipart/form-data")
    doc = db.session.query(Document).filter_by(template_id=tpl.id).one()
    assert doc.status == "draft" and doc.message == "Welcome aboard"
    recs = sorted(doc.recipients, key=lambda x: x.order_index)
    assert [x.role_name for x in recs] == ["Employee", "HR manager"]
    assert db.session.query(Field).filter_by(document_id=doc.id).count() == 3
    page = c.get(f"/documents/{doc.public_id}/edit/recipients")
    assert b"Employee" in page.data
    c.post(f"/documents/{doc.public_id}/edit/recipients", data={
        "_csrf": _tok(c, f"/documents/{doc.public_id}/edit/recipients"), "routing": "sequential",
        "r_id": [str(recs[0].id), str(recs[1].id)], "r_name": ["Kofi", "Esi"],
        "r_email": ["kofi@example.com", "esi@example.com"], "r_role": ["signer", "signer"],
        "r_auth": ["none", "none"], "r_code": ["", ""], "go": "next"})
    # fields stayed attached to the same recipients
    assert db.session.query(Field).filter_by(recipient_id=recs[0].id).count() == 2
    c.post(f"/documents/{doc.public_id}/edit/review", data={"_csrf": _tok(c, f"/documents/{doc.public_id}/edit/review"),
                                                            "when": "now"})
    db.session.refresh(doc)
    assert doc.status == "out_for_signature"


def test_delegate_moves_fields(app, api_client):
    c, user, org = _org_admin(app, api_client)
    doc, _ = _wizard_upload(c, make_pdf(1), title="Delegated")
    c.post(f"/documents/{doc.public_id}/edit/recipients", data={
        "_csrf": _tok(c, f"/documents/{doc.public_id}/edit/recipients"), "r_id": [""], "r_name": ["Ama"],
        "r_email": ["ama@example.com"], "r_role": ["signer"], "r_auth": ["none"], "r_code": [""], "go": "next"})
    db.session.refresh(doc)
    rec = doc.recipients[0]
    _save_fields(c, doc, [{"type": "signature", "page": 1, "x": .1, "y": .8, "w": .25, "h": .06, "recipient": str(rec.id)}])
    c.post(f"/documents/{doc.public_id}/edit/review", data={"_csrf": _tok(c, f"/documents/{doc.public_id}/edit/review")})
    from app.services import agreements

    new = agreements.delegate(db.session.get(Recipient, rec.id), "Kwesi", "kwesi@example.com", None)
    assert db.session.query(Field).filter_by(recipient_id=new.id).count() == 1
    page = app.test_client().get(f"/s/{new.token}")
    assert b"gs-field" in page.data
    assert re.search(rb"Ama", page.data)
