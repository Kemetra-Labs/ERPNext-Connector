"""RT-1714 (RT-873 layer 2, RT-1493 Phase 8 C-2, Connector part): enforce internal import direction.

    python integrations/erpnext-connector/scripts/check_import_layers.py

Every module of ``retail_tower_erpnext_connector`` (not its tests) belongs to exactly one LAYER.
Each CONTRACT names the layers a layer must not import. The import graph is the one that
``check_import_cycles.py`` (RT-1460) builds: every ``import`` statement counts, including the ones
inside a function and under ``if TYPE_CHECKING``. A violation is an edge from a module of a
source layer to a module of a forbidden layer.

Three things make a violation fail, and nothing is excluded silently:

* a module that matches no layer or more than one (a new module must be classified on purpose);
* a forbidden edge that is not listed in the contract's ``ignore`` list;
* an ``ignore`` entry whose edge no longer exists (shrink-only: delete the entry when the import goes).

Adding an ``ignore`` entry is a reviewed code change in this file. ``MAX_IGNORED_EDGES`` pins the count
(``tests/test_import_layers.py``); it is the ratchet and is only ever lowered. The layers are not
a new design. They record what the code already does on ``origin/main`` (verified 2026-12-04): the shared
foundation modules under ``connector/`` import no feature package, the feature packages do not import
each other, the provisioner and the Frappe entry points sit on top, and nothing imports upward. The
ignored edges are the places where the code does not match that yet; each names its reason.

Stdlib only, Python 3.14. No frappe import. Exit codes: 0 pass, 1 violation or stale ignore, 2 unreadable.
"""

from __future__ import annotations

import fnmatch
import importlib.util
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("check_import_cycles", HERE / "check_import_cycles.py")
cic = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cic)

PACKAGE = cic.PACKAGE
ROOT_LAYER = "root"

# Relative module patterns (to the package). A pattern matches a module when it equals it, when it is a
# package prefix of it (``connector.posting`` covers ``connector.posting.builder``) or when fnmatch does.
# A leading ``=`` means that exact module only (the bare ``connector`` package, so that a new module
# under ``connector/`` is reported as unclassified instead of landing in the foundation).
LAYERS: dict[str, tuple[str, ...]] = {
	# The package root (``retail_tower_erpnext_connector/__init__.py``): version string only.
	ROOT_LAYER: ("",),
	# Shared modules every feature uses: HTTP transport, auth circuit, credential slots, tick state,
	# request ids, text helpers, DocType index schema, Sentry and the tick capacity summary. They sit
	# below the feature packages.
	"foundation": (
		"=connector",
		"connector.auth_circuit",
		"connector.auth_circuit_status",
		"connector.auth_circuit_store",
		"connector.credential_slots",
		"connector.drawer_cash_map",
		"connector.drawer_cash_settings",
		"connector.drawer_cash_writer",
		"connector.write_off_account",
		"connector.write_off_settings",
		"connector.feed_state",
		"connector.http_transport",
		"connector.job_time_limit",
		"connector.observability",
		"connector.request_id",
		"connector.scheduling",
		"connector.limited_sql",
		"connector.schema",
		"connector.settings_rows",
		"connector.text",
		"connector.unit_map",
		"connector.tick_summary",
		"connector.write_identity",
	),
	"posting": ("connector.posting",),
	"bin_view": ("connector.bin_view",),
	"stock_import": ("connector.stock_import",),
	"health": ("connector.health",),
	"supplier_balance": ("connector.supplier_balance",),
	"item_setup": ("connector.item_setup",),
	# Frappe-loaded surfaces (DocType controllers and the Script Report). They read foundation only.
	"frappe_ui": ("connector.doctype", "connector.report"),
	# Frappe migrations. A patch may call the one index helper it applies (see IGNORED below).
	"patches": ("patches",),
	"provisioner": ("provisioner",),
	# Frappe entry points: ``hooks.py`` and the bench CLI. Nothing imports them.
	"entrypoints": ("commands", "hooks"),
}

