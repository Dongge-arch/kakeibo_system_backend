#!/usr/bin/env bash
# 2026-12-05 Codex: 本番 DB と画像を NAS に暗号化して保存し、復号できた世代だけ確定する。
set -euo pipefail
umask 077

state="$HOME/.local/state/home-kakeibo-production"
postgres="$HOME/.local/state/home-kakeibo-neon-migration"
bin="$postgres/pg17/usr/lib/postgresql/17/bin"
key="$postgres/nas-backup.secret"
export LD_LIBRARY_PATH="$postgres/pg17/usr/lib/aarch64-linux-gnu"
test "$(findmnt -n -o TARGET /mnt/nas)" = /mnt/nas
test -f "$key" && test "$(stat -c '%a' "$key")" = 600
test -d "$state/receipt-images" && test -d "$state/supplier-logos"

backup=/mnt/nas/home-kakeibo-production-backups
mkdir -p "$backup"
exec 9>"$state/backup.lock"
flock -n 9
stamp="$(TZ=Asia/Tokyo date +%Y%m%d_%H%M%S)"
work="$(mktemp -d "$state/backup.XXXXXXXX")"
encrypted=""
trap 'rm -f -- "$work/db.dump"; rmdir "$work"; if test -n "$encrypted"; then rm -f -- "$encrypted"; fi' EXIT
encrypted="$(mktemp "$backup/.pending.XXXXXXXX")"
final="$backup/kakeibo-production-$stamp.tar.gz.gpg"

PGOPTIONS="-c default_transaction_read_only=on" "$bin/pg_dump" -w --format=custom --no-owner --no-privileges \
    --lock-wait-timeout=5000 -h "$postgres/socket" -p 15434 -U armbian -d kakeibo_home_production -f "$work/db.dump"
gpg_options=(--quiet --batch --pinentry-mode loopback --passphrase-file "$key")
tar -czf - -C "$work" db.dump -C "$state" receipt-images supplier-logos \
    | gpg "${gpg_options[@]}" --yes --symmetric --cipher-algo AES256 --output "$encrypted"
dump_sha="$(sha256sum "$work/db.dump" | cut -d' ' -f1)"
archive_sha="$(gpg "${gpg_options[@]}" --decrypt "$encrypted" | tar -xzOf - db.dump | sha256sum | cut -d' ' -f1)"
test "$dump_sha" = "$archive_sha"
sync -f "$encrypted"
test ! -e "$final"
mv -- "$encrypted" "$final"
echo "Verified Home Kakeibo backup: ${final##*/}"
