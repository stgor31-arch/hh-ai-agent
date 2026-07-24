#!/bin/sh
set -eu

service_user=${HH_SERVICE_USER:-$(id -un)}
service_group=${HH_SERVICE_GROUP:-$(id -gn "$service_user")}
config_dir=${HH_CONFIG_DIR:-/etc/hh-auth}
runtime_template=${HH_RUNTIME_TEMPLATE:-ops/hh-auth-runtime.env.example}
subgid_file=${HH_SUBGID_FILE:-/etc/subgid}
secret_gid=${HH_SECRET_GID:-20000}
replace=${HH_CONFIG_REPLACE:-0}
root_runner=${HH_SUDO-sudo}
runtime_env="$config_dir/runtime.env"
release_env="$config_dir/release.env"

as_root() {
  if test -n "$root_runner"; then
    "$root_runner" "$@"
  else
    "$@"
  fi
}

id "$service_user" >/dev/null
case "$replace" in
  0|1) ;;
  *) echo "HH_CONFIG_REPLACE must be 0 or 1" >&2; exit 2 ;;
esac
case "$secret_gid" in
  *[!0-9]*|"") echo "HH_SECRET_GID must be numeric" >&2; exit 2 ;;
esac

subgid_entry=$(awk -F: -v user="$service_user" \
  '$1 == user {print $2 ":" $3; exit}' "$subgid_file")
test -n "$subgid_entry"
subgid_start=${subgid_entry%:*}
subgid_count=${subgid_entry#*:}
if test "$secret_gid" -lt 1 || test "$secret_gid" -gt "$subgid_count"; then
  echo "HH_SECRET_GID is outside the service account subgid range" >&2
  exit 2
fi
secret_host_gid=$((subgid_start + secret_gid - 1))
HH_SECRET_HOST_GID=$secret_host_gid

protected_files="$runtime_env
$config_dir/redis-gateway-password
$config_dir/redis-orchestrator-password
$config_dir/gateway-cookie-key"
for target in $protected_files "$release_env"; do
  if as_root test -L "$target"; then
    echo "refusing symlinked HH configuration: $target" >&2
    exit 3
  fi
done
if test "$replace" = 0; then
  for target in $protected_files; do
    if as_root test -e "$target"; then
      echo "refusing to overwrite existing HH configuration: $target" >&2
      exit 4
    fi
  done
fi

as_root install -d -o "$service_user" -g "$service_group" -m 0700 \
  "$config_dir"
if test "$replace" = 1; then
  backup_dir="$config_dir/backup-$(date -u +%Y%m%dT%H%M%SZ)-$$"
  as_root install -d -o "$service_user" -g "$service_group" -m 0700 \
    "$backup_dir"
  for target in $protected_files; do
    if as_root test -e "$target"; then
      as_root cp -p "$target" "$backup_dir/$(basename "$target")"
    fi
  done
fi

temporary=$(mktemp)
cleanup() {
  rm -f "$temporary"
}
trap cleanup EXIT INT TERM
sed \
  -e "s/<container-secret-gid>/$secret_gid/g" \
  -e "s/<host-subgid-range-start>/$subgid_start/g" \
  -e "s/<host-subgid-range-count>/$subgid_count/g" \
  -e "s/<mapped-host-secret-gid>/$HH_SECRET_HOST_GID/g" \
  "$runtime_template" > "$temporary"
as_root install -o "$service_user" -g "$service_group" -m 0600 \
  "$temporary" "$runtime_env"

for target in \
  "$config_dir/redis-gateway-password" \
  "$config_dir/redis-orchestrator-password" \
  "$config_dir/gateway-cookie-key"
do
  openssl rand -base64 48 > "$temporary"
  as_root install -o "$service_user" -g "$secret_host_gid" -m 0640 \
    "$temporary" "$target"
done

if ! as_root test -e "$release_env"; then
  as_root install -o "$service_user" -g "$service_group" -m 0600 \
    /dev/null "$release_env"
fi
as_root chown "$service_user:$service_group" \
  "$config_dir" "$runtime_env" "$release_env"
as_root chmod 0700 "$config_dir"
as_root chmod 0600 "$runtime_env" "$release_env"
for target in \
  "$config_dir/redis-gateway-password" \
  "$config_dir/redis-orchestrator-password" \
  "$config_dir/gateway-cookie-key"
do
  as_root chown "$service_user:$secret_host_gid" "$target"
  as_root chmod 0640 "$target"
done

echo "Installed HH config for $service_user; secret GID $secret_gid maps to host GID $secret_host_gid"
