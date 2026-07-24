#!/bin/sh
set -eu

service_user=${HH_SERVICE_USER:-$(id -un)}
service_group=${HH_SERVICE_GROUP:-$(id -gn "$service_user")}
config_dir=/etc/hh-auth
runtime_env="$config_dir/runtime.env"
release_env="$config_dir/release.env"

sudo install -d -o "$service_user" -g "$service_group" -m 0700 "$config_dir"
sudo install -o "$service_user" -g "$service_group" -m 0600 \
  ops/hh-auth-runtime.env.example "$runtime_env"
sudo install -o "$service_user" -g "$service_group" -m 0600 \
  /dev/null "$release_env"

install_secret() {
  target=$1
  if ! sudo test -e "$target"; then
    temporary=$(mktemp)
    openssl rand -base64 48 > "$temporary"
    sudo install -o "$service_user" -g "$service_group" -m 0600 \
      "$temporary" "$target"
    rm -f "$temporary"
  fi
  sudo chown "$service_user:$service_group" "$target"
  sudo chmod 0600 "$target"
}

install_secret "$config_dir/redis-gateway-password"
install_secret "$config_dir/redis-orchestrator-password"
install_secret "$config_dir/gateway-cookie-key"
sudo chown "$service_user:$service_group" \
  "$config_dir" "$runtime_env" "$release_env"
sudo chmod 0700 "$config_dir"
sudo chmod 0600 "$runtime_env" "$release_env"

echo "Installed private HH runtime configuration for $service_user"
