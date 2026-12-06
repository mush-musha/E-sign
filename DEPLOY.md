# Going live with CATICS-SIGN

This guide takes the platform from your laptop to a server that real clients can use safely.
Allow about two hours, plus the time your certificate provider needs.

After each step, open **Settings › System health** (super admin): it shows in green, amber or red
what is ready and what is left.

## 1. A server

- A Linux VPS or on-premise server: 2 vCPU, 4 GB RAM, 40 GB disk is enough to start
  (Ubuntu 24.04, Debian 12, Fedora or Rocky Linux).
- Install Docker Engine and the Compose plugin: <https://docs.docker.com/engine/install/>.
- Open ports **80** and **443** to the internet (and 22 for your own SSH access). Keep 8000 closed.

## 2. A domain

Create a DNS **A record** (and AAAA if you have IPv6) pointing a name such as
`sign.your-company.tg` to the server's public IP address. Wait until `ping sign.your-company.tg`
answers with that address.

## 3. The code and the settings

```bash
unzip catics-sign.zip && cd catics-sign
cp .env.production.example .env
nano .env        # fill in every <…> value
```

Generate the secrets with the two commands at the top of the file. **Copy `ENCRYPTION_KEY` and
`POSTGRES_PASSWORD` to a password manager**: the encrypted data cannot be read without them.

## 4. Start with HTTPS and backups

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.prod.yml logs -f caddy app
```

Caddy obtains a Let's Encrypt certificate for your domain within a minute. Then open
`https://sign.your-company.tg`, sign in with `ADMIN_EMAIL` / `ADMIN_PASSWORD`, and:

1. **My account** → change the password, turn on two-step verification.
2. **Settings › General** → require two-step verification for super admins, choose the default
   language (English or French), registration mode and default quota.
3. **Settings › Platform branding** → your logo, icon and name.

Tip: add `alias dc='docker compose -f docker-compose.yml -f docker-compose.prod.yml'` to your shell.

## 5. Backups

The `backup` service saves the database and the documents every night at `BACKUP_HOUR` (UTC) into
the `backups/` folder next to `docker-compose.yml`, keeping `BACKUP_KEEP_DAYS` days.

- Run one now: `dc exec backup /usr/local/bin/backup.sh now`
- **Copy backups off the server** every day (another server, NAS or cloud), for example with
  `rsync` from another machine, or `rclone` (set `BACKUP_RCLONE_REMOTE`). A backup on the same disk
  does not survive a disk failure.
- Restore: `bash scripts/restore.sh backups/db-….sql.gz backups/documents-….tar.gz`
- Test a restore on a spare machine once a quarter.

## 6. The real signing certificate

The development certificate is created automatically for testing; PDF readers do not trust it.
For legally reliable signatures:

1. Buy an organisation (seal) certificate from a qualified trust service provider recognised in
   your jurisdiction, delivered as a PKCS#12 file (`.p12` / `.pfx`) with its password, or in an
   HSM. Also ask for their RFC 3161 timestamp service URL.
2. Copy it into the data volume:
   ```bash
   docker cp signer.p12 $(dc ps -q app):/data/pki/signer.p12
   ```
3. In `.env` set `SIGNING_P12_PASSWORD`, `CERT_VOLUME_TOTAL`, `REQUIRE_TIMESTAMP=true`,
   `AUTO_DEV_PKI=false`, then `dc up -d`.
4. **Settings › Signing certificate** → *Reload from key store*.
5. **Settings › Timestamps & validity**: choose your provider's timestamp service (or DigiCert /
   Sectigo / GlobalSign to start), keep the level on *Long-term (PAdES B-LTA)*, then *Save and test*.
   Click *Upgrade older documents* once to bring documents signed earlier to long-term validity.
   If your CA or TSA chains to a root that is not in the public list, put its PEM in the data
   volume and set `EXTRA_TRUST_ROOTS=/data/pki/extra-roots.pem`.
6. Open a signed PDF in Adobe Reader: the signature panel should show the timestamp and
   "LTV enabled". System health turns green.

## 7. E-mail and SMS

- **Settings › Mail server**: an SMTP account on your own domain (Google Workspace,
  Microsoft 365, Zoho Mail, SendGrid, Mailgun, Amazon SES…). Add SPF and DKIM records for the
  domain, then *Send test*.
- **Settings › SMS & WhatsApp**: Twilio, Africa's Talking or your operator's HTTP API. Use
  *Send test* before enabling it. For WhatsApp, have the message templates approved in Twilio.

## 8. Monitoring

- **Settings › Monitoring & alerts**: enter the e-mail addresses (and mobile numbers for critical
  alerts) of whoever looks after the platform, then *Send a test alert*.
- Add an outside uptime check (UptimeRobot, Better Stack…) on `https://your-domain/api/v1/health`:
  it answers 503 when the database is down, which the platform cannot report itself.
- Optional: create a Sentry project and set `SENTRY_DSN` in `.env` for detailed error reports.

## 9. Personal data

- Under **Settings › Personal data** each organisation sets how long finished documents are kept
  and a privacy contact. Check the legal retention period for your sector first (banking and
  insurance contracts are often kept 10 years after they end).
- Requests arrive from the public *Your data* page, linked from every signing page. Open requests
  are carried out after `ERASURE_GRACE_DAYS` (30) unless an administrator puts them on hold.

## 10. Day-to-day

| Task | Command |
| --- | --- |
| Status | `dc ps` |
| Logs | `dc logs -f app worker` |
| Update to a new version | unzip the new zip over the folder (your `.env` is kept), then `dc up -d --build` |
| Restart | `dc restart app worker` |
| Manual backup | `dc exec backup /usr/local/bin/backup.sh now` |

Updates apply database changes automatically on start. Take a manual backup first.

## Security notes

- Only Caddy is reachable from outside (`APP_BIND=127.0.0.1`).
- Cookies are `Secure` and HSTS is sent when `PUBLIC_BASE_URL` starts with `https://`.
- Sign-ins are slowed after `LOGIN_MAX_FAILURES` failures per e-mail (and 3× that per IP) in 15 minutes.
- Keep the server updated (`unattended-upgrades` on Ubuntu/Debian) and restrict SSH to keys.
