"""Bulk send from CSV / Excel: column matching, row checks, background sending, follow-up."""
import csv
import io

from openpyxl import Workbook

from app.extensions import db
from app.models import BulkRow, BulkSend, Document, EmailMessage, Template
from app.services import bulk

from .conftest import make_pdf
from .test_features_v3 import _org_admin, _tok


def _xlsx(rows) -> bytes:
    wb = Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _upload(c, sheet: bytes, filename: str, **extra):
    data = {"_csrf": _tok(c, "/send/bulk"), "source": "upload", "name": "January contracts",
            "title": "Contract – {Nom complet}", "expires_days": "10", "reminder_days": "3",
            "pdf": (io.BytesIO(make_pdf(1)), "c.pdf"), "sheet": (io.BytesIO(sheet), filename)}
    data.update(extra)
    r = c.post("/send/bulk", data=data, content_type="multipart/form-data")
    assert r.status_code == 302, r.data[:400]
    return db.session.query(BulkSend).order_by(BulkSend.id.desc()).first()


def test_excel_upload_auto_maps_french_columns_and_checks_rows(app, api_client):
    c, user, org = _org_admin(app, api_client)
    sheet = _xlsx([["Nom complet", "Courriel", "Téléphone", "Référence"],
                   ["Awa Koné", "awa@example.com", 22890000001, "CTR-1"],
                   ["Kofi Mensah", "KOFI@example.com", None, "CTR-2"],
                   ["", "", "", ""],  # empty row ignored
                   ["Esi", "not-an-email", None, "CTR-3"],
                   ["Awa again", "awa@example.com", None, "CTR-4"]])
    b = _upload(c, sheet, "list.xlsx")
    assert b.columns == ["Nom complet", "Courriel", "Téléphone", "Référence"]
    assert b.mapping == {"signer.name": "Nom complet", "signer.email": "Courriel", "signer.phone": "Téléphone",
                         "reference": "Référence"}
    cnt = bulk.counts(b)
    assert cnt["total"] == 4 and cnt["pending"] == 2 and cnt["invalid"] == 2
    page = c.get(f"/send/bulk/{b.public_id}")
    assert b"not an e-mail address" in page.data and b"same e-mail as row 2" in page.data

    r = c.post(f"/send/bulk/{b.public_id}/mapping", data={
        "_csrf": _tok(c, f"/send/bulk/{b.public_id}"), "map_signer.name": "Nom complet", "map_signer.email": "Courriel",
        "map_signer.phone": "Téléphone", "map_reference": "Référence", "name": b.name, "title": "Contract – {Nom complet}",
        "expires_days": "10", "reminder_days": "3", "go": "send"})
    db.session.refresh(b)
    assert b.status == "done" and b.sent == 2 and b.failed == 0  # jobs run inline in tests
    docs = db.session.query(Document).filter_by(bulk_id=b.public_id).order_by(Document.id).all()
    assert [d.title for d in docs] == ["Contract – Awa Koné", "Contract – Kofi Mensah"]
    assert docs[0].external_reference == "CTR-1" and docs[0].recipients[0].phone == "+22890000001"
    assert docs[1].recipients[0].email == "kofi@example.com"
    assert db.session.query(EmailMessage).filter_by(kind="bulk_done", to_email=user.email).count() == 1

    done = c.get(f"/send/bulk/{b.public_id}")
    assert b"Waiting to sign" in done.data
    res = list(csv.reader(io.StringIO(c.get(f"/send/bulk/{b.public_id}/results.csv").data.decode())))
    assert res[0][:4] == ["row", "name", "email", "send status"] and len(res) == 5
    assert {r[3] for r in res[1:]} == {"sent", "invalid"}

    r = c.post(f"/send/bulk/{b.public_id}/remind", data={"_csrf": _tok(c, f"/send/bulk/{b.public_id}")},
               follow_redirects=True)
    assert b"Reminder sent for 2" in r.data
    c.post(f"/send/bulk/{b.public_id}/cancel", data={"_csrf": _tok(c, f"/send/bulk/{b.public_id}"), "recall": "on"})
    assert all(d.status == "cancelled" for d in db.session.query(Document).filter_by(bulk_id=b.public_id))


def test_csv_semicolon_and_missing_mapping(app, api_client):
    c, _, _ = _org_admin(app, api_client)
    b = _upload(c, "Client;Adresse\nAwa;awa@x.tg\n".encode("cp1252"), "l.csv")
    assert b.columns == ["Client", "Adresse"]
    assert "signer.email" not in b.mapping  # could not be guessed
    assert bulk.counts(b)["invalid"] == 1
    r = c.post(f"/send/bulk/{b.public_id}/mapping", data={"_csrf": _tok(c, f"/send/bulk/{b.public_id}"),
                                                          "go": "send"}, follow_redirects=True)
    assert b"Choose a column for" in r.data
    c.post(f"/send/bulk/{b.public_id}/mapping", data={"_csrf": _tok(c, f"/send/bulk/{b.public_id}"),
                                                      "map_signer.name": "Client", "map_signer.email": "Adresse",
                                                      "go": "check"})
    db.session.refresh(b)
    assert bulk.counts(b)["pending"] == 1 and b.status == "preview"
    c.post(f"/send/bulk/{b.public_id}/discard", data={"_csrf": _tok(c, f"/send/bulk/{b.public_id}")})
    assert db.session.get(BulkSend, b.id) is None


