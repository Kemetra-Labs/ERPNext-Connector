"""RTV-128: the ERPNext backup, its age check and the restore stop where they must. docker and restic are stand-ins."""

import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1]
SHOP = DEPLOY / "shop"
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(
	BASH is None or os.name == "nt" or shutil.which("flock") is None, reason="needs bash and flock (Linux)"
)

DOCKER = """#!/usr/bin/env bash
echo "docker $*" >> "$RT_CALLS"
[ "$1 $2" != "volume inspect" ] || exit "${FAKE_VOLUME_EXISTS:-1}"
case "$*" in
  *summary*) printf '%s' "$FAKE_FACTS" ;;
  *" config "*) set -a; . "$(sed -E 's/.*--env-file ([^ ]+).*/\\1/' <<<"$*")"; "$RT_FAKE_CONFIG" ;;
  *" ps -q "*) echo cid ;;
  *db_user*) echo shop ;;
  "exec -i "*"cat > "*) cat > /dev/null ;;
esac
if [ "$1" = cp ]; then
  out="${!#}"
  printf '%s\\n' "${FAKE_DUMP:-row}" "${FAKE_END:--- Dump completed on 2026-12-24}" | gzip > "$out/20261224_100000-shop-database.sql.gz"
  echo a > "$out/a"; tar -C "$out" -cf "$out/20261224_100000-shop-files.tar" a
  tar -C "$out" -cf "$out/20261224_100000-shop-private-files.tar" a; rm "$out/a"
  printf '%s\\n' "${FAKE_CONFIG:-{\\"encryption_key\\": \\"k\\"\\}}" > "$out/20261224_100000-shop-site_config_backup.json"
fi
"""
DC = """#!/usr/bin/env bash
echo "dc $*" >> "$RT_CALLS"
[ "$1" != ps ] || echo "${FAKE_CID-cid}"
[ "$1" != config ] || { . <(sed -E 's/^([A-Z_]+)=(.*)/: "${\\1:=\\2}"/' "${FAKE_OTHER_ENV:-$RT_STACK_DIR/erp.env}"); export RT_ERP_DB_VOLUME RT_ERP_SITES_VOLUME; "$RT_FAKE_CONFIG"; }
"""
# What `docker compose config` resolves: the names come from the settings, unless compose.yml holds one itself.
CONFIG = """#!/usr/bin/env bash
db="${FAKE_DB_VOLUME:-$RT_ERP_DB_VOLUME}"
printf '{"services": {"mariadb": {"volumes": [{"type": "volume", "source": "d", "target": "/var/lib/mysql"}]},
"backend": {"volumes": [{"type": "volume", "source": "s", "target": "/home/frappe/frappe-bench/sites"}]}},
"volumes": {"d": {"name": "%s"}, "s": {"name": "%s"}}}' "$db" "$RT_ERP_SITES_VOLUME"
"""
RESTIC = """#!/usr/bin/env bash
echo "restic $*" >> "$RT_CALLS"
[ "$1" != "${FAKE_RESTIC_FAILS:-}" ] || exit 1
case "$1" in
  backup) ls | sort | tr '\\n' ' ' > "$RT_CALLS.stored" ;;
  snapshots) printf '%s' "$FAKE_SNAPSHOTS" ;;
  restore) while [ "$1" != --target ]; do shift; done; mkdir -p "$2"; cp "$FAKE_COPY"/* "$2/" ;;
esac
"""


@pytest.fixture
def host(tmp_path):
	stack, bin_dir = tmp_path / "stack", tmp_path / "bin"
	stack.mkdir()
	bin_dir.mkdir()
	(stack / "erp.env").write_text("RT_ERP_SITE=shop.example\n", encoding="utf-8")
	(stack / "backup.env").write_text("RESTIC_PASSWORD=x\n", encoding="utf-8")
	(stack / "compose.yml").write_text("services: {}\n", encoding="utf-8")
	for path, text in (
		(stack / "dc", DC),
		(bin_dir / "config", CONFIG),
		(bin_dir / "docker", DOCKER),
		(bin_dir / "restic", RESTIC),
	):
		path.write_text(text, encoding="utf-8")
		path.chmod(0o755)
	env = os.environ | {
		"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
		"RT_STACK_DIR": str(stack),
		"RT_STAGE_DIR": str(tmp_path / "stage"),
		"RT_WORK_ROOT": str(tmp_path),
		"RT_DEPLOY_LOCK": str(tmp_path / "lock"),
		"RT_CALLS": str(tmp_path / "calls"),
		"RT_FAKE_CONFIG": str(bin_dir / "config"),
		"RT_DRILL_RECORD": str(tmp_path / "drill"),
		"RT_RESUME_MARKER": str(tmp_path / "host" / "last-resumed-at"),
	}

	def run(script, *args, typed="", **extra):
		done = subprocess.run(
			[BASH, str(SHOP / script), *args], env=env | extra, input=typed, capture_output=True, text=True
		)
		calls = tmp_path / "calls"
		return done, calls.read_text(encoding="utf-8") if calls.exists() else ""

	run.root = tmp_path
	return run


