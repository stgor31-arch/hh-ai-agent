#!/bin/sh
set -eu
umask 077

: "${BACKUP_DIR:=/backups}"
: "${BACKUP_ROOT:=/backups}"
: "${AGE_IDENTITY_FILE:?AGE_IDENTITY_FILE is required}"
: "${PGHOST:?PGHOST is required}"
: "${PGPORT:=5432}"
: "${PGUSER:?PGUSER is required}"
: "${PRODUCTION_DATABASE:?PRODUCTION_DATABASE is required}"
: "${PGMAINTENANCE:?PGMAINTENANCE is required}"
: "${PGPASSFILE:?PGPASSFILE is required}"

case "$BACKUP_DIR" in
    "$BACKUP_ROOT"|"$BACKUP_ROOT"/*) ;;
    *) echo "BACKUP_DIR must be under BACKUP_ROOT" >&2; exit 64 ;;
esac
if [ "$PGMAINTENANCE" = "$PRODUCTION_DATABASE" ]; then
    echo "maintenance database must differ from production" >&2
    exit 64
fi
case "$PRODUCTION_DATABASE" in
    ''|[!a-z]*|*[!a-z0-9_]*) echo "production database is invalid" >&2; exit 64 ;;
esac
case "$PGMAINTENANCE" in
    ''|[!a-z]*|*[!a-z0-9_]*) echo "maintenance database is invalid" >&2; exit 64 ;;
esac
python -m ops.secret_file_gate "$AGE_IDENTITY_FILE"
python -m ops.secret_file_gate "$PGPASSFILE"
newest=
for backup in "$BACKUP_DIR"/hh-*.dump.age; do
    [ -f "$backup" ] || continue
    [ -f "$backup.verified" ] || continue
    if [ -z "$newest" ] || [ "$backup" -nt "$newest" ]; then
        newest=$backup
    fi
done
[ -n "$newest" ] || { echo "no verified encrypted backup found" >&2; exit 66; }

restore_nonce=$(python -c 'import secrets; print(secrets.token_hex(4))')
restore_db="hh_restore_${restore_nonce}"
if [ "$restore_db" = "$PRODUCTION_DATABASE" ] || [ "$restore_db" = "$PGMAINTENANCE" ]; then
    echo "restore target must be isolated" >&2
    exit 64
fi
dump_tmp=$(mktemp "${TMPDIR:-/tmp}/hh-restore.XXXXXX.dump")
created=0

cleanup_database() {
    attempts=0
    while [ "$attempts" -lt 3 ]; do
        if dropdb --force --if-exists --maintenance-db="$PGMAINTENANCE" \
            "$restore_db" >/dev/null 2>&1; then
            return 0
        fi
        attempts=$((attempts + 1))
        sleep 1
    done
    return 1
}

cleanup_on_exit() {
    original_status=$?
    rm -f "$dump_tmp"
    if [ "$created" -eq 1 ]; then
        if ! cleanup_database; then
            echo "restore cleanup failed" >&2
            original_status=74
        fi
    fi
    trap - EXIT HUP INT TERM
    exit "$original_status"
}
trap cleanup_on_exit EXIT
trap 'exit 130' HUP INT TERM

age --decrypt --identity "$AGE_IDENTITY_FILE" --output "$dump_tmp" "$newest"
pg_restore --list "$dump_tmp" >/dev/null
createdb --maintenance-db="$PGMAINTENANCE" --template=template0 "$restore_db"
created=1
pg_restore --exit-on-error --no-owner --no-privileges --dbname="$restore_db" "$dump_tmp"

psql --dbname="$restore_db" --no-psqlrc --set=ON_ERROR_STOP=1 <<'SQL' >/dev/null
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = 'alembic_version'
    ) THEN
        RAISE EXCEPTION 'missing migration state';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM alembic_version) THEN
        RAISE EXCEPTION 'empty migration state';
    END IF;
    IF (
        SELECT count(*) FROM information_schema.tables
        WHERE table_schema = 'public'
    ) < 5 THEN
        RAISE EXCEPTION 'incomplete application schema';
    END IF;
END
$$;
SQL

if ! cleanup_database; then
    echo "restore cleanup failed" >&2
    exit 74
fi
created=0
printf '%s\n' "restore_verified"