# Inside ``connector.posting``: Frappe-bound adapters. The pure posting modules (builders, flows,
# policies, contracts) must not import them.
POSTING_ADAPTERS = (
	"connector.posting.frappe_*",
	"connector.posting.poller",
	"connector.posting.compatibility_glue",
)

FEATURES = ("posting", "bin_view", "stock_import", "health", "supplier_balance", "item_setup")
UPPER = ("provisioner", "entrypoints")
SURFACES = ("frappe_ui", "patches")

# (name, source layers, forbidden layers). nothing-imports-upward alone owns every edge into the provisioner
# or an entry point, so one upward edge is one violation and one ignore entry. ``ignore`` entries live in IGNORED, keyed by contract name.
CONTRACTS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
	("foundation-below-features", ("foundation",), (*FEATURES, *SURFACES)),
	(
		"posting-independent",
		("posting",),
		("bin_view", "stock_import", "health", "supplier_balance", "item_setup", *SURFACES),
	),
	(
		"bin_view-independent",
		("bin_view",),
		("posting", "stock_import", "health", "supplier_balance", "item_setup", *SURFACES),
	),
	# stock_import may reuse bin_view (it feeds the same Bin view).
	(
		"stock_import-independent",
		("stock_import",),
		("posting", "health", "supplier_balance", "item_setup", *SURFACES),
	),
	(
		"health-independent",
		("health",),
		("posting", "bin_view", "stock_import", "supplier_balance", "item_setup", *SURFACES),
	),
	(
		"supplier_balance-independent",
		("supplier_balance",),
		("posting", "bin_view", "stock_import", "health", "item_setup", *SURFACES),
	),
	(
		"item_setup-independent",
		("item_setup",),
		("posting", "bin_view", "stock_import", "health", "supplier_balance", *SURFACES),
	),
	("frappe_ui-reads-foundation-only", ("frappe_ui",), (*FEATURES, "patches")),
	("patches-are-leaves", ("patches",), (*FEATURES, "foundation", "frappe_ui")),
	("provisioner-below-entrypoints", ("provisioner",), (*FEATURES, *SURFACES, "entrypoints")),
	("nothing-imports-upward", (*FEATURES, "foundation", "frappe_ui", "patches"), UPPER),
)

# The edges that break a contract today. Shrink-only. Format: contract -> {(importer, imported): reason}.
# provisioner-below-entrypoints lists the only three places the provisioner reaches into a feature.
IGNORED: dict[str, dict[tuple[str, str], str]] = {
	"foundation-below-features": {
		("connector.text", "connector.posting.reasons"): "text helpers render posting reason codes",
		("connector.schema", "connector.posting.give_back_item"): "schema applies the give-back item index",
		("connector.schema", "connector.posting.index_guard"): "schema reuses the index guard",
		**{
			("connector.schema", f"patches.{name}"): "schema re-runs the migration's index step"
			for name in (
				"opening_unique_provenance",
				"purchase_unique_provenance",
				"sales_invoice_unique_provenance",
				"stock_entry_unique_provenance",
				"stock_reconciliation_unique_provenance",
			)
		},
	},
	"health-independent": {
		(
			"connector.health.heartbeat",
			"connector.posting.contracts",
		): "heartbeat reuses the posting contracts",
		("connector.health.sender", "connector.posting.opening_writer"): "sender writes the opening marker",
	},
	"patches-are-leaves": {
		(
			"patches.stock_entry_unique_provenance",
			"connector.posting.index_guard",
		): "patch uses the index guard",
		(
			"patches.stock_reconciliation_unique_provenance",
			"connector.posting.index_guard",
		): "patch uses the index guard",
	},
	"provisioner-below-entrypoints": {
		(
			"provisioner.engine",
			"connector.posting.compatibility_profile",
		): "template reads the compatibility profile",
		("provisioner.opening_writer", "connector.posting.opening_writer"): "applies the opening writer",
		("provisioner.site_ops", "connector.health.sender"): "site ops sends the health message",
	},
}
MAX_IGNORED_EDGES = 15