def test_a_backup_stores_the_four_files_with_the_compose_file_and_checksums(host):
	done, calls = host("backup.sh")
	assert done.returncode == 0, done.stderr
	stored = (host.root / "calls.stored").read_text(encoding="utf-8").split()
	assert stored == sorted(
		"SHA256SUMS compose.yml database.sql private.tar public.tar site site_config.json".split()
	)
	assert calls.index("restic backup") < calls.index("restic forget")
	assert not (host.root / "stage").exists()


@pytest.mark.parametrize(
	("broken", "message"),
	[
		({"FAKE_END": "cut off"}, "not complete"),
		({"FAKE_CONFIG": "{}"}, "no encryption key"),
		({"FAKE_CID": ""}, "not running"),
	],
)
def test_a_damaged_backup_never_reaches_the_store(host, broken, message):
	done, calls = host("backup.sh", **broken)
	assert done.returncode == 1
	assert message in done.stderr
	assert "restic" not in calls


def test_old_copies_stay_when_the_new_one_did_not_arrive(host):
	done, calls = host("backup.sh", FAKE_RESTIC_FAILS="backup")
	assert done.returncode == 1
	assert "restic forget" not in calls


def test_no_backup_while_an_update_holds_the_lock(host):
	with subprocess.Popen(
		["flock", str(host.root / "lock"), "sh", "-c", "echo held; read x"],
		stdin=subprocess.PIPE,
		stdout=subprocess.PIPE,
		text=True,
	) as held:
		held.stdout.readline()
		done, calls = host("backup.sh")
		held.communicate("\n")
	assert (done.returncode, calls) == (0, "")
	assert "skipped" in done.stdout


def _check(host, **extra):
	with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as agent:
		agent.bind(("127.0.0.1", 0))
		agent.settimeout(0.5)
		env = os.environ | {
			"PATH": f"{host.root / 'bin'}{os.pathsep}{os.environ['PATH']}",
			"RT_CALLS": str(host.root / "calls"),
			"RT_STATSD_PORT": str(agent.getsockname()[1]),
		}
		done = subprocess.run(
			[sys.executable, str(SHOP / "backup_check.py")], env=env | extra, capture_output=True, text=True
		)
		try:
			return done.returncode, agent.recv(1024).decode()
		except TimeoutError:
			return done.returncode, None


def test_the_age_of_the_newest_copy_goes_to_the_agent(host):
	snapshots = '[{"time":"2026-12-24T10:00:00.123456789Z"},{"time":"2026-12-24T09:00:00+02:00"}]'
	assert _check(host, FAKE_SNAPSHOTS=snapshots, RT_NOW="1798110000.5") == (
		0,
		"rt.backup.age_seconds:3600|g|#service:backup-erpnext",
	)


@pytest.mark.parametrize(
	"broken", [{"FAKE_SNAPSHOTS": "[]"}, {"FAKE_SNAPSHOTS": "", "FAKE_RESTIC_FAILS": "snapshots"}]
)
def test_an_unknown_age_is_not_sent(host, broken):
	assert _check(host, **broken) == (1, None)


@pytest.mark.parametrize("args", [(), ("--drill", "--live"), ("--drill", "--snapshot", "../x"), ("--force",)])
def test_restore_refuses_unclear_orders(host, args):
	done, calls = host("restore.sh", *args)
	assert (done.returncode, calls) == (1, "")


def test_a_live_restore_refuses_while_the_server_runs(host):
	done, calls = host("restore.sh", "--live")
	assert done.returncode == 1
	assert "stop it first" in done.stderr
	assert "docker" not in calls


def test_a_restore_stops_at_a_copy_that_does_not_match_its_checksums(host):
	copy = host.root / "copy"
	copy.mkdir()
	(copy / "site").write_text("shop.example\n", encoding="utf-8")
	(copy / "SHA256SUMS").write_text(f"{'0' * 64}  site\n", encoding="utf-8")
	done, calls = host("restore.sh", "--drill", FAKE_COPY=str(copy))
	assert done.returncode == 1
	assert "does not match its checksums" in done.stderr
	assert "docker" not in calls


