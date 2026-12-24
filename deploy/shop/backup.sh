#!/usr/bin/env bash
# RTV-128: one backup of the ERPNext site, copied off the server and encrypted (restic).
#
# Run as root by rt-erp-backup.timer, every hour. `bench backup --with-files` makes the four files (database, public
# files, private files, site settings with the encryption key); they are checked as the deploy checks them, and go to
# the store with compose.yml, which names the exact ERPNext image they belong to.
#
# Kept: every hour for 2 days, every day for 35 days, every month for 12 months.
# The database goes in uncompressed: restic compresses it, and stores only what changed since the last hour.
set -Eeuo pipefail
export LC_ALL=C
umask 077

STACK="${RT_STACK_DIR:-/opt/rt-erp}"
STAGE="${RT_STAGE_DIR:-/var/lib/rt-erp-backup}"
LOCK="${RT_DEPLOY_LOCK:-/run/rt-erp-deploy.lock}"
BENCH=/home/frappe/frappe-bench
die() { echo "backup: $*" >&2; exit 1; }

# The deploy and the restore hold the same lock: never copy a site that is half way through an update.
exec 9>"$LOCK"
flock -n 9 || { echo "backup: skipped, an update or a restore holds $LOCK"; exit 0; }

SITE="$(sed -n 's/^RT_ERP_SITE=//p' "$STACK/erp.env")"
[[ "$SITE" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die "erp.env has no valid RT_ERP_SITE"
CID="$("$STACK/dc" ps -q backend)"
[ "$(wc -w <<<"$CID")" = 1 ] || die "the backend is not running"

IN="/tmp/rt-shop-backup"
rm -rf "$STAGE"
mkdir -p "$STAGE"
clean() { rm -rf "$STAGE"; docker exec "$CID" rm -rf "$IN" || true; }
trap clean EXIT
docker exec "$CID" rm -rf "$IN"
docker exec -w "$BENCH" "$CID" bench --site "$SITE" backup --with-files --backup-path "$IN" >/dev/null || die "bench backup failed"
docker cp -q "$CID:$IN/." "$STAGE/"

# ERPNext puts the time in the names; the store wants the same names every hour.
one() {
  local found=("$STAGE"/*-"$1")
  if [ "${#found[@]}" != 1 ] || [ ! -s "${found[0]}" ]; then die "expected exactly one *-$1"; fi
  mv "${found[0]}" "$STAGE/$2"
}
one database.sql.gz database.sql.gz
one private-files.tar private.tar
one files.tar public.tar
one site_config_backup.json site_config.json
gzip -d "$STAGE/database.sql.gz" || die "the database copy is damaged"
tail -c 200 "$STAGE/database.sql" | grep -q 'Dump completed' || die "the database copy is not complete"
tar -tf "$STAGE/public.tar" >/dev/null || die "the public files are damaged"
tar -tf "$STAGE/private.tar" >/dev/null || die "the private files are damaged"
grep -q '"encryption_key"' "$STAGE/site_config.json" || die "the site settings have no encryption key: saved passwords could not be read after a restore"
cp "$STACK/compose.yml" "$STAGE/compose.yml"
printf '%s\n' "$SITE" > "$STAGE/site"
(cd "$STAGE" && sha256sum -- * > SHA256SUMS)

# Relative paths, so a restore never depends on where this ran.
cd "$STAGE"
restic backup --quiet --retry-lock 20m --host rt-erp --tag erpnext . || die "the copy to the store failed"
restic forget --quiet --retry-lock 20m --host rt-erp --tag erpnext --group-by host,tags \
  --keep-within-hourly 2d --keep-within-daily 35d --keep-within-monthly 12m || die "old copies could not be retired"
echo "backup: done"
