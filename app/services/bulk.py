"""Bulk send: one document (a PDF or a template) to many people listed in a spreadsheet.

1. upload – the document and a CSV / Excel file; rows are stored with the file's columns;
2. preview – columns are matched to each recipient role (auto-detected, can be changed), every
   row is checked (missing or invalid e-mail, duplicates) before anything is sent;
3. send – a background job creates one agreement per valid row, recording progress so the page
   can show it live; it can be cancelled, failed rows retried, and the worker resumes a send
   that was interrupted by a restart.
"""
from __future__ import annotations

import csv
import io
import re
from datetime import timedelta

from flask import current_app

from .. import audit, storage
from ..errors import ApiError
from ..extensions import db
from ..models import BulkRow, BulkSend, Client, Document, Template, User, utcnow
from . import urls

MAX_ROWS = 2000
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ALIASES = {
    "name": ["name", "full name", "fullname", "nom", "nom complet", "recipient", "signer", "signataire"],
    "email": ["email", "e-mail", "mail", "email address", "e-mail address", "courriel", "adresse e-mail",
              "adresse email"],
    "phone": ["phone", "mobile", "phone number", "telephone", "téléphone", "tel", "tél", "gsm", "portable"],
    "language": ["language", "langue", "lang"],
}
GLOBAL_SLOTS = [("reference", "Reference (optional)", ["reference", "référence", "ref", "contract", "contrat",
                                                         "contract number", "numéro"])]


# --------------------------------------------------------------------------- reading the file
def read_sheet(filename: str, data: bytes) -> tuple[list[str], list[dict]]:
    """Columns and rows of a CSV or Excel (.xlsx) file. Empty rows are dropped."""
    name = (filename or "").lower()
    if name.endswith((".xlsx", ".xlsm")):
        rows = _read_xlsx(data)
    elif name.endswith(".xls"):
        raise ApiError("VALIDATION_ERROR", "Save the file as .xlsx or .csv (the old .xls format is not supported).",
                       422, "sheet")
    else:
        rows = _read_csv(data)
    if not rows:
        raise ApiError("VALIDATION_ERROR", "The file is empty.", 422, "sheet")
    header = [str(h or "").strip() for h in rows[0]]
    seen, columns = {}, []
    for i, h in enumerate(header):
        h = h or f"Column {i + 1}"
        if h in seen:
            seen[h] += 1
            h = f"{h} ({seen[h]})"
        else:
            seen[h] = 1
        columns.append(h)
    out = []
    for raw in rows[1:]:
        cells = [("" if v is None else str(v)).strip() for v in raw]
        if not any(cells):
            continue
        cells += [""] * (len(columns) - len(cells))
        out.append(dict(zip(columns, cells[:len(columns)])))
    if not out:
        raise ApiError("VALIDATION_ERROR", "The file has a header row but no people.", 422, "sheet")
    if len(out) > MAX_ROWS:
        raise ApiError("VALIDATION_ERROR", f"At most {MAX_ROWS} rows per bulk send (this file has {len(out)}).",
                       422, "sheet")
    return columns, out


def _read_csv(data: bytes) -> list[list]:
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
        if sample.count(";") > sample.count(","):
            dialect = type("semi", (csv.excel,), {"delimiter": ";"})
    return [r for r in csv.reader(io.StringIO(text), dialect)]


def _read_xlsx(data: bytes) -> list[list]:
    from openpyxl import load_workbook

    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise ApiError("VALIDATION_ERROR", "The Excel file could not be read.", 422, "sheet") from exc
    ws = wb.worksheets[0]
    rows = []
    for row in ws.iter_rows(values_only=True):
        rows.append([_cell(v) for v in row])
        if len(rows) > MAX_ROWS + 1:
            break
    wb.close()
    return rows


def _cell(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))  # phone numbers typed as numbers
    return str(v)


