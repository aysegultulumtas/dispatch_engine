#!/bin/sh
# Replace the database with a dump read from stdin: one the backup service wrote,
# or one from your own computer (docs/deploy.md). It is loaded into a new database
# first, so a broken or wrongly decrypted dump changes nothing, and the database
# it replaces is kept under another name.
#
#   deploy/restore.sh < dump
set -eu
cd "$(dirname "$0")/.."
compose() { sh deploy/compose.sh "$@"; }
kept=dispatch_before_$(date -u +%Y%m%d_%H%M%S)

compose exec -T backup sh -c \
  'dropdb --if-exists restored && createdb restored && pg_restore --single-transaction --dbname=restored'

compose stop api worker
# Whatever happens from here, do not leave the site down.
trap 'compose up --detach --wait --wait-timeout 300' EXIT
compose exec -T backup psql -d postgres -1 -v ON_ERROR_STOP=1 \
  -c "ALTER DATABASE dispatch RENAME TO $kept" -c "ALTER DATABASE restored RENAME TO dispatch"
compose run --rm -T migrate # a dump from an older version gets the newer schema
echo "restored; the database it replaced is kept as $kept"
