"""Management commands: `flask --app wsgi <command>`."""
from __future__ import annotations

import io
import os
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

import click
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from flask import Flask, current_app

from . import audit
from .extensions import db
from .models import Alert, Client, DepositTarget, Document, DocumentStatus, Role, Template, User, utcnow
from .security import hash_secret, new_secret


def register_cli(app: Flask) -> None:
    @app.cli.command("init-db")
    def init_db():
        """Create or upgrade tables and the first super admin."""
        from .schema import upgrade

        added = upgrade()
        if added:
            click.echo(f"Schema upgraded: {', '.join(added)}")
        email = current_app.config["ADMIN_EMAIL"]
        # Only when there is no super admin yet: the admin may later change this e-mail in My account,
        # and a restart must not bring the default account back.
        if not db.session.query(User).filter_by(role=Role.SUPERADMIN).first() and \
                not db.session.query(User).filter_by(email=email).first():
            user = User(email=email, name="Platform administrator", role=Role.SUPERADMIN)
            user.set_password(current_app.config["ADMIN_PASSWORD"])
            db.session.add(user)
            audit.record("user.created", object_type="user", object_id=email, actor_type="system")
            db.session.commit()
            click.echo(f"Created admin {email}")
        main = ensure_main_org()
        if main is not None:
            click.echo(f"Main organisation: {main.name}")
        from .services import template_library

        added_tpl = template_library.install()
        if added_tpl:
            click.echo(f"Template library: {added_tpl} templates installed or updated.")
        click.echo("Database ready.")

    @app.cli.command("pki-dev")
    @click.option("--force", is_flag=True, help="Overwrite an existing key store.")
    @click.option("--org", default="CATICS Demo Organisation")
    def pki_dev(force: bool, org: str):
        """Generate a development CA and signing certificate (PKCS#12). NOT for production."""
        path = Path(current_app.config["SIGNING_P12_PATH"])
        if path.exists() and not force:
            click.echo(f"Key store already exists at {path}")
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        p12, ca_pem = generate_dev_pki(current_app.config["SIGNING_P12_PASSWORD"].encode(), org)
        path.write_bytes(p12)
        os.chmod(path, 0o600)
        (path.parent / "dev-root-ca.pem").write_bytes(ca_pem)
        click.echo(f"Wrote {path} and dev-root-ca.pem")

    @app.cli.command("sync-cert")
    def sync_cert():
        """Register the key-store certificate as the current signing certificate."""
        from .services import pki

        pki.reset_signer_cache()
        cert = pki.sync_certificate_from_keystore()
        click.echo(f"Current certificate {cert.serial_number} valid to {cert.valid_to:%Y-%m-%d}, "
                   f"{cert.volume_remaining}/{cert.volume_total} signatures left")

    @app.cli.command("install-templates")
    @click.option("--force", is_flag=True, help="Rebuild the library templates even if up to date.")
    def install_templates(force: bool):
        """Install the ready-made English and French templates (shared with every organisation)."""
        from .services import template_library

        click.echo(f"{template_library.install(force=force)} templates installed or updated.")

    @app.cli.command("deposit-test-ftp")
    @click.option("--org", "org_code", default=None, help="Organisation code (default: the main organisation).")
    @click.option("--host", default="ftp")
    @click.option("--port", default=21, type=int)
    @click.option("--user", "username", default="deposit")
    @click.option("--password", default="deposit")
    def deposit_test_ftp(org_code, host, port, username, password):
        """Add (or update) a deposit target pointing at the local test FTP server and test it."""
        from .services import deposit

        org = (db.session.query(Client).filter_by(code=org_code.upper()).first() if org_code
               else ensure_main_org())
        if org is None:
            raise click.ClickException(f"No organisation with code {org_code}.")
        t = db.session.query(DepositTarget).filter_by(client_id=org.id, name="Local test FTP").first()
        if t is None:
            t = DepositTarget(client_id=org.id, name="Local test FTP")
            db.session.add(t)
        t.kind, t.host, t.port, t.username, t.password = "ftp", host, port, username, password
        t.remote_path, t.subfolder_pattern, t.active = "/", "{yyyy}/{mm}", True
        if not db.session.query(DepositTarget).filter_by(client_id=org.id, is_default=True).filter(
                DepositTarget.id != (t.id or 0)).first():
            t.is_default = True
        db.session.commit()
        ok, info = deposit.test_connection(t)
        click.echo(f"Deposit target 'Local test FTP' for {org.name}: {'connected – ' if ok else 'FAILED – '}{info}")
        if not ok:
            raise SystemExit(1)

    @app.cli.command("remove-demo")
    def remove_demo():
        """Remove the demo organisations, users and documents (keeps everything you created)."""
        from .services import demo

        out = demo.remove(actor="cli")
        click.echo(f"Removed {out['documents']} demo documents, {out['users']} demo users, organisations: "
                   f"{', '.join(out['organisations']) or 'none'}"
                   + (f"; kept (they hold your own data): {', '.join(out['keptOrganisations'])}"
                      if out["keptOrganisations"] else ""))

    @app.cli.command("create-client")
    @click.argument("name")
    @click.argument("code")
    def create_client(name: str, code: str):
        """Create an API client and print its credentials once."""
        client, secret = make_client(name, code)
        db.session.commit()
        click.echo(f"client_id:     {client.client_key}\nclient_secret: {secret}\nwebhook_secret: {client.webhook_secret}")

    @app.cli.command("retry-deposits")
    def retry_deposits():
        """Re-run deposits for signed documents not yet deposited (after a restart)."""
        from .services import deposit

        docs = db.session.query(Document).filter(
            Document.deposit_target_id.isnot(None),
            Document.status.in_([DocumentStatus.SIGNED, DocumentStatus.DEPOSIT_FAILED]),
        ).all()
        for d in docs:
            ok = deposit.deposit_with_retries(d.id)
            click.echo(f"{d.public_id}: {'ok' if ok else 'failed'}")

    @app.cli.command("scheduler")
    @click.option("--once", is_flag=True, help="Run one pass and exit.")
    def scheduler(once: bool):
        """Reminders, expiry, stuck deposits and e-mail retries (run as the 'worker' container)."""
        import time

        from .services import scheduler as sched

        interval = current_app.config["SCHEDULER_INTERVAL_SECONDS"]
        click.echo(f"Scheduler started (every {interval}s)")
        while True:
            try:
                result = sched.tick()
                if any(result.values()):
                    click.echo(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} {result}")
            except Exception as exc:  # noqa: BLE001
                current_app.logger.exception("scheduler tick failed: %s", exc)
                db.session.rollback()
            finally:
                db.session.remove()
            if once:
                break
            time.sleep(interval)

    @app.cli.command("verify-audit")
    def verify_audit():
        """Check the audit log hash chain."""
        ok, broken, n = audit.verify_chain()
        click.echo(f"{n} entries checked – " + ("chain intact" if ok else f"BROKEN at entry {broken}"))
        if not ok:
            raise SystemExit(1)

    @app.cli.command("seed-demo")
    @click.option("--documents", default=120, help="Documents for the largest demo organisation.")
    def seed_demo(documents: int):
        """Create a demo client, template, deposit folder and signed documents for the dashboard."""
        seed(documents)


