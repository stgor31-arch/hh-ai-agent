#!/bin/sh
set -eu
umask 077

: "${BACKUP_DIR:=/backups}"
: "${BACKUP_ROOT:=/backups}"
: "${BACKUP_RETENTION_DAYS:=30}"
: "${AGE_RECIPIENT_FILE:?AGE_RECIPIENT_FILE is required}"
: "${AGE_IDENTITY_FILE:?AGE_IDENTITY_FILE is required}"
: "${PGHOST:?PGHOST is required}"
: "${PGPORT:=5432}"
: "${PGUSER:?PGUSER is required}"
: "${PRODUCTION_DATABASE:?PRODUCTION_DATABASE is required}"
: "${PGPASSFILE:?PGPASSFILE is required}"

case "$BACKUP_DIR" in
    "$BACKUP_ROOT"|"$BACKUP_ROOT"/*) ;;
    *) echo "BACKUP_DIR must be under BACKUP_ROOT" >&2; exit 64 ;;
esac
case "$BACKUP_RETENTION_DAYS" in
    ''|*[!0-9]*) echo "BACKUP_RETENTION_DAYS must be numeric" >&2; exit 64 ;;
esac
case "$PRODUCTION_DATABASE" in
    ''|[!a-z]*|*[!a-z0-9_]*) echo "PRODUCTION_DATABASE is invalid" >&2; exit 64 ;;
esac
python -m ops.secret_file_gate "$AGE_RECIPIENT_FILE"
python -m ops.secret_file_gate "$AGE_IDENTITY_FILE"
python -m ops.secret_file_gate "$PGPASSFILE"

mkdir -p "$BACKUP_DIR"
exec 9>"$BACKUP_DIR/.backup.lock"
flock -n 9 || { echo "backup already running" >&2; exit 75; }

timestamp=$(date -u +%Y%m%dT%H%M%SZ)
reservation=$(mktemp "$BACKUP_DIR/.hh-$timestamp.XXXXXX")
nonce=${reservation##*.}
encrypted="$BACKUP_DIR/hh-$timestamp-$nonce.dump.age"
base=${encrypted%.dump.age}
dump_tmp="$base.dump.tmp"
encrypted_tmp="$base.dump.age.tmp"
verify_tmp="$base.verify.dump.tmp"
verified_tmp="$encrypted.verified.tmp"
verified="$encrypted.verified"
published=0

cleanup() {
    rm -f "$reservation" "$dump_tmp" "$encrypted_tmp" "$verify_tmp" "$verified_tmp"
    if [ "$published" -eq 0 ]; then
        rm -f "$encrypted" "$verified"
    fi
}
trap cleanup EXIT
trap 'exit 130' HUP INT TERM

pg_dump --dbname="$PRODUCTION_DATABASE" --format=custom --file="$dump_tmp"
pg_restore --list "$dump_tmp" >/dev/null
age --encrypt --recipients-file "$AGE_RECIPIENT_FILE" --output "$encrypted_tmp" "$dump_tmp"
age --decrypt --identity "$AGE_IDENTITY_FILE" --output "$verify_tmp" "$encrypted_tmp"
pg_restore --list "$verify_tmp" >/dev/null
rm -f "$verify_tmp"
sync -f "$encrypted_tmp"
ln "$encrypted_tmp" "$encrypted"
rm -f "$encrypted_tmp"
printf '%s\n' "$timestamp" >"$verified_tmp"
sync -f "$verified_tmp"
mv "$verified_tmp" "$verified"
sync -f "$BACKUP_DIR"
rm -f "$dump_tmp"
published=1

# Retention is permitted only after a new verified backup exists. The new file is
# excluded explicitly, so the last known-good backup can never be deleted.
find "$BACKUP_DIR" -type f -name 'hh-*.dump.age' ! -path "$encrypted" \
    -mtime "+$BACKUP_RETENTION_DAYS" -exec sh -c '
        for backup do
            [ -f "$backup.verified" ] || continue
            rm -f -- "$backup" "$backup.verified"
        done
    ' sh {} +

printf '%s\n' "backup_verified"
