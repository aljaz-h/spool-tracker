#!/usr/bin/env bash
# Is ghcr.io/aljaz-h/spool-tracker:<VERSION> already published?
#
# Prints "exists" (the registry has it) or "missing" (a clear "not found":
# HTTP 404 with the registry's MANIFEST_UNKNOWN code). Anything else - no
# answer, a timeout, a refused sign-in, a server error, or a 404 that
# doesn't say MANIFEST_UNKNOWN - stops with an error, so a release never
# builds over a version that might already be out.
#
# Usage: scripts/image_tag_state.sh 0.215.2
# Optional: REGISTRY_USER + REGISTRY_PASSWORD (the workflow passes
# github.actor and GITHUB_TOKEN), REGISTRY (default https://ghcr.io),
# IMAGE (default aljaz-h/spool-tracker), MAX_TIME (seconds per request,
# default 20). Reads only; never publishes anything.
set -euo pipefail

VERSION="${1:-}"
REGISTRY="${REGISTRY:-https://ghcr.io}"
IMAGE="${IMAGE:-aljaz-h/spool-tracker}"
MAX_TIME="${MAX_TIME:-20}"

fail() {
  echo "::error::Can't tell whether $IMAGE:$VERSION is published: $1. Stopping so nothing is built over it." >&2
  exit 1
}

[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "\"$VERSION\" is not a version like 1.2.3"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

auth=()
if [ -n "${REGISTRY_USER:-}" ] && [ -n "${REGISTRY_PASSWORD:-}" ]; then
  auth=(--user "$REGISTRY_USER:$REGISTRY_PASSWORD")
fi

service="${REGISTRY#*://}"
code="$(curl --silent --show-error --max-time "$MAX_TIME" ${auth[@]+"${auth[@]}"} \
  --output "$tmp/token" --write-out '%{http_code}' \
  "$REGISTRY/token?scope=repository:$IMAGE:pull&service=$service" 2>"$tmp/err")" \
  || fail "the registry did not answer ($(head -c 200 "$tmp/err"))"
[ "$code" = 200 ] || fail "the sign-in answered HTTP $code"
token="$(sed -n 's/.*"token"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$tmp/token")"
[ -n "$token" ] || fail "the sign-in gave no token"

accept="application/vnd.oci.image.index.v1+json,application/vnd.docker.distribution.manifest.list.v2+json"
accept="$accept,application/vnd.oci.image.manifest.v1+json,application/vnd.docker.distribution.manifest.v2+json"
code="$(curl --silent --show-error --max-time "$MAX_TIME" \
  --header "Authorization: Bearer $token" --header "Accept: $accept" \
  --output "$tmp/body" --write-out '%{http_code}' \
  "$REGISTRY/v2/$IMAGE/manifests/$VERSION" 2>"$tmp/err")" \
  || fail "the registry did not answer ($(head -c 200 "$tmp/err"))"

case "$code" in
  200) echo exists ;;
  404)
    if grep -q '"MANIFEST_UNKNOWN"' "$tmp/body"; then
      echo missing
    else
      fail "HTTP 404 without MANIFEST_UNKNOWN"
    fi
    ;;
  *) fail "the registry answered HTTP $code" ;;
esac