def ensure_main_org() -> Client | None:
    """The platform owner's organisation (CATICS by default): created once, marked as main."""
    from .models import OrgStatus

    main = db.session.query(Client).filter_by(is_main=True).first()
    if main is not None:
        return main
    code = (current_app.config.get("MAIN_ORG_CODE") or "CATICS").upper()
    main = db.session.query(Client).filter_by(code=code).first()
    if main is None:
        main, _ = make_client(current_app.config.get("MAIN_ORG_NAME") or "CATICS", code)
        main.contact_email = current_app.config.get("ADMIN_EMAIL")
        main.contact_name = "Platform administrator"
    main.is_main = True
    main.status, main.active = OrgStatus.ACTIVE, True
    main.approved_at = main.approved_at or utcnow()
    audit.record("organisation.main", object_type="client", object_id=main.id, client_id=main.id, actor_type="system")
    db.session.commit()
    return main


def make_client(name: str, code: str) -> tuple[Client, str]:
    secret = new_secret()
    client = Client(name=name, code=code.upper(), client_key=f"cs_{new_secret(12)}",
                    secret_hash=hash_secret(secret), webhook_secret=new_secret(24))
    db.session.add(client)
    db.session.flush()
    audit.record("client.created", object_type="client", object_id=client.id, actor_type="system",
                 details={"code": client.code})
    return client, secret


