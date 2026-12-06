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
3. *General › Provider*: **GitHub**, choose the repository and the branch `main`.
   *Compose path*: `./docker-compose.dokploy.yml`. Save.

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

## 6. Real signing certificate

Until you have a certificate from a trust service provider, `AUTO_DEV_PKI=true` creates a
development certificate (signatures work, but are not legally recognised). When you receive the
`.p12`:

```bash
# on the server, from the folder where you uploaded signer.p12
docker cp signer.p12 $(docker ps -qf name=catics-sign.*-app-1):/data/pki/signer.p12
```

Set `SIGNING_P12_PASSWORD` to its password and `AUTO_DEV_PKI=false` in *Environment*, redeploy, then
*Settings › Signing certificate › Reload from key store*.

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
