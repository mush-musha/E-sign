"""Demo seeding runs once and never sends real e-mails."""
from app.cli import seed
from app.extensions import db
from app.models import EmailMessage, MailConfig


def test_seed_once_without_sending(app):
    db.session.add(MailConfig(client_id=None, host="smtp.test", port=587, security="starttls",
                              from_email="no-reply@catics.tg", enabled=True))
    db.session.commit()
    seed(4)
    assert db.session.query(EmailMessage).count() > 0
    assert db.session.query(EmailMessage).filter(EmailMessage.status != "logged").count() == 0
    n = db.session.query(EmailMessage).count()
    app.config.pop("MESSAGES_SUPPRESSED", None)
    seed(4)  # second start: skipped
    assert db.session.query(EmailMessage).count() == n
