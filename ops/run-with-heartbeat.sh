#!/bin/sh
set -eu

if [ "$#" -lt 2 ]; then
    echo "usage: run-with-heartbeat.sh service command..." >&2
    exit 64
fi

service_name=$1
shift
service_pid=
python -m ops.heartbeat "$service_name" &
heartbeat_pid=$!

cleanup() {
    if [ -n "$service_pid" ]; then
        kill "$service_pid" 2>/dev/null || true
        wait "$service_pid" 2>/dev/null || true
    fi
    kill "$heartbeat_pid" 2>/dev/null || true
    wait "$heartbeat_pid" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

"$@" &
service_pid=$!
wait "$service_pid"
