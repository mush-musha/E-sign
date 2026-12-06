"""Updating logos: platform logo, icon and name (super admin) and organisation logos."""
import io

from PIL import Image

from app.extensions import db
from app.models import Client, Setting

from .test_features_v3 import _org_admin, _png, _tok
from .test_tenancy import login


def _img(w, h, color=(200, 30, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def test_platform_logo_icon_and_name(app):
    su = app.test_client()
    login(su, "admin@test.local", "password1234")
    assert su.get("/favicon.ico").status_code == 302  # default icon
    r = su.post("/platform/branding", data={"_csrf": _tok(su, "/platform/branding"), "name": "Togo eSign",
                                            "tagline": "Signatures for Togo",
                                            "logo": (io.BytesIO(_img(1200, 300)), "logo.png"),
                                            "icon": (io.BytesIO(_img(300, 200)), "icon.png")},
                content_type="multipart/form-data")
    assert r.status_code == 302
    logo = su.get("/brand/platform/logo.png")
    assert logo.mimetype == "image/png" and Image.open(io.BytesIO(logo.data)).size[0] <= 600
    icon = Image.open(io.BytesIO(app.test_client().get("/favicon.ico").data))
    assert icon.size == (256, 256)
    page = app.test_client().get("/login")
    assert b"Togo eSign" in page.data and b"/brand/platform/logo.png" in page.data
    home = su.get("/home")
    assert b"<title>Home \xc2\xb7 Togo eSign</title>" in home.data
    # Replacing gives a new version; the browser revalidates with the ETag.
    etag = su.get("/brand/platform/logo.png").headers["ETag"]
    su.post("/platform/branding", data={"_csrf": _tok(su, "/platform/branding"), "name": "Togo eSign",
                                        "logo": (io.BytesIO(_img(800, 200, (0, 0, 200))), "l2.png")},
            content_type="multipart/form-data")
    assert su.get("/brand/platform/logo.png").headers["ETag"] != etag
    assert su.get("/brand/platform/logo.png", headers={"If-None-Match": su.get("/brand/platform/logo.png").headers["ETag"]}).status_code == 304
    # Remove the logo: the name shows again.
    su.post("/platform/branding", data={"_csrf": _tok(su, "/platform/branding"), "name": "Togo eSign",
                                        "remove_logo": "on"})
    assert su.get("/brand/platform/logo.png").status_code == 404
    assert b"/brand/platform/logo.png" not in app.test_client().get("/login").data
    r = su.post("/platform/branding", data={"_csrf": _tok(su, "/platform/branding"), "name": "X",
                                            "logo": (io.BytesIO(b"not an image"), "x.png")},
                content_type="multipart/form-data", follow_redirects=True)
    assert b"Upload a PNG or JPEG image" in r.data


def test_org_admin_replaces_and_removes_logo(app, api_client):
    c, user, org = _org_admin(app, api_client)
    assert b"Upload logo" in c.get("/settings/branding").data
    c.post("/settings/branding", data={"_csrf": _tok(c, "/settings/branding"), "action": "brand", "brand_color": "#0d9488",
                                       "logo": (io.BytesIO(_png()), "a.png")}, content_type="multipart/form-data")
    first = db.session.get(Client, org.id).logo_key
    assert first and b"Replace logo" in c.get("/settings/branding").data
    assert b"/brand/%d/logo.png" % org.id in c.get("/home").data  # shown in the menu
    c.post("/settings/branding", data={"_csrf": _tok(c, "/settings/branding"), "action": "brand", "brand_color": "#0d9488",
                                       "logo": (io.BytesIO(_img(400, 120)), "b.png"), "remove_logo": "on"},
           content_type="multipart/form-data")
    second = db.session.get(Client, org.id).logo_key
    assert second and second != first  # a new upload wins over "remove"
    c.post("/settings/branding", data={"_csrf": _tok(c, "/settings/branding"), "action": "brand", "brand_color": "#0d9488",
                                       "remove_logo": "on"})
    assert db.session.get(Client, org.id).logo_key is None
    assert Setting.get("platform_logo_key") is None


def _wide_logo() -> bytes:
    """Transparent wordmark: a purple square symbol on the left, then a long dark bar (the name)."""
    img = Image.new("RGBA", (640, 160), (0, 0, 0, 0))
    from PIL import ImageDraw

    d = ImageDraw.Draw(img)
    d.rectangle((20, 20, 140, 140), fill=(124, 58, 237, 255))
    d.rectangle((170, 60, 620, 100), fill=(30, 27, 75, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_favicon_follows_the_logo(app):
    su = app.test_client()
    login(su, "admin@test.local", "password1234")
    su.post("/platform/branding", data={"_csrf": _tok(su, "/platform/branding"), "name": "Togo eSign",
                                        "logo": (io.BytesIO(_wide_logo()), "logo.png")},
            content_type="multipart/form-data")
    fav = app.test_client().get("/favicon.ico")
    assert fav.mimetype == "image/png"
    icon = Image.open(io.BytesIO(fav.data)).convert("RGBA")
    assert icon.size == (256, 256)
    r, g, b, a = icon.getpixel((128, 128))
    assert (r, g, b) == (124, 58, 237) and a == 255  # the symbol, not the name bar
    page = app.test_client().get("/login").data
    assert b'rel="icon" type="image/png"' in page and b"apple-touch-icon" in page

    # a new logo gives a new favicon
    other = io.BytesIO()
    Image.new("RGB", (300, 300), (0, 128, 0)).save(other, format="PNG")
    etag = app.test_client().get("/favicon.ico").headers["ETag"]
    su.post("/platform/branding", data={"_csrf": _tok(su, "/platform/branding"), "name": "Togo eSign",
                                        "logo": (io.BytesIO(other.getvalue()), "l.png")},
            content_type="multipart/form-data")
    fav2 = app.test_client().get("/favicon.ico")
    assert fav2.headers["ETag"] != etag
    assert Image.open(io.BytesIO(fav2.data)).convert("RGB").getpixel((128, 128)) == (0, 128, 0)

    # an uploaded icon wins over the logo
    su.post("/platform/branding", data={"_csrf": _tok(su, "/platform/branding"), "name": "Togo eSign",
                                        "icon": (io.BytesIO(_img(100, 100, (200, 0, 0))), "i.png")},
            content_type="multipart/form-data")
    assert Image.open(io.BytesIO(app.test_client().get("/favicon.ico").data)).convert("RGB").getpixel((128, 128)) == (200, 0, 0)


def test_verify_pages_show_current_logos(app, api_client):
    from app.extensions import db
    from app.models import Client, Document

    from .conftest import b64, sign_payload

    su = app.test_client()
    login(su, "admin@test.local", "password1234")
    # no platform logo yet: default mark
    page = app.test_client().get("/verify").data
    assert b"brand-mark" in page and b"public-platform-logo" not in page
    su.post("/platform/branding", data={"_csrf": _tok(su, "/platform/branding"), "name": "Togo eSign",
                                        "logo": (io.BytesIO(_img(400, 120, (20, 60, 200))), "logo.png")},
            content_type="multipart/form-data")
    page = app.test_client().get("/verify").data
    assert b"public-platform-logo" in page and b"/brand/platform/logo.png" in page

    # a document's own verification page shows its organisation's current logo
    _, h = api_client
    r = app.test_client().post("/api/v1/documents/sign", json=sign_payload(), headers={**h, "Idempotency-Key": "vl1"})
    doc = db.session.query(Document).filter_by(public_id=r.json["data"]["documentId"]).one()
    org = db.session.get(Client, doc.client_id)
    org.logo_key = __import__("app.storage", fromlist=["save"]).save(_img(300, 100, (200, 0, 0)), "branding")
    db.session.commit()
    vpage = app.test_client().get(f"/v/{doc.verify_token}").data.decode()
    assert f"/brand/{org.id}/logo.png?v={org.logo_key[-12:]}" in vpage and "public-platform-logo" not in vpage
    # uploading that signed PDF on /verify also shows the organisation's logo
    from app import storage

    pub = app.test_client()
    up = pub.post("/verify", data={"_csrf": _tok(pub, "/verify"), "pdf": (io.BytesIO(storage.load(doc.signed_key)), "s.pdf")},
                  content_type="multipart/form-data").data.decode()
    assert f"/brand/{org.id}/logo.png" in up
