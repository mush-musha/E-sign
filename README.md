# CATICS-SIGN – Multi-tenant Electronic Signature Platform

Flask + PostgreSQL + Docker implementation of the **CATICS-SIGN User Requirements Specification**, extended with
multi-tenancy, interactive BI and Adobe Sign–style agreements.

![Analytics](docs/screenshots/analytics.png)

## What it does

| Area | Features |
| --- | --- |
| **Organisations (multi-tenant)** | Every user, document, template, deposit target, alert, e-mail and audit entry belongs to an organisation. Self-registration (open, approval required or closed) or registration by the super admin. Approve, reject, suspend, reactivate. Per-organisation signature quotas. Branding colour on signing pages, e-mails and signature pages. |
| **Super-admin monitoring** | Organisations console (users, documents, completion rate, open, failures, quota, last activity), organisation detail pages, platform-wide analytics with an organisation comparison, platform settings. |
| **Interactive BI** | Chart.js dashboard: 7 d / 30 d / 90 d / 12 m / custom, day/week/month grouping, click a bar to open those documents, click a channel, template or organisation to filter everything, removable filter chips, live refresh, CSV export. Charts: activity, OBA (any segment) signing rate by channel, conversion funnel, channels, time to sign, status, top templates, organisations. |
| **Agreements (Adobe Sign-style)** | Request signatures from several recipients – signers, approvers, copies (CC) – in order or all at once. E-mail links to a hosted signing page: type, draw or upload a signature. Decline with a reason, delegate to someone else, e-mail code or access code identity checks. Reminders, expiry, cancellation. Bulk send from CSV. Signature page and **certificate of completion** in the sealed PDF; separate audit report download. E-mail outbox. |
| **Instant seal / API signing** | PAdES signature (certified, no changes allowed), RFC 3161 timestamp, initials, custom signature block, QR code, templates, encrypted signatory data, signatory OTP. |
| **Retrieval, deposit, certificate, verification** | As in the URS: by document or signatory ID; SFTP / FTPS / FTP / directory with retries and alerts; certificate serial, validity and volume; public QR page and PDF validation. |
| **English & French** | Every console page, signing page and e-mail in English or French. EN/FR switch in the menu, on the sign-in page and on signing pages; the choice is remembered per user and per recipient. Organisations set the default language of their recipients and e-mails; senders can set it per recipient; the platform has a default. Translations live in `app/i18n/fr.json` (English → French). |
| **SMS & WhatsApp** | Settings › SMS & WhatsApp (super admin): Twilio (SMS + WhatsApp), Africa's Talking, any HTTP SMS gateway, or test mode. Recipients can get a mobile number, *Also send by SMS / WhatsApp* (signing link, reminders, completion notice) and *Verify identity: SMS code*. Messages are in the recipient's language and listed in the outbox. API: `phone`, `notifyBy`, `authMethod: sms_otp`, `language`. |
| **Production readiness** | `docker-compose.prod.yml` adds HTTPS with Caddy (automatic Let's Encrypt) and a nightly backup service (database + documents, retention, optional rclone copy); `scripts/restore.sh`; `.env.production.example`; **DEPLOY.md (own server) or DEPLOY-DOKPLOY.md (Dokploy)** step-by-step guide. Login throttling, secure cookies + HSTS behind HTTPS, worker heartbeat, and **Settings › System health**: a red/amber/green go-live checklist (worker, disk, backups, keys, HTTPS, admin password, 2FA, certificate, timestamps, e-mail, SMS). |
| **Logos** | Super admin: Settings › Platform branding – upload or replace the platform **logo** (sign-in page, menu, platform e-mails), the square **icon** (browser tab / favicon, menu) and the platform **name** and tagline, with a live preview. Each organisation admin replaces or removes its own logo under Settings › Branding & signing (shown in its e-mails, signing pages, sign links and menu). Updated logos appear immediately. |
| **Navigation & settings** | Short main menu (Home, Documents, Templates, Sign links, Contacts, Reports) with a **New** button for every way to send. Everything that configures the organisation or the platform is in one **Settings** area with its own menu: profile & security, users, branding & signing, e-mail, API & webhooks, Google Drive, archive, audit log, outbox, alerts, certificate. |
| **E-mail configuration** | Platform mail server set in the console (presets for Gmail/Workspace, Microsoft 365, Zoho Mail, SendGrid, Mailgun, Amazon SES; password encrypted; *Send test*); `.env` values are the fallback. Each organisation can use its own server, set the sender name, reply-to and footer, and choose notifications: sender when a document is opened or signed, completed copy to every recipient, signed PDF attached. |
| **API & integrations** | Settings › API & webhooks: quick start with a copyable `curl` example, API keys, OAuth client credentials, **webhook endpoints** with event selection (sent, viewed, signed, completed, declined, recalled, expired, archived, failed), test event, pause/delete, HMAC signing secret with verification sample, and a delivery log. |
| **Zoho Sign-style sending** | Home page with what needs attention (waiting for me, waiting for others, expiring, drafts, activity). 4-step wizard: **Add documents** (several PDFs merged, Google Drive or a template) › **Recipients** (sign in order toggle, drag to reorder, signer / approver / copy, identity check) › **Place fields** (drag-and-drop editor: signature, initials, date signed, name, e-mail, company, job title, text, checkbox; per recipient colours, move, resize, required, labels, autosave) › **Review & send** (now or scheduled). Drafts are kept and can be continued. **Sign myself** for documents you sign yourself. |
| **Guided signing** | Signers see the fields on the pages: *Start* jumps to each field, *Adopt your signature* (type / draw / upload) and initials once, date, name and e-mail fill themselves, progress bar, *Finish*. Values are stamped on the pages of the sealed PDF; the certificate of completion is appended. |
| **Documents & templates** | Document list with Zoho tabs (All, Drafts, Waiting for me, In progress, Scheduled, Completed, Declined, Expired, Recalled, Failed), folders and bulk move. Templates with **roles** (e.g. Employee, HR manager) and fields per role; *Use* a template to fill in the people and send. |
| **Google Drive** | Each organisation connects its Google Drive (OAuth). Senders pick PDFs straight from Drive; completed, sealed documents are saved to a chosen Drive folder automatically (switchable per document or per sign link). Errors raise an alert. |
| **Sign links + QR codes** | Public, reusable signing forms built from a template or a PDF, with a link and a QR code (SVG/PNG). Template fields become questions; optional e-mail code, countersigner, response limit, end date, pause/resume. Each response becomes its own agreement. |
| **Branding & signer experience** | Logo, colour, e-mail sender name, reply-to and footer used in e-mails and on signing pages, with live previews. Per organisation: allowed ways to sign (type, draw, upload), lock the typed name, allow or forbid decline and delegation – enforced on the server. |
| **Contacts & scheduling** | Address book with search, CSV import/export and autocomplete when adding recipients; recipients are saved automatically. "Add me". Schedule an agreement for a later date and time (console or API `sendAt`); send now or cancel while scheduled. |
| **Registration review (KYB)** | Self-registering organisations attach their business registration certificate, representative ID and tax ID (can be made mandatory). The super admin opens, accepts or rejects each document from the organisation page. |
| **Long-term validity (PAdES B-LTA)** | Settings › Timestamps & validity (super admin): choose a timestamp authority (DigiCert, Sectigo, GlobalSign, FreeTSA or your provider's, with optional login) and the level. At B-LTA every sealed PDF carries a trusted timestamp, the certificate chain and revocation data (OCSP/CRL) and an archive timestamp, so it still verifies after the signing certificate expires. The worker renews archive timestamps before the timestamp service's certificate expires (`LTV_RENEW_DAYS`) and can upgrade older documents; earlier versions keep verifying by hash. The verify page shows the level and each archive timestamp. |
| **Personal data** | Public **Your data** page (`/privacy`, linked from every signing page): a person proves their e-mail with a code, downloads everything held about them (ZIP: JSON + the signed PDFs) and asks each organisation to erase it. Organisations get a queue (Settings › Personal data): erase now (optionally deleting finished documents), put on hold or decline with a reason sent to the person; open requests are carried out automatically after `ERASURE_GRACE_DAYS`. Export a person's data for requests received by letter. **Retention**: delete finished documents after 1–10 years or N days. Users download their own data and request deletion of their account under My account. |
| **Signed PDF in French** | The signature page, the certificate of completion (headings, recipient lines, event history, dates) and the API signature block are written in the document's language: the organisation's language by default, chosen per document in the wizard, per bulk send, or with `"language": "fr"` in the API. The audit report can be downloaded in either language. |
| **Monitoring & alerts** | Settings › Monitoring & alerts (super admin): alerts are e-mailed at once to chosen addresses (default: super admins) and, for critical ones, sent by SMS; hourly cap; organisation admins get their own organisation's alerts. Watched: worker stopped, e-mails/SMS failing, **bounced e-mails** (the sender is told), signing failures, disk space, missing backups, failing webhooks and deposits, certificate quota/expiry, unexpected application errors (grouped, with traceback, *mark fixed*). Optional Sentry (`SENTRY_DSN`) and an uptime URL (`/api/v1/health`). |
| **Bulk send** | Upload a PDF or a template (including templates with roles and placed fields) and an **Excel or CSV** list (up to 2,000 rows). Columns are matched automatically (English and French names), every row is checked before sending (missing/invalid e-mail, phone, duplicates), roles can be the same person for every row (e.g. the HR manager). Sending runs in the background with live progress; stop, recall unsigned, remind everyone who hasn't signed, retry failed rows, download results. Interrupted sends resume automatically. |
| **Template library** | Five ready-made English templates shared with every organisation: employment contract, mutual NDA, service agreement, loan agreement, residential lease – roles, signing order and fields (blanks, initials on every page, signature, name, date) already placed. Organisation admins can *Copy & edit* one. Installed by `flask init-db` (or `flask install-templates --force`). Starting points – have them reviewed for your country. |
| **Main organisation** | `flask init-db` creates **CATICS** as the platform's own organisation (`MAIN_ORG_NAME`, `MAIN_ORG_CODE`). It is listed first, chosen by default when the super admin sends, and cannot be suspended, rejected or deleted. Other organisations can be deleted by the super admin from their page (type the code to confirm): users, documents and files, templates, contacts and settings are removed; the audit log keeps a record. |
| **Deleting documents** | Super admins only: *Delete* on a document, *Delete selected* in the Documents list, or Platform settings › *Delete documents* (one organisation or all; all, finished only or drafts only; type DELETE to confirm). Files and records are erased; each deletion stays in the audit log. |
| **Demo data removal** | Platform settings › *Remove demo data* (or `flask remove-demo`): deletes the seeded organisations, users, documents and template, keeps anything you created (a demo organisation holding your own documents is kept), and stops `SEED_DEMO` from creating them again. |
| **Test FTP server** | `bash start-test-ftp.sh [ORG_CODE…]` (next to the zip) starts a local FTP server (`docker compose --profile ftp up -d ftp`) and adds a "Local test FTP" deposit target (host `ftp`, user/password `deposit`) to CATICS or the given organisations, then tests it (`flask deposit-test-ftp`). Deposited PDFs appear in `catics-sign/ftp-data/<year>/<month>/`. |
| **Forgotten password** | *Forgot password?* on the sign-in page e-mails a one-time link (valid 1 hour, unusable after the password changes) to choose a new password; the same answer is shown whether or not the address has an account; at most 5 links per address per hour; the user is told by e-mail when the password changes. Every password field has an eye button to show or hide what was typed. |
| **Security** | Two-step verification (TOTP authenticator apps + one-time recovery codes), required per organisation or for super admins. Long-lived, revocable API keys (`Bearer csk_…`) with last-used tracking. Encryption at rest, hash-chained audit log, CSRF, strict CSP (no inline script/style), tenant isolation, role-based access, idempotency. |

### Roles

| Role | Can |
| --- | --- |
| Super admin | Everything, for every organisation: organisations, approvals, quotas, platform settings, certificate |
| Organisation admin | Their organisation: users, API keys, 2FA policy, branding, Google Drive, verification documents, templates, deposit targets, outbox, audit log, sending |
| Sender | Request signatures, bulk send, sign links, contacts, instant seal; see documents and analytics |
| Analyst | Analytics and documents (read only) |
| Auditor | Documents and audit log (read only) |

---

## Run it

```bash
cp .env.example .env
docker compose up --build                 # app + worker + PostgreSQL → http://localhost:8000
docker compose --profile dev up --build   # also a test SFTP server and a test mail server (http://localhost:8025)
```

The first start creates the database, the super admin, a **development** signing certificate and demo data. The
demo data has three organisations with documents and agreements, plus one organisation awaiting approval.

| Who | Login | Password |
| --- | --- | --- |
| Super admin | `admin@catics.local` | `admin12345` (from `.env`) |
| Organisation admins | `admin@demo.example`, `admin@atlb.example`, `admin@telco.example` | `demo-password` |
| Senders / analysts | `sender@demo.example`, `analyst@telco.example`, … | `demo-password` |

Demo API credentials are in the logs: `docker compose logs app | grep "Demo API credentials"`.

**Try the signing flow.** Go to **Request signatures**, upload a PDF and add yourself as a recipient. Without an SMTP
server, the e-mail goes to **E-mail outbox**: open it and click *Review and sign*. To see real e-mails, run the dev
profile and set `SMTP_HOST=mailpit`, `SMTP_PORT=1025` and `SMTP_STARTTLS=false` in `.env`.

**Upgrading from version 1.** Just rebuild: `flask init-db` runs on start and adds the new tables and columns in
place. The former `admin` account becomes super admin.

---

## API

Full contract: `GET /api/v1/openapi.yaml`. Authenticate with your organisation's credentials (organisation admins
find them under **Settings & API**).

```bash
B=http://localhost:8000/api/v1
TOKEN=$(curl -s -X POST $B/auth/token -d client_id=cs_xxx -d client_secret=yyy | jq -r .access_token)

# Send an agreement to two people, in order, the second with an access code
curl -s -X POST $B/agreements -H "Authorization: Bearer $TOKEN" -H "Idempotency-Key: lease-42" \
  -H 'Content-Type: application/json' -d '{
    "title": "Lease agreement",
    "document": "'"$(base64 -w0 lease.pdf)"'",
    "routing": "sequential",
    "message": "Please sign before Friday",
    "reminderEveryDays": 2, "expiresInDays": 14, "initials": true,
    "recipients": [
      {"name": "Awa Koné", "email": "awa@example.com", "segment": "OBA"},
      {"name": "Yao Mensah", "email": "yao@example.com", "role": "approver", "authMethod": "access_code", "accessCode": "7788"},
      {"name": "Legal", "email": "legal@example.com", "role": "cc"}
    ],
    "callbackUrl": "https://your-system.example/webhooks/catics"
  }'

curl -s -H "Authorization: Bearer $TOKEN" $B/agreements/<documentId>          # who has viewed / signed
curl -s -X POST -H "Authorization: Bearer $TOKEN" $B/agreements/<documentId>/remind
curl -s -H "Authorization: Bearer $TOKEN" $B/agreements/<documentId>/audit-report -o audit.pdf
curl -s -H "Authorization: Bearer $TOKEN" $B/documents/<documentId> -o signed.pdf   # when completed
```

These URS endpoints are unchanged: `POST /documents/sign` (instant seal), `sign-from-template`, `sign/batch`,
retrieval, `stats/*`, `certificate*`, `verify` and deposit.

---

## Configuration (`.env`)

| Variable | Purpose |
| --- | --- |
| `SECRET_KEY`, `ENCRYPTION_KEY` | Sessions/tokens, and encryption of personal data and documents. Set both before going live and back up `ENCRYPTION_KEY`. |
| `REGISTRATION_MODE` | `approval` (default), `open` or `closed`. The super admin can change it in Platform settings. |
| `SMTP_*`, `MAIL_FROM*` | E-mail delivery. Without them, e-mails stay in the outbox. |
| `AGREEMENT_DEFAULT_EXPIRY_DAYS`, `SCHEDULER_INTERVAL_SECONDS` | Agreement defaults and how often the worker runs. |
| `SIGNING_P12_PATH`, `SIGNING_P12_PASSWORD`, `TSA_URL` | Signing certificate and timestamp authority. |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_STARTTLS`, `SMTP_SSL`, `MAIL_FROM`, `MAIL_FROM_NAME` | Optional fallback mail server. Easier: set it in the console under Settings › Mail server (super admin), which takes priority. |
| `SIGNATURE_LEVEL`, `TSA_USERNAME`, `TSA_PASSWORD`, `LTV_RENEW_DAYS`, `EXTRA_TRUST_ROOTS` | Long-term validity defaults (the console setting wins): `LTA` / `T` / `B`; timestamp login; renew archive timestamps N days before the TSA certificate expires (365); a PEM file of extra trusted roots (national CA, private TSA). |
| `ERASURE_GRACE_DAYS` | Days before an open erasure request is carried out automatically (30). |
| `SENTRY_DSN`, `SENTRY_ENVIRONMENT` | Optional error tracking in Sentry, on top of the built-in error list. |
| `PUBLIC_BASE_URL` | Used in e-mail links, QR codes and verification pages. Set it to your public address. |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | Google Drive. In the Google Cloud console enable the **Google Drive API**, create an OAuth client of type *Web application* with the redirect URI `PUBLIC_BASE_URL/integrations/google-drive/callback`. Optional `GOOGLE_REDIRECT_URI` overrides it. |

The **worker** container runs `flask scheduler`. It sends scheduled agreements when their time comes, sends reminders, expires overdue agreements, resumes stuck
deposits, bulk sends and failed e-mails, runs the monitoring checks, renews archive timestamps, carries out due erasure requests and applies retention rules.

### Before going live
1. Set `SECRET_KEY` and `ENCRYPTION_KEY`, change `ADMIN_PASSWORD`, then turn on two-step verification for your super admin account (My account) and require it in Platform settings. Set `SEED_DEMO=false`, `OTP_DEBUG=false` and `AUTO_DEV_PKI=false`.
2. Mount the qualified certificate from your accredited trust service provider at `/data/pki/signer.p12` (or switch `get_signer()` to the HSM), then run `flask sync-cert`. Set `TSA_URL` and `REQUIRE_TIMESTAMP=true`.
3. Configure SMTP and `PUBLIC_BASE_URL`. Put a TLS reverse proxy in front and set `SESSION_COOKIE_SECURE=true`.
4. Back up the `pgdata` and `appdata` volumes daily.

---

## Tests

```bash
docker compose exec app pytest -q          # or locally: TEST_DATABASE_URL=postgresql+psycopg2://… pytest -q
```

There are 112 tests:
- **URS acceptance criteria:** signing, tampering, idempotency, templates, OTP, isolation, OBA statistics, quota, deposits, batch and audit chain.
- **Agreements:** in-order and all-at-once routing, placement, decline, delegate, cancel, access code and e-mail code, reminders, expiry and organisation quota.
- **Multi-tenancy:** self-registration and approval, open and closed modes, tenant isolation in the console and the BI, suspended organisations.
- **Browser flows:** BI data, agreements API, web signing ceremony, console send and bulk send.
- **Languages, SMS, production:** French pages and e-mails, language choice per user / recipient / organisation / platform, SMS & WhatsApp invitations and SMS codes (providers mocked), login throttling, HTTPS cookies and HSTS, health page and backups view.
- **Settings:** platform and organisation mail servers (SMTP mocked), test e-mails, notification options and PDF attachment, API keys and webhooks with event filters and delivery log, settings navigation.
- **Zoho flows:** wizard with placed fields and guided signing to a sealed PDF with the values on the pages, Sign Myself, drafts, folders, tabs, Home, templates with roles, delegation keeps fields.
- **Version 8:** PAdES B-LTA signing with a test timestamp authority, upgrade and archive-timestamp renewal (old hashes still recognised); French signature page, certificate and API block; the Your data page, export ZIP, erasure queue (hold, decline, automatic), account deletion, retention; alert e-mails/SMS, hourly cap, periodic checks, worker watchdog, error grouping, bounces; bulk send from Excel/CSV with French column names, role templates with a fixed role, failure retry, resume and tenant isolation.
- **Version 3:** two-step verification and recovery codes, required 2FA, API keys, contacts and CSV import, scheduled sending (API and console), sign links (limits, countersigner, QR), branding and enforced signer options, registration documents, Google Drive connect / pick / save (Google API mocked).

## Layout

```
app/api/                 REST API v1 (URS endpoints + agreements)
app/web/                 bi.py (analytics) · orgs.py (organisations, registration, settings) · sending.py (agreements,
                         bulk, outbox) · signing.py (public signing ceremony) · views.py (documents, templates, users…)
                         links.py (sign links) · contacts.py · integrations.py (Google Drive) · branding.py (branding,
                         API keys, KYB documents) · account.py (profile, password, 2FA) · wizard.py (send wizard,
                         Sign Myself, drafts, folders, template roles) · home.py
app/static/js/           app.js (console) · editor.js (field editor) · sign.js (guided signing)
app/services/            agreements · agreement_pdf · signing · pdf_tools · pki · deposit · mailer · scheduler · stats
                         gdrive (Google Drive) · twofa (TOTP) · qr · fields (placed fields) · ltv (timestamps,
                         B-LTA, renewal) · privacy (export, erasure, retention) · alerts (monitoring) · bulk
                         (spreadsheet sends) · pdf_text (PDF wording in English / French)
app/static/vendor/       Chart.js 4.4.7 (MIT), served locally
app/schema.py            additive schema upgrades on start
```

## Known limitations
- The quick send form (`/send/quick`), bulk send and the API still use a signature page unless the API gives `placement`; placed fields come from the wizard or from templates with roles.
- E-mail one-time codes work. SMS delivery needs a gateway plugged into `services/agreements.issue_email_otp` / `signing._issue_otp`.
- Schema upgrades are additive only. Adopt Alembic before renaming columns.
- Long-term validity embeds revocation data only when the signing CA publishes OCSP/CRL; the development certificate has none (it is still B-LTA, with an archive timestamp).
- Bounces are detected when the mail server refuses an address while sending. Bounces reported later by e-mail (delivery-failure messages) are not read.
- Erasure keeps the audit log (tamper-evident) and the signed PDFs unless the organisation deletes the documents: signed PDFs cannot be edited without breaking the signature.
- Alert messages are stored in English.