def _copy(host):
	copy = host.root / "copy"
	copy.mkdir()
	for name, text in {
		"site": "shop.example\n",
		"site_config.json": "{}",
		"compose.yml": "services: {}\n",
		"database.sql": "('System Settings','enable_scheduler','1')\n",
		"public.tar": "",
		"private.tar": "",
	}.items():
		(copy / name).write_text(text, encoding="utf-8")
	sums = subprocess.run("sha256sum -- *", shell=True, cwd=copy, capture_output=True, text=True, check=True)
	(copy / "SHA256SUMS").write_text(sums.stdout, encoding="utf-8")
	return str(copy)


def test_a_drill_uses_its_own_volumes_and_removes_them(host):
	done, calls = host("restore.sh", "--drill", FAKE_COPY=_copy(host), FAKE_FACTS=FACTS)
	assert done.returncode == 0, done.stderr
	assert "FLUSHALL" not in calls
	assert re.search(r"--project-name rt-erp-drill .* down --volumes", calls)
	assert not re.search(r"--project-name rt-erp ", calls)
	assert FACTS in (host.root / "drill").read_text(encoding="utf-8")
	assert not (host.root / "host").exists()


def test_a_live_restore_empties_the_queue_first_and_closes_the_way_back_for_earlier_updates(host):
	done, calls = host("restore.sh", "--live", FAKE_COPY=_copy(host), FAKE_FACTS=FACTS, FAKE_CID="")
	assert done.returncode == 0, done.stderr
	assert calls.index("exec -T redis-queue redis-cli FLUSHALL") < calls.index("up -d --no-deps backend")
	assert not re.search(r"--volumes|volume rm", calls)
	assert re.search(r"RT_ERP_DB_VOLUME=rt-erp_erp_db-\d{14}\n", done.stdout)
	marker = (host.root / "host" / "last-resumed-at").read_text(encoding="utf-8")
	assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\n", marker)
	assert (host.root / "stack" / "erp.env").read_text(encoding="utf-8") == "RT_ERP_SITE=shop.example\n"


@pytest.mark.parametrize("mode", ["--drill", "--live"])
@pytest.mark.parametrize(
	("broken", "message"),
	[
		({"FAKE_DB_VOLUME": "rt-erp_mariadb-restore-7"}, "does not use the new volumes"),
		({"FAKE_VOLUME_EXISTS": "0"}, "exists already"),
	],
)
def test_no_restore_starts_on_a_volume_that_is_not_new(host, mode, broken, message):
	done, calls = host("restore.sh", mode, FAKE_COPY=_copy(host), FAKE_FACTS=FACTS, FAKE_CID="", **broken)
	assert done.returncode == 1
	assert message in done.stderr
	assert " up " not in calls


def test_the_drill_cannot_reach_backend_core_and_no_restore_starts_the_workers():
	text = (SHOP / "restore.sh").read_text(encoding="utf-8")
	assert re.search(r"networks:\\n  default:\\n    internal: true", text)
	started = " ".join(re.findall(r"^c up (.*)$", text, re.M))
	assert started
	assert not re.search(r"scheduler|queue-short|queue-long|frontend", started)


FACTS = "submitted_invoices=2\nnewest_invoice=2026-12-24 10:00:00\nposting_log=3\n"
SENTENCE = f"wipe shop.example with 2 invoices on {socket.gethostname()}\n"


def _wipe(host, *args, drill=None, typed="", age=60, **extra):
	record = host.root / "drill"
	if drill is not None:
		record.write_text(f"at={int(time.time()) - age}\n{drill}scheduler=off\n", encoding="utf-8")
	done, calls = host("wipe.sh", *args, typed=typed, FAKE_FACTS=FACTS, **extra)
	return done, calls, (host.root / "stack" / "erp.env").read_text(encoding="utf-8")


def test_the_wipe_is_a_dry_run_by_default(host):
	done, calls, env = _wipe(host, "--site", "books.example")
	assert done.returncode == 0
	assert "missing: a restore drill" in done.stdout
	assert done.stdout.endswith("dry run: nothing was changed\n")
	assert env == "RT_ERP_SITE=shop.example\n"
	assert "dc down" not in calls


