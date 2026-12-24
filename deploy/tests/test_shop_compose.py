"""RTV-128: the ERPNext server's compose file keeps the shape its deploy and restore scripts rely on."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1]
SHOP = DEPLOY / "shop"
TEXT = (SHOP / "compose.yml").read_text(encoding="utf-8")
DOCUMENT = json.loads((DEPLOY / "lab" / "ssm" / "RT-ErpLabDeploy.json").read_text(encoding="utf-8"))
DEPLOY_SCRIPT = "\n".join(line for step in DOCUMENT["mainSteps"] for line in step["inputs"]["runCommand"])
ERP_SERVICES = set(re.search(r'^SERVICES="([^"]+)"', DEPLOY_SCRIPT, re.M).group(1).split())


def _x_erp() -> str:
	return re.search(r"^x-erp:.*?(?=^\S)", TEXT, re.M | re.S).group(0)


def test_one_pinned_erp_image_that_the_deploy_can_rewrite():
	images = re.findall(r"^\s+image: (\S+)$", _x_erp(), re.M)
	assert len(images) == 1
	assert re.fullmatch(r"ghcr\.io/kemetra-labs/rt-erpnext@sha256:[0-9a-f]{64}", images[0])


def test_one_database_mount_and_one_volumes_key():
	assert len(re.findall(r"^\s*-\s*[\w.-]+:/var/lib/mysql\s*$", TEXT, re.M)) == 1
	assert len(re.findall(r"^volumes:\s*$", TEXT, re.M)) == 1


def test_no_secret_has_a_default():
	for name in re.findall(r"\$\{(\w*(?:PASSWORD|SECRET|KEY)\w*)([^}]*)\}", TEXT):
		assert name[1].startswith(":?"), name


@pytest.mark.parametrize("example", ["erp.env.example", "backup.env.example"])
def test_examples_hold_no_real_secret(example):
	for line in (SHOP / example).read_text(encoding="utf-8").splitlines():
		if re.match(r"\w*(PASSWORD|SECRET|ACCESS_KEY)\w*=", line):
			assert line.endswith("=CHANGE_ME"), line.split("=")[0]


def _compose_available() -> bool:
	return (
		shutil.which("docker") is not None
		and subprocess.run(["docker", "compose", "version"], capture_output=True).returncode == 0
	)


@pytest.mark.skipif(not _compose_available(), reason="docker compose is not installed")
def test_resolved_configuration(tmp_path):
	env = tmp_path / "erp.env"
	env.write_text(
		"RT_ERP_SITE=shop.example\nRT_ERP_DB_ROOT_PASSWORD=test-only\nRT_ERP_DB_VOLUME=rt-erp_other\n",
		encoding="utf-8",
	)
	command = [
		"docker",
		"compose",
		"-p",
		"rt-erp",
		"--env-file",
		str(env),
		"-f",
		str(SHOP / "compose.yml"),
		"config",
		"--format",
		"json",
	]
	config = json.loads(subprocess.run(command, capture_output=True, text=True, check=True).stdout)
	services = config["services"]
	assert set(services) == ERP_SERVICES | {"configurator", "mariadb", "redis-cache", "redis-queue"}
	assert len({services[name]["image"] for name in ERP_SERVICES}) == 1
	ports = [(name, port) for name, service in services.items() for port in service.get("ports", [])]
	assert [(name, p["host_ip"], p["published"]) for name, p in ports] == [("frontend", "127.0.0.1", "18000")]
	assert config["volumes"]["erp_db"]["name"] == "rt-erp_other"
	assert config["volumes"]["sites"]["name"] == "rt-erp_sites"
