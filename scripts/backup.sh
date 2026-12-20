#!/usr/bin/env bash
# Online-consistent SQLite backup + retention cleanup for BBRecon.
set -euo pipefail

BASE="${BBRECON_HOME:-$HOME/bbrecon}"
DB="$BASE/data/recon.db"
DEST="$BASE/backups"
mkdir -p "$DEST" "$BASE/reports"

if [[ ! -f "$DB" ]]; then
    echo "backup: database not found: $DB" >&2
    exit 1
fi

stamp="$(date -u +%Y%m%d-%H%M%S)"
tmp="$DEST/.recon-$stamp.db"
sqlite3 "$DB" ".timeout 10000" ".backup '$tmp'"
gzip -9 "$tmp"
mv "$tmp.gz" "$DEST/recon-$stamp.db.gz"
echo "backup: wrote $DEST/recon-$stamp.db.gz"

# Retention: 14 days of DB backups, 90 days of digest reports,
# 30 days of screenshots (only if you later add screenshots).
find "$DEST" -maxdepth 1 -type f -name 'recon-*.db.gz' -mtime +14 -delete
find "$BASE/reports" -maxdepth 1 -type f -name 'digest-*.md' -mtime +90 -delete
if [[ -d "$BASE/screenshots" ]]; then
    find "$BASE/screenshots" -maxdepth 2 -type f -mtime +30 -delete
fi
