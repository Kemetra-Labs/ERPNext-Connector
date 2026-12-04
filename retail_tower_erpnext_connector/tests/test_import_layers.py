"""RT-1714: the Connector's internal import direction, and the guard that enforces it.

Frappe-free. ``scripts/check_import_layers.py`` classifies every module into a layer and fails on an
import that a contract forbids. Running it from here wires it into the Connector unit-test job (and the
bench discovery, which imports every test module), next to the RT-1460 import-cycle guard.
"""

import importlib.util
import textwrap
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_import_layers.py"
_spec = importlib.util.spec_from_file_location("check_import_layers", SCRIPT)
cil = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cil)

PKG = cil.PACKAGE


def run(tmp_path: Path, files: dict[str, str], ignored=None):
	"""Write a synthetic package, then return (classification problems, violations, stale ignores)."""
	for rel, body in files.items():
		path = tmp_path / PKG / rel
		path.parent.mkdir(parents=True, exist_ok=True)
		path.write_text(textwrap.dedent(body), encoding="utf-8")
	for directory in {p.parent for p in (tmp_path / PKG).rglob("*.py")} | {tmp_path / PKG}:
		(directory / "__init__.py").touch()
	modules = cil.cic.discover(tmp_path)
	layer_of, problems = cil.classify(sorted(modules))
	violations, stale = cil.check(
		cil.cic.build_graph(modules), layer_of, ignored={} if ignored is None else ignored
	)
	return problems, violations, stale


# -- the real package -----------------------------------------------------------------------------


def test_the_connector_package_respects_its_layers():
	modules = cil.cic.discover(cil.cic.PRODUCT)
	layer_of, problems = cil.classify(sorted(modules))
	violations, stale = cil.check(cil.cic.build_graph(modules), layer_of)
	assert problems == [], problems
	assert violations == [], violations
	assert stale == [], stale


def test_the_ignored_edges_only_shrink():
	"""The ratchet: lower the pinned number (here and in the script) when an ignored import is removed; never raise it."""
	assert sum(len(edges) for edges in cil.IGNORED.values()) == cil.MAX_IGNORED_EDGES == 15


def test_every_ignored_edge_names_a_reason():
	for contract, edges in cil.IGNORED.items():
		for edge, reason in edges.items():
			assert reason.strip(), f"{contract}: {edge} has no reason"


def test_every_ignored_contract_exists():
	assert set(cil.IGNORED) <= {name for name, _src, _dst in cil.CONTRACTS}


# -- synthetic prohibited dependencies fail ---------------------------------------------------------


def test_a_foundation_module_importing_a_feature_fails(tmp_path):
	_p, violations, _s = run(
		tmp_path,
		{
			"connector/request_id.py": "from .posting import builder\n",
			"connector/posting/builder.py": "x = 1\n",
		},
	)
	assert violations == ["foundation-below-features: connector.request_id imports connector.posting.builder"]


def test_a_function_local_import_counts(tmp_path):
	_p, violations, _s = run(
		tmp_path,
		{
			"connector/http_transport.py": "def f():\n\tfrom .health import sender\n\treturn sender\n",
			"connector/health/sender.py": "x = 1\n",
		},
	)
	assert violations == [
		"foundation-below-features: connector.http_transport imports connector.health.sender"
	]


def test_sibling_features_may_not_import_each_other(tmp_path):
	_p, violations, _s = run(
		tmp_path,
		{
			"connector/posting/worker.py": "from ..bin_view import worker\n",
			"connector/bin_view/worker.py": "from ..posting import worker\n",
		},
	)
	assert violations == [
		"bin_view-independent: connector.bin_view.worker imports connector.posting.worker",
		"posting-independent: connector.posting.worker imports connector.bin_view.worker",
	]


def test_stock_import_may_reuse_bin_view(tmp_path):
	"""The one sibling dependency that is allowed (it feeds the same Bin view)."""
	_p, violations, _s = run(
		tmp_path,
		{
			"connector/stock_import/reader.py": "from ..bin_view import worker\n",
			"connector/bin_view/worker.py": "x = 1\n",
		},
	)
	assert violations == []


def test_a_feature_importing_the_provisioner_is_reported_as_upward(tmp_path):
	_p, violations, _s = run(
		tmp_path,
		{
			"connector/posting/tender.py": "from ...provisioner import engine\n",
			"provisioner/engine.py": "x = 1\n",
		},
	)
	assert violations == ["nothing-imports-upward: connector.posting.tender imports provisioner.engine"]


