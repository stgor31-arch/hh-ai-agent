#!/bin/sh
set -eu

: "${PYTHON_BASE_IMAGE:?set digest-pinned Python base image}"
: "${REDIS_BASE_IMAGE:?set digest-pinned Redis base image}"
: "${HH_IMAGE_REGISTRY:?set destination registry namespace}"
: "${HH_IMAGE_TAG:?set immutable release tag}"

HH_RELEASE_ENV=${HH_RELEASE_ENV:-/etc/hh-auth/release.env}

for base in "$PYTHON_BASE_IMAGE" "$REDIS_BASE_IMAGE"; do
  case "$base" in
    *@sha256:????????????????????????????????????????????????????????????????) ;;
    *) echo "base images must be digest-pinned" >&2; exit 2 ;;
  esac
done

test -d "$(dirname "$HH_RELEASE_ENV")"
test -w "$(dirname "$HH_RELEASE_ENV")"
umask 077
release_tmp=$(mktemp "${HH_RELEASE_ENV}.tmp.XXXXXX")
trap 'rm -f "$release_tmp"' EXIT INT TERM

build_and_report() {
  name=$1
  dockerfile=$2
  variable=$3
  build_arg=$4
  build_base=$5
  reference="${HH_IMAGE_REGISTRY}/${name}:${HH_IMAGE_TAG}"
  docker buildx build --pull --push \
    --build-arg "${build_arg}=${build_base}" \
    --file "$dockerfile" --tag "$reference" .
  digest=$(docker buildx imagetools inspect "$reference" \
    --format '{{.Manifest.Digest}}')
  case "$digest" in
    sha256:????????????????????????????????????????????????????????????????) ;;
    *) echo "registry did not return a sha256 digest for $reference" >&2; exit 3 ;;
  esac
  printf '%s=%s/%s@%s\n' \
    "$variable" "$HH_IMAGE_REGISTRY" "$name" "$digest" >> "$release_tmp"
}

build_and_report hh-auth-redis ops/hh-auth-redis/Dockerfile REDIS_IMAGE \
  REDIS_BASE_IMAGE "$REDIS_BASE_IMAGE"
build_and_report hh-auth-browser ops/hh-auth-browser/Dockerfile HH_BROWSER_IMAGE \
  PYTHON_BASE_IMAGE "$PYTHON_BASE_IMAGE"
build_and_report hh-auth-gateway ops/hh-auth-gateway/Dockerfile HH_GATEWAY_IMAGE \
  PYTHON_BASE_IMAGE "$PYTHON_BASE_IMAGE"
build_and_report hh-auth-orchestrator ops/hh-auth-orchestrator/Dockerfile \
  HH_ORCHESTRATOR_IMAGE PYTHON_BASE_IMAGE "$PYTHON_BASE_IMAGE"
build_and_report hh-auth-egress ops/hh-auth-egress/Dockerfile HH_EGRESS_IMAGE \
  PYTHON_BASE_IMAGE "$PYTHON_BASE_IMAGE"

chmod 0600 "$release_tmp"
mv "$release_tmp" "$HH_RELEASE_ENV"
trap - EXIT INT TERM
echo "Installed immutable image digests: $HH_RELEASE_ENV"
