#!/bin/sh
# Copy the server's newest database dump to this computer, encrypted so that only
# the holder of your private key can read it. Run it on your own computer (Git
# Bash on Windows), not on the server. Setup and restoring: docs/deploy.md.
#
#   deploy/pull-backup.sh ubuntu@203.0.113.10 [directory]
#
# The directory (default ~/dispatch-backups) holds backup-cert.pem, the public
# half of your key pair. Copies older than 30 days are deleted.
set -eu
host=${1:?usage: pull-backup.sh user@host [directory]}
dir=${2:-$HOME/dispatch-backups}
cert=$dir/backup-cert.pem
[ -f "$cert" ] || { echo "no $cert: make the key pair first (docs/deploy.md)" >&2; exit 1; }
backup="sh dispatch_engine/deploy/compose.sh exec -T backup sh -c"

# Line 1: the newest dump. Line 2: any dump from the last 26 hours.
found=$(ssh "$host" "$backup 'ls /backups/dispatch-*.dump | tail -1; find /backups -name \"dispatch-*.dump\" -mmin -1560 | head -1'" </dev/null)
name=$(echo "$found" | sed -n 1p)
name=${name##*/}
[ -n "$name" ] || { echo "the server has no dump yet" >&2; exit 1; }

# The certificate goes in, the encrypted dump comes out; nothing readable leaves.
out=$dir/$name.cms
ssh "$host" "$backup 'cat >/tmp/to.pem && openssl cms -encrypt -binary -aes-256-gcm -outform DER -in /backups/$name /tmp/to.pem'" \
  <"$cert" >"$out.part"
mv "$out.part" "$out"
echo "saved $out"
find "$dir" -name 'dispatch-*.dump.cms' -mtime +30 -delete

if [ -z "$(echo "$found" | sed -n 2p)" ]; then
  echo "WARNING: no dump in the last 26 hours; on the server run: deploy/compose.sh logs backup" >&2
  exit 1
fi
