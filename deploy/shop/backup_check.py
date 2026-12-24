#!/usr/bin/env python3
"""RTV-128: tell the Datadog agent on this server how old the newest ERPNext backup in the store is.

Run by rt-erp-backup-check.timer every 5 minutes. One gauge, in seconds: rt.backup.age_seconds, tagged
service:backup-erpnext. When the store cannot be read, nothing is sent and the run fails: the monitor alerts on missing
data, so "unknown" is never reported as "fine".
"""

import json
import os
import re
import socket
import subprocess
import sys
import time
from datetime import datetime


def newest(snapshots: list) -> float:
	# restic writes nanoseconds; datetime reads at most microseconds.
	return max(
		datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", s["time"])).timestamp() for s in snapshots
	)


def main() -> int:
	now = float(os.environ.get("RT_NOW") or time.time())
	try:
		command = ["restic", "snapshots", "--no-lock", "--json", "--host", "rt-erp", "--tag", "erpnext"]
		listed = subprocess.run(command, check=True, capture_output=True, text=True, timeout=100).stdout
		age = max(0, int(now - newest(json.loads(listed))))
	except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError) as err:
		print(f"rt.backup.age_seconds: not sent ({type(err).__name__})", file=sys.stderr)
		return 1
	with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as out:
		agent = ("127.0.0.1", int(os.environ.get("RT_STATSD_PORT") or 8125))
		out.sendto(f"rt.backup.age_seconds:{age}|g|#service:backup-erpnext".encode(), agent)
	print(f"rt.backup.age_seconds={age}")
	return 0


if __name__ == "__main__":
	sys.exit(main())
