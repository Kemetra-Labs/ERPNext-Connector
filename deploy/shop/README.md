# The ERPNext server of the shop

RTV-128. Until now the compose file of the ERPNext server existed only on the server. These files describe the whole server, so it can be built again from this repository, and add the backups it did not have.

| File | On the server | What it is |
| --- | --- | --- |
| `compose.yml` | `/opt/rt-erp/compose.yml` | ERPNext with the Connector, MariaDB and Redis |
| `dc` | `/opt/rt-erp/dc` (0755) | `docker compose` for this project |
| `erp.env.example` | `/opt/rt-erp/erp.env` (0600) | the site name and the database password |
| `backup.env.example` | `/opt/rt-erp/backup.env` (0600) | the off-server store and its keys |
| `backup.sh`, `backup_check.py` | `/opt/rt-erp/` | the hourly backup, and the age it reports to Datadog |
| `restore.sh`, `site_report.py`, `compose_volumes.py` | `/opt/rt-erp/` | the restore and its monthly drill |
| `wipe.sh` | `/opt/rt-erp/` | puts the test books aside before the shop opens, once |
| `systemd/` | `/etc/systemd/system/` | the timers |

## A server that already runs: compare first

`compose.yml` was written from the [frappe_docker](https://github.com/frappe/frappe_docker) files and from what the deploy and restore scripts require. **It has not been compared with the file on the running server**, which this work could not read. Before it replaces that file:

1. Print both, without the passwords, and compare them:

   ```bash
   cd /opt/rt-erp
   docker compose --project-name rt-erp -f compose.yml config --no-interpolate > /root/live.yml
   docker compose --project-name rt-erp -f /root/new/compose.yml config --no-interpolate > /root/new.yml
   diff /root/live.yml /root/new.yml
   docker volume ls --filter label=com.docker.compose.project=rt-erp
   ```

2. Explain every difference. These would lose data or stop the server, so they must match, or be set in `erp.env`:
   - the MariaDB volume (`RT_ERP_DB_VOLUME`) and the sites volume (`RT_ERP_SITES_VOLUME`). A wrong name starts an empty database beside the real one;
   - the site name (`RT_ERP_SITE`) and the port on `127.0.0.1`;
   - the MariaDB and Redis versions, and any MariaDB option the live file has.
3. Put the live image digest on the `image:` line of `x-erp`. The one in this repository is a placeholder that cannot be pulled.

4. Keep one settings file. The deploy looks for `/root/rt-lab-secrets/erp.env`, and `dc` here reads `/opt/rt-erp/erp.env`. If the live `dc` reads the first, move that file to the second place, keep its lines and add the ones above, then link it: `ln -s /opt/rt-erp/erp.env /root/rt-lab-secrets/erp.env`.

`docker compose config` without `--no-interpolate` prints the database password. Do not paste it anywhere.

## A new server or a new site

Docker with the compose plugin, restic 0.16 or newer and the Datadog agent must be installed. As root:

1. Copy the files to the places in the table. Fill `erp.env` and set the image digest from `build-erp-image.yml`. Then `./dc config --quiet` must print nothing. The deploy looks for the settings in another place, so link them: `mkdir -p -m 700 /root/rt-lab-secrets && ln -s /opt/rt-erp/erp.env /root/rt-lab-secrets/erp.env`.
2. `./dc up -d backend`. MariaDB and Redis start with it.
3. Make the site. The commands ask for both passwords, so they stay out of the shell history:

   ```bash
   ./dc exec backend bench new-site <site> --mariadb-user-host-login-scope=% --install-app erpnext
   ```

4. `./dc up -d`, then open ERPNext through an SSH or SSM port-forward to `127.0.0.1:18000` and finish the setup wizard. **The time zone must be the shop's (`Africa/Cairo`) before the Connector is installed.**
5. Install the Connector, which is already in the image, and switch the scheduler on (`new-site` leaves it off):

   ```bash
   ./dc exec backend bench --site <site> install-app retail_tower_erpnext_connector
   ./dc exec backend bench --site <site> enable-scheduler
   ```

6. Set up stock, accounts and units as [staging-install.md](../../docs/runbooks/staging-install.md) says from "Stock-posting prerequisites" on, then the credential as [connector-credential-cutover.md](../../docs/runbooks/connector-credential-cutover.md) says.

## Switching the backups on

The store is a bucket outside this server. What it needs, and the key that may use it, are in the [backup and restore runbook](../../../../services/backend-core/docs/operations/shop-backup-restore.md).

```bash
cd /opt/rt-erp && set -a && . ./backup.env && set +a
restic init                                   # once, for a new store
systemctl enable --now rt-erp-backup.timer rt-erp-backup-check.timer rt-erp-backup-prune.timer
systemctl start rt-erp-backup.service && restic snapshots
./restore.sh --drill                          # a backup that was never restored is not a backup yet
```

- A copy is made every hour at :15, and holds the database, the public and private files, the site settings with the encryption key, and `compose.yml`. It is encrypted before it leaves the server.
- Kept: hourly for 2 days, daily for 35 days, monthly for 12 months.
- **Keep `RESTIC_PASSWORD` in the password manager as well.** If only the server has it, losing the server loses every copy.
- A new site has no encryption key until the first password is saved in it (the Connector credential is one). Until then `backup.sh` fails and says so.
- While an update or a restore runs, the hourly copy is skipped. The alert on the backup's age covers a skip that lasts.

## Restoring

`./restore.sh --drill` restores the newest copy beside the running server, reads it and removes it. It cannot reach Backend-Core or the internet, and starts no worker. It needs free memory for a second MariaDB (about 1 GB) and free disk for one more copy, so run it outside shop hours, once a month.

`./restore.sh --live` is for a lost or damaged server. It fills new volumes, leaves the old ones alone, and prints the next steps. One of them must not be skipped: Backend-Core counts the sales made after the copy as posted, so they have to be offered to ERPNext again **before** the workers start. The [runbook](../../../../services/backend-core/docs/operations/shop-backup-restore.md) has the steps.

Docker Compose then warns that old volumes are "no longer needed" and can be removed. They are the old books: leave them.

Both start only if the compose file stored with the copy takes its volumes from `erp.env`. If it does not, they say so and start nothing. Then make a file from `compose.yml` of this repository with the `image:` line of the stored one (`restic dump --host rt-erp latest compose.yml` prints it, with `backup.env` loaded as above), and give it with `--compose <file>`.

### After an undone update

`../lab/restore.sh`, which undoes a failed update, writes the name of its new database volume into `/opt/rt-erp/compose.yml` itself. From then on `RT_ERP_DB_VOLUME` in `erp.env` changes nothing, and `restore.sh` and `wipe.sh` refuse. Put it right the same day:

1. `docker inspect "$(./dc ps -q mariadb)" --format '{{range .Mounts}}{{.Name}} {{end}}'` prints the volume in use, `rt-erp_mariadb-restore-…`. Put that name in `erp.env` as `RT_ERP_DB_VOLUME`.
2. In `compose.yml` change the line `- rt-erp_mariadb-restore-…:/var/lib/mysql` back to `- erp_db:/var/lib/mysql`, and remove the two lines that declare that volume under `volumes:`.
3. `./dc config --format json | python3 compose_volumes.py <the volume> <the sites volume> rt-erp` must print nothing. Then `./dc up -d`, `systemctl start rt-erp-backup` and a drill.

### After Backend-Core's database was restored

The Connector remembers how far it has read Backend-Core's list of sales. A restored Backend-Core counts from an earlier point again, so new sales would get numbers the Connector believes it has seen, and **would never reach ERPNext, without any error**. Make it read from the start once. That is safe: Backend-Core offers only what is not posted yet, and a sale that ERPNext already has is recognised by its own number.

```bash
cd /opt/rt-erp && ./dc stop scheduler queue-short queue-long
forget() { ./dc exec backend bench --site <site> execute retail_tower_erpnext_connector.connector.feed_state.save --args "['$1', '$2', None]"; }
forget rt_posting_cursor posting_feed_cursor
forget rt_bin_view_cursor bin_view_feed_cursor
./dc up -d
```

The stock-ledger import needs nothing: Backend-Core tells it to start again by itself.

### When a document waits

A document that ERPNext cannot post within the 300 seconds of one run no longer holds up the others: it waits, and is tried again after 1, 2, 4 and then every 8 hours. A stock count of the same goods waits for it. Backend-Core is told nothing about it, so nothing is refused. ERPNext's Error Log names it ("Retail Tower: … waits"), and **Connector Settings > Posting Waiting Items** lists what waits, why and until when. `slow`: it needs more time than a run has. `refused`: Backend-Core did not take the answer. `behind`: it needs a document that waits; with no next try it is posted right after that one.

A document that stays `slow` can be posted without a time limit. Do it outside shop hours, with the scheduler and both queues stopped, so that two runs never work at once:

```bash
cd /opt/rt-erp && ./dc stop scheduler queue-short queue-long
./dc exec backend bench --site <site> execute retail_tower_erpnext_connector.connector.posting.poller.run_posting_poll
./dc up -d
```

Repeat the middle line until **Posting Waiting Items** is empty or only shows what you know about; one run posts at most 20 pages of new documents first.

Before this existed, a document whose answer was refused could be passed over for good. To have those offered again, run the `rt_posting_cursor` line of the section above once.

## From test books to the shop's books

Once, before the shop opens. `./wipe.sh --site <new site name>` is a dry run: it prints what is there and what is missing. With `--apply` it asks for a typed sentence, stops the server, and points `erp.env` at new, empty volumes and the new site name. The old volumes stay until someone removes them, and it prints the command that undoes it. It refuses unless `./restore.sh --drill` read back as many invoices and Connector documents in the last 24 hours, up to the same newest invoice. Then make the new site as above, from step 2.

The order around it, for both servers, is "From the lab to the shop" in the [runbook](../../../../services/backend-core/docs/operations/shop-backup-restore.md).
