#!/bin/sh
# Move a shop from a computer (SQLite) into this server's PostgreSQL:
#   sh deploy/move_in.sh sales.db [shop-files.tar.gz] [--leave-out-broken]
# The server's shop must be new: run this instead of create-admin (the admin accounts move too).
# See docs/OPERATIONS.md section 5.
set -eu
cd "$(dirname "$0")/.."
DB_FILE=${1:?Usage: sh deploy/move_in.sh sales.db [shop-files.tar.gz] [--leave-out-broken]}
shift
FILES=""
case "${1:-}" in ""|--*) ;; *) FILES=$1; shift ;; esac
[ -s "$DB_FILE" ] || { echo "$DB_FILE is missing or empty."; exit 1; }
if [ -n "$FILES" ]; then tar tzf "$FILES" > /dev/null || { echo "$FILES can't be read. Nothing was moved."; exit 1; }; fi
if [ -s "$DB_FILE-wal" ]; then
  echo "$DB_FILE-wal is there too: the shop was still open when the file was copied. Close the shop, then copy sales.db again."
  exit 1
fi

# The container's own files are read-only, so the database goes in through /tmp (memory) and is removed again
docker compose exec -T web sh -c 'cat > /tmp/move.db; flask --app app copy-to-postgres /tmp/move.db "$@"; r=$?; rm -f /tmp/move.db; exit $r' move "$@" < "$DB_FILE"
if [ -n "$FILES" ]; then
  docker compose exec -T web tar xzf - -C /app < "$FILES"
  echo "Photos copied."
fi
echo "Moved. Log in with the same admin account as before."