# --------------------------------------------------------------------------- roles and slots
def roles_for(bulk: BulkSend) -> list[dict]:
    tpl = bulk.template
    if bulk.source == "template" and tpl is not None and tpl.roles:
        return [{"key": r["key"], "name": r.get("name") or r["key"], "role": r.get("role", "signer")}
                for r in sorted(tpl.roles, key=lambda r: r.get("order", 0))]
    return [{"key": "signer", "name": "Signer", "role": "signer"}]


def slots(bulk: BulkSend) -> list[dict]:
    """Every value we need per row: name/email (required), phone/language (optional) per role."""
    out = []
    roles = roles_for(bulk)
    for r in roles:
        if r["key"] in (bulk.fixed or {}):
            continue
        prefix = f"{r['name']} – " if len(roles) > 1 else ""
        out += [{"key": f"{r['key']}.name", "label": f"{prefix}Name", "required": True, "role": r["key"], "kind": "name"},
                {"key": f"{r['key']}.email", "label": f"{prefix}E-mail", "required": True, "role": r["key"], "kind": "email"},
                {"key": f"{r['key']}.phone", "label": f"{prefix}Mobile (optional)", "required": False, "role": r["key"], "kind": "phone"},
                {"key": f"{r['key']}.language", "label": f"{prefix}Language (optional)", "required": False, "role": r["key"], "kind": "language"}]
    for key, label, _ in GLOBAL_SLOTS:
        out.append({"key": key, "label": label, "required": False, "role": None, "kind": key})
    return out


def _norm(s: str) -> str:
    return re.sub(r"[\s_\-:.]+", " ", (s or "").strip().lower())


def auto_map(bulk: BulkSend) -> dict:
    cols = bulk.columns or []
    normed = {c: _norm(c) for c in cols}
    roles = roles_for(bulk)
    mapping = {}
    for s in slots(bulk):
        if s["role"] is None:
            names = next(a for k, _, a in GLOBAL_SLOTS if k == s["key"])
            hit = next((c for c, n in normed.items() if n in names), None)
        else:
            role = next(r for r in roles if r["key"] == s["role"])
            rn = _norm(role["name"])
            aliases = ALIASES[s["kind"]]
            # "<role> email", "email <role>", "<role key>_email" …
            hit = next((c for c, n in normed.items()
                        if any(n in (f"{rn} {a}", f"{a} {rn}", f"{_norm(role['key'])} {a}") for a in aliases)), None)
            if hit is None and (len(roles) == 1 or role is roles[0]):
                hit = next((c for c, n in normed.items() if n in aliases and c not in mapping.values()), None)
        if hit:
            mapping[s["key"]] = hit
    return mapping


# --------------------------------------------------------------------------- creating and checking
def create(client: Client, sender: User, *, filename: str, data: bytes, source: str, pdf: bytes | None,
           template: Template | None, name: str, title_pattern: str, options: dict) -> BulkSend:
    columns, rows = read_sheet(filename, data)
    if source == "upload":
        if not pdf:
            raise ApiError("VALIDATION_ERROR", "Choose the PDF to send.", 422, "pdf")
        from . import pdf_tools

        pdf = pdf_tools.strip_content_credentials(pdf)
        pdf_tools.validate_pdf(pdf, current_app.config["MAX_UPLOAD_MB"])
    elif template is None:
        raise ApiError("VALIDATION_ERROR", "Choose a template.", 422, "template")
    bulk = BulkSend(client_id=client.id, sender_user_id=sender.id, name=(name or "").strip()[:255] or (
        template.name if template else "Bulk send"), title_pattern=(title_pattern or "").strip()[:255] or (
        template.name if template else "Document"), source=source, template_id=template.id if template else None,
        pdf_key=storage.save(pdf, "original") if source == "upload" else None, file_name=(filename or "")[:255],
        columns=columns, options=options, fixed={})
    db.session.add(bulk)
    db.session.flush()
    for i, row in enumerate(rows, start=2):  # row 1 is the header in the user's spreadsheet
        db.session.add(BulkRow(bulk_id=bulk.id, row_number=i, data=row))
    db.session.flush()
    bulk.mapping = auto_map(bulk)
    check(bulk)
    audit.record("bulk.created", object_type="bulk", object_id=bulk.public_id, client_id=client.id,
                 details={"rows": len(rows), "source": source, "file": bulk.file_name})
    db.session.commit()
    return bulk


