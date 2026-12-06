"""Interface languages (English, French).

Pages and e-mails are written in English. When the reader's language is French, the rendered
HTML (and e-mail text) is translated with the catalogue in `fr.json`: text between tags and the
attributes people read (placeholder, title, aria-label, alt, data-confirm, data-hint). Strings that
contain numbers, names or dates are handled by the patterns below. User content (document titles,
names, messages) is never in the catalogue, so it is left as typed.

To add or correct a translation, edit `fr.json` (English → French).
"""
from __future__ import annotations

import html
import json
import re
from functools import lru_cache
from pathlib import Path

LANGUAGES = {"en": "English", "fr": "Français"}
DEFAULT = "en"

MONTHS = {"Jan": "janv.", "Feb": "févr.", "Mar": "mars", "Apr": "avr.", "May": "mai", "Jun": "juin", "Jul": "juil.",
          "Aug": "août", "Sep": "sept.", "Oct": "oct.", "Nov": "nov.", "Dec": "déc."}

# (regex on the whole English string, French replacement)
PATTERNS_FR = [
    (r"Sent for signature to (\d+) recipient\(s\)\.", r"Envoyé pour signature à \1 destinataire(s)."),
    (r"Scheduled: (\d+) recipient\(s\) will receive it on (.+) UTC\.", r"Programmé : \1 destinataire(s) le recevront le \2 UTC."),
    (r"Scheduled for (.+) UTC\.", r"Programmé pour le \1 UTC."),
    (r"Reminder sent to (\d+) recipient\(s\)\.", r"Relance envoyée à \1 destinataire(s)."),
    (r"Bulk send: (\d+) agreement\(s\) sent, (\d+) row\(s\) skipped\.", r"Envoi groupé : \1 contrat(s) envoyé(s), \2 ligne(s) ignorée(s)."),
    (r"(\d+) agreement\(s\) sent\.", r"\1 contrat(s) envoyé(s)."),
    (r"Moved (\d+) document\(s\)\.", r"\1 document(s) déplacé(s)."),
    (r"Re-deposit started for (\d+) document\(s\)\.", r"Nouveau dépôt lancé pour \1 document(s)."),
    (r"Folder “(.+)” created\.", r"Dossier « \1 » créé."),
    (r"API key “(.+)” revoked\.", r"Clé API « \1 » révoquée."),
    (r"Test e-mail sent to (.+)\. Check the inbox \(and spam folder\)\.", r"E-mail de test envoyé à \1. Vérifiez la boîte de réception (et les spams)."),
    (r"The test failed: (.+)", r"Le test a échoué : \1"),
    (r"Imported: (\d+) new, (\d+) updated, (\d+) skipped\.", r"Importé : \1 nouveau(x), \2 mis à jour, \3 ignoré(s)."),
    (r"(.+) (added|updated)\.", None),  # handled in code (contact saved)
    (r"We sent a 6-digit code by SMS to your mobile ending in (\d+)\.", r"Nous avons envoyé un code à 6 chiffres par SMS à votre mobile se terminant par \1."),
    (r"We sent a 6-digit code to (.+)\.", r"Nous avons envoyé un code à 6 chiffres à \1."),
    (r"A mobile number is needed for (.+) \(SMS / WhatsApp\)\.", r"Un numéro de mobile est nécessaire pour \1 (SMS / WhatsApp)."),
    (r"'(.+)' is not a valid phone number\.", r"« \1 » n'est pas un numéro de téléphone valide."),
    (r"Sent to (.+) \((.+)\)\.", r"Envoyé à \1 (\2)."),
    (r"Please complete: (.+)\.", r"Veuillez compléter : \1."),
    (r"Added ([\d,]+) signatures\.", r"\1 signatures ajoutées."),
    (r"User (.+) created\.", r"Utilisateur \1 créé."),
    (r"Template (.+) saved with (\d+) field\(s\)\.", r"Modèle \1 enregistré avec \2 champ(s)."),
    (r"Google Drive connected \((.+)\)\. Now choose a folder for signed copies\.", r"Google Drive connecté (\1). Choisissez maintenant un dossier pour les copies signées."),
    (r"(.+) has no signature field\. Add one in the Place fields step\.", r"\1 n'a pas de champ de signature. Ajoutez-en un à l'étape Placer les champs."),
    (r"(.+) has no signature field\.", r"\1 n'a pas de champ de signature."),
    (r"Enter a name and e-mail for (.+)\.", r"Saisissez un nom et un e-mail pour \1."),
    (r"Page (\d+) of (\d+)", r"Page \1 sur \2"),
    (r"(\d+) of (\d+) done", r"\1 sur \2 terminé(s)"),
    (r"(\d+) of (\d+) required fields?", r"\1 sur \2 champ(s) obligatoire(s)"),
    (r"(\d+) of (\d+) left", r"\1 restantes sur \2"),
    (r"(\d+) pages?", r"\1 page(s)"),
    (r"(\d+) fields?", r"\1 champ(s)"),
    (r"(\d+) recipients?", r"\1 destinataire(s)"),
    (r"(\d+) documents? sent in the last 7 days", r"\1 document(s) envoyé(s) au cours des 7 derniers jours"),
    (r"(\d+) failures? in a row", r"\1 échec(s) d'affilée"),
    (r"Hello, (.+)", r"Bonjour, \1"),
    (r"Hello (.+),", r"Bonjour \1,"),
    (r"Reminder: Sign: (.+)", r"Relance : Signer : \1"),
    (r"Reminder: Approve: (.+)", r"Relance : Approuver : \1"),
    (r"Please sign: (.+)", r"Veuillez signer : \1"),
    (r"Please review and approve: (.+)", r"Veuillez vérifier et approuver : \1"),
    (r"(.+) from (.+) has sent you", r"\1 de \2 vous a envoyé"),
    (r"to sign before (.+)\.", r"à signer avant le \1."),
    (r"to approve before (.+)\.", r"à approuver avant le \1."),
    (r"to sign\.", r"à signer."),
    (r"to approve\.", r"à approuver."),
    (r'(.+) from (.+) has sent you "(.+)" to sign before (.+)\.', r"\1 de \2 vous a envoyé « \3 » à signer avant le \4."),
    (r'(.+) from (.+) has sent you "(.+)" to approve before (.+)\.', r"\1 de \2 vous a envoyé « \3 » à approuver avant le \4."),
    (r'(.+) from (.+) has sent you "(.+)" to sign\.', r"\1 de \2 vous a envoyé « \3 » à signer."),
    (r'(.+) from (.+) has sent you "(.+)" to approve\.', r"\1 de \2 vous a envoyé « \3 » à approuver."),
    (r"Message: (.+)", r"Message : \1"),
    (r"Open: (.+)", r"Ouvrir : \1"),
    (r'(.+) \((.+)\) signed "(.+)"\. Still waiting for (\d+) recipients?\.', r"\1 (\2) a signé « \3 ». Encore \4 destinataire(s) en attente."),
    (r'(.+) \((.+)\) approved "(.+)"\. Still waiting for (\d+) recipients?\.', r"\1 (\2) a approuvé « \3 ». Encore \4 destinataire(s) en attente."),
    (r"Sign: (.+)", r"Signer : \1"),
    (r"Approve: (.+)", r"Approuver : \1"),
    (r"Reminder: (Sign|Approve): (.+)", None),
    (r"Completed: (.+)", r"Finalisé : \1"),
    (r"Declined: (.+)", r"Refusé : \1"),
    (r"Expired: (.+)", r"Expiré : \1"),
    (r"Recalled: (.+)", r"Rappelé : \1"),
    (r"Viewed: (.+)", r"Consulté : \1"),
    (r"Signed: (.+)", r"Signé : \1"),
    (r"Approved: (.+)", r"Approuvé : \1"),
    (r"Could not complete: (.+)", r"Finalisation impossible : \1"),
    (r"Your code for (.+)", r"Votre code pour \1"),
    (r"New organisation: (.+)", r"Nouvelle organisation : \1"),
    (r"Welcome to (.+), (.+)!", r"Bienvenue sur \1, \2 !"),
    (r"(.+) opened your document", r"\1 a ouvert votre document"),
    (r"(.+) signed your document", r"\1 a signé votre document"),
    (r"(.+) approved your document", r"\1 a approuvé votre document"),
    (r"(.+) declined to sign", r"\1 a refusé de signer"),
    (r'(.+) \((.+)\) opened "(.+)"\.', r"\1 (\2) a ouvert « \3 »."),
    (r'(.+) \((.+)\) (signed|approved) "(.+)"\. Still waiting for (\d+) recipients?\.', None),
    (r'"(.+)" is complete\. Download your copy, sealed by (.+)\.', r"« \1 » est finalisé. Téléchargez votre copie, scellée par \2."),
    (r'Everyone signed "(.+)"\.', r"Tout le monde a signé « \1 »."),
    (r'(.+) recalled "(.+)"\. You do not need to do anything\.', r"\1 a rappelé « \2 ». Vous n'avez rien à faire."),
    (r'"(.+)" expired before everyone signed\.', r"« \1 » a expiré avant que tout le monde ait signé."),
    (r'"(.+)" was declined by (.+)\.(.*)', r"« \1 » a été refusé par \2.\3"),
    (r"(.+) has sent you a document to sign\.", r"\1 vous a envoyé un document à signer."),
    (r"Use this code to open (.+)\.", r"Utilisez ce code pour ouvrir \1."),
    (r"It expires in (\d+) minutes\. Never share it\.", r"Il expire dans \1 minutes. Ne le communiquez jamais."),
    (r"Last test (.+): OK", r"Dernier test \1 : OK"),
    (r"Last test (.+): (.+)", r"Dernier test \1 : \2"),
    (r"Expires (.+)", r"Expire le \1"),
    (r"Off for: (.+)", r"Désactivée pour : \1"),
    (r"Expires in (-?\d+) days", r"Expire dans \1 jours"),
    (r"Development certificate – not trusted outside this platform\. Expires in (-?\d+) days",
     r"Certificat de développement – non reconnu hors de cette plateforme. Expire dans \1 jours"),
    (r"Last run (.+) ago", r"Dernière exécution il y a \1"),
    (r"Last backup (.+) ago · (\d+) files · (.+) MB", r"Dernière sauvegarde il y a \1 · \2 fichiers · \3 Mo"),
    (r"(.+) GB free \((\d+) %\)", r"\1 Go libres (\2 %)"),
    (r"(\d+) open", r"\1 ouverte(s)"),
    (r"Still the initial password: (.+)", r"Toujours le mot de passe initial : \1"),
    (r"(Development certificate – not trusted outside this platform\. )?Expires in (-?\d+) days", None),
    (r"(\d+) documents? sent in the last 7 days at (.+)", r"\1 document(s) envoyé(s) au cours des 7 derniers jours chez \2"),
    (r"Connect (.+) to the tools it already uses", r"Connectez \1 aux outils qu'elle utilise déjà"),
    (r"Connect (.+)'s own systems \(CRM, ERP, HR, core banking…\) to CATICS-SIGN", r"Connectez les systèmes de \1 (CRM, ERP, RH, core banking…) à CATICS-SIGN"),
    (r"How (.+) appears to the people who sign", r"Comment \1 apparaît aux signataires"),
    (r"How (.+) sends e-mails: sender, notifications and mail server", r"Comment \1 envoie ses e-mails : expéditeur, notifications et serveur"),
    (r"(.+) – settings", r"\1 – paramètres"),
    (r"(.+) asks you to review and sign", r"\1 vous demande de lire et signer"),
    (r"(.+) asks you to", r"\1 vous demande de"),
    (r"this document before (.+)\.", r"ce document avant le \1."),
    (r"Search your Drive \((.+)\)", r"Rechercher dans votre Drive (\1)"),
    (r"of ([\d  ]+) purchased", r"sur \1 achetées"),
    (r"([\d.]+)% of volume", r"\1 % du volume"),
    (r"by (.+)", r"par \1"),
    (r"Step (\d+) of (\d+)", r"Étape \1 sur \2"),
    # bulk send, personal data, monitoring, timestamps
    (r"(\d+) ready to send", r"\1 prêt(s) à envoyer"),
    (r"(\d+) row\(s\) to fix will be skipped", r"\1 ligne(s) à corriger seront ignorées"),
    (r"Send (\d+) document\(s\)", r"Envoyer \1 document(s)"),
    (r"Send (\d+) document\(s\) now\?", r"Envoyer \1 document(s) maintenant ?"),
    (r"Sending (\d+) document\(s\)…", r"Envoi de \1 document(s)…"),
    (r"(\d+) row\(s\) ready, (\d+) to fix\.", r"\1 ligne(s) prête(s), \2 à corriger."),
    (r"Retrying (\d+) row\(s\)…", r"Nouvel essai pour \1 ligne(s)…"),
    (r"Reminder sent for (\d+) document\(s\)\.", r"Relance envoyée pour \1 document(s)."),
    (r"Sending stopped\. (\d+) unsigned document\(s\) recalled\.", r"Envoi arrêté. \1 document(s) non signé(s) rappelé(s)."),
    (r"Remind the (\d+) who haven't signed", r"Relancer les \1 personnes qui n'ont pas signé"),
    (r"Retry the (\d+) failed row\(s\)", r"Réessayer les \1 ligne(s) en échec"),
    (r"› (.+) · (\d+) row\(s\)", r"› \1 · \2 ligne(s)"),
    (r"› (.+) · (\d+) row\(s\) · template (.+)", r"› \1 · \2 ligne(s) · modèle \3"),
    (r"'(.+)' is not an e-mail address", r"« \1 » n'est pas une adresse e-mail"),
    (r"'(.+)' is not a phone number", r"« \1 » n'est pas un numéro de téléphone"),
    (r"same e-mail as row (\d+)", r"même e-mail que la ligne \1"),
    (r"(.+): name is empty", r"\1 : le nom est vide"),
    (r"(.+): e-mail is empty", r"\1 : l'e-mail est vide"),
    (r"Choose a column for: (.+)", r"Choisissez une colonne pour : \1"),
    (r"At most (\d+) rows per bulk send \(this file has (\d+)\)\.", r"Au plus \1 lignes par envoi groupé (ce fichier en contient \2)."),
    (r"(\d+) in progress", r"\1 en cours"),
    (r"(\d+) document\(s\) to renew within a year", r"\1 document(s) à renouveler dans l'année"),
    (r"([\d,]+) within (\d+) days", r"\1 dans les \2 jours"),
    (r"(\d+) organisation\(s\) hold data about you\. Download everything in one file, or ask them to erase it\.",
     r"\1 organisation(s) détiennent des données vous concernant. Téléchargez tout en un fichier ou demandez leur effacement."),
    (r"Each organisation decides; it has (\d+) days to act", r"Chaque organisation décide ; elle a \1 jours pour agir"),
    (r"By (\d{1,2} \w{3}\.? \d{4})", r"Avant le \1"),
    (r"Separate with commas\. Empty: all super admins \((.+)\)\.", r"Séparez par des virgules. Vide : tous les super administrateurs (\1)."),
    (r"Last test (.+): answered (.+)", r"Dernier test \1 : réponse \2"),
    (r"Last test (.+): (.+)", r"Dernier test \1 : \2"),
    (r"Erased: (\d+) recipient entr\(ies\), (\d+) contact\(s\), (\d+) e-mail\(s\)(.*)\.", r"Effacé : \1 entrée(s) destinataire, \2 contact(s), \3 e-mail(s)\4."),
    (r"Checks done: (\d+) new alert\(s\)\.", r"Vérifications terminées : \1 nouvelle(s) alerte(s)."),
    (r"Test alert sent to: (.+)", r"Alerte de test envoyée à : \1"),
    (r"The timestamp authority answered: (.+)", r"Le service d'horodatage a répondu : \1"),
    (r"Not an e-mail address: (.+)", r"Adresse e-mail invalide : \1"),
    (r"Not a phone number: (.+)", r"Numéro de téléphone invalide : \1"),
    (r"Finished (\d{1,2} \w{3}\.? \d{4}.*)", r"Terminé le \1"),
    (r"Started (\d{1,2} \w{3}\.? \d{4}.*)", r"Commencé le \1"),
    (r"Raised (.+) UTC\.", r"Déclenchée le \1 UTC."),
    (r"(\d+) failed", r"\1 en échec"),
    (r"Within (\d+) days", r"Sous \1 jours"),
    (r"This PDF already carries (\d+) digital signature\(s\)\. They will be kept as images on the pages and the platform's seal will replace them; the original file stays downloadable unchanged\.",
     r"Ce PDF porte déjà \1 signature(s) numérique(s). Elles seront conservées en image sur les pages et le sceau de la plateforme les remplacera ; le fichier original reste téléchargeable tel quel."),
    (r"Sealing failed again: (.*)", r"Le scellement a de nouveau échoué : \1"),
    (r"(?:Retry settings saved\. )?Immediate retries after (.+); then every (\d+ (?:s|min|h)), up to (\d+) attempts within (\d+ (?:s|min|h)) \(SMS: (\d+ (?:s|min|h))\)\.(.*)",
     r"Nouvelles tentatives immédiates après \1 ; puis toutes les \2, jusqu'à \3 tentatives en \4 (SMS : \5).\6"),
    (r"(\d+) attempts", r"\1 tentatives"),
    (r"Thank you for registering (.+)\. After review, the registration was not approved, so the account cannot be used to send documents\.",
     r"Merci d'avoir inscrit \1. Après examen, l'inscription n'a pas été approuvée : le compte ne peut pas être utilisé pour envoyer des documents."),
    (r"If you think this is a mistake or can provide the missing information, contact us at (.+)\.",
     r"Si vous pensez qu'il s'agit d'une erreur ou pouvez fournir les informations manquantes, contactez-nous à \1."),
    (r"(.+) rejected\. Notified: (.+)\.", r"\1 refusée. Prévenu(s) : \2."),
    (r"E-mail (\S+@\S+)", r"Envoyer un e-mail à \1"),
    (r"Reject (.+)\? They will be told by e-mail\. To give a reason, open the organisation\.",
     r"Refuser \1 ? Ils seront prévenus par e-mail. Pour indiquer un motif, ouvrez l'organisation."),
    (r"Account deletion requested by (.+) \((.+?)\)\. It will be carried out on (.+) unless an administrator puts it on hold\.",
     r"Suppression de compte demandée par \1 (\2). Elle sera effectuée le \3, sauf si un administrateur la suspend."),
    (r"Personal data erasure requested by (.+) for (.+)\. It will be carried out on (.+) unless an administrator puts it on hold\.",
     r"Effacement de données personnelles demandé par \1 pour \2. Il sera effectué le \3, sauf si un administrateur le suspend."),
    (r"(\d+) template\(s\)\.", r"\1 modèle(s)."),
    (r"“(.+)” copied to your templates\. Change its roles and fields as you need\.", r"« \1 » a été copié dans vos modèles. Modifiez ses rôles et champs selon vos besoins."),
    (r"Demo data removed: (.+)", r"Données de démonstration supprimées : \1"),
    (r"(\d+) demo document\(s\), (\d+) demo user\(s\)(?: in (.+))?\.", r"\1 document(s) et \2 utilisateur(s) de démonstration\3."),
    (r"(\d+) document\(s\) you created in these organisations are kept, together with their organisation\.",
     r"\1 document(s) que vous avez créé(s) dans ces organisations sont conservés, avec leur organisation."),
    (r"(.+) is the main organisation: it cannot be suspended or rejected\.", r"\1 est l'organisation principale : elle ne peut être ni suspendue ni refusée."),
    (r"(.+) was deleted with (\d+) document\(s\) and (\d+) user\(s\)\.", r"\1 a été supprimée avec \2 document(s) et \3 utilisateur(s)."),
    (r"Type the organisation code (.+) to confirm\.", r"Saisissez le code de l'organisation \1 pour confirmer."),
    (r"(.+) is the main organisation: it cannot be deleted\.", r"\1 est l'organisation principale : elle ne peut pas être supprimée."),
    (r"Delete (.+) and everything in it\? This cannot be undone\.", r"Supprimer \1 et tout son contenu ? C'est irréversible."),
    (r"For (\S+@\S+)\. At least (\d+) characters\.", r"Pour \1. Au moins \2 caractères."),
    (r"Choose a password of at least (\d+) characters\.", r"Choisissez un mot de passe d'au moins \1 caractères."),
    (r"The link works once and expires in (\d+) hour\. If you did not ask for it, ignore this e-mail: your password stays the same\.",
     r"Le lien ne fonctionne qu'une fois et expire dans \1 heure. Si vous n'êtes pas à l'origine de la demande, ignorez cet e-mail : votre mot de passe reste inchangé."),
    (r"Bulk send finished: (.+)", r"Envoi groupé terminé : \1"),
    (r"E-mail not delivered: (.+)", r"E-mail non remis : \1"),
    (r"“(.+)”: (\d+) document\(s\) sent, (\d+) could not be sent\.", r"« \1 » : \2 document(s) envoyé(s), \3 n'ont pas pu être envoyés."),
    (r"“(.+)”: (\d+) document\(s\) sent\.", r"« \1 » : \2 document(s) envoyé(s)."),
    (r"The message to (.+) about “(.+)” was rejected by their mail server\.", r"Le message à \1 concernant « \2 » a été rejeté par son serveur de messagerie."),
    (r"(.+) asked (.+) to erase their personal data\.", r"\1 a demandé à \2 d'effacer ses données personnelles."),
    (r"It will be erased automatically on (.+) unless you put the request on hold \(for example, because a signed contract must be kept by law\) or reject it\.",
     r"Elles seront effacées automatiquement le \1, sauf si vous suspendez la demande (par exemple parce qu'un contrat signé doit être conservé par la loi) ou la refusez."),
    (r"(.+) received your request to erase your personal data\.", r"\1 a reçu votre demande d'effacement de vos données personnelles."),
    (r"Unless they have to keep it by law, it will be erased by (.+)\. We will e-mail you when it is done\.",
     r"Sauf obligation légale de conservation, elles seront effacées avant le \1. Nous vous enverrons un e-mail une fois que c'est fait."),
    (r"(.+) erased your personal data on (.+)\.", r"\1 a effacé vos données personnelles le \2."),
    (r"(.+) cannot erase your personal data yet\.", r"\1 ne peut pas encore effacer vos données personnelles."),
    (r"(.+) declined your request to erase your personal data\.", r"\1 a refusé votre demande d'effacement de vos données personnelles."),
    (r"Reason: (.+)", r"Motif : \1"),
    (r"Questions: (.+)", r"Questions : \1"),
]
_COMPILED = [(re.compile(rf"^{p}$", re.S), r) for p, r in PATTERNS_FR if r is not None]
_DATE = re.compile(r"\b(\d{1,2}) (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\b")
_AT = re.compile(r"(\d{4}),? at (\d{1,2}:\d{2})")
_TOKENS = re.compile(r"(<script\b.*?</script>|<style\b.*?</style>|<pre\b.*?</pre>|<textarea\b.*?</textarea>"
                     r"|<code\b.*?</code>|<!--.*?-->|<[^>]+>)", re.S | re.I)
