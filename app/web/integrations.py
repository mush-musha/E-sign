"""Integrations: Google Drive (connect, choose the folder for signed copies, pick PDFs to send)."""
from __future__ import annotations

import secrets

from flask import abort, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user

from ..extensions import db
from ..models import Client, DriveConnection
from ..services import gdrive
from . import ADMINS, SENDERS, bp, is_super, roles_required


def _org() -> Client:
    if is_super():
        oid = request.values.get("org", "")
        org = db.session.get(Client, int(oid)) if oid.isdigit() else None
        if org is None:
            abort(404)
        return org
    return current_user.client


def _back(org: Client):
    return redirect(url_for("web.integrations", org=org.id) if is_super() else url_for("web.integrations"))


@bp.get("/integrations")
@roles_required(*ADMINS)
def integrations():
    if is_super() and not request.args.get("org", "").isdigit():
        flash("Open an organisation, then Integrations, to manage its Google Drive.", "info")
        return redirect(url_for("web.organisations"))
    org = _org()
    conn = db.session.query(DriveConnection).filter_by(client_id=org.id).one_or_none()
    folders, folder_error = [], None
    if conn and conn.refresh_token and request.args.get("browse") == "1":
        try:
            folders = gdrive.list_folders(conn, request.args.get("q", ""))
        except gdrive.DriveError as err:
            folder_error = str(err)
    return render_template("web/integrations.html", org=org, conn=conn, configured=gdrive.configured(),
                           folders=folders, folder_error=folder_error, redirect_uri=gdrive.redirect_uri())


@bp.post("/integrations/google-drive/connect")
@roles_required(*ADMINS)
def drive_connect():
    org = _org()
    if not gdrive.configured():
        flash("Google Drive is not configured on this server (GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET).", "error")
        return _back(org)
    state = secrets.token_urlsafe(24)
    session["drive_oauth"] = {"state": state, "org": org.id}
    return redirect(gdrive.authorization_url(state))


@bp.get("/integrations/google-drive/callback")
@roles_required(*ADMINS)
def drive_callback():
    pending = session.pop("drive_oauth", None) or {}
    org = db.session.get(Client, pending.get("org") or 0)
    if org is None or not secrets.compare_digest(pending.get("state", ""), request.args.get("state", "")):
        flash("The Google Drive connection could not be verified. Try again.", "error")
        return redirect(url_for("web.dashboard"))
    if not is_super() and org.id != current_user.client_id:
        abort(403)
    if request.args.get("error"):
        flash(f"Google Drive was not connected: {request.args['error']}.", "error")
        return _back(org)
    try:
        conn = gdrive.complete_connection(org, request.args.get("code", ""), current_user)
        flash(f"Google Drive connected ({conn.account_email or 'account'}). Now choose a folder for signed copies.",
              "success")
    except gdrive.DriveError as err:
        db.session.rollback()
        flash(str(err), "error")
    return _back(org)


@bp.post("/integrations/google-drive/settings")
@roles_required(*ADMINS)
def drive_settings():
    org = _org()
    conn = gdrive.connection(org.id) or abort(404)
    f = request.form
    try:
        if f.get("new_folder", "").strip():
            info = gdrive.create_folder(conn, f["new_folder"].strip())
            conn.folder_id, conn.folder_name = info["id"], info["name"]
        elif f.get("folder"):
            fid, _, name = f["folder"].partition("|")
            if fid == "root":
                conn.folder_id, conn.folder_name = None, None
            else:
                conn.folder_id, conn.folder_name = fid[:120], name[:255] or fid
        if "auto_save_present" in f:
            conn.auto_save = f.get("auto_save") == "on"
        db.session.commit()
        flash("Google Drive settings saved.", "success")
    except gdrive.DriveError as err:
        db.session.rollback()
        flash(str(err), "error")
    return _back(org)


@bp.post("/integrations/google-drive/disconnect")
@roles_required(*ADMINS)
def drive_disconnect():
    org = _org()
    conn = db.session.query(DriveConnection).filter_by(client_id=org.id).one_or_none() or abort(404)
    gdrive.disconnect(conn)
    flash("Google Drive disconnected.", "success")
    return _back(org)


@bp.get("/integrations/google-drive/files.json")
@roles_required(*SENDERS)
def drive_files():
    """PDFs in the organisation's Drive, for the 'From Google Drive' picker on the send page."""
    org_id = int(request.args["org"]) if is_super() and request.args.get("org", "").isdigit() else current_user.client_id
    conn = gdrive.connection(org_id)
    if conn is None:
        return jsonify({"connected": False, "files": []})
    try:
        files = gdrive.list_pdfs(conn, request.args.get("q", ""))
    except gdrive.DriveError as err:
        return jsonify({"connected": True, "error": str(err), "files": []}), 502
    return jsonify({"connected": True, "account": conn.account_email, "files": [
        {"id": f["id"], "name": f.get("name"), "size": int(f.get("size") or 0), "modified": f.get("modifiedTime"),
         "owner": (f.get("owners") or [{}])[0].get("displayName")} for f in files]})
