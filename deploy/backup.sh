#!/bin/sh
# Nightly backup: the database, uploaded photos (static/uploads) and packing proofs (private_uploads).
#   1. saves them in ./backups and checks the files can be read back
#   2. if BACKUP_AGE_RECIPIENT and BACKUP_RCLONE_REMOTE are set in .env: encrypts them with age and
#      copies them off this server with rclone (Backblaze B2, Google Drive, S3, ...)
#   3. tells the shop how it went (admin dashboard); a failure is texted/emailed to staff
#      (Admin > Shop settings > Order alerts) and BACKUP_PING_URL (healthchecks.io) is told too,
#      so you also hear about it when the backup does not run at all.
# Keeps BACKUP_KEEP_DAYS (14) days here and BACKUP_REMOTE_KEEP_DAYS (60) days off the server.
# Run from cron, see docs/OPERATIONS.md section 4:
#   15 2 * * * cd /opt/shop && sh deploy/backup.sh >> backups/backup.log 2>&1
set -eu
umask 077   # backups hold customer data: only the owner may read them
cd "$(dirname "$0")/.."
mkdir -p backups
chmod 700 backups

# Read one setting from .env without running the file (values may contain $, spaces or quotes)
env_get() {
  [ -f .env ] || return 0
  sed -n "s/^$1=//p" .env | tail -n 1 | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/"
}
AGE_RECIPIENT=${BACKUP_AGE_RECIPIENT:-$(env_get BACKUP_AGE_RECIPIENT)}
REMOTE=${BACKUP_RCLONE_REMOTE:-$(env_get BACKUP_RCLONE_REMOTE)}
PING_URL=${BACKUP_PING_URL:-$(env_get BACKUP_PING_URL)}
KEEP_DAYS=${BACKUP_KEEP_DAYS:-$(env_get BACKUP_KEEP_DAYS)}; KEEP_DAYS=${KEEP_DAYS:-14}
REMOTE_KEEP_DAYS=${BACKUP_REMOTE_KEEP_DAYS:-$(env_get BACKUP_REMOTE_KEEP_DAYS)}; REMOTE_KEEP_DAYS=${REMOTE_KEEP_DAYS:-60}
COMPOSE=${COMPOSE:-docker compose}

STAMP=$(date +%Y-%m-%d_%H%M)
DB_FILE="backups/db_$STAMP.dump"
UP_FILE="backups/uploads_$STAMP.tar.gz"
STEP="starting"

report() {   # report ok|fail "message" [offsite]
  if [ "${3:-}" = offsite ]; then
    $COMPOSE exec -T web flask --app app backup-report "$1" "$2" --offsite >/dev/null 2>&1 || echo "(could not record the result in the shop)"
  else
    $COMPOSE exec -T web flask --app app backup-report "$1" "$2" >/dev/null 2>&1 || echo "(could not record the result in the shop)"
  fi
  if [ -n "$PING_URL" ]; then
    if [ "$1" = ok ]; then
      curl -fsS -m 10 --retry 3 -o /dev/null "$PING_URL" || echo "(could not reach BACKUP_PING_URL)"
    else
      curl -fsS -m 10 --retry 3 -o /dev/null --data-raw "$2" "$PING_URL/fail" || echo "(could not reach BACKUP_PING_URL)"
    fi
  fi
}

on_exit() {
  rc=$?
  rm -f backups/*.partial
  if [ "$rc" -ne 0 ]; then
    echo "$(date): BACKUP FAILED while $STEP"
    report fail "Backup failed while $STEP."
  fi
  exit "$rc"
}
trap on_exit EXIT

need() { command -v "$1" >/dev/null 2>&1 || { STEP="looking for $1 ($1 is not installed on the server)"; exit 1; }; }
if [ -n "$AGE_RECIPIENT$REMOTE" ]; then
  if [ -z "$AGE_RECIPIENT" ] || [ -z "$REMOTE" ]; then
    STEP="checking settings (set both BACKUP_AGE_RECIPIENT and BACKUP_RCLONE_REMOTE in .env, or neither)"
    exit 1
  fi
  need age
  need rclone
fi

STEP="saving the database"
$COMPOSE exec -T db pg_dump -U shop -d shop --format=custom > "$DB_FILE.partial"
STEP="checking the database backup"
[ -s "$DB_FILE.partial" ]
$COMPOSE exec -T db pg_restore --list < "$DB_FILE.partial" > /dev/null
mv "$DB_FILE.partial" "$DB_FILE"

STEP="saving the photos"
$COMPOSE exec -T web tar czf - -C /app static/uploads private_uploads > "$UP_FILE.partial"
STEP="checking the photos backup"
gzip -t "$UP_FILE.partial"
mv "$UP_FILE.partial" "$UP_FILE"

OFFSITE=""
if [ -n "$REMOTE" ]; then
  STEP="encrypting the backup"
  for f in "$DB_FILE" "$UP_FILE"; do
    age -r "$AGE_RECIPIENT" -o "$f.age.partial" "$f"
    mv "$f.age.partial" "$f.age"
  done
  STEP="copying the backup off the server"
  # Copies tonight's files, and any from earlier nights that did not get there
  rclone copy backups/ "$REMOTE" --include '*.age' --max-age "${KEEP_DAYS}d"
  rclone check backups/ "$REMOTE" --one-way --include "*_$STAMP.*.age"
  STEP="removing old backups off the server"
  rclone delete "$REMOTE" --include '*.age' --min-age "${REMOTE_KEEP_DAYS}d"
  OFFSITE=offsite
fi

STEP="removing old backups"
find backups -maxdepth 1 \( -name 'db_*.dump' -o -name 'uploads_*.tar.gz' -o -name '*.age' \) -mtime +"$KEEP_DAYS" -delete

STEP="finishing"
SIZE=$(du -sh backups | cut -f1)
if [ -n "$OFFSITE" ]; then
  echo "$(date): backup $STAMP done, encrypted copy sent to $REMOTE ($SIZE in backups/)"
  report ok "Backup $STAMP done and copied off the server." offsite
else
  echo "$(date): backup $STAMP done ($SIZE in backups/). NOT copied off this server: set BACKUP_AGE_RECIPIENT and BACKUP_RCLONE_REMOTE in .env (docs/OPERATIONS.md section 4)."
  report ok "Backup $STAMP done (kept on this server only)."
fi