def test_template_with_roles_and_fixed_manager(app, api_client):
    c, user, org = _org_admin(app, api_client)
    c.post("/templates", data={"_csrf": _tok(c, "/templates"), "code": "EMP", "name": "Employment contract",
                               "pdf": (io.BytesIO(make_pdf(1)), "emp.pdf")}, content_type="multipart/form-data")
    tpl = db.session.query(Template).filter_by(code="EMP").one()
    c.post(f"/templates/{tpl.id}/edit", data={"_csrf": _tok(c, f"/templates/{tpl.id}/edit"), "name": "Employment contract",
                                              "role_key": ["", ""], "role_name": ["Employee", "HR manager"],
                                              "role_kind": ["signer", "signer"], "routing": "sequential",
                                              "message": "Welcome", "go": "fields"})
    db.session.refresh(tpl)
    emp, hr = tpl.roles
    c.post(f"/templates/{tpl.id}/fields", json={"fields": [
        {"type": "signature", "page": 1, "x": .1, "y": .8, "w": .25, "h": .06, "role": emp["key"]},
        {"type": "signature", "page": 1, "x": .6, "y": .8, "w": .25, "h": .06, "role": hr["key"]}]},
        headers={"X-CSRF-Token": _tok(c, f"/templates/{tpl.id}/fields")})

    sample = c.get(f"/send/bulk/sample.csv?template={tpl.id}").data.decode()
    assert sample.splitlines()[0].startswith("Employee name,Employee email,Employee phone,HR manager name")

    sheet = "Employee name,Employee email\nAma,ama@x.tg\nYao,yao@x.tg\n".encode()
    r = c.post("/send/bulk", data={"_csrf": _tok(c, "/send/bulk"), "source": "template", "template": str(tpl.id),
                                   "title": "Contract – {Employee name}", "sheet": (io.BytesIO(sheet), "staff.csv")},
               content_type="multipart/form-data")
    b = db.session.query(BulkSend).order_by(BulkSend.id.desc()).first()
    assert b.mapping["{}.email".format(emp["key"])] == "Employee email"
    assert bulk.counts(b)["invalid"] == 2  # HR manager has no column yet
    c.post(f"/send/bulk/{b.public_id}/mapping", data={
        "_csrf": _tok(c, f"/send/bulk/{b.public_id}"), f"map_{emp['key']}.name": "Employee name",
        f"map_{emp['key']}.email": "Employee email", f"fixed_{hr['key']}": "on",
        f"fixed_{hr['key']}_name": "Esi HR", f"fixed_{hr['key']}_email": "hr@acme.tg", "go": "send"})
    db.session.refresh(b)
    assert b.sent == 2, [r.error for r in db.session.query(BulkRow).filter_by(bulk_id=b.id)]
    docs = db.session.query(Document).filter_by(bulk_id=b.public_id).all()
    for d in docs:
        assert d.status == "out_for_signature" and d.template_id == tpl.id
        names = [r.name for r in sorted(d.recipients, key=lambda r: r.order_index)]
        assert names[1] == "Esi HR" and len(d.fields) == 2


def test_failed_row_retry_and_resume(app, api_client, monkeypatch):
    c, _, org = _org_admin(app, api_client)
    b = _upload(c, b"name,email\nA,a@x.tg\nB,b@x.tg\n", "l.csv", title="Doc {name}")
    real = bulk._send_row
    calls = {"n": 0}

    def flaky(bk, row, *a):
        calls["n"] += 1
        if row.row_number == 3 and calls["n"] < 3:
            raise RuntimeError("SMTP down")
        return real(bk, row, *a)

    monkeypatch.setattr(bulk, "_send_row", flaky)
    bulk.start(b)
    db.session.refresh(b)
    assert (b.sent, b.failed, b.status) == (1, 1, "done")
    bulk.retry_failed(b)
    db.session.refresh(b)
    assert (b.sent, b.failed) == (2, 0)

    # an interrupted send is resumed by the worker, without duplicating documents
    b2 = _upload(c, b"name,email\nC,c@x.tg\n", "m.csv", title="Doc {name}")
    b2.status, b2.progress_at = "sending", None
    db.session.commit()
    assert bulk.resume_stuck() == 1
    db.session.refresh(b2)
    assert b2.status == "done" and db.session.query(Document).filter_by(bulk_id=b2.public_id).count() == 1


def test_bulk_is_private_to_the_organisation(app, api_client):
    from app.cli import make_client

    c, _, _ = _org_admin(app, api_client)
    b = _upload(c, b"name,email\nA,a@x.tg\n", "l.csv")
    other, _ = make_client("Other", "OTH")
    db.session.commit()
    from app.models import User

    u = User(email="o@oth.tg", name="O", role="org_admin", client_id=other.id)
    u.set_password("password1234")
    db.session.add(u)
    db.session.commit()
    from .test_tenancy import login

    oc = app.test_client()
    login(oc, "o@oth.tg", "password1234")
    assert oc.get(f"/send/bulk/{b.public_id}").status_code == 404