@pytest.mark.parametrize(
	("site", "drill", "typed", "age", "reason"),
	[
		("shop.example", f"site=shop.example\n{FACTS}", SENTENCE, 60, "needs another name"),
		("books.example", None, SENTENCE, 60, "refused"),
		("books.example", f"site=shop.example\n{FACTS}", SENTENCE, 86500, "refused"),
		("books.example", f"site=other.example\n{FACTS}", SENTENCE, 60, "refused"),
		("books.example", f"site=shop.example\n{FACTS.replace('=2\n', '=1\n')}", SENTENCE, 60, "refused"),
		("books.example", f"site=shop.example\n{FACTS}", "yes\n", 60, "not the sentence"),
	],
)
def test_the_wipe_refuses(host, site, drill, typed, age, reason):
	done, calls, env = _wipe(host, "--site", site, "--apply", drill=drill, typed=typed, age=age)
	assert done.returncode == 1
	assert reason in done.stderr
	assert env == "RT_ERP_SITE=shop.example\n"
	assert "dc down" not in calls


def test_the_wipe_refuses_a_compose_file_that_names_its_database_volume(host):
	drill = f"site=shop.example\n{FACTS}"
	args = ("--site", "books.example", "--apply")
	done, calls, env = _wipe(
		host, *args, drill=drill, typed=SENTENCE, FAKE_DB_VOLUME="rt-erp_mariadb-restore-7"
	)
	assert done.returncode == 1
	assert "takes its volumes from erp.env" in done.stdout
	assert env == "RT_ERP_SITE=shop.example\n"
	assert "dc down" not in calls


def test_the_wipe_puts_the_settings_back_when_the_server_reads_another_file(host):
	other = host.root / "other.env"
	other.write_text("RT_ERP_DB_VOLUME=rt-erp_erp_db\nRT_ERP_SITES_VOLUME=rt-erp_sites\n", encoding="utf-8")
	drill = f"site=shop.example\n{FACTS}"
	args = ("--site", "books.example", "--apply")
	done, _, env = _wipe(host, *args, drill=drill, typed=SENTENCE, FAKE_OTHER_ENV=str(other))
	assert done.returncode == 1
	assert "reads its settings from another file" in done.stderr
	assert env == "RT_ERP_SITE=shop.example\n"


def test_the_wipe_keeps_the_old_volumes_and_points_at_new_ones(host):
	drill = f"site=shop.example\n{FACTS}"
	done, calls, env = _wipe(host, "--site", "books.example", "--apply", drill=drill, typed=SENTENCE)
	assert done.returncode == 0, done.stderr
	assert re.fullmatch(
		r"RT_ERP_SITE=books\.example\nRT_ERP_DB_VOLUME=rt-erp_erp_db-(\d{14})\nRT_ERP_SITES_VOLUME=rt-erp_sites-\1\n",
		env,
	)
	assert "dc down\n" in calls
	assert not re.search(r"--volumes|down -v|volume rm", calls)
	assert len(list((host.root / "stack").glob("erp.env.before-wipe-*"))) == 1
	assert (host.root / "host" / "last-resumed-at").exists()


def test_the_readme_forgets_the_places_the_pollers_really_keep():
	readme = (SHOP / "README.md").read_text(encoding="utf-8")
	connector = DEPLOY.parent / "retail_tower_erpnext_connector" / "connector"
	for poller in ("posting", "bin_view"):
		source = (connector / poller / "poller.py").read_text(encoding="utf-8")
		key, field = (re.search(rf'^_CURSOR_{n} = "(\w+)"$', source, re.M).group(1) for n in ("KEY", "FIELD"))
		assert f"forget {key} {field}\n" in readme


def test_the_readme_puts_the_settings_where_the_deploy_looks():
	document = (DEPLOY / "lab" / "ssm" / "RT-ErpLabDeploy.json").read_text(encoding="utf-8")
	place = re.search(r"ENV_FILE=([^\"]+)", document).group(1)
	assert f"ln -s /opt/rt-erp/erp.env {place}" in (SHOP / "README.md").read_text(encoding="utf-8")


def test_the_lab_restore_can_still_rewrite_this_compose_file(tmp_path):
	script = (DEPLOY / "lab" / "restore.sh").read_text(encoding="utf-8")
	fold = re.search(r"^PY_COMPOSE='(.*?)'$", script, re.M | re.S).group(1)
	out = tmp_path / "compose.yml"
	subprocess.run(
		[sys.executable, "-c", fold, "fold", str(SHOP / "compose.yml"), "restored", str(out)], check=True
	)
	assert "- restored:/var/lib/mysql" in out.read_text(encoding="utf-8")


def test_every_unit_runs_a_script_that_exists():
	for unit in (SHOP / "systemd").glob("*.service"):
		for name in re.findall(r"^ExecStart=\S*?/opt/rt-erp/(\S+)", unit.read_text(encoding="utf-8"), re.M):
			assert (SHOP / name).exists(), unit.name
	for timer in (SHOP / "systemd").glob("*.timer"):
		assert timer.with_suffix(".service").exists(), timer.name
