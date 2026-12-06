"""French interface: language choice, translated pages and e-mails, signer language."""
from app import i18n
from app.extensions import db
from app.models import Client, EmailMessage, Setting, User
from app.services import agreements

from .conftest import make_pdf
from .test_features_v3 import _org_admin, _tok
from .test_tenancy import login


def test_translator_basics():
    assert i18n.translate("Send for signatures", "fr") == "Envoyer pour signature"
    assert i18n.translate("Sent for signature to 3 recipient(s).", "fr") == "Envoyé pour signature à 3 destinataire(s)."
    assert i18n.translate("02 Dec 2026", "fr") == "02 déc. 2026"
    assert i18n.translate("Awa Koné", "fr") == "Awa Koné"  # names are left alone
    html = '<p title="Copy link">Documents &amp; <b>Awa</b></p><textarea placeholder="Search">Send</textarea><script>"Sign"</script>'
    out = i18n.translate_html(html, "fr")
    assert 'title="Copier le lien"' in out and 'placeholder="Rechercher"' in out
    assert ">Send</textarea>" in out and '"Sign"' in out  # typed content and scripts untouched
    assert i18n.pick("fr-FR,fr;q=0.9,en;q=0.8") == "fr" and i18n.pick("de-DE") is None


def test_console_in_french_by_browser_and_choice(app, api_client):
    c, user, org = _org_admin(app, api_client)
    page = c.get("/home", headers={"Accept-Language": "fr-FR,fr;q=0.9"}).get_data(as_text=True)
    assert "Envoyer pour signature" in page and 'lang="fr"' in page
    # An explicit choice wins over the browser and is saved on the user.
    c.get("/lang/en?next=/home")
    assert "Send for signatures" in c.get("/home", headers={"Accept-Language": "fr"}).get_data(as_text=True)
    assert db.session.get(User, user.id).language == "en"
    c.get("/lang/fr")
    assert db.session.get(User, user.id).language == "fr"
    fresh = app.test_client()
    login(fresh, user.email, "password1234")
    assert "Paramètres" in fresh.get("/home").get_data(as_text=True)
    js = fresh.get("/documents").get_data(as_text=True)
    assert "data-i18n=" in js and "Enregistrement…" in js.replace("\\u2026", "…")


def test_signer_and_emails_in_french(app, api_client):
    c, user, org = _org_admin(app, api_client)
    c.post("/settings/email", data={"_csrf": _tok(c, "/settings/email"), "action": "sender", "language": "fr",
                                    "sender_on_sign": "on", "completed_copy": "on"})
    assert db.session.get(Client, org.id).language == "fr"
    org = db.session.get(Client, org.id)
    doc = agreements.create(org, pdf=make_pdf(1), title="Bail", sender=user,
                            recipients=[{"name": "Awa", "email": "awa@example.com"}])
    mail = db.session.query(EmailMessage).filter_by(document_id=doc.id, kind="sign_request").one()
    assert mail.subject == "Signer : Bail"
    assert "Bonjour Awa," in mail.body_html and "Vérifier et signer" in mail.body_html
    assert "Bonjour Awa," in mail.body_text
    r = doc.recipients[0]
    page = app.test_client().get(f"/s/{r.token}").get_data(as_text=True)
    assert "Signer le document" in page or "Adopter" in page or "Votre signature" in page
    # The signer switches to English: remembered for this recipient.
    pub = app.test_client()
    pub.get(f"/lang/en?r={r.token}&next=/s/{r.token}")
    db.session.refresh(r)
    assert r.language == "en"
    assert "Your signature" in pub.get(f"/s/{r.token}").get_data(as_text=True)


def test_platform_default_language(app):
    su = app.test_client()
    login(su, "admin@test.local", "password1234")
    su.post("/platform/settings", data={"_csrf": _tok(su, "/platform/settings"), "registration_mode": "approval",
                                        "default_language": "fr"})
    assert Setting.get("default_language") == "fr"
    assert "Se connecter" in app.test_client().get("/login").get_data(as_text=True)
    assert "Sign in" in app.test_client().get("/login", headers={"Accept-Language": "en-US"}).get_data(as_text=True)
