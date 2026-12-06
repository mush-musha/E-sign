"""Ready-made English and French templates."""
import io

from pypdf import PdfReader

from app import storage
from app.extensions import db
from app.models import Document, Field, Template
from app.services import agreements, template_library

from .test_features_v3 import _org_admin, _tok


def test_install_library(app):
    n = template_library.install()
    assert n == 5
    assert template_library.install() == 0  # up to date: nothing to do
    tpls = db.session.query(Template).filter(Template.code.like("LIB-%")).all()
    assert {t.language for t in tpls} == {"en"}
    assert {t.name for t in tpls} == {"Employment contract", "Mutual non-disclosure agreement", "Service agreement",
                                      "Loan agreement", "Residential lease"}
    for t in tpls:
        assert t.client_id is None and t.active and t.roles
        pdf = storage.load(t.storage_key)
        assert len(PdfReader(io.BytesIO(pdf)).pages) == t.page_count
        fields = db.session.query(Field).filter_by(template_id=t.id).all()
        for r in t.roles:  # every role signs
            assert any(f.type == "signature" and f.role_key == r["key"] for f in fields), (t.code, r)
        for f in fields:
            assert 0 <= f.x <= 1 and 0 <= f.y <= 1 and f.x + f.w <= 1.001 and f.y + f.h <= 1.001
    emp = db.session.query(Template).filter_by(code="LIB-EMPLOYMENT-EN").one()
    assert [r["name"] for r in emp.roles] == ["Employer", "Employee"]


def test_upgrade_removes_templates_no_longer_offered(app, api_client):
    from app.models import Setting

    # an earlier install with more templates: unused ones are deleted, used ones retired
    unused = Template(code="LIB-SUPPLY-FR", client_id=None, name="Contrat de fourniture", version=1, active=True,
                      storage_key=storage.save(b"%PDF-1.4", "templates"), sha256="x", page_count=1, fields=[])
    used = Template(code="LIB-ACCOUNT-EN", client_id=None, name="Account opening form", version=1, active=True,
                    storage_key=storage.save(b"%PDF-1.4", "templates"), sha256="y", page_count=1, fields=[])
    db.session.add_all([unused, used])
    db.session.commit()
    _, user, org = _org_admin(app, api_client)
    from .conftest import make_pdf

    doc = agreements.create(org, pdf=make_pdf(1), title="Old", recipients=[{"name": "Ama Doe", "email": "a@x.tg"}])
    doc.template_id = used.id
    Setting.put("template_library_version", "2")
    db.session.commit()
    template_library.install()
    assert db.session.query(Template).filter_by(code="LIB-SUPPLY-FR").count() == 0
    assert db.session.query(Template).filter_by(code="LIB-ACCOUNT-EN").one().active is False


def test_send_and_sign_a_library_template(app, api_client):
    template_library.install()
    c, user, org = _org_admin(app, api_client)
    page = c.get("/templates")
    assert b"Residential lease" in page.data and b"Contrat" not in page.data
    tpl = db.session.query(Template).filter_by(code="LIB-NDA-EN").one()
    doc = agreements.create_draft(org, pdf=storage.load(tpl.storage_key), title="NDA – Awa", sender=user,
                                  template=tpl)
    a, b = sorted(doc.recipients, key=lambda r: r.order_index)
    agreements.set_recipients(doc, [{"id": str(a.id), "name": "Awa Koné", "email": "awa@x.tg"},
                                    {"id": str(b.id), "name": "Kofi Mensah", "email": "kofi@x.tg"}])
    agreements.send_draft(doc, actor=user)
    db.session.refresh(doc)
    assert doc.status == "out_for_signature"
    fields = db.session.query(Field).filter_by(document_id=doc.id).all()
    assert {f.type for f in fields} >= {"signature", "name", "date", "text", "initials"}


def test_copy_library_template(app, api_client):
    template_library.install()
    c, user, org = _org_admin(app, api_client)
    tpl = db.session.query(Template).filter_by(code="LIB-LOAN-EN").one()
    r = c.post(f"/templates/{tpl.id}/copy", data={"_csrf": _tok(c, "/templates")})
    assert r.status_code == 302 and "/edit" in r.headers["Location"]
    copy = db.session.query(Template).filter_by(client_id=org.id).one()
    assert copy.name == "Loan agreement" and copy.roles == tpl.roles
    assert db.session.query(Field).filter_by(template_id=copy.id).count() == \
        db.session.query(Field).filter_by(template_id=tpl.id).count()
