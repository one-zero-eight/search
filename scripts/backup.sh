#!/usr/bin/env bash
# Dump the database of the production stack to a compressed file; keep the last KEEP dumps.
#   scripts/backup.sh [private directory outside the checkout; default: ~/backups/catix]
set -euo pipefail
umask 077
cd -P -- "$(dirname -- "$0")/.."
DIR=$(realpath -m -- "${1:-$HOME/backups/catix}")
KEEP=${KEEP:-14}
if [[ $DIR == "$PWD" || $DIR == "$PWD/"* ]]; then
  printf 'Backup directory must be outside the checkout: %s\n' "$DIR" >&2
  exit 1
fi
if [[ ! $KEEP =~ ^[1-9][0-9]{0,8}$ ]]; then
  printf 'KEEP must be a positive number of backups (up to nine digits)\n' >&2
  exit 1
fi
mkdir -p -m 700 -- "$DIR"
if [[ ! -O "$DIR" || $(stat -c '%a' -- "$DIR") != 700 ]]; then
  printf 'Backup directory must be owned by this user with mode 0700: %s\n' "$DIR" >&2
  exit 1
fi

FILE="$DIR/catix-$(date -u +%Y%m%d-%H%M%S-%N).sql.gz"
TEMP_FILE=$(mktemp -- "$DIR/.catix-XXXXXXXX.sql.gz")
trap 'rm -f -- "$TEMP_FILE"' EXIT
docker compose -f docker-compose.prod.yml exec -T db pg_dump -U ctx -d ctx | gzip > "$TEMP_FILE"
mv -T -- "$TEMP_FILE" "$FILE"
trap - EXIT
printf 'wrote %s (%s)\n' "$FILE" "$(du -h -- "$FILE" | cut -f1)"

# The filenames begin with UTC timestamps, so the glob order is oldest first.
export LC_ALL=C
backups=("$DIR"/catix-*.sql.gz)
excess=$((${#backups[@]} - KEEP))
if (( excess > 0 )); then
  rm -f -- "${backups[@]:0:excess}"
fi
