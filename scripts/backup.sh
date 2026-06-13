#!/usr/bin/env bash
# backup.sh — Take a base backup of the Postgres primary.
#
# Usage:
#   ./scripts/backup.sh
#
# Produces: backups/base_backup_<timestamp>.tar.gz
# Requires: pg_basebackup in PATH, Postgres running on localhost:5432
#
# In production, this script would:
#   1. Ship the tar.gz to S3 (aws s3 cp ...)
#   2. Record the backup LSN in a catalog table for PITR reference
#   3. Run on a cron schedule (daily for base backup, WAL archiving is continuous)

set -euo pipefail

PG_HOST="${PG_HOST:-localhost}"
PG_PORT="${PG_PORT:-5432}"
PG_USER="${PG_USER:-postgres}"
PG_DB="${PG_DB:-payments_db}"
BACKUP_DIR="./backups"
TIMESTAMP=$(date +%Y%m%d_%H%M%S)
BACKUP_NAME="base_backup_${TIMESTAMP}"

mkdir -p "$BACKUP_DIR"

echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] Starting base backup: $BACKUP_NAME"
echo "  Source: ${PG_HOST}:${PG_PORT}"
echo "  Target: ${BACKUP_DIR}/${BACKUP_NAME}.tar.gz"

# pg_basebackup: -Ft = tar format, -z = gzip, -P = progress, -Xs = WAL streaming
PGPASSWORD="$PGPASSWORD" pg_basebackup \
    -h "$PG_HOST" \
    -p "$PG_PORT" \
    -U "$PG_USER" \
    -D "$BACKUP_DIR/$BACKUP_NAME" \
    -Ft -z -Xs -P \
    --checkpoint=fast

echo "[$(date -u '+%Y-%m-%dT%H:%M:%SZ')] Base backup complete: ${BACKUP_DIR}/${BACKUP_NAME}/"

# Record the backup LSN (useful for identifying restore targets)
PGPASSWORD="$PGPASSWORD" psql -h "$PG_HOST" -p "$PG_PORT" -U "$PG_USER" -d "$PG_DB" \
    -c "SELECT pg_current_wal_lsn(), now() AS backup_time;" \
    | tee "${BACKUP_DIR}/${BACKUP_NAME}/backup_info.txt"

echo ""
echo "Next steps:"
echo "  1. Copy $BACKUP_DIR/$BACKUP_NAME/ to offsite storage (S3, GCS, etc.)"
echo "  2. Verify WAL archive is running: check wal_archive/ directory"
echo "  3. Schedule PITR test within 7 days to validate recoverability"
