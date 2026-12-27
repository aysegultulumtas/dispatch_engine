#!/bin/sh
# docker compose the way this server runs it: both files, the secrets and the
# image tags deploy.sh pinned.
#
#   deploy/compose.sh ps
#   deploy/compose.sh logs -f api worker
set -eu
cd "$(dirname "$0")/.."
touch .deploy.env
exec docker compose -f docker-compose.yml -f docker-compose.prod.yml \
  --env-file .env.prod --env-file .deploy.env "$@"
