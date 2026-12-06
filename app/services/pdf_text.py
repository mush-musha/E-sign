"""Text printed inside signed PDFs (signature page, certificate of completion, API signature
block), in the document's language. Kept separate from the web catalogue because these lines
are legal evidence: each one is written out in full rather than assembled by the page translator."""
from __future__ import annotations

from datetime import datetime, timezone

LANGS = ("en", "fr")

FR = {
    # headings
    "Signatures": "Signatures",
    "Signatures (continued)": "Signatures (suite)",
    "Certificate of completion": "Certificat d'achèvement",
    "Certificate of completion (continued)": "Certificat d'achèvement (suite)",
    "Document ID": "ID du document",
    "Recipients": "Destinataires",
    "Event history": "Historique des événements",
    "Scan to verify": "Scanner pour vérifier",
    "APPROVED": "APPROUVÉ",
    "Signed": "Signé le",
    "Approved": "Approuvé le",
    # summary
    "Document": "Document",
    "Organisation": "Organisation",
    "Sent by": "Envoyé par",
    "Created": "Créé le",
    "Completed": "Terminé le",
    "Routing": "Ordre de signature",
    "Original SHA-256": "SHA-256 de l'original",
    "Status": "Statut",
    "Signature level": "Niveau de signature",
    "Earlier signatures": "Signatures antérieures",
    "{n} digital signature(s) in the original, kept as images": "{n} signature(s) numérique(s) dans l'original, conservée(s) en image",
    "sequential": "séquentiel",
    "parallel": "parallèle",
    "Completed status": "Terminé",
    # recipients
    "signer": "signataire",
    "approver": "approbateur",
    "copy": "copie",
    "receives the completed document": "reçoit le document final",
    "signed": "a signé",
    "approved": "a approuvé",
    "declined": "a refusé",
    "delegated": "a délégué",
    "waiting": "en attente",
    "viewed": "a consulté",
    "copied": "copie envoyée",
    "Sent {when}": "Envoyé le {when}",
    "Viewed {when}": "Consulté le {when}",
    "Signed {when}": "Signé le {when}",
    "Approved {when}": "Approuvé le {when}",
    "Declined {when}": "Refusé le {when}",
    "Delegated {when}": "Délégué le {when}",
    " by typed signature": " par signature saisie",
    " by drawn signature": " par signature dessinée",
    " by uploaded signature": " par image de signature",
    "IP {ip}": "IP {ip}",
    "identity check: {how}": "vérification d'identité : {how}",
    "none": "aucune",
    "email otp": "code par e-mail",
    "sms otp": "code par SMS",
    "access code": "code d'accès",
    "Device: {ua}": "Appareil : {ua}",
    # footer
    "This page is part of the sealed document. The document is certified with the platform's":
        "Cette page fait partie du document scellé. Le document est certifié avec le certificat de",
    "signing certificate: any change after completion invalidates the signature.":
        "signature de la plateforme : toute modification après achèvement invalide la signature.",
    "Long-term validation: trusted timestamp, certificate chain and revocation data are embedded.":
        "Validation à long terme : horodatage de confiance, chaîne de certificats et données de révocation intégrés.",
    # API signature block
    "Digitally signed by": "Signé électroniquement par",
    "Date: {when}": "Date : {when}",
    "Reason: {reason}": "Motif : {reason}",
    "Location: {location}": "Lieu : {location}",
    "Ref: {ref}": "Réf. : {ref}",
    "Electronic signature": "Signature électronique",
    "Agreement completed": "Accord finalisé",
}

# Audit actions → sentence for the event history.
EVENTS = {
    "agreement.created": ("Document created", "Document créé"),
    "agreement.draft_created": ("Draft created", "Brouillon créé"),
    "agreement.scheduled_send": ("Sending scheduled", "Envoi programmé"),
    "agreement.sent": ("Sent to recipients", "Envoyé aux destinataires"),
    "agreement.viewed": ("Opened by a recipient", "Ouvert par un destinataire"),
    "recipient.viewed": ("Opened by a recipient", "Ouvert par un destinataire"),
    "agreement.otp_sent": ("Identity code sent", "Code d'identité envoyé"),
    "agreement.authenticated": ("Identity verified", "Identité vérifiée"),
    "agreement.signed": ("Signed", "Signé"),
    "recipient.signed": ("Signed", "Signé"),
    "agreement.approved": ("Approved", "Approuvé"),
    "agreement.declined": ("Declined", "Refusé"),
    "agreement.delegated": ("Delegated to another person", "Délégué à une autre personne"),
    "agreement.reminded": ("Reminder sent", "Relance envoyée"),
    "agreement.completed": ("All recipients finished – document sealed", "Tous les destinataires ont terminé – document scellé"),
    "agreement.expired": ("Expired", "Expiré"),
    "agreement.cancelled": ("Recalled by the sender", "Rappelé par l'expéditeur"),
    "agreement.sign_request_sms": ("Signing link sent by SMS", "Lien de signature envoyé par SMS"),
    "agreement.reminder_sms": ("Reminder sent by SMS", "Relance envoyée par SMS"),
    "agreement.completed_sms": ("Completion notice sent by SMS", "Avis d'achèvement envoyé par SMS"),
    "document.downloaded": ("Downloaded", "Téléchargé"),
    "document.signed": ("Sealed with the platform certificate", "Scellé avec le certificat de la plateforme"),
    "document.verify_page": ("Verification page opened", "Page de vérification consultée"),
    "document.verified": ("Verified", "Vérifié"),
    "agreement.existing_signatures_flattened": ("Earlier digital signatures in the original kept as images",
                                                "Signatures numériques antérieures de l'original conservées en image"),
    "document.drive_saved": ("Saved to Google Drive", "Enregistré dans Google Drive"),
}

MONTHS_FR = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]


def norm(lang: str | None) -> str:
    return lang if lang in LANGS else "en"


def t(text: str, lang: str | None, **values) -> str:
    """Translate a fixed string (with {placeholders}) for the PDF."""
    if norm(lang) == "fr":
        text = FR.get(text, text)
    return text.format(**values) if values else text


def fmt_dt(dt: datetime | None, lang: str | None = "en") -> str:
    if not dt:
        return "—"
    dt = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    if norm(lang) == "fr":
        return f"{dt.day:02d} {MONTHS_FR[dt.month - 1]} {dt.year} {dt:%H:%M:%S} UTC"
    return dt.strftime("%d %b %Y %H:%M:%S UTC")


def event(action: str, lang: str | None) -> str:
    if action in EVENTS:
        en, fr = EVENTS[action]
        return fr if norm(lang) == "fr" else en
    return action.split(".", 1)[-1].replace("_", " ").capitalize()


def document_language(doc) -> str:
    """Language of a document's signature page and certificate: the document's own setting,
    else the organisation's, else the platform default."""
    opts = doc.options or {}
    if opts.get("pdf_language") in LANGS:
        return opts["pdf_language"]
    if doc.client is not None and doc.client.language in LANGS:
        return doc.client.language
    try:
        from .. import platform_language

        return norm(platform_language())
    except Exception:  # noqa: BLE001
        return "en"
