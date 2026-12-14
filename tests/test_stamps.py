"""The president's official stamp is added automatically when he signs."""
import io

from PIL import Image
from pypdf import PdfReader

from app import storage
from app.extensions import db
from app.models import AuditLog, User
from app.services import agreements, fields as fieldsvc, stamps

from .conftest import make_pdf
from .test_features_v3 import _org_admin, _tok


def _stamp_png() -> bytes:
    """Blue box on white paper, like a scanned rubber stamp."""
    im = Image.new("RGB", (600, 340), "white")
    from PIL import ImageDraw

    d = ImageDraw.Draw(im)
    d.rectangle((20, 20, 580, 320), outline=(30, 40, 200), width=14)
    d.rectangle((40, 40, 560, 140), fill=(30, 40, 200))
    buf = io.BytesIO()
    im.save(buf, "JPEG")
    return buf.getvalue()


def _images_on(pdf: bytes, page: int) -> int:
    res = PdfReader(io.BytesIO(pdf)).pages[page].get("/Resources") or {}
    xo = res.get("/XObject") or {}
    n = 0
    for _, ref in xo.items():
        o = ref.get_object()
        if o.get("/Subtype") == "/Image":
            n += 1
        elif o.get("/Subtype") == "/Form":
            inner = (o.get("/Resources") or {}).get("/XObject") or {}
            n += sum(1 for _, r in inner.items() if r.get_object().get("/Subtype") == "/Image")
    return n


def test_upload_cleans_background():
    png = stamps.process_upload(_stamp_png())
    im = Image.open(io.BytesIO(png)).convert("RGBA")
    assert im.getpixel((im.width // 2, im.height - 40))[3] == 0          # paper is transparent
    assert im.getpixel((im.width // 2, 30))[3] > 200                       # ink stays
    import pytest

    from app.errors import ApiError

    with pytest.raises(ApiError):
        stamps.process_upload(b"not an image")


def _setup(app, api_client, access=True):
    """Org admin uploads the company stamp and gives the president stamp access."""
    c, admin, org = _org_admin(app, api_client)
    r = c.post("/settings/stamp", data={"_csrf": _tok(c, "/settings/stamp"), "action": "upload",
                                        "stamp": (io.BytesIO(_stamp_png()), "stamp.jpg")},
               content_type="multipart/form-data", follow_redirects=True)
    assert b"Company stamp saved" in r.data
    assert c.get("/settings/stamp.png").status_code == 200
    # invited with stamp access and a title in one step
    c.post("/users", data={"_csrf": _tok(c, "/users"), "name": "Koffi Agbeko", "email": "president@acme.test",
                           "role": "sender", "org": org.id, "mode": "invite", "job_title": "President",
                           **({"can_stamp": "on"} if access else {})})
    pres = db.session.query(User).filter_by(email="president@acme.test").one()
    assert pres.can_stamp is access and pres.job_title == "President"
    return c, org, pres


def _sign(app, doc, r):
    pub = app.test_client()
    page = pub.get(f"/s/{r.token}")
    pub.post(f"/s/{r.token}/sign", data={"_csrf": _tok(pub, f"/s/{r.token}"), "kind": "typed",
                                         "typed_name": r.name, "consent": "on"})
    return page


def test_stamp_over_signature_field(app, api_client):
    c, org, pres = _setup(app, api_client)
    doc = agreements.create(org, pdf=make_pdf(1), title="Contract",
                            recipients=[{"name": "Koffi Agbeko", "email": "President@Acme.test"},
                                        {"name": "Ama Doe", "email": "ama@x.tg"}])
    p, a = doc.recipients
    fieldsvc.replace_document_fields(doc, [
        {"type": "signature", "page": 1, "x": 0.1, "y": 0.7, "w": 0.3, "h": 0.06, "recipient": p.id},
        {"type": "signature", "page": 1, "x": 0.55, "y": 0.7, "w": 0.3, "h": 0.06, "recipient": a.id}])
    db.session.commit()
    page = _sign(app, doc, p)
    assert b"stamp will be placed over your signature (President)" in page.data
    assert b"stamp will be placed" not in _sign(app, doc, a).data                 # others: no stamp
    db.session.refresh(doc)
    assert doc.status in ("signed", "deposited"), doc.error_message
    assert p.stamp_key == org.stamp_key and p.signer_title == "President" and not a.stamp_key
    assert _images_on(storage.load(doc.signed_key), 0) >= 1
    assert any((e.details or {}).get("stamp") == "President"
               for e in db.session.query(AuditLog).filter_by(action="agreement.signed"))

    # replacing the company stamp later doesn't touch the signed document's stamp
    old = p.stamp_key
    c.post("/settings/stamp", data={"_csrf": _tok(c, "/settings/stamp"), "action": "upload",
                                    "stamp": (io.BytesIO(_stamp_png()), "new.jpg")}, content_type="multipart/form-data")
    db.session.refresh(org)
    assert org.stamp_key != old and storage.load(old)


def test_access_toggle_and_block(app, api_client):
    c, org, pres = _setup(app, api_client, access=False)
    doc = agreements.create(org, pdf=make_pdf(1), title="No access", recipients=[{"name": "Koffi Agbeko",
                                                                                  "email": "president@acme.test"}])
    _sign(app, doc, doc.recipients[0])
    assert doc.recipients[0].stamp_key is None                                    # no access: no stamp

    r = c.post(f"/users/{pres.id}/stamp-access", data={"_csrf": _tok(c, "/users")}, follow_redirects=True)
    assert b"now adds the company stamp" in r.data and b"Stamp \xe2\x9c\x93" in c.get("/users").data
    doc2 = agreements.create(org, pdf=make_pdf(1), title="Letter", recipients=[{"name": "Koffi Agbeko",
                                                                                "email": "president@acme.test"}])
    _sign(app, doc2, doc2.recipients[0])
    db.session.refresh(doc2)
    text = "\n".join(pg.extract_text() or "" for pg in PdfReader(io.BytesIO(storage.load(doc2.signed_key))).pages)
    assert "Koffi Agbeko · President" in text

    # access list on the stamp page: untick everyone
    page = c.get("/settings/stamp").data
    assert b"Who adds the stamp" in page and b"president@acme.test" in page
    c.post("/settings/stamp", data={"_csrf": _tok(c, "/settings/stamp"), "action": "access",
                                    f"title_{pres.id}": "Chairman"})
    db.session.refresh(pres)
    assert pres.can_stamp is False and pres.job_title == "Chairman"


def test_no_company_stamp_means_no_stamp(app, api_client):
    c, admin, org = _org_admin(app, api_client)
    admin.can_stamp = True
    db.session.commit()
    doc = agreements.create(org, pdf=make_pdf(1), title="X", recipients=[{"name": admin.name, "email": admin.email}])
    _sign(app, doc, doc.recipients[0])
    assert doc.recipients[0].stamp_key is None
    # a sender can't manage the stamp
    s, _, _ = _org_admin(app, api_client, email="s@acme.test", role="sender")
    assert s.get("/settings/stamp").status_code in (302, 403)


def test_super_admin_picks_organisation(app, api_client):
    from .test_tenancy import login

    _, _, org = _org_admin(app, api_client)
    c = app.test_client()
    login(c, "admin@test.local", "password1234")
    page = c.get(f"/settings/stamp?org={org.id}").data
    assert b"Company stamp" in page and org.name.encode() in page and b'name="org"' in page
    assert c.get("/settings/stamp").status_code == 200
