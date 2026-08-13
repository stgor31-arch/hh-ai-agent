#!/bin/sh
set -eu

: "${NGINX_KEY_FILE:=/run/secrets/privkey.pem}"
: "${NGINX_CERT_FILE:=/run/secrets/fullchain.pem}"
: "${NGINX_CONFIG_FILE:=/etc/nginx/nginx.conf}"
: "${NGINX_EXPECTED_UID:=101}"
: "${NGINX_EXPECTED_GID:=101}"

metadata() {
    stat -c '%u:%g:%a' "$1" 2>/dev/null ||
        stat -f '%u:%g:%Lp' "$1"
}

require_regular_readable() {
    label=$1
    path=$2
    if [ -L "$path" ] || [ ! -f "$path" ]; then
        echo "$label must be a regular non-symlink file" >&2
        exit 78
    fi
    if [ ! -r "$path" ]; then
        echo "$label is unreadable" >&2
        exit 78
    fi
}

require_regular_readable "TLS private key" "$NGINX_KEY_FILE"
key_metadata=$(metadata "$NGINX_KEY_FILE") || {
    echo "TLS private key metadata is unavailable" >&2
    exit 78
}
if [ "$key_metadata" != "$NGINX_EXPECTED_UID:$NGINX_EXPECTED_GID:400" ]; then
    echo "TLS private key permissions or ownership are unsafe" >&2
    exit 78
fi

require_regular_readable "TLS certificate" "$NGINX_CERT_FILE"
cert_metadata=$(metadata "$NGINX_CERT_FILE") || {
    echo "TLS certificate metadata is unavailable" >&2
    exit 78
}
if [ "$cert_metadata" != "$NGINX_EXPECTED_UID:$NGINX_EXPECTED_GID:444" ]; then
    echo "TLS certificate permissions or ownership are unsafe" >&2
    exit 78
fi

require_regular_readable "nginx config" "$NGINX_CONFIG_FILE"
config_metadata=$(metadata "$NGINX_CONFIG_FILE") || {
    echo "nginx config metadata is unavailable" >&2
    exit 78
}
config_mode=${config_metadata##*:}
group_mode=${config_mode%?}
group_mode=${group_mode#?}
other_mode=${config_mode#??}
case "$group_mode$other_mode" in
    *2*|*3*|*6*|*7*)
        echo "nginx config permissions are unsafe" >&2
        exit 78
        ;;
esac
if [ -w "$NGINX_CONFIG_FILE" ]; then
    echo "nginx config must not be writable by the runtime user" >&2
    exit 78
fi

if [ "${NGINX_DRY_RUN:-0}" = "1" ]; then
    exit 0
fi
exec /docker-entrypoint.sh "$@"