def generate_dev_pki(password: bytes, org: str) -> tuple[bytes, bytes]:
    now = datetime.now(timezone.utc)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    ca_name = x509.Name([
        x509.NameAttribute(NameOID.COUNTRY_NAME, "TG"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "CATICS Development CA"),
        x509.NameAttribute(NameOID.COMMON_NAME, "CATICS-SIGN Dev Root CA"),
    ])
    ca_cert = (
        x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name)
        .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=False, content_commitment=False, key_encipherment=False,
                                     data_encipherment=False, key_agreement=False, key_cert_sign=True,
                                     crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([
        x509.NameAttribute(NameOID.COUNTRY_NAME, "TG"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, org),
        x509.NameAttribute(NameOID.COMMON_NAME, "CATICS-SIGN Signing Service"),
    ])
    cert = (
        x509.CertificateBuilder().subject_name(subject).issuer_name(ca_name)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=730))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=True, key_encipherment=False,
                                     data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                     crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.EMAIL_PROTECTION]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    p12 = pkcs12.serialize_key_and_certificates(
        b"catics-sign", key, cert, [ca_cert], serialization.BestAvailableEncryption(password)
    )
    return p12, ca_cert.public_bytes(serialization.Encoding.PEM)


# --------------------------------------------------------------------------- demo data
def build_demo_template_pdf() -> bytes:
    """A two-page subscription contract with fillable fields."""
    from reportlab.lib.colors import HexColor
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    w, h = A4
    ink, muted, line = HexColor("#0f172a"), HexColor("#475569"), HexColor("#cbd5e1")

    def header(title):
        c.setFillColor(HexColor("#1d4ed8"))
        c.rect(0, h - 8, w, 8, stroke=0, fill=1)
        c.setFillColor(ink)
        c.setFont("Helvetica-Bold", 18)
        c.drawString(56, h - 70, title)
        c.setFont("Helvetica", 9)
        c.setFillColor(muted)
        c.drawString(56, h - 86, "CATICS-SIGN demo template · Subscription contract")

    header("Subscription contract")
    form = c.acroForm
    y = h - 140
    for label, name in [("Contract number", "contract_number"), ("Customer name", "customer_name"),
                        ("Customer ID", "customer_id"), ("Offer", "offer"), ("Monthly amount (XOF)", "amount"),
                        ("Start date", "start_date")]:
        c.setFont("Helvetica", 9)
        c.setFillColor(muted)
        c.drawString(56, y + 22, label.upper())
        form.textfield(name=name, x=56, y=y, width=w - 112, height=18, borderWidth=0, fillColor=None,
                       borderColor=None, textColor=ink, fontName="Helvetica", fontSize=11, forceBorder=False)
        c.setStrokeColor(line)
        c.line(56, y - 2, w - 56, y - 2)
        y -= 52
    c.setFont("Helvetica", 10)
    c.setFillColor(ink)
    text = c.beginText(56, y - 10)
    text.setLeading(15)
    for ln in ["The customer subscribes to the offer above under the general terms of service.",
               "Payments are due monthly. Either party may terminate with 30 days' written notice.",
               "Personal data is processed in accordance with the applicable data-protection law."]:
        text.textLine(ln)
    c.drawText(text)
    c.showPage()
    header("General terms")
    text = c.beginText(56, h - 130)
    text.setFont("Helvetica", 10)
    text.setLeading(15)
    for i in range(1, 16):
        text.textLine(f"Article {i}. Standard clause text for the demonstration template, item {i}.")
    c.drawText(text)
    c.setFont("Helvetica", 9)
    c.setFillColor(muted)
    c.drawString(56, 200, "Signed electronically by the customer. The signature block and QR code appear below.")
    c.showPage()
    c.save()
    return buf.getvalue()


