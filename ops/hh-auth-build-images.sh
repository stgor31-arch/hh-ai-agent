#!/bin/sh
set -eu

: "${PYTHON_BASE_IMAGE:?set digest-pinned Python base image}"
: "${HH_IMAGE_REGISTRY:?set destination registry namespace}"
: "${HH_IMAGE_TAG:?set immutable release tag}"

case "$PYTHON_BASE_IMAGE" in
  *@sha256:????????????????????????????????????????????????????????????????) ;;
  *) echo "PYTHON_BASE_IMAGE must be digest-pinned" >&2; exit 2 ;;
esac

build_and_report() {
  name=$1
  dockerfile=$2
  variable=$3
  reference="${HH_IMAGE_REGISTRY}/${name}:${HH_IMAGE_TAG}"
  docker buildx build --pull --push \
    --build-arg "PYTHON_BASE_IMAGE=$PYTHON_BASE_IMAGE" \
    --file "$dockerfile" --tag "$reference" .
  digest=$(docker buildx imagetools inspect "$reference" \
    --format '{{.Manifest.Digest}}')
  case "$digest" in
    sha256:????????????????????????????????????????????????????????????????) ;;
    *) echo "registry did not return a sha256 digest for $reference" >&2; exit 3 ;;
  esac
  echo "${variable}=${HH_IMAGE_REGISTRY}/${name}@${digest}"
}

build_and_report hh-auth-browser ops/hh-auth-browser/Dockerfile HH_BROWSER_IMAGE
build_and_report hh-auth-gateway ops/hh-auth-gateway/Dockerfile HH_GATEWAY_IMAGE
build_and_report hh-auth-orchestrator ops/hh-auth-orchestrator/Dockerfile HH_ORCHESTRATOR_IMAGE
build_and_report hh-auth-egress ops/hh-auth-egress/Dockerfile HH_EGRESS_IMAGE
