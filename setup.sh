#!/usr/bin/env bash
# One-shot setup: writes a working .env (random secret key, DB password and
# first admin password,
# prompts for the hostname you'll browse Spool through) and brings the
# stack up. Safe to re-run - it never overwrites an existing .env.
set -euo pipefail
cd "$(dirname "$0")"
NEW_ADMIN_PASSWORD=""

if [ -f .env ]; then
  echo ".env already exists - leaving it alone. Delete it first if you want setup.sh to regenerate it."
else
  rand_hex() { openssl rand -hex "$1" 2>/dev/null || head -c "$1" /dev/urandom | od -An -tx1 | tr -d ' \n'; }
  SECRET_KEY="$(rand_hex 32)"
  DB_PASSWORD="$(rand_hex 32)"
  NEW_ADMIN_PASSWORD="$(rand_hex 12)"

  # Checked before .env exists: a value that came out empty or only zeros
  # (no working random source) must never end up in a new install.
  for pair in "DJANGO_SECRET_KEY:${SECRET_KEY}" "DB_PASSWORD:${DB_PASSWORD}" "ADMIN_PASSWORD:${NEW_ADMIN_PASSWORD}"; do
    name="${pair%%:*}"
    value="${pair#*:}"
    if [ -z "$value" ] || [ -z "$(printf '%s' "$value" | tr -d '0')" ]; then
      echo "Could not make a random ${name} (it came out empty or only zeros). Nothing was written." >&2
      echo "Install openssl, or make sure /dev/urandom works, then run setup.sh again." >&2
      exit 1
    fi
  done

  read -rp "Hostname/IP you'll access Spool through [localhost]: " ALLOWED_HOST
  ALLOWED_HOST="${ALLOWED_HOST:-localhost}"

  cp .env.example .env

  # Portable in-place sed (BSD sed on macOS needs -i '', GNU sed needs -i)
  sedi() { sed -i.bak "$1" .env && rm -f .env.bak; }
  sedi "s#^DJANGO_SECRET_KEY=.*#DJANGO_SECRET_KEY=${SECRET_KEY}#"
  sedi "s#^DB_PASSWORD=.*#DB_PASSWORD=${DB_PASSWORD}#"
  sedi "s#^DATABASE_URL=.*#DATABASE_URL=postgres://spool:${DB_PASSWORD}@db:5432/spool#"
  sedi "s#^DJANGO_ALLOWED_HOSTS=.*#DJANGO_ALLOWED_HOSTS=${ALLOWED_HOST}#"
  sedi "s#^ADMIN_PASSWORD=.*#ADMIN_PASSWORD=${NEW_ADMIN_PASSWORD}#"

  echo "Wrote .env with a random DJANGO_SECRET_KEY, DB_PASSWORD and ADMIN_PASSWORD."
  echo "Edit .env now if you want Trakt/Simkl/TMDB integration or HTTPS via a reverse proxy - see docs/CONFIGURATION.md."
fi

echo "Starting Spool (this builds the image and runs migrations - first run can take a minute or two)..."
docker compose up -d --build

echo
echo "Done. Once 'docker compose ps' shows all five services healthy, open http://<the host you entered>:8000"
if [ -n "${NEW_ADMIN_PASSWORD:-}" ]; then
  echo "and sign in as 'admin' with this password (shown only now; you choose your own username and password at the first sign-in):"
  echo
  echo "    ${NEW_ADMIN_PASSWORD}"
  echo
else
  echo "and sign in with ADMIN_USERNAME/ADMIN_PASSWORD from your existing .env - see docs/QUICKSTART.md's First login section."
fi