def seed(n_docs: int) -> None:
    """Demo platform: three active organisations, one awaiting approval, API documents and agreements."""
    from . import storage
    from .models import OrgStatus, Recipient
    from .security import sha256_hex
    from .services import agreements, pdf_tools, pki, signing

    app = current_app
    from .models import Setting

    if Setting.get("demo_removed") == "1":
        click.echo("Demo data was removed by an administrator – not created again.")
        return
    if db.session.query(Document.id).filter(Document.idempotency_key == "seed-DEMO-00001").first() is not None \
            or db.session.query(Client.id).filter_by(code="KARA").first() is not None:
        click.echo("Demo data already present – skipped.")
        return
    app.config["BACKGROUND_INLINE"] = True
    # Demo recipients are fake addresses: keep their e-mails and SMS in the outbox, never send them.
    app.config["MESSAGES_SUPPRESSED"] = True
    pki.sync_certificate_from_keystore()
    rng = random.Random(42)
    now = datetime.now(timezone.utc)

    tpl = db.session.query(Template).filter_by(code="SUBSCRIPTION", client_id=None).first()
    if tpl is None:
        pdf = build_demo_template_pdf()
        tpl = Template(code="SUBSCRIPTION", name="Subscription contract", client_id=None,
                       description="Two-page contract with six fillable fields (shared).",
                       fields=pdf_tools.template_fields(pdf), storage_key=storage.save(pdf, "templates"),
                       sha256=sha256_hex(pdf), page_count=2,
                       defaults={"initials": {"pages": "all"}, "signatureAppearance": {"reason": "Contract acceptance"}})
        db.session.add(tpl)
        db.session.commit()
    template_pdf = storage.load(tpl.storage_key)

    orgs_spec = [
        ("DEMO", "Demo Insurance Co.", "#1d4ed8", "Insurance", "Côte d'Ivoire", None, 1.0),
        ("ATLB", "Atlantic Bank Togo", "#0f766e", "Banking", "Togo", 5000, 0.7),
        ("TELCO", "TelcoPlus Mobile", "#7c3aed", "Telecom", "Senegal", 800, 0.45),
    ]
    first = ["Awa", "Koffi", "Mariam", "Yao", "Fatou", "Kouadio", "Aminata", "Serge", "Adjoa", "Ibrahim",
             "Grace", "Moussa", "Esther", "Didier", "Salimata"]
    last = ["Koné", "Traoré", "Mensah", "Kouassi", "Diallo", "Bamba", "Agbodjan", "Ouattara", "Yeo", "Coulibaly"]
    weights = {"web": 5, "mobile": 7, "agency": 4, "partner": 2}
    secrets_out = []
    for code, name, color, sector, country, quota, share in orgs_spec:
        client = db.session.query(Client).filter_by(code=code).first()
        if client is None:
            client, secret = make_client(name, code)
            secrets_out.append((code, client.client_key, secret))
        client.brand_color, client.sector, client.country = color, sector, country
        client.signature_quota, client.status, client.approved_at = quota, OrgStatus.ACTIVE, now
        client.contact_name, client.contact_email = f"{name} admin", f"admin@{code.lower()}.example"
        out_dir = Path(app.config["STORAGE_DIR"]).parent / "deposit" / code.lower()
        if not db.session.query(DepositTarget).filter_by(client_id=client.id).first():
            db.session.add(DepositTarget(client_id=client.id, name="Archive folder", kind="directory",
                                         remote_path=str(out_dir), subfolder_pattern="{yyyy}/{mm}", is_default=True))
        for email, role, uname in ((f"admin@{code.lower()}.example", Role.ORG_ADMIN, f"{name} admin"),
                                   (f"sender@{code.lower()}.example", Role.SENDER, f"{name} sender"),
                                   (f"analyst@{code.lower()}.example", Role.ANALYST, f"{name} analyst")):
            if not db.session.query(User).filter_by(email=email).first():
                u = User(email=email, name=uname, role=role, client_id=client.id)
                u.set_password("demo-password")
                db.session.add(u)
        db.session.commit()
        sender = db.session.query(User).filter_by(email=f"sender@{code.lower()}.example").one()

        n = int(n_docs * share)
        for i in range(n):
            nm = f"{rng.choice(first)} {rng.choice(last)}"
            cust = f"{code[0]}{1000 + rng.randint(0, max(n // 2, 5))}"
            channel = rng.choices(list(weights), weights=list(weights.values()))[0]
            segment = "OBA" if rng.random() < 0.7 else "STANDARD"
            back = timedelta(days=rng.randint(0, 89), hours=rng.randint(0, 10), minutes=rng.randint(0, 59))
            ref = f"{code}-{i + 1:05d}"
            fields = {"contract_number": ref, "customer_name": nm, "customer_id": cust,
                      "offer": rng.choice(["Essentiel", "Confort", "Premium"]),
                      "amount": f"{rng.choice([5, 10, 15, 25]) * 1000:,}",
                      "start_date": (now + timedelta(days=rng.randint(1, 30))).strftime("%d/%m/%Y")}
            try:
                if rng.random() < 0.6:   # API / instant seal
                    payload = {"externalReference": ref, "channel": channel, "deposit": "default",
                               "signatory": {"signatoryId": cust, "fullName": nm, "segment": segment,
                                             "phone": f"+22507{rng.randint(10000000, 99999999)}"}}
                    doc, _, _ = signing.create_and_sign(client, signing.normalize_request(payload, client),
                                                        pdf_tools.fill_template(template_pdf, fields), f"seed-{ref}",
                                                        template=tpl)
                else:                    # agreement sent by e-mail
                    email = nm.lower().replace(" ", ".").replace("é", "e").replace("ï", "i") + f"{i}@example.com"
                    rec = [{"name": nm, "email": email, "segment": segment, "signatoryId": cust}]
                    if rng.random() < 0.35:
                        rec.append({"name": "Branch manager", "email": f"manager@{code.lower()}.example", "role": "approver"})
                    doc = agreements.create(client, pdf=pdf_tools.fill_template(template_pdf, fields),
                                            title=f"Subscription contract – {nm}", recipients=rec, sender=sender,
                                            channel=channel, external_reference=ref, template=tpl, reminder_days=3,
                                            initials=True)
                    fate = rng.random()
                    if back > timedelta(days=2) and fate < 0.68:
                        for r in list(doc.recipients):
                            agreements.mark_viewed(r, "41.66.10.%d" % rng.randint(1, 250), "Mozilla/5.0")
                            agreements.sign(r, kind="typed", value=r.name, ip="41.66.10.%d" % rng.randint(1, 250),
                                            ua="Mozilla/5.0", consent=True)
                    elif fate < 0.76:
                        agreements.mark_viewed(doc.recipients[0], "102.0.0.1", "Mozilla/5.0")
                        agreements.decline(doc.recipients[0], rng.choice(["Wrong amount", "Need to discuss terms",
                                                                          "Not the right person"]), "102.0.0.1")
                    elif fate < 0.82 and back > timedelta(days=30):
                        doc.expires_at = now - timedelta(days=1)
                        db.session.commit()
                        agreements.expire_overdue()
                    elif fate < 0.9:
                        agreements.mark_viewed(doc.recipients[0], "102.0.0.2", "Mozilla/5.0")
            except Exception as exc:  # noqa: BLE001
                db.session.rollback()
                click.echo(f"  {ref}: {exc}")
                continue
            doc = db.session.get(Document, doc.id)
            doc.created_at = now - back
            if doc.signed_at:
                delay = timedelta(minutes=rng.randint(2, 60 * 24 * (4 if doc.workflow == "agreement" else 0) + 30))
                doc.signed_at = doc.completed_at = min(doc.created_at + delay, now)
            if doc.first_viewed_at:
                doc.first_viewed_at = doc.created_at + timedelta(minutes=rng.randint(1, 120))
            for r in doc.recipients:
                for attr in ("sent_at", "viewed_at", "acted_at"):
                    if getattr(r, attr):
                        setattr(r, attr, min(doc.created_at + timedelta(minutes=rng.randint(1, 3000)), now))
        db.session.commit()
        click.echo(f"Seeded {n} documents for {code}.")

    if not db.session.query(Client).filter_by(code="KARA").first():
        from .web.orgs import create_organisation

        org, _ = create_organisation(name="Kara Microfinance", admin_name="Esso Kara", admin_email="esso@kara.example",
                                     password="demo-password", status=OrgStatus.PENDING, self_registered=True,
                                     country="Togo", sector="Microfinance")
        db.session.add(Alert(kind="org_registration", severity="warning", dedupe_key=f"org_registration:{org.id}",
                             message="New organisation registered: Kara Microfinance (esso@kara.example) – awaiting approval."))
        db.session.commit()
        click.echo("Added a self-registered organisation awaiting approval (Kara Microfinance).")
    for code, key, secret in secrets_out:
        click.echo(f"Demo API credentials {code} -> client_id: {key}  client_secret: {secret}")
    click.echo("Demo users (password 'demo-password'): admin@demo.example, sender@demo.example, analyst@demo.example "
               "(same pattern for atlb / telco).")