def recipients_for_row(bulk: BulkSend, row: BulkRow) -> list[dict]:
    """Recipient dicts (agreements format) for one row, one per role."""
    m, d, opts = bulk.mapping or {}, row.data or {}, bulk.options or {}
    out = []
    for i, r in enumerate(roles_for(bulk), start=1):
        fixed = (bulk.fixed or {}).get(r["key"])
        if fixed:
            item = {"name": fixed.get("name", ""), "email": fixed.get("email", ""), "phone": fixed.get("phone") or None}
        else:
            get = lambda k: (d.get(m.get(f"{r['key']}.{k}") or "", "") or "").strip()  # noqa: E731
            item = {"name": get("name"), "email": get("email").lower(), "phone": get("phone") or None,
                    "language": _lang(get("language"))}
        item.update({"role": r["role"], "order": i, "role_key": r["key"]})
        if item["role"] != "cc" and not fixed:
            if opts.get("auth") in ("email_otp", "sms_otp"):
                item["authMethod"] = opts["auth"]
            if opts.get("notify") in ("sms", "whatsapp") and item.get("phone"):
                item["notifyBy"] = opts["notify"]
        out.append(item)
    return out


def _lang(v: str) -> str | None:
    v = (v or "").strip().lower()
    if v in ("fr", "french", "français", "francais"):
        return "fr"
    if v in ("en", "english", "anglais"):
        return "en"
    return None


def check(bulk: BulkSend) -> dict:
    """Validate every row that has not been sent yet. Returns counts."""
    missing = [s["label"] for s in slots(bulk) if s["required"] and not (bulk.mapping or {}).get(s["key"])]
    seen: dict[str, int] = {}
    valid = invalid = 0
    for row in db.session.query(BulkRow).filter(BulkRow.bulk_id == bulk.id,
                                                BulkRow.status.in_(["pending", "invalid"])).order_by(BulkRow.row_number):
        recips = recipients_for_row(bulk, row)
        first = next((r for r in recips if r["role"] != "cc"), recips[0])
        row.name, row.email = (first["name"] or None), (first["email"] or None)
        errors = []
        if missing:
            errors.append("Choose a column for: " + ", ".join(missing))
        for r in recips:
            label = "" if len(recips) == 1 else f"{r['role_key']}: "
            if not r["name"]:
                errors.append(f"{label}name is empty")
            if not r["email"]:
                errors.append(f"{label}e-mail is empty")
            elif not EMAIL_RE.match(r["email"]):
                errors.append(f"{label}'{r['email']}' is not an e-mail address")
            if r.get("phone"):
                from . import sms

                cfg = sms.config()
                if sms.normalize(r["phone"], cfg.default_country if cfg else "+228") is None:
                    errors.append(f"{label}'{r['phone']}' is not a phone number")
            if (bulk.options or {}).get("auth") == "sms_otp" and r["role"] != "cc" and not r.get("phone") \
                    and r["role_key"] not in (bulk.fixed or {}):
                errors.append(f"{label}a mobile number is needed for the SMS code")
        key = "|".join(r["email"] for r in recips)
        if first["email"] and key in seen:
            errors.append(f"same e-mail as row {seen[key]}")
        elif first["email"]:
            seen[key] = row.row_number
        row.status = "invalid" if errors else "pending"
        row.error = "; ".join(errors)[:1000] or None
        valid += not errors
        invalid += bool(errors)
    bulk.total = db.session.query(BulkRow).filter_by(bulk_id=bulk.id).count()
    return {"valid": valid, "invalid": invalid, "missing": missing}


