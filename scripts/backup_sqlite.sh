#!/usr/bin/env bash
# Create a transactionally-consistent, compressed SQLite backup.
#
# The source database is discovered from the Compose service's /data mount.
# SOURCE_DB may be set explicitly for tests or non-Docker restores. Python's
# sqlite3 backup API safely snapshots a live WAL/rollback-journal database.
set -euo pipefail
umask 077

PROJECT_DIR="${PROJECT_DIR:-/opt/lp-radar-paid}"
COMPOSE_FILE="${COMPOSE_FILE:-${PROJECT_DIR}/docker-compose.paid.yml}"
SERVICE="${SERVICE:-lp-radar-paid}"
DB_NAME="${DB_NAME:-lpradar.db}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/lp-radar}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"

case "$RETENTION_DAYS" in
    ''|*[!0-9]*) echo "backup: RETENTION_DAYS must be a non-negative integer" >&2; exit 2 ;;
esac

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

if [ -z "${SOURCE_DB:-}" ]; then
    container_id="$(docker compose --project-directory "$PROJECT_DIR" \
        -f "$COMPOSE_FILE" ps --all -q "$SERVICE" | head -n 1)"
    if [ -z "$container_id" ]; then
        echo "backup: Compose service ${SERVICE} has no container" >&2
        exit 1
    fi
    data_mount="$(docker inspect "$container_id" | python3 -c '
import json, sys
items = json.load(sys.stdin)
mounts = items[0].get("Mounts", []) if items else []
print(next((m.get("Source", "") for m in mounts if m.get("Destination") == "/data"), ""))
')"
    if [ -z "$data_mount" ]; then
        echo "backup: could not discover the service /data mount" >&2
        exit 1
    fi
    SOURCE_DB="${data_mount}/${DB_NAME}"
fi

if [ ! -s "$SOURCE_DB" ]; then
    echo "backup: source database is missing or empty: ${SOURCE_DB}" >&2
    exit 1
fi

timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
tmp_db="$(mktemp "${BACKUP_DIR}/.lpradar.XXXXXX.db")"
tmp_gz="${tmp_db}.gz"
tmp_sha="${tmp_db}.sha256"
final="${BACKUP_DIR}/lpradar-${timestamp}.db.gz"
final_sha="${final}.sha256"

cleanup() {
    rm -f "$tmp_db" "$tmp_gz" "$tmp_sha"
}
trap cleanup EXIT

python3 - "$SOURCE_DB" "$tmp_db" <<'PY'
import pathlib
import sqlite3
import sys

source_path = pathlib.Path(sys.argv[1]).resolve()
dest_path = pathlib.Path(sys.argv[2]).resolve()
source = sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True, timeout=30)
dest = sqlite3.connect(dest_path)
try:
    source.execute("PRAGMA busy_timeout=30000")
    source.backup(dest, pages=1000, sleep=0.05)
    result = dest.execute("PRAGMA integrity_check").fetchone()
    if not result or result[0] != "ok":
        raise RuntimeError(f"backup integrity_check failed: {result!r}")
finally:
    dest.close()
    source.close()
PY

gzip -c "$tmp_db" > "$tmp_gz"
chmod 600 "$tmp_gz"
mv "$tmp_gz" "$final"
(
    cd "$BACKUP_DIR"
    sha256sum "$(basename "$final")"
) > "$tmp_sha"
chmod 600 "$tmp_sha"
mv "$tmp_sha" "$final_sha"

python3 - "$BACKUP_DIR" "$RETENTION_DAYS" <<'PY'
import pathlib
import sys
import time

directory = pathlib.Path(sys.argv[1]).resolve()
retention_days = int(sys.argv[2])
cutoff = time.time() - retention_days * 86400
for backup in directory.glob("lpradar-*.db.gz"):
    if backup.stat().st_mtime < cutoff:
        checksum = backup.with_name(backup.name + ".sha256")
        backup.unlink()
        checksum.unlink(missing_ok=True)
PY

trap - EXIT
rm -f "$tmp_db"
printf 'backup: created %s\n' "$final"