def test_a_doctype_importing_a_feature_fails(tmp_path):
	_p, violations, _s = run(
		tmp_path,
		{
			"connector/doctype/posting_log/posting_log.py": "from ...posting import tender\n",
			"connector/posting/tender.py": "x = 1\n",
		},
	)
	assert violations == [
		"frappe_ui-reads-foundation-only: connector.doctype.posting_log.posting_log imports connector.posting.tender"
	]


def test_a_patch_importing_a_foundation_module_fails(tmp_path):
	_p, violations, _s = run(
		tmp_path,
		{"patches/one.py": "from ..connector import schema\n", "connector/schema.py": "x = 1\n"},
	)
	assert violations == ["patches-are-leaves: patches.one imports connector.schema"]


def test_the_provisioner_may_not_reach_into_a_feature_without_an_ignore(tmp_path):
	files = {
		"provisioner/engine.py": "from ..connector.posting import tender\n",
		"connector/posting/tender.py": "x = 1\n",
	}
	_p, violations, _s = run(tmp_path, files)
	assert violations == [
		"provisioner-below-entrypoints: provisioner.engine imports connector.posting.tender"
	]


def test_the_provisioner_may_use_foundation(tmp_path):
	_p, violations, _s = run(
		tmp_path,
		{
			"provisioner/transport.py": "from ..connector import http_transport\n",
			"connector/http_transport.py": "x = 1\n",
		},
	)
	assert violations == []


def test_a_pure_posting_module_importing_an_adapter_fails(tmp_path):
	_p, violations, _s = run(
		tmp_path,
		{
			"connector/posting/builder.py": "from . import frappe_glue\n",
			"connector/posting/frappe_glue.py": "x = 1\n",
			"connector/posting/poller.py": "from . import frappe_glue\n",
		},
	)
	assert violations == [
		"posting-core-below-adapters: connector.posting.builder imports connector.posting.frappe_glue"
	]


# -- allowed dependencies pass ----------------------------------------------------------------------


def test_allowed_imports_pass(tmp_path):
	problems, violations, stale = run(
		tmp_path,
		{
			"connector/auth_circuit.py": "x = 1\n",
			"connector/http_transport.py": "from . import auth_circuit\n",
			"connector/posting/contracts.py": "x = 1\n",
			"connector/posting/transport.py": "from .. import http_transport\nfrom . import contracts\n",
			"connector/posting/poller.py": "from . import transport\n",
			"connector/report/r.py": "from .. import auth_circuit\n",
			"provisioner/feed_client.py": "from ..connector import http_transport\n",
			"commands.py": "from .provisioner import feed_client\n",
		},
	)
	assert (problems, violations, stale) == ([], [], [])


# -- nothing is excluded silently -------------------------------------------------------------------


def test_an_ignore_entry_clears_exactly_its_edge(tmp_path):
	files = {
		"connector/request_id.py": "from .posting import builder\n",
		"connector/posting/builder.py": "x = 1\n",
	}
	ignored = {"foundation-below-features": {("connector.request_id", "connector.posting.builder"): "test"}}
	_p, violations, stale = run(tmp_path, files, ignored)
	assert (violations, stale) == ([], [])


def test_a_stale_ignore_entry_fails(tmp_path):
	ignored = {"foundation-below-features": {("connector.request_id", "connector.posting.builder"): "test"}}
	_p, violations, stale = run(tmp_path, {"connector/request_id.py": "x = 1\n"}, ignored)
	assert violations == []
	assert stale == [
		"foundation-below-features: connector.request_id no longer imports connector.posting.builder (delete the ignore entry)"
	]


def test_an_unclassified_module_fails(tmp_path):
	"""A new top-level module under connector/ must be put in a layer on purpose."""
	problems, _v, _s = run(tmp_path, {"connector/brand_new.py": "x = 1\n", "newpkg/a.py": "x = 1\n"})
	assert sorted(problems) == [
		"unclassified module (add it to a layer in LAYERS): connector.brand_new",
		"unclassified module (add it to a layer in LAYERS): newpkg",
		"unclassified module (add it to a layer in LAYERS): newpkg.a",
	]


def test_every_real_module_is_classified():
	modules = cil.cic.discover(cil.cic.PRODUCT)
	layer_of, problems = cil.classify(sorted(modules))
	assert problems == []
	assert len(layer_of) == len(modules)


def test_an_unreadable_module_exits_two(tmp_path, monkeypatch, capsys):
	"""CI can tell an unreadable or unparsable module (2) from a violation (1)."""
	(tmp_path / PKG).mkdir()
	(tmp_path / PKG / "__init__.py").write_text("def broken(:\n", encoding="utf-8")
	monkeypatch.setattr(cil.cic, "PRODUCT", tmp_path)
	assert cil.main() == 2
	assert "import-layers: import-cycles: cannot read" in capsys.readouterr().err
