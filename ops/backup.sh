#!/bin/sh
set -eu
umask 077

: "${BACKUP_DIR:=/backups}"
: "${BACKUP_RETENTION_DAYS:=30}"
: "${AGE_RECIPIENT_FILE:?AGE_RECIPIENT_FILE is required}"
: "${AGE_IDENTITY_FILE:?AGE_IDENTITY_FILE is required}"
: "${PGHOST:?PGHOST is required}"
: "${PGPORT:=5432}"
: "${PGUSER:?PGUSER is required}"
: "${PGDATABASE:?PGDATABASE is required}"

case "$BACKUP_DIR" in
    /backups|/backups/*) ;;
    *) echo "BACKUP_DIR must be under /backups" >&2; exit 64 ;;
esac
case "$BACKUP_RETENTION_DAYS" in
    ''|*[!0-9]*) echo "BACKUP_RETENTION_DAYS must be numeric" >&2; exit 64 ;;
esac
[ -r "$AGE_RECIPIENT_FILE" ] || { echo "age recipient file is unreadable" >&2; exit 66; }
[ ! -w "$AGE_RECIPIENT_FILE" ] || { echo "age recipient file must be read-only" >&2; exit 77; }
[ -r "$AGE_IDENTITY_FILE" ] || { echo "age identity file is unreadable" >&2; exit 66; }
[ ! -w "$AGE_IDENTITY_FILE" ] || { echo "age identity file must be read-only" >&2; exit 77; }

mkdir -p "$BACKUP_DIR"
exec 9>"$BACKUP_DIR/.backup.lock"
flock -n 9 || { echo "backup already running" >&2; exit 75; }

timestamp=$(date -u +%Y%m%dT%H%M%SZ)
base="$BACKUP_DIR/hh-$timestamp-$$"
dump_tmp="$base.dump.tmp"
encrypted_tmp="$base.dump.age.tmp"
verify_tmp="$base.verify.dump.tmp"
encrypted="$base.dump.age"
verified_tmp="$encrypted.verified.tmp"
verified="$encrypted.verified"

cleanup() {
    rm -f "$dump_tmp" "$encrypted_tmp" "$verify_tmp" "$verified_tmp"
}
trap cleanup EXIT HUP INT TERM

pg_dump --format=custom --file="$dump_tmp"
pg_restore --list "$dump_tmp" >/dev/null
age --encrypt --recipients-file "$AGE_RECIPIENT_FILE" --output "$encrypted_tmp" "$dump_tmp"
age --decrypt --identity "$AGE_IDENTITY_FILE" --output "$verify_tmp" "$encrypted_tmp"
pg_restore --list "$verify_tmp" >/dev/null
rm -f "$verify_tmp"
sync -f "$encrypted_tmp"
mv "$encrypted_tmp" "$encrypted"
printf '%s\n' "$timestamp" >"$verified_tmp"
sync -f "$verified_tmp"
mv "$verified_tmp" "$verified"
sync -f "$BACKUP_DIR"
rm -f "$dump_tmp"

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
