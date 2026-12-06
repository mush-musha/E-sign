"""Deposit to a real (local, in-process) FTP server, as with the test FTP container."""
import socket
import threading

import pytest

from app.extensions import db
from app.models import DepositTarget, Document

from .conftest import sign_payload

pyftpdlib = pytest.importorskip("pyftpdlib")


@pytest.fixture()
def ftp_server(tmp_path):
    from pyftpdlib.authorizers import DummyAuthorizer
    from pyftpdlib.handlers import FTPHandler
    from pyftpdlib.servers import FTPServer

    root = tmp_path / "ftp"
    root.mkdir()
    auth = DummyAuthorizer()
    auth.add_user("deposit", "deposit", str(root), perm="elradfmw")
    handler = type("H", (FTPHandler,), {"authorizer": auth})
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = FTPServer(("127.0.0.1", port), handler)
    t = threading.Thread(target=server.serve_forever, kwargs={"timeout": 0.2}, daemon=True)
    t.start()
    yield root, port
    server.close_all()


def test_signed_document_is_deposited_by_ftp(client, api_client, ftp_server):
    root, port = ftp_server
    cid, h = api_client
    db.session.query(DepositTarget).filter_by(client_id=cid).update({"is_default": False})
    db.session.add(DepositTarget(client_id=cid, name="Local test FTP", kind="ftp", host="127.0.0.1", port=port,
                                 username="deposit", password="deposit", remote_path="/archive",
                                 subfolder_pattern="{yyyy}", is_default=True))
    db.session.commit()
    body = sign_payload(ref="FTP-1")
    body["deposit"] = "default"
    r = client.post("/api/v1/documents/sign", json=body, headers={**h, "Idempotency-Key": "ftp1"})
    assert r.status_code == 201, r.json
    doc = db.session.query(Document).filter_by(public_id=r.json["data"]["documentId"]).one()
    assert doc.status == "deposited", (doc.status, doc.error_message)
    files = list(root.rglob("*.pdf"))
    assert len(files) == 1 and files[0].parent.parent.name == "archive"
    assert files[0].read_bytes()[:5] == b"%PDF-"