def counts(bulk: BulkSend) -> dict:
    from sqlalchemy import func

    rows = dict(db.session.query(BulkRow.status, func.count(BulkRow.id)).filter_by(bulk_id=bulk.id)
                .group_by(BulkRow.status).all())
    docs = dict(db.session.query(Document.status, func.count(Document.id)).join(BulkRow, BulkRow.document_id == Document.id)
                .filter(BulkRow.bulk_id == bulk.id).group_by(Document.status).all())
    completed = sum(v for k, v in docs.items() if k in ("signed", "deposited", "deposit_failed"))
    waiting = docs.get("out_for_signature", 0)
    return {"pending": rows.get("pending", 0), "invalid": rows.get("invalid", 0), "sent": rows.get("sent", 0),
            "failed": rows.get("failed", 0), "skipped": rows.get("skipped", 0), "total": sum(rows.values()),
            "completed": completed, "waiting": waiting, "declined": docs.get("declined", 0),
            "expired": docs.get("expired", 0), "status": bulk.status}


# --------------------------------------------------------------------------- sending
def start(bulk: BulkSend, *, include_invalid: bool = False) -> int:
    """Queue the valid rows and start the background job. Returns how many rows will be sent."""
    if bulk.status not in ("preview", "done", "cancelled"):
        raise ApiError("VALIDATION_ERROR", "This bulk send is already running.", 422, "status")
    result = check(bulk)
    if result["missing"]:
        raise ApiError("VALIDATION_ERROR", "Choose a column for: " + ", ".join(result["missing"]), 422, "mapping")
    n = db.session.query(BulkRow).filter_by(bulk_id=bulk.id, status="pending").count()
    if not n:
        raise ApiError("VALIDATION_ERROR", "There is no valid row to send.", 422, "rows")
    if not bulk.client.is_operational:
        raise ApiError("FORBIDDEN", "This organisation is not active.", 403)
    bulk.status, bulk.started_at, bulk.progress_at, bulk.finished_at = "sending", bulk.started_at or utcnow(), utcnow(), None
    audit.record("bulk.started", object_type="bulk", object_id=bulk.public_id, client_id=bulk.client_id,
                 details={"rows": n})
    db.session.commit()
    from . import jobs

    jobs.submit(process, bulk.id)
    return n


def process(bulk_id: int, limit: int | None = None) -> int:
    """Send pending rows one by one (background job). Stops when cancelled."""
    bulk = db.session.get(BulkSend, bulk_id)
    if bulk is None or bulk.status != "sending":
        return 0
    done = 0
    base_pdf = storage.load(bulk.pdf_key) if bulk.pdf_key else None
    tpl_pdf = storage.load(bulk.template.storage_key) if bulk.template else None
    while True:
        db.session.refresh(bulk)
        if bulk.status != "sending":
            break
        row = db.session.query(BulkRow).filter_by(bulk_id=bulk.id, status="pending").order_by(BulkRow.row_number).first()
        if row is None:
            bulk.status, bulk.finished_at = "done", utcnow()
            audit.record("bulk.finished", object_type="bulk", object_id=bulk.public_id, client_id=bulk.client_id,
                         actor_type="system", details={"sent": bulk.sent, "failed": bulk.failed})
            db.session.commit()
            _notify_sender(bulk)
            break
        try:
            doc = _send_row(bulk, row, base_pdf, tpl_pdf)
            row = db.session.get(BulkRow, row.id)
            row.status, row.document_id, row.error = "sent", doc.id, None
            bulk.sent = (bulk.sent or 0) + 1
        except Exception as exc:  # noqa: BLE001
            db.session.rollback()
            row = db.session.get(BulkRow, row.id)
            bulk = db.session.get(BulkSend, bulk_id)
            row.status = "failed"
            row.error = (getattr(exc, "message", None) or f"{type(exc).__name__}: {exc}")[:1000]
            bulk.failed = (bulk.failed or 0) + 1
            if not isinstance(exc, ApiError):
                current_app.logger.exception("bulk row %s failed", row.id)
        bulk.progress_at = utcnow()
        db.session.commit()
        done += 1
        if limit and done >= limit:
            break
    return done