_ATTR = re.compile(r'(\s(?:placeholder|title|aria-label|alt|data-confirm|data-confirm-click|data-hint)=")([^"]*)(")', re.I)
_WS = re.compile(r"\s+")


@lru_cache(maxsize=4)
def catalogue(lang: str) -> dict:
    path = Path(__file__).with_name(f"{lang}.json")
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _dates(s: str) -> str:
    s = _AT.sub(r"\1 à \2", s)
    return _DATE.sub(lambda m: f"{m.group(1)} {MONTHS[m.group(2)]}", s)


def translate(text: str, lang: str) -> str:
    """Translate one plain-text string (no HTML)."""
    if lang == "en" or not text:
        return text
    m = re.match(r"^(\s*)(.*?)(\s*)$", text, re.S)
    lead, core, trail = m.groups()
    if not core:
        return text
    out = _translate_core(_WS.sub(" ", core), lang)
    return f"{lead}{out}{trail}" if out is not None else text


def _translate_core(core: str, lang: str) -> str | None:
    cat = catalogue(lang)
    if core in cat:
        return cat[core]
    for rx, rep in _COMPILED:
        m = rx.match(core)
        if m:
            out = m.expand(rep)
            # translate inner pieces that are themselves catalogue entries (e.g. names of statuses)
            return _dates(out)
    for sep in (" · ", "; "):
        if sep in core:
            parts = core.split(sep)
            done = [(_translate_core(p, lang) or p) for p in parts]
            if done != parts:
                return sep.join(done)
    replaced = _phrases(lang).sub(lambda m: cat[m.group(0)], core)
    replaced = _dates(replaced)
    return replaced if replaced != core else None


