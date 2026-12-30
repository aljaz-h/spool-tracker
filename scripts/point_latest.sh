#!/usr/bin/env bash
# Points ghcr.io/aljaz-h/spool-tracker:latest at an already published
# version, without building anything: the version's manifest is copied to
# :latest byte for byte, so :latest gets exactly the same digest. Used by
# finish-release.yml (started by hand, see docs/MAINTENANCE.md).
#
# Usage: scripts/point_latest.sh 0.215.2 [--dry-run]
# --dry-run reads the version and prints what :latest would become, and
# writes nothing. Env: REGISTRY_USER + REGISTRY_PASSWORD (needed to write),
# REGISTRY (default https://ghcr.io), IMAGE (default
# aljaz-h/spool-tracker), MAX_TIME (seconds per request, default 30).
set -euo pipefail

VERSION="${1:-}"
DRY_RUN="${2:-}"
REGISTRY="${REGISTRY:-https://ghcr.io}"
IMAGE="${IMAGE:-aljaz-h/spool-tracker}"
MAX_TIME="${MAX_TIME:-30}"

fail() {
  echo "::error::Pointing :latest at $VERSION failed: $1." >&2
  exit 1
}

[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "\"$VERSION\" is not a version like 1.2.3"
[ -z "$DRY_RUN" ] || [ "$DRY_RUN" = --dry-run ] || fail "unknown option $DRY_RUN"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

auth=()
if [ -n "${REGISTRY_USER:-}" ] && [ -n "${REGISTRY_PASSWORD:-}" ]; then
  auth=(--user "$REGISTRY_USER:$REGISTRY_PASSWORD")
elif [ -z "$DRY_RUN" ]; then
  fail "REGISTRY_USER and REGISTRY_PASSWORD are needed to write"
fi
scope="pull"
[ -n "$DRY_RUN" ] || scope="pull,push"

service="${REGISTRY#*://}"
code="$(curl --silent --show-error --max-time "$MAX_TIME" ${auth[@]+"${auth[@]}"} \
  --output "$tmp/token" --write-out '%{http_code}' \
  "$REGISTRY/token?scope=repository:$IMAGE:$scope&service=$service")" || fail "the registry did not answer"
[ "$code" = 200 ] || fail "the sign-in answered HTTP $code"
token="$(sed -n 's/.*"token"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$tmp/token")"
[ -n "$token" ] || fail "the sign-in gave no token"

accept="application/vnd.oci.image.index.v1+json,application/vnd.docker.distribution.manifest.list.v2+json"
accept="$accept,application/vnd.oci.image.manifest.v1+json,application/vnd.docker.distribution.manifest.v2+json"

# The version's manifest, exactly as the registry stores it.
code="$(curl --silent --show-error --max-time "$MAX_TIME" \
  --header "Authorization: Bearer $token" --header "Accept: $accept" \
  --dump-header "$tmp/headers" --output "$tmp/manifest" --write-out '%{http_code}' \
  "$REGISTRY/v2/$IMAGE/manifests/$VERSION")" || fail "the registry did not answer"
[ "$code" = 200 ] || fail "$IMAGE:$VERSION answered HTTP $code (is it published?)"
type="$(tr -d '\r' < "$tmp/headers" | sed -n 's/^[Cc]ontent-[Tt]ype:[[:space:]]*//p' | tail -1)"
[ -n "$type" ] || fail "the manifest came without a content type"
want="sha256:$(sha256sum < "$tmp/manifest" | cut -d' ' -f1)"

if [ -n "$DRY_RUN" ]; then
  echo "Would point :latest at $VERSION ($want, $type). Nothing was written."
  exit 0
fi

code="$(curl --silent --show-error --max-time "$MAX_TIME" --request PUT \
  --header "Authorization: Bearer $token" --header "Content-Type: $type" \
  --data-binary "@$tmp/manifest" --output /dev/null --write-out '%{http_code}' \
  "$REGISTRY/v2/$IMAGE/manifests/latest")" || fail "the registry did not answer the write"
[ "$code" = 201 ] || fail "writing :latest answered HTTP $code"

# Read it back: :latest must now have the version's digest.
code="$(curl --silent --show-error --max-time "$MAX_TIME" \
  --header "Authorization: Bearer $token" --header "Accept: $accept" \
  --output "$tmp/latest" --write-out '%{http_code}' \
  "$REGISTRY/v2/$IMAGE/manifests/latest")" || fail "the registry did not answer the check"
[ "$code" = 200 ] || fail "reading :latest back answered HTTP $code"
got="sha256:$(sha256sum < "$tmp/latest" | cut -d' ' -f1)"
[ "$got" = "$want" ] || fail ":latest is $got, expected $want"
echo ":latest now points at $VERSION ($want)."
