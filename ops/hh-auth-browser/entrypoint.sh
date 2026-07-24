#!/bin/sh
set -eu
umask 077

python -c 'import secrets; print(secrets.token_urlsafe(32))' > /run/hh/display-token
python -c 'import secrets; print(secrets.token_urlsafe(32))' > /run/hh/control-token
display_token="$(sed -n '1p' /run/hh/display-token)"
printf '%s: 127.0.0.1:5900\n' "$display_token" > /run/hh/websockify.tokens
unset display_token

Xvfb :99 -screen 0 1440x900x24 -nolisten tcp &
x11vnc -display :99 -localhost -forever -shared -nopw -quiet &
websockify \
  --web=/usr/share/novnc \
  --token-plugin=TokenFile \
  --token-source=/run/hh/websockify.tokens \
  0.0.0.0:6080 &

export DISPLAY=:99
exec python /opt/hh-browser/session_agent.py
