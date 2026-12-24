#!/usr/bin/env bash
# RTV-128: restore the ERPNext site from the off-server store (backup.sh made the copies).
#
#   restore.sh --drill [--snapshot <id>]    a throwaway copy beside the real one: restore, read, remove
#   restore.sh --live  [--snapshot <id>]    the real server: fill NEW volumes, then stop and say what to do next
#   --compose <file>                        use this compose file, not the one stored with the copy (README.md, "Restoring")
#
# Run as root with /opt/rt-erp/{compose.yml,erp.env,backup.env}. Without --snapshot it takes the newest copy.
# `restic snapshots --host rt-erp` lists them.
#
# What keeps it safe:
#   - it never writes to an existing database or files volume, so the old books stay until someone removes them by hand.
#     It checks that the compose file really uses the new volumes before it starts anything;
#   - it uses the compose.yml stored with the copy, so the database meets the ERPNext version it belongs to;
#   - the drill has its own project, volumes and password, and a network without a way out. Its Connector holds the
#     real credential, so a copy that could reach Backend-Core would take the shop's sales;
#   - the scheduler and the workers are never started. After --live, sales made since the copy must first be offered
#     again (README.md, "Restoring"), or their invoices stay missing.
set -Eeuo pipefail
export LC_ALL=C
umask 077

STACK="${RT_STACK_DIR:-/opt/rt-erp}"
LOCK="${RT_DEPLOY_LOCK:-/run/rt-erp-deploy.lock}"
RECORD="${RT_DRILL_RECORD:-/var/lib/rt-erp-last-drill}"
MARKER="${RT_RESUME_MARKER:-/var/backups/rt-erp/last-resumed-at}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SITES=/home/frappe/frappe-bench/sites
die() { echo "restore: $*" >&2; exit 1; }

MODE=""; SNAPSHOT=latest; COMPOSE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --drill|--live) [ -z "$MODE" ] || die "choose --drill or --live"; MODE="${1#--}" ;;
    --snapshot) SNAPSHOT="${2:?}"; shift ;;
    --compose) COMPOSE="${2:?}"; shift ;;
    *) die "unknown option $1" ;;
  esac
  shift
done
[ -n "$MODE" ] || die "choose --drill or --live"
[[ "$SNAPSHOT" =~ ^(latest|[0-9a-f]{8,64})$ ]] || die "--snapshot is an id from: restic snapshots"
[ -z "$COMPOSE" ] || [ -f "$COMPOSE" ] || die "there is no file $COMPOSE"
STARTED=$(date +%s)

exec 9>"$LOCK"
flock -n 9 || die "an update or a backup is running ($LOCK is held); wait for it to end"
if [ "$MODE" = live ]; then
  [ -z "$("$STACK/dc" ps -q)" ] || die "the ERPNext server is running; stop it first: $STACK/dc stop"
fi

WORK="$(mktemp -d "${RT_WORK_ROOT:-/var/lib}/rt-erp-restore.XXXXXX")"
PROJECT=rt-erp
[ "$MODE" = live ] || PROJECT=rt-erp-drill
c() { docker compose --progress quiet --project-name "$PROJECT" --env-file "$WORK/erp.env" -f "$WORK/copy/compose.yml" -f "$WORK/override.yml" "$@"; }
finish() {
  if [ "$MODE" = drill ] && [ -f "$WORK/override.yml" ]; then c down --volumes --remove-orphans >/dev/null 2>&1 || true; fi
  rm -rf "$WORK"
}
trap finish EXIT

