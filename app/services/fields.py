"""Fields placed on documents and templates (Zoho Sign style): save from the editor, copy from a
template, fill during guided signing, and turn into stamps for the sealed PDF."""
from __future__ import annotations

from .. import storage
from ..errors import api_error
from ..extensions import db
from ..models import Document, Field, Recipient, Template, utcnow

MAX_FIELDS = 300


def _num(v, lo=0.0, hi=1.0) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise api_error("VALIDATION_ERROR", "Field positions must be numbers.", "fields") from None
    return max(lo, min(hi, f))


def clean(items, page_count: int, allowed_owner: set) -> list[dict]:
    """Validate editor JSON: [{type, page, x, y, w, h, required, label, recipient|role}]."""
    if not isinstance(items, list):
        raise api_error("VALIDATION_ERROR", "fields must be a list.", "fields")
    if len(items) > MAX_FIELDS:
        raise api_error("VALIDATION_ERROR", f"At most {MAX_FIELDS} fields.", "fields")
    out = []
    for i, it in enumerate(items):
        if not isinstance(it, dict) or it.get("type") not in Field.TYPES:
            raise api_error("VALIDATION_ERROR", f"Field {i + 1}: unknown type.", "fields")
        owner = it.get("recipient") if it.get("recipient") is not None else it.get("role")
        owner = str(owner) if owner is not None else None
        if owner not in allowed_owner:
            raise api_error("VALIDATION_ERROR", f"Field {i + 1} is not assigned to a recipient.", "fields")
        page = int(_num(it.get("page", 1), 1, page_count))
        w, h = _num(it.get("w", 0.2), 0.01, 1), _num(it.get("h", 0.04), 0.008, 1)
        x, y = _num(it.get("x", 0), 0, 1 - w), _num(it.get("y", 0), 0, 1 - h)
        out.append({"type": it["type"], "page": page, "x": x, "y": y, "w": w, "h": h, "owner": owner,
                    "required": bool(it.get("required", True)) if it["type"] not in Field.AUTO else True,
                    "label": str(it.get("label") or "")[:120] or None})
    return out


def replace_document_fields(doc: Document, items) -> int:
    allowed = {str(r.id) for r in doc.recipients if r.role != "cc"}
    data = clean(items, doc.page_count or 1, allowed)
    db.session.query(Field).filter_by(document_id=doc.id).delete()
    for f in data:
        db.session.add(Field(document_id=doc.id, recipient_id=int(f["owner"]), type=f["type"], page=f["page"],
                             x=f["x"], y=f["y"], w=f["w"], h=f["h"], required=f["required"], label=f["label"]))
    db.session.flush()
    return len(data)


def replace_template_fields(tpl: Template, items) -> int:
    allowed = {r["key"] for r in (tpl.roles or []) if r.get("role") != "cc"}
    data = clean(items, tpl.page_count or 1, allowed)
    db.session.query(Field).filter_by(template_id=tpl.id).delete()
    for f in data:
        db.session.add(Field(template_id=tpl.id, role_key=f["owner"], type=f["type"], page=f["page"], x=f["x"],
                             y=f["y"], w=f["w"], h=f["h"], required=f["required"], label=f["label"]))
    db.session.flush()
    return len(data)


def template_fields(tpl: Template) -> list[Field]:
    return db.session.query(Field).filter_by(template_id=tpl.id).order_by(Field.page, Field.y).all()


def copy_template_fields(tpl: Template, doc: Document) -> int:
    """Give each recipient the fields of the template role they fill."""
    by_role = {r.role_key: r for r in doc.recipients if r.role_key}
    n = 0
    for f in template_fields(tpl):
        rec = by_role.get(f.role_key)
        if rec is None or rec.role == "cc":
            continue
        db.session.add(Field(document_id=doc.id, recipient_id=rec.id, type=f.type, page=f.page, x=f.x, y=f.y,
                             w=f.w, h=f.h, required=f.required, label=f.label))
        n += 1
    db.session.flush()
    return n


def for_recipient(r: Recipient) -> list[Field]:
    return db.session.query(Field).filter_by(document_id=r.document_id, recipient_id=r.id) \
        .order_by(Field.page, Field.y, Field.x).all()


def document_has_fields(doc: Document) -> bool:
    return db.session.query(Field.id).filter_by(document_id=doc.id).first() is not None


def check_ready(doc: Document) -> list[str]:
    """Problems that block sending: a signer without a signature field (when fields are used)."""
    problems = []
    if not document_has_fields(doc):
        return problems
    for r in doc.recipients:
        if r.role != "signer":
            continue
        if not db.session.query(Field.id).filter_by(document_id=doc.id, recipient_id=r.id, type="signature").first():
            problems.append(f"{r.name or r.email} has no signature field.")
    return problems


def fill(r: Recipient, values: dict, initials_value: str | None) -> None:
    """Store the values a recipient entered. Signature fields use the recipient's signature;
    date, name and e-mail are filled automatically."""
    now = utcnow()
    missing = []
    for f in for_recipient(r):
        if f.type == "signature":
            f.value = "signature"
        elif f.type == "initials":
            f.value = initials_value or None
        elif f.type == "date":
            f.value = now.strftime("%d %b %Y")
        elif f.type == "name":
            f.value = r.name
        elif f.type == "email":
            f.value = r.email
        elif f.type == "checkbox":
            f.value = "1" if str(values.get(str(f.id), "")).lower() in ("1", "on", "true", "yes") else None
        else:
            v = str(values.get(str(f.id), "") or "").strip()[:500]
            f.value = v or None
        if f.required and not f.value and f.type != "checkbox":
            missing.append(f.label or Field.TYPES[f.type])
        if f.required and f.type == "checkbox" and not f.value:
            missing.append(f.label or "Checkbox")
        f.filled_at = now if f.value else None
    if missing:
        raise api_error("VALIDATION_ERROR", "Please complete: " + ", ".join(missing[:5]) + ".", "fields")


def stamps(doc: Document) -> list[dict]:
    """Everything to draw on the pages of the final PDF."""
    out = []
    recips = {r.id: r for r in doc.recipients}
    seals: dict[int, bytes] = {}
    for f in db.session.query(Field).filter_by(document_id=doc.id).all():
        r = recips.get(f.recipient_id)
        if r is None or r.status not in ("signed", "approved") or not f.value:
            continue
        item = {"type": f.type, "page": f.page, "x": f.x, "y": f.y, "w": f.w, "h": f.h, "text": None, "image": None}
        if f.type == "signature":
            if r.signature_key:
                item["image"] = storage.load(r.signature_key)
            else:
                item["text"] = r.signature_text or r.name
                item["script"] = True
            if r.stamp_key:  # official stamp overlapping the signature (services.stamps)
                if r.id not in seals:
                    seals[r.id] = storage.load(r.stamp_key)
                out.append({**item, "type": "seal", "image": seals[r.id], "text": None, "script": False})
        elif f.type == "initials":
            if f.value.startswith("img:"):
                item["image"] = storage.load(f.value[4:])
            else:
                item["text"], item["script"] = f.value, True
        elif f.type == "checkbox":
            item["text"] = "X"
        else:
            item["text"] = f.value
        out.append(item)
    return out