def relative(module: str) -> str:
	if module == PACKAGE:
		return ""
	return module[len(PACKAGE) + 1 :]


def _matches(module: str, pattern: str) -> bool:
	if pattern.startswith("="):
		return module == pattern[1:]
	if pattern == "":
		return module == ""
	return module == pattern or module.startswith(pattern + ".") or fnmatch.fnmatchcase(module, pattern)


def classify(modules: list[str]) -> tuple[dict[str, str], list[str]]:
	"""Module -> layer, plus the problems (a module with no layer, or with two)."""
	layer_of: dict[str, str] = {}
	problems: list[str] = []
	for module in modules:
		rel = relative(module)
		hits = [name for name, patterns in LAYERS.items() if any(_matches(rel, p) for p in patterns)]
		if len(hits) == 1:
			layer_of[module] = hits[0]
		elif not hits:
			problems.append(f"unclassified module (add it to a layer in LAYERS): {rel}")
		else:
			problems.append(f"module in more than one layer ({', '.join(sorted(hits))}): {rel}")
	return layer_of, problems


def edges_of(graph: dict[str, set[str]]) -> list[tuple[str, str]]:
	return sorted((a, b) for a, targets in graph.items() for b in targets)


def check(
	graph: dict[str, set[str]],
	layer_of: dict[str, str],
	contracts=CONTRACTS,
	ignored: dict[str, dict[tuple[str, str], str]] | None = None,
	adapters=POSTING_ADAPTERS,
) -> tuple[list[str], list[str]]:
	"""(violations, stale ignore entries)."""
	ignored = IGNORED if ignored is None else ignored
	edges = edges_of(graph)
	violations: list[str] = []
	used: set[tuple[str, tuple[str, str]]] = set()
	for name, sources, forbidden in contracts:
		allowed = ignored.get(name, {})
		for src, dst in edges:
			if layer_of.get(src) not in sources or layer_of.get(dst) not in forbidden:
				continue
			key = (relative(src), relative(dst))
			if key in allowed:
				used.add((name, key))
				continue
			violations.append(f"{name}: {key[0]} imports {key[1]}")
	# Pure posting modules must not import the Frappe-bound posting adapters.
	for src, dst in edges:
		s, d = relative(src), relative(dst)
		if not _matches(s, "connector.posting") or not any(_matches(d, a) for a in adapters):
			continue
		if any(_matches(s, a) for a in adapters):
			continue
		violations.append(f"posting-core-below-adapters: {s} imports {d}")
	stale = [
		f"{name}: {key[0]} no longer imports {key[1]} (delete the ignore entry)"
		for name, edges_ in ignored.items()
		for key in edges_
		if (name, key) not in used
	]
	return sorted(violations), sorted(stale)


def main() -> int:
	try:
		modules = cic.discover(cic.PRODUCT)
		graph = cic.build_graph(modules)
	except SystemExit as exc:  # check_import_cycles raises SystemExit("...") for an unreadable module
		print(f"import-layers: {exc}", file=sys.stderr)
		return 2
	layer_of, problems = classify(sorted(modules))
	violations, stale = check(graph, layer_of)
	for line in problems:
		print(f"import-layers: {line}", file=sys.stderr)
	for line in violations:
		print(f"import-layers: VIOLATION {line}", file=sys.stderr)
	for line in stale:
		print(f"import-layers: STALE {line}", file=sys.stderr)
	if problems or violations or stale:
		return 1
	n = sum(len(v) for v in IGNORED.values())
	print(f"import-layers: ok ({len(CONTRACTS) + 1} contracts, {n} ignored edge(s))")
	return 0


if __name__ == "__main__":
	sys.exit(main())
