#!/bin/sh
set -eu
umask 077

: "${BACKUP_DIR:=/backups}"
: "${AGE_IDENTITY_FILE:?AGE_IDENTITY_FILE is required}"
: "${PGHOST:?PGHOST is required}"
: "${PGPORT:=5432}"
: "${PGUSER:?PGUSER is required}"
: "${PGDATABASE:?PGDATABASE is required}"

[ -r "$AGE_IDENTITY_FILE" ] || { echo "age identity file is unreadable" >&2; exit 66; }
[ ! -w "$AGE_IDENTITY_FILE" ] || { echo "age identity file must be read-only" >&2; exit 77; }
newest=
for backup in "$BACKUP_DIR"/hh-*.dump.age; do
    [ -f "$backup" ] || continue
    [ -f "$backup.verified" ] || continue
    if [ -z "$newest" ] || [ "$backup" -nt "$newest" ]; then
        newest=$backup
    fi
done
[ -n "$newest" ] || { echo "no verified encrypted backup found" >&2; exit 66; }

restore_db="hh_restore_$(date -u +%Y%m%d%H%M%S)_$$"
dump_tmp=$(mktemp "${TMPDIR:-/tmp}/hh-restore.XXXXXX.dump")
created=0
cleanup() {
    rm -f "$dump_tmp"
    if [ "$created" -eq 1 ]; then
        dropdb --if-exists "$restore_db" >/dev/null 2>&1 || true
    fi
}
trap cleanup EXIT HUP INT TERM

age --decrypt --identity "$AGE_IDENTITY_FILE" --output "$dump_tmp" "$newest"
pg_restore --list "$dump_tmp" >/dev/null
createdb --template=template0 "$restore_db"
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

printf '%s\n' "restore_verified"