echo "STEP 1 fetch and check the copy"
set -a
# shellcheck source=/dev/null
. "$STACK/backup.env"
set +a
restic restore --quiet "$SNAPSHOT" --host rt-erp --tag erpnext --target "$WORK/copy" >/dev/null || die "the copy could not be read from the store"
(cd "$WORK/copy" && sha256sum -c --quiet SHA256SUMS) || die "the copy does not match its checksums"
[ -z "$COMPOSE" ] || cp "$COMPOSE" "$WORK/copy/compose.yml"
SITE="$(cat "$WORK/copy/site")"
[[ "$SITE" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die "the copy names no valid site"
# A forced restore turns the site's scheduler off whatever the copy had (../lab/restore.sh), so read it here.
SCHEDULER="$(grep -aoE "\('System Settings','enable_scheduler','[01]'\)" "$WORK/copy/database.sql" | grep -oE "[01]'" | tr -d "'" | sort -u)" || true
[[ "$SCHEDULER" =~ ^[01]$ ]] || die "the copy does not say whether its scheduler was on"

NAME="$(date -u +%Y%m%d%H%M%S)"
if [ "$MODE" = live ]; then
  DB_VOLUME="rt-erp_erp_db-$NAME"; SITES_VOLUME="rt-erp_sites-$NAME"
  grep -vE '^RT_ERP_(DB|SITES)_VOLUME=' "$STACK/erp.env" > "$WORK/erp.env"
  [ "$(sed -n 's/^RT_ERP_SITE=//p' "$WORK/erp.env")" = "$SITE" ] || die "erp.env names another site than the copy ($SITE)"
  echo "services: {}" > "$WORK/override.yml"
else
  [ -z "$(docker volume ls -q --filter name='^rt-erp-drill')" ] || die "volumes of an earlier drill exist; remove them first (docker volume ls --filter name=rt-erp-drill)"
  DB_VOLUME="rt-erp-drill_erp_db"; SITES_VOLUME="rt-erp-drill_sites"
  printf '%s\n' "RT_ERP_SITE=$SITE" "RT_ERP_DB_ROOT_PASSWORD=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')" "RT_ERP_DB_MEMORY=256M" > "$WORK/erp.env"
  printf 'networks:\n  default:\n    internal: true\n' > "$WORK/override.yml"
fi
printf '%s\n' "RT_ERP_DB_VOLUME=$DB_VOLUME" "RT_ERP_SITES_VOLUME=$SITES_VOLUME" >> "$WORK/erp.env"
c config --format json | python3 "$HERE/compose_volumes.py" "$DB_VOLUME" "$SITES_VOLUME" "$PROJECT" \
  || die "the compose file of this copy does not use the new volumes, so nothing was started. Give it another one with --compose: README.md, \"Restoring\""
for volume in "$DB_VOLUME" "$SITES_VOLUME"; do
  if docker volume inspect "$volume" >/dev/null 2>&1; then die "the volume $volume exists already"; fi
done

echo "STEP 2 start an empty MariaDB and the ERPNext backend on new volumes"
c up -d --wait --wait-timeout 300 mariadb redis-cache redis-queue || die "MariaDB or Redis did not start"
if [ "$MODE" = live ]; then
  # Jobs of before the loss that still wait in the queue must not run against the restored books.
  for redis in redis-cache redis-queue; do c exec -T "$redis" redis-cli FLUSHALL >/dev/null || die "$redis could not be emptied"; done
fi
c run --rm --no-deps configurator >/dev/null || die "the settings could not be written"
c up -d --no-deps backend || die "the backend did not start"
BACKEND="$(c ps -q backend)"
MARIADB="$(c ps -q mariadb)"
if [ -z "$BACKEND" ] || [ -z "$MARIADB" ]; then die "a container is missing"; fi

echo "STEP 3 restore the database and the files"
docker exec "$BACKEND" mkdir -p "$SITES/$SITE/private/files" "$SITES/$SITE/public/files" "$SITES/$SITE/locks" "$SITES/$SITE/logs" /tmp/restore
# The saved settings bring the encryption key back; without it no saved password can be read.
docker exec -i "$BACKEND" sh -c "umask 077; cat > '$SITES/$SITE/site_config.json'" < "$WORK/copy/site_config.json"
for f in database.sql public.tar private.tar; do
  docker exec -i "$BACKEND" sh -c "umask 077; cat > '/tmp/restore/$f'" < "$WORK/copy/$f" || die "$f could not be copied in"
done
DB_ROOT_PW="$(docker exec "$MARIADB" printenv MARIADB_ROOT_PASSWORD)"
export DB_ROOT_PW
# shellcheck disable=SC2016 # expanded inside the container
docker exec -e DB_ROOT_PW "$BACKEND" sh -c 'exec bench --site "$0" --force restore /tmp/restore/database.sql \
  --with-public-files /tmp/restore/public.tar --with-private-files /tmp/restore/private.tar --db-root-password "$DB_ROOT_PW"' "$SITE" \
  >"$WORK/bench.log" 2>&1 || { tail -n 20 "$WORK/bench.log" >&2; die "bench restore failed"; }
docker exec "$BACKEND" rm -rf /tmp/restore
# bench ties the site's database user to the backend's address of this moment, which changes at the next start.
DB_USER="$(docker exec "$BACKEND" python3 -c 'import json, sys
site = json.load(open(sys.argv[1]))
print(site.get("db_user") or site["db_name"])' "$SITES/$SITE/site_config.json")"
[[ "$DB_USER" =~ ^[A-Za-z0-9_]{1,64}$ ]] || die "the site's database user is not a plain name"
# shellcheck disable=SC2016 # expanded inside the container
docker exec -e DB_USER="$DB_USER" "$MARIADB" sh -c '
q() { MYSQL_PWD="$MARIADB_ROOT_PASSWORD" mariadb -uroot -N -e "$1"; }
hosts="$(q "SELECT host FROM mysql.user WHERE user = \"$DB_USER\"")" || exit 1
[ "$(printf "%s\n" "$hosts" | wc -l)" = 1 ] && [ -n "$hosts" ] || exit 1
[ "$hosts" = "%" ] || q "RENAME USER \`$DB_USER\`@\`$hosts\` TO \`$DB_USER\`@\`%\`"' || die "the site's database user could not be freed from its address"

echo "STEP 4 read the restored site"
docker exec -i -w "$SITES" "$BACKEND" /home/frappe/frappe-bench/env/bin/python - "$SITE" summary < "$HERE/site_report.py" > "$WORK/summary" || die "the restored site cannot be read"
grep -E '^(submitted_invoices|newest_invoice|posting_log|saved_passwords)=' "$WORK/summary"
docker exec "$BACKEND" python3 -c 'import sys, urllib.request
request = urllib.request.Request("http://127.0.0.1:8000/api/method/ping", headers={"Host": sys.argv[1]})
sys.exit(0 if urllib.request.urlopen(request, timeout=60).status == 200 else 1)' "$SITE" || die "the restored site does not answer"
echo "answers=yes"
echo "seconds=$(( $(date +%s) - STARTED ))"
if [ "$MODE" = drill ]; then
  # wipe.sh asks for this: what a restore really read back, and when.
  { printf '%s\n' "at=$STARTED" "site=$SITE"; cat "$WORK/summary"; } > "$RECORD"
  echo "The drill is over; its copy is removed."
  exit 0
fi

[ "$SCHEDULER" = 0 ] || docker exec "$BACKEND" bench --site "$SITE" enable-scheduler >/dev/null || die "the scheduler could not be switched back on"
cp "$WORK/copy/compose.yml" "$STACK/compose.restored.yml"
c stop >/dev/null
# From here ../lab/restore.sh must refuse every earlier update: its copy is older than these books.
mkdir -p "$(dirname "$MARKER")"
date -u +%Y-%m-%dT%H:%M:%SZ > "$MARKER"
cat <<EOF
The books are restored into new volumes; nothing is running, and the old volumes were not touched. Next, in this order:
  1. In $STACK/erp.env set:   RT_ERP_DB_VOLUME=$DB_VOLUME
                              RT_ERP_SITES_VOLUME=$SITES_VOLUME
  2. mv $STACK/compose.restored.yml $STACK/compose.yml
  3. $STACK/dc up -d --no-deps mariadb redis-cache redis-queue backend     (not the scheduler, not the workers)
  4. Offer the sales made since this copy again: "After an ERPNext restore" in the
     runbook that README.md links to
  5. $STACK/dc up -d
EOF
