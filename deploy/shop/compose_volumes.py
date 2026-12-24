#!/usr/bin/env python3
"""RTV-128: does this compose file really use the volumes a restore or a wipe chose? Used by restore.sh and wipe.sh.

  docker compose ... config --format json | compose_volumes.py <database volume> <sites volume> <prefix>

A compose.yml can name its database volume outright: ../lab/restore.sh rewrites it that way. The names in erp.env then
change nothing, and a restore would run over the old books. Prints service and volume names only, never the
configuration: it holds the database password.
"""

import json
import sys

database, sites, prefix = sys.argv[1:4]
wanted = {"/var/lib/mysql": database, "/home/frappe/frappe-bench/sites": sites}
config = json.load(sys.stdin)
declared = config.get("volumes") or {}
seen = set()
for name, service in config["services"].items():
	for mount in service.get("volumes") or []:
		target = mount["target"].rstrip("/")
		volume = (declared.get(mount.get("source")) or {}).get("name") if mount["type"] == "volume" else None
		if target in wanted:
			seen.add(target)
			if volume != wanted[target]:
				sys.exit(
					f"{name} keeps {target} on {volume or 'something else than a volume'}, not on {wanted[target]}"
				)
		elif volume and not volume.startswith(prefix):
			sys.exit(f"{name} uses the volume {volume}, which does not belong to {prefix}")
if seen != set(wanted):
	sys.exit(f"nothing is kept on {', '.join(sorted(set(wanted) - seen))}")