def _title(bulk: BulkSend, row: BulkRow, recips: list[dict]) -> str:
    values = {**{_norm(k): v for k, v in (row.data or {}).items()}, **{k: v for k, v in (row.data or {}).items()}}
    values.setdefault("name", recips[0]["name"])

    def sub(m):
        key = m.group(1)
        return str(values.get(key, values.get(_norm(key), m.group(0))))

    return re.sub(r"\{([^{}]+)\}", sub, bulk.title_pattern)[:255] or "Document"


def _send_row(bulk: BulkSend, row: BulkRow, base_pdf: bytes | None, tpl_pdf: bytes | None) -> Document:
    from . import agreements, pdf_tools

    opts = bulk.options or {}
    recips = recipients_for_row(bulk, row)
    title = _title(bulk, row, recips)
    ref_col = (bulk.mapping or {}).get("reference")
    reference = (row.data or {}).get(ref_col) if ref_col else None
    sender = bulk.sender
    tpl = bulk.template
    key = f"bulk-{bulk.public_id}-{row.row_number}"
    existing = db.session.query(Document).filter_by(client_id=bulk.client_id, idempotency_key=key).one_or_none()
    if existing is not None:  # already created before an interruption
        return existing
    if tpl is not None and tpl.roles:
        doc = agreements.create_draft(bulk.client, pdf=tpl_pdf, title=title, sender=sender, template=tpl)
        doc.idempotency_key, doc.bulk_id = key, bulk.public_id
        if reference:
            doc.external_reference = str(reference)[:120]
        if opts.get("pdf_language") in ("en", "fr"):
            doc.options = {**(doc.options or {}), "pdf_language": opts["pdf_language"]}
        by_role = {r.role_key: r for r in doc.recipients}
        items = []
        for r in recips:
            rec = by_role.get(r["role_key"])
            items.append({**r, "id": str(rec.id) if rec else None})
        agreements.set_recipients(doc, items, routing=tpl.routing or "sequential")
        return agreements.send_draft(doc, actor=sender, expires_days=opts.get("expires_days"),
                                     reminder_days=opts.get("reminder_days"), message=opts.get("message"),
                                     initials=bool(opts.get("initials")), deposit=bool(opts.get("deposit")))
    pdf = base_pdf
    if tpl is not None:
        pdf = pdf_tools.fill_template(tpl_pdf, row.data or {})
    doc = agreements.create(
        bulk.client, pdf=pdf, title=title, recipients=recips, sender=sender, message=opts.get("message"),
        expires_days=opts.get("expires_days"), reminder_days=opts.get("reminder_days"),
        initials=bool(opts.get("initials")), external_reference=str(reference)[:120] if reference else None,
        idempotency_key=key, template=tpl, bulk_id=bulk.public_id, pdf_language=opts.get("pdf_language"),
        deposit_target_id="default" if opts.get("deposit") else None, save_contacts=bool(opts.get("save_contacts", True)))
    return doc


def _notify_sender(bulk: BulkSend) -> None:
    from . import mailer

    if bulk.sender is None:
        return
    base = urls.base_url()
    mailer.send(to_email=bulk.sender.email, to_name=bulk.sender.name, subject=f"Bulk send finished: {bulk.name}",
                template="notice", kind="bulk_done", client=bulk.client, lang=bulk.sender.language,
                heading="Your bulk send is finished",
                paragraphs=[f"“{bulk.name}”: {bulk.sent} document(s) sent" +
                            (f", {bulk.failed} could not be sent." if bulk.failed else ".")],
                url=f"{base}/send/bulk/{bulk.public_id}", button="See the results")
    db.session.commit()


