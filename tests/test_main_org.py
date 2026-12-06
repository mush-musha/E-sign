"""CATICS as the main organisation."""
from app.cli import ensure_main_org
from app.extensions import db
from app.models import Client

from .test_tenancy import csrf, login


def test_main_org_created_once_listed_first_and_protected(app):
    from app.cli import make_client

    make_client("Aardvark Bank", "AARD")
    main = ensure_main_org()
    assert main.name == "CATICS" and main.code == "CATICS" and main.is_main and main.status == "active"
    assert ensure_main_org().id == main.id and db.session.query(Client).filter_by(is_main=True).count() == 1
    c = app.test_client()
    login(c, "admin@test.local", "password1234")
    page = c.get("/organisations").data.decode()
    assert page.index("CATICS") < page.index("Aardvark Bank") and ">Main</span>" in page
    # default choice when the super admin sends: first option of the organisation list
    send = c.get("/send").data.decode()
    assert send.index(f'value="{main.id}"') < send.index("Aardvark Bank")
    r = c.post(f"/organisations/{main.id}/suspend", data={"_csrf": csrf(c, f"/organisations/{main.id}")},
               follow_redirects=True)
    assert b"main organisation" in r.data
    db.session.refresh(main)
    assert main.status == "active"


def test_delete_organisation(app, api_client):
    from app.models import Document, Template, User

    from .test_features_v3 import _org_admin
    from .conftest import make_pdf
    from app.services import agreements

    oa, boss, org = _org_admin(app, api_client)
    agreements.create(org, pdf=make_pdf(1), title="X", recipients=[{"name": "Ama Doe", "email": "a@x.tg"}])
    oid, code = org.id, org.code
    main = ensure_main_org()
    c = app.test_client()
    login(c, "admin@test.local", "password1234")
    assert b"Delete organisation" in c.get(f"/organisations/{oid}").data
    assert b"Delete organisation" not in c.get(f"/organisations/{main.id}").data
    r = c.post(f"/organisations/{oid}/delete", data={"_csrf": csrf(c, f"/organisations/{oid}"), "confirm_text": "x"},
               follow_redirects=True)
    assert b"to confirm" in r.data and db.session.get(Client, oid) is not None
    r = c.post(f"/organisations/{oid}/delete", data={"_csrf": csrf(c, f"/organisations/{oid}"),
                                                     "confirm_text": code.lower()}, follow_redirects=True)
    assert b"was deleted" in r.data
    db.session.expire_all()
    assert db.session.get(Client, oid) is None
    assert db.session.query(Document).filter_by(client_id=oid).count() == 0
    assert db.session.query(User).filter_by(client_id=oid).count() == 0
    r = c.post(f"/organisations/{main.id}/delete", data={"_csrf": csrf(c, f"/organisations/{main.id}"),
                                                         "confirm_text": "CATICS"}, follow_redirects=True)
    assert db.session.get(Client, main.id) is not None
