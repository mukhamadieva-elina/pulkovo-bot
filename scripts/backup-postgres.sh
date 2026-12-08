#!/bin/sh
# Run from the repository root. Set COMPOSE_PROJECT_NAME for a staging deployment.
set -eu
umask 077
mkdir -p backups
stamp=$(date -u +%Y%m%dT%H%M%SZ)
target="backups/pulkovo-${stamp}.dump"
if [ -e "$target" ]; then
  echo 'Backup file already exists.' >&2
  exit 1
fi
temporary=$(mktemp 'backups/.pulkovo-dump.XXXXXX')
trap 'rm -f "$temporary"' EXIT HUP INT TERM
docker compose --env-file .env.docker exec -T postgres pg_dump -U postgres -d pulkovo --format=custom > "$temporary"
# Check the archive directory before publishing the backup file.
docker compose --env-file .env.docker exec -T postgres pg_restore --list < "$temporary" > /dev/null
mv "$temporary" "$target"
trap - EXIT HUP INT TERM
printf 'Backup saved: %s\n' "$target"
