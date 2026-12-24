#!/usr/bin/env bash
# RTV-128: put the test books aside and make room for the shop's own ERPNext site.
#
#   wipe.sh --site <new site name>              dry run: what is there, what would happen, what is still missing
#   wipe.sh --site <new site name> --apply      asks for a typed sentence, then does it
#
# Run as root on the ERPNext server, once, before the shop opens. Never after: then it holds real invoices.
#
# It stops the server and points erp.env at new, empty volumes and the new site name. The old volumes stay, so this
# can be undone until someone removes them. The new name must differ from the old one: then no copy of the test books
# can ever be restored over the shop's. It refuses unless a restore drill of the last 24 hours (restore.sh --drill)
# read back as many invoices and Connector documents as are here now, up to the same newest invoice.
set -Eeuo pipefail
export LC_ALL=C
umask 077

STACK="${RT_STACK_DIR:-/opt/rt-erp}"
LOCK="${RT_DEPLOY_LOCK:-/run/rt-erp-deploy.lock}"
RECORD="${RT_DRILL_RECORD:-/var/lib/rt-erp-last-drill}"
MARKER="${RT_RESUME_MARKER:-/var/backups/rt-erp/last-resumed-at}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH=/home/frappe/frappe-bench
NAME='^[A-Za-z0-9][A-Za-z0-9._-]*$'
die() { echo "wipe: $*" >&2; exit 1; }

APPLY=0; NEW=""
while [ $# -gt 0 ]; do
  case "$1" in
    --site) NEW="${2:?}"; shift ;;
    --apply) APPLY=1 ;;
    *) die "unknown option $1" ;;
  esac
  shift
done
SITE="$(sed -n 's/^RT_ERP_SITE=//p' "$STACK/erp.env")"
[[ "$SITE" =~ $NAME ]] || die "erp.env has no valid RT_ERP_SITE"
[[ "$NEW" =~ $NAME ]] || die "--site needs the name of the shop's new site"
[ "$NEW" != "$SITE" ] || die "the new site needs another name than $SITE"

exec 9>"$LOCK"
flock -n 9 || die "an update, a backup or a restore is running ($LOCK is held); wait for it to end"
CID="$("$STACK/dc" ps -q backend)"
[ "$(wc -w <<<"$CID")" = 1 ] || die "the backend is not running, so the books cannot be read"
facts() { grep -E '^(submitted_invoices|newest_invoice|posting_log)=' || true; }
NOW="$(docker exec -i -w "$BENCH/sites" "$CID" "$BENCH/env/bin/python" - "$SITE" summary < "$HERE/site_report.py" | facts)"
INVOICES="$(sed -n 's/^submitted_invoices=//p' <<<"$NOW")"
[[ "$INVOICES" =~ ^[0-9]+$ ]] || die "the books cannot be read"

MISSING=""
AT="$(sed -n 's/^at=//p' "$RECORD" 2>/dev/null || true)"
if [[ ! "$AT" =~ ^[0-9]+$ ]] || [ $(( $(date +%s) - AT )) -gt 86400 ]; then
  MISSING="a restore drill of the last 24 hours (restore.sh --drill)"
elif [ "$(sed -n 's/^site=//p' "$RECORD")" != "$SITE" ] || [ "$(facts < "$RECORD")" != "$NOW" ]; then
  MISSING="a restore drill that read back these books; the last one read others. Make a backup, then drill again"
fi

STAMP="$(date -u +%Y%m%d%H%M%S)"
NEW_VOLUMES=("RT_ERP_DB_VOLUME=rt-erp_erp_db-$STAMP" "RT_ERP_SITES_VOLUME=rt-erp_sites-$STAMP")
# Would the server really start on those? Not if its compose.yml names a volume outright (../lab/restore.sh does that).
if ! env "${NEW_VOLUMES[@]}" "$STACK/dc" config --format json | python3 "$HERE/compose_volumes.py" "${NEW_VOLUMES[@]#*=}" rt-erp; then
  MISSING="${MISSING:+$MISSING; and }a compose.yml that takes its volumes from erp.env (README.md, \"After an undone update\")"
fi
echo "server=$(hostname) site=$SITE"
echo "$NOW"
echo "would stop the server, leave its volumes as they are, and point erp.env at empty ones for the site $NEW"
[ -z "$MISSING" ] || echo "missing: $MISSING"
if [ "$APPLY" = 0 ]; then echo "dry run: nothing was changed"; exit 0; fi
[ -z "$MISSING" ] || die "refused: see above"

SENTENCE="wipe $SITE with $INVOICES invoices on $(hostname)"
echo "Type exactly:  $SENTENCE"
read -r typed || true
[ "$typed" = "$SENTENCE" ] || die "that is not the sentence; nothing was changed"

OLD_ENV="$STACK/erp.env.before-wipe-$STAMP"
cp -p "$STACK/erp.env" "$OLD_ENV"
# Jobs of the old site that still wait in the queue must not run against the new one.
"$STACK/dc" stop scheduler queue-short queue-long
"$STACK/dc" exec -T redis-queue redis-cli FLUSHALL >/dev/null
"$STACK/dc" down
{ grep -vE '^RT_ERP_(SITE|DB_VOLUME|SITES_VOLUME)=' "$OLD_ENV" || true
  printf '%s\n' "RT_ERP_SITE=$NEW" "${NEW_VOLUMES[@]}"
} > "$STACK/erp.env.new"
mv "$STACK/erp.env.new" "$STACK/erp.env"
if ! "$STACK/dc" config --format json | python3 "$HERE/compose_volumes.py" "${NEW_VOLUMES[@]#*=}" rt-erp; then
  cp -p "$OLD_ENV" "$STACK/erp.env"
  die "$STACK/dc reads its settings from another file, so erp.env is as it was. Start the server again: $STACK/dc up -d"
fi
rm -f "$RECORD"
# From here ../lab/restore.sh must refuse every earlier update: it would bring the test books back.
mkdir -p "$(dirname "$MARKER")"
date -u +%Y-%m-%dT%H:%M:%SZ > "$MARKER"
cat <<EOF
done: the server is stopped, and erp.env names empty volumes for $NEW.
Next: README.md, "A new server or a new site", from step 2.
Undo: $STACK/dc down; cp -p $OLD_ENV $STACK/erp.env; $STACK/dc up -d
EOF
