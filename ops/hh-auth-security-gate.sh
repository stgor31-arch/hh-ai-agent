#!/bin/sh
set -eu

command -v syft >/dev/null
command -v grype >/dev/null
mkdir -p "${SBOM_OUTPUT_DIR:-artifacts/sbom}"

for item in \
  "browser:${HH_BROWSER_IMAGE:?set digest-pinned HH_BROWSER_IMAGE}" \
  "gateway:${HH_GATEWAY_IMAGE:?set digest-pinned HH_GATEWAY_IMAGE}" \
  "orchestrator:${HH_ORCHESTRATOR_IMAGE:?set digest-pinned HH_ORCHESTRATOR_IMAGE}" \
  "egress:${HH_EGRESS_IMAGE:?set digest-pinned HH_EGRESS_IMAGE}" \
  "redis:${REDIS_IMAGE:?set digest-pinned REDIS_IMAGE}"
do
  name=${item%%:*}
  image=${item#*:}
  case "$image" in
    *@sha256:????????????????????????????????????????????????????????????????) ;;
    *) echo "$name image must be pinned by sha256 digest" >&2; exit 2 ;;
  esac
  output="${SBOM_OUTPUT_DIR:-artifacts/sbom}/hh-auth-${name}.spdx.json"
  syft "$image" -o "spdx-json=$output"
  grype "sbom:$output" --fail-on high
done