def cancel(bulk: BulkSend, *, recall: bool = False, by: str = "user") -> int:
    """Stop sending the remaining rows; optionally recall the documents nobody has finished."""
    from ..models import DocumentStatus
    from . import agreements

    n = 0
    if bulk.status == "sending":
        bulk.status, bulk.finished_at = "cancelled", utcnow()
        for row in db.session.query(BulkRow).filter_by(bulk_id=bulk.id, status="pending"):
            row.status = "skipped"
    if recall:
        docs = db.session.query(Document).join(BulkRow, BulkRow.document_id == Document.id).filter(
            BulkRow.bulk_id == bulk.id, Document.status.in_([DocumentStatus.OUT_FOR_SIGNATURE, DocumentStatus.SCHEDULED]))
        for d in docs.all():
            agreements.cancel(d, "Bulk send recalled by the sender.", by=by)
            n += 1
    audit.record("bulk.cancelled", object_type="bulk", object_id=bulk.public_id, client_id=bulk.client_id,
                 details={"recalled": n})
    db.session.commit()
    return n


def retry_failed(bulk: BulkSend) -> int:
    rows = db.session.query(BulkRow).filter_by(bulk_id=bulk.id, status="failed").all()
    for r in rows:
        r.status, r.error = "pending", None
    bulk.failed = max((bulk.failed or 0) - len(rows), 0)
    db.session.flush()
    bulk.status = "preview" if bulk.status != "sending" else bulk.status
    return start(bulk) if rows else 0


def remind_unsigned(bulk: BulkSend, actor: str) -> int:
    from . import agreements

    n = 0
    docs = db.session.query(Document).join(BulkRow, BulkRow.document_id == Document.id).filter(
        BulkRow.bulk_id == bulk.id, Document.status == "out_for_signature").all()
    for d in docs:
        n += 1 if agreements.remind(d, actor=actor) else 0
    return n


def resume_stuck() -> int:
    """Worker: restart bulk sends whose job stopped (e.g. the web container restarted)."""
    stale = utcnow() - timedelta(minutes=5)
    rows = db.session.query(BulkSend).filter(BulkSend.status == "sending",
                                             (BulkSend.progress_at.is_(None)) | (BulkSend.progress_at < stale)).all()
    n = 0
    for b in rows:
        b.progress_at = utcnow()
        db.session.commit()
        n += process(b.id)
    return n


def results_csv(bulk: BulkSend) -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["row", "name", "email", "send status", "error", "document", "document status", "signed at"])
    for r in db.session.query(BulkRow).filter_by(bulk_id=bulk.id).order_by(BulkRow.row_number):
        d = r.document
        w.writerow([r.row_number, r.name or "", r.email or "", r.status, r.error or "",
                    d.public_id if d else "", d.status if d else "",
                    d.completed_at.isoformat() if d and d.completed_at else ""])
    return out.getvalue()


def sample_csv(bulk_or_template: Template | None) -> str:
    """A sample file matching the template's roles (or a single signer)."""
    out = io.StringIO()
    w = csv.writer(out)
    roles = ([{"name": r.get("name") or r["key"]} for r in sorted(bulk_or_template.roles, key=lambda r: r.get("order", 0))]
             if bulk_or_template is not None and bulk_or_template.roles else [{"name": ""}])
    header = []
    for r in roles:
        p = f"{r['name']} " if len(roles) > 1 else ""
        header += [f"{p}name", f"{p}email", f"{p}phone"]
    extra = [] if bulk_or_template is None or bulk_or_template.roles else list(bulk_or_template.fields or [])
    header += ["reference"] + extra
    w.writerow(header)
    examples = [("Awa Koné", "awa@example.com", "+228 90 00 00 01"), ("Kofi Mensah", "kofi@example.com", "+228 90 00 00 02")]
    for i, (n, e, p) in enumerate(examples, start=1):
        row = []
        for j, _ in enumerate(roles):
            row += [n if j == 0 else f"Manager {j}", e if j == 0 else f"manager{j}@example.com", p if j == 0 else ""]
        w.writerow(row + [f"CTR-000{i}"] + ["" for _ in extra])
    return out.getvalue()
