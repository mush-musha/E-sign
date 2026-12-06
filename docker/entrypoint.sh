#!/bin/sh
# Prepare the database and signing key store, then start the server.
set -e

echo "Waiting for the database..."
python - <<'PY'
import os, sys, time
from sqlalchemy import create_engine, text
url = os.environ.get("DATABASE_URL")
for attempt in range(60):
    try:
        with create_engine(url).connect() as c:
            c.execute(text("SELECT 1"))
        sys.exit(0)
    except Exception as exc:
        print(f"  database not ready ({exc.__class__.__name__}), retrying...")
        time.sleep(2)
sys.exit("Database never became ready")
PY

export FLASK_APP=wsgi

if [ "${ROLE:-web}" = "worker" ]; then
  # The worker waits for the web container to prepare the schema, then runs housekeeping.
  sleep 20
  exec "$@"
fi

flask init-db

if [ ! -f "${SIGNING_P12_PATH:-/data/pki/signer.p12}" ]; then
  if [ "${AUTO_DEV_PKI:-false}" = "true" ]; then
    echo "No signing key store found - generating a DEVELOPMENT certificate (not for production)."
    flask pki-dev
  else
    echo "WARNING: no signing key store at ${SIGNING_P12_PATH:-/data/pki/signer.p12}. Signing will fail until one is mounted."
  fi
fi
if [ -f "${SIGNING_P12_PATH:-/data/pki/signer.p12}" ]; then
  flask sync-cert || echo "WARNING: could not load the signing certificate"
fi

if [ "${SEED_DEMO:-false}" = "true" ]; then
  flask seed-demo --documents "${SEED_DOCUMENTS:-120}" || true
fi

# Resume deposits interrupted by a restart.
(sleep 5 && flask retry-deposits >/dev/null 2>&1 || true) &

exec "$@"
