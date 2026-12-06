# Deploying CATICS-SIGN on Dokploy

Dokploy builds the app from GitHub, runs it with Docker Compose and gives it HTTPS through its
Traefik proxy. Use `docker-compose.dokploy.yml` (database, app, worker, nightly backups).

## 1. Before you start

- A server with Dokploy installed (`curl -sSL https://dokploy.com/install.sh | sh`) – 2 CPU / 4 GB
  RAM is comfortable.
- A domain or sub-domain, e.g. `sign.your-company.tg`, with an **A record** pointing to the
  server's IP.
- This repository on GitHub, and GitHub connected to Dokploy: *Settings › Git › GitHub*
  (Dokploy installs a GitHub App with access to the repository).

## 2. Create the service

1. *Projects › Create project* (e.g. "CATICS-SIGN").
2. In the project: *Create Service › Compose*. Name it `catics-sign`.
3. *General › Provider*: **GitHub**, choose the repository and the branch **`production`**
   (not `main` – see "Releases" below). *Compose path*: `./docker-compose.dokploy.yml`. Save.
   The `production` branch is created by GitHub Actions the first time tests pass on `main`;
   if it is not in the list yet, open the repository's *Actions* tab and wait for the green tick.

## 3. Environment

*Environment* tab: paste the content of `.env.dokploy.example` and replace every `<…>`:

| Variable | Value |
| --- | --- |
| `PUBLIC_BASE_URL` | `https://sign.your-company.tg` (the domain of step 4) |
| `SECRET_KEY` | `python3 -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `ENCRYPTION_KEY` | `python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` – **keep a copy offline**: without it, encrypted data cannot be read |
| `POSTGRES_PASSWORD` | another long random string |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD` | the first super admin (change the password after signing in) |
| `SIGNING_P12_PASSWORD` | a password for the certificate store |

Save. Dokploy writes these to `.env` next to the compose file; the app and worker read it.

## 4. Domain and HTTPS

*Domains › Add domain*:
- Service name: **app**
- Host: `sign.your-company.tg`
- Path `/`, Container port **8000**
- HTTPS **on**, certificate **Let's Encrypt**

## 5. Deploy

Click **Deploy**. The first build takes 3–6 minutes. *Logs* shows the progress; the app is ready when
the app container logs `Database ready.` and Gunicorn starts. Open `https://sign.your-company.tg`
and sign in with `ADMIN_EMAIL` / `ADMIN_PASSWORD`. Then:

- **Settings › System health** lists what is left before going live;
- **Settings › Mail server**: your SMTP account (and Delivery & retries);
- **Settings › Monitoring & alerts**: who is told when something goes wrong;
- **Settings › Timestamps & validity**: choose a timestamp service, *Save and test*.

*Auto deploy* (on by default) redeploys on every push to `main`. The database and documents are in
Docker volumes, so they survive redeploys.

## 6. Signing certificate

Every completed document is sealed with the platform's certificate. Install it in the console:
*Settings › Signing certificate* (super admin):

- **Install certificate** – upload the `.p12` / `.pfx` from your trust service provider and type its
  password. It is checked, stored in the `appdata` volume and used straight away by the app and the
  worker. No file copying or redeploy.
- **Create a temporary test certificate** – while you wait for the real one. Seals work but are not
  legally recognised; the page reminds you until you replace it.

Documents whose sealing failed because no certificate was installed are sealed automatically as
soon as one is installed. (`AUTO_DEV_PKI=true` still creates a test certificate on first start.)

## 7. Backups

The `backup` service writes a database dump and a copy of the documents to the `backups` volume
every night (kept 14 days, `BACKUP_KEEP_DAYS`). Copy them off the server too, e.g. with Dokploy's
*Volume backups* to S3, or `docker run --rm -v <project>_backups:/b alpine tar c /b > backups.tar`.
Restore: `scripts/restore.sh` (see DEPLOY.md).

## 8. Updating

Push to `main` (or click *Deploy*). The database schema upgrades itself on start.

## Troubleshooting

- **Bad gateway / 404**: check the domain points to service `app`, port `8000`, and the app container
  is running (*Logs*).
- **Links in e-mails point to localhost**: `PUBLIC_BASE_URL` is wrong.
- **"ENCRYPTION_KEY is not set" warning**: add it before storing real data.


## Public address in links

Links in e-mails, QR codes on signed PDFs and API answers use the platform's public address.
It follows the domain you use: after you change the domain in Dokploy, sign in once on the new
domain and every new link uses it. To fix it yourself, set it in *Settings › Platform › Public web
address*. `PUBLIC_BASE_URL` is only the starting value.

## Releases: only tested code is deployed

`.github/workflows/ci.yml` runs on every push and pull request:

1. the full test suite twice – on SQLite and on PostgreSQL 16 – with the exact package
   versions in `requirements.lock`;
2. a build of the Docker image and a check of `docker-compose.dokploy.yml`;
3. if everything passes on `main`, it moves the `production` branch to that commit.

Dokploy deploys `production`, so a push that breaks a test never reaches the live site.
Turn on *Autodeploy* in the Dokploy service (General tab) so each green build goes live by itself.

One-time GitHub setting: *Repository › Settings › Actions › General › Workflow permissions* must
allow **Read and write**, or the last step cannot update `production`. Do not commit to
`production` by hand – the next green build overwrites it.

To roll back: in Dokploy, *Deployments* › redeploy an earlier deployment; or in GitHub run
`git push --force origin <good-commit>:production`.

### Upgrading packages

`requirements.txt` lists what the app needs; `requirements.lock` pins the exact versions that were
tested. To upgrade, in a clean virtual environment:

```bash
pip install -r requirements.txt && pip freeze > requirements.lock   # keep the header lines
pip install -r requirements-dev.txt && python -m pytest -q
```

then commit both files – CI tests the new versions before they can be deployed.

## Rate limits

Requests per minute are limited, counted in the database so all app processes share them:

| Variable | Default | Applies to |
| --- | --- | --- |
| `RATE_LIMIT_API` | 600 | API calls per organisation (API key) |
| `RATE_LIMIT_API_SIGN` | 120 | `POST /api/v1/documents/sign` per organisation |
| `RATE_LIMIT_API_PUBLIC` | 60 | API calls without a key, per IP (token, verify) |
| `RATE_LIMIT_PUBLIC` | 30 | form posts on public pages per IP: verify, register, signing links, "Your data", password reset |

Over the limit the answer is `429` with a `Retry-After` header (API: error code `RATE_LIMITED`).
`RATE_LIMITS_ENABLED=false` turns them off. Per-IP limits rely on `TRUST_PROXY=true` (already set
for Dokploy) so the visitor's address is used, not the proxy's.
