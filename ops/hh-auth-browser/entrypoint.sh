#!/bin/sh
set -eu
umask 077

python -c 'import secrets; print(secrets.token_urlsafe(32))' > /run/hh/display-token
python -c 'import secrets; print(secrets.token_urlsafe(32))' > /run/hh/control-token
display_token="$(sed -n '1p' /run/hh/display-token)"
printf '%s: 127.0.0.1:5900\n' "$display_token" > /run/hh/websockify.tokens
unset display_token

export DISPLAY=:99
exec python /opt/hh-browser/supervisor.py