@lru_cache(maxsize=4)
def _phrases(lang: str) -> re.Pattern:
    """Longer catalogue phrases found inside a sentence that also holds names or numbers."""
    keys = sorted((k for k in catalogue(lang) if len(k) >= 9 and " " in k.strip()), key=len, reverse=True)
    return re.compile("|".join(rf"(?<![\w]){re.escape(k)}(?![\w])" for k in keys) or r"(?!x)x")


def translate_html(markup: str, lang: str) -> str:
    """Translate the readable text of an HTML page or fragment."""
    if lang == "en" or not markup:
        return markup
    out = []

    def _attr(m: re.Match) -> str:
        raw = html.unescape(m.group(2))
        tr = translate(raw, lang)
        return m.group(1) + (html.escape(tr, quote=True) if tr != raw else m.group(2)) + m.group(3)

    for i, part in enumerate(_TOKENS.split(markup)):
        if not part:
            continue
        if i % 2 == 1:  # a tag (or a skipped block)
            low = part[:10].lower()
            if low.startswith(("<script", "<style", "<pre", "<code", "<!--")):
                out.append(part)
                continue
            if low.startswith("<textarea"):  # translate the opening tag's attributes only
                end = part.index(">") + 1
                out.append(_ATTR.sub(_attr, part[:end]) + part[end:])
                continue
            if low.startswith("<html"):
                part = re.sub(r'lang="[a-z-]+"', f'lang="{lang}"', part)
            out.append(_ATTR.sub(_attr, part) if "=" in part else part)
            continue
        raw = html.unescape(part)
        if not raw.strip():
            out.append(part)
            continue
        tr = translate(raw, lang)
        out.append(part if tr == raw else html.escape(tr, quote=False))
    return "".join(out)


def translate_text_email(text: str, lang: str) -> str:
    if lang == "en":
        return text
    return "\n".join(translate(line, lang) for line in text.split("\n"))


def js_strings(lang: str) -> dict:
    """Strings the browser scripts need (passed in a data attribute)."""
    keys = ["Copied", "Copy", "Loading…", "No PDF found.", "Could not reach Google Drive.",
            "Choose a PDF from Google Drive first.", "Schedule sending", "Send for signature", "On", "Off",
            "Add a recipient first.", "All changes saved", "Saving…", "Unsaved changes", "Could not save",
            "No signature field yet for:", "field", "fields", "Page", "of", "Recipient", "required field",
            "required fields", "Type your full name.", "Please draw your signature first.",
            "Choose an image of your signature.", "Type your initials.", "Please draw your initials first.",
            "Signing…", "Finish", "Show password", "Hide password"]
    cat = catalogue(lang)
    return {k: cat[k] for k in keys if k in cat}


def pick(accept_language: str | None) -> str | None:
    """Best supported language from an Accept-Language header."""
    for part in (accept_language or "").split(","):
        code = part.split(";")[0].strip().lower()[:2]
        if code in LANGUAGES:
            return code
    return None
