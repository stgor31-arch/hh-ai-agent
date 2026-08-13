#!/bin/sh
set -eu

if [ "$#" -lt 2 ]; then
    echo "usage: run-with-heartbeat.sh service command..." >&2
    exit 64
fi

service_name=$1
shift
: "${READY_DIR:=/tmp/service-ready}"
: "${READINESS_TIMEOUT_SECONDS:=60}"
case "$READINESS_TIMEOUT_SECONDS" in
    ''|*[!0-9]*) echo "READINESS_TIMEOUT_SECONDS must be numeric" >&2; exit 64 ;;
esac
ready_file="$READY_DIR/$service_name.ready"
service_pid=

cleanup() {
    if [ -n "$service_pid" ]; then
        kill "$service_pid" 2>/dev/null || true
        wait "$service_pid" 2>/dev/null || true
    fi
    rm -f "$ready_file"
}
trap cleanup EXIT INT TERM

mkdir -p "$READY_DIR"
rm -f "$ready_file"
"$@" &
service_pid=$!

elapsed=0
while [ ! -f "$ready_file" ]; do
    if ! kill -0 "$service_pid" 2>/dev/null; then
        if wait "$service_pid"; then
            exit 70
        else
            exit $?
        fi
    fi
    if [ "$elapsed" -ge "$READINESS_TIMEOUT_SECONDS" ]; then
        echo "service readiness timeout" >&2
        exit 70
    fi
    sleep 1
    elapsed=$((elapsed + 1))
done

if wait "$service_pid"; then
    exit 0
else
    exit $?
fi
