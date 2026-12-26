# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RTV-138 — the job queue's time limit hits the posting job in the middle of a sale, on a real ERPNext v16.

The job queue (RQ) gives the posting job 300 seconds and then raises ``JobTimeoutException`` at whatever line is
running. It is an ordinary ``Exception``, so the sale legs' last handler took it for a problem with that sale and
told Backend-Core ``permanently_rejected``: a good sale was missing from the books for good.

Everything here is the real thing except the network and the clock: RQ's own ``UnixSignalDeathPenalty``, Frappe's
own ``ScheduledJobType.execute``, the Connector's whole poll, and ERPNext's documents. Backend-Core is a small feed
that offers an item until it has a final answer. The alarm signal is raised at a chosen step (a Python function
is entered or left) and, in the sweep, at evenly spread function calls between the pull and the last answer.

For a sale, a void and a partial return, wherever the limit hits:

* nothing is told to Backend-Core after it;
* ERPNext holds either nothing of the item or all of it;
* the next offer ends as ``posted`` with one document.

Isolation: the test transaction is never committed. ``frappe.db.commit`` becomes a savepoint and a full
``frappe.db.rollback`` goes back to it, so "the last saved item" keeps its meaning; everything is rolled back in
cleanup. Runs only on a bench (``bench run-tests``); otherwise it skips. ``RT_TIME_LIMIT_POINTS`` sets the number
of sweep points per kind.
"""

import os
import signal
import sys
import time
import unittest
from collections import Counter
from contextlib import contextmanager
from unittest import mock

try:
	import frappe
except ImportError:  # the frappe-free unit-test environment
	frappe = None

SAVED, BASE = "rtv138_saved", "rtv138_base"
SWEEP_POINTS = int(os.environ.get("RT_TIME_LIMIT_POINTS", "4"))
FINAL = {"posted", "permanently_rejected", "reconciliation_required"}
# What one posted item leaves in ERPNext. A row more or less than a whole item is something half done.
TABLES = (
	"Sales Invoice",
	"Sales Invoice Item",
	"Sales Invoice Payment",
	"GL Entry",
	"Payment Ledger Entry",
	"Stock Ledger Entry",
	"Posting Log",
)
# (event, function, file ending): the limit hits when the function is entered ("call") or left ("return").
STEPS = {
	"replay_lookup": ("call", "get_document_ref", "frappe_store.py"),
	"batch_guard": ("call", "_read_item_tracking", "frappe_glue.py"),
	"insert": ("call", "insert", "model/document.py"),
	"inserted": ("return", "insert", "model/document.py"),
	"submit": ("call", "submit", "model/document.py"),
	"stock_ledger": ("call", "update_stock_ledger", ".py"),
	"general_ledger": ("call", "make_gl_entries", ".py"),
	"submitted": ("return", "submit", "model/document.py"),
	"stock_check": ("call", "_verify_stock_ledger", "frappe_glue.py"),
	"posting_log": ("call", "record_posted", "frappe_store.py"),
	"read_back": ("call", "reload", "model/document.py"),
	"before_commit": ("call", "_commit_before_ack", "frappe_glue.py"),
	"committed": ("return", "_commit_before_ack", "frappe_glue.py"),
	"answer": ("call", "ack_outcome", "transport.py"),
	"answered": ("return", "ack_outcome", "transport.py"),
}
SALE_STEPS = {
	"build": ("call", "build_sales_invoice", "builder.py"),
	"company": ("call", "_sale_company", "frappe_glue.py"),
}
REVERSAL_STEPS = {
	"original_vat": ("call", "_original_vat", "frappe_glue.py"),
	"find_original": ("return", "_resolve_original_invoice", "frappe_glue.py"),
	"original_time": ("call", "_read_original_posting", "frappe_glue.py"),
	"link_original": ("call", "_read_original_invoice", "frappe_glue.py"),
}


def _connected_site() -> bool:
	return frappe is not None and bool(getattr(getattr(frappe, "local", None), "site", None))


class _Feed:
	"""Backend-Core's posting feed as the Connector's transport sees it: an item is offered until it is final."""

	def __init__(self, items):
		self.pending = {item["workItemRef"]: item for item in items}
		self.answers: list[tuple[str, dict]] = []
		self.on_pull = lambda: None

	def get(self, path, *, params, headers):
		self.on_pull()
		return {"items": list(self.pending.values()), "cursor": "1", "next_page_token": None}

	def post(self, path, *, json, headers):
		ref = next(ref for ref in self.pending if ref in path)
		self.answers.append((ref, json))
		if json["outcome"] in FINAL:
			del self.pending[ref]
		return {}


class _Alarm:
	"""Raises the alarm signal once: at the first match of a step, or at the n-th function call."""

	def __init__(self, *, step=None, call_number=None):
		self.step, self.call_number = step, call_number
		self.calls = 0
		self.fired = False
		self.on_fire = lambda: None

	def start(self):
		sys.setprofile(self._event)

	def stop(self):
		sys.setprofile(None)

	def _event(self, frame, event, _arg):
		if event == "call":
			self.calls += 1
		if self._hit(frame, event):
			sys.setprofile(None)
			self.fired = True
			self.on_fire()
			signal.raise_signal(signal.SIGALRM)

	def _hit(self, frame, event) -> bool:
		code = frame.f_code
		if self.step is None:
			# Not inside the database driver: before a query's rows are read the connection is lost, and the tests
			# after this one with it. test_a_limit_while_the_database_answers is about that moment.
			in_time = event == "call" and 0 < self.call_number <= self.calls
			return in_time and "MySQLdb" not in code.co_filename
		wanted, name, file_ending = self.step
		return event == wanted and code.co_name == name and code.co_filename.endswith(file_ending)


class _AlarmBeforeTheRowsAreRead(_Alarm):
	"""Raises the alarm in ``submit``, after MariaDB answered a query and before its rows are read.

	A signal that arrives while the driver waits for MariaDB is handled exactly there. The connection then refuses
	every statement, a rollback included, until the rows are read (:meth:`read_them`)."""

	def __init__(self):
		super().__init__()
		self.submitting = False
		self.connection = None

	def _hit(self, frame, event) -> bool:
		name = frame.f_code.co_name
		if event != "call":
			return False
		if name == "submit" and frame.f_code.co_filename.endswith("model/document.py"):
			self.submitting = True
		if not self.submitting or name != "_do_get_result":
			return False
		self.connection = frame.f_locals["db"]
		return self.connection.field_count() > 0

	def read_them(self):
		self.connection.store_result()


class TestJobTimeLimitOnBench(unittest.TestCase):
	def setUp(self):
		if not _connected_site():
			self.skipTest("needs a bench site with the app installed (bench run-tests)")
		from retail_tower_erpnext_connector.provisioner import site_ops
		from retail_tower_erpnext_connector.tests import test_vat_posting_db as kit_module
		from retail_tower_erpnext_connector.tests.bench_support import ensure_fiscal_year
		from retail_tower_erpnext_connector.tests.test_provisioner_site_ops_db import WIZARD_ARGS

		if not site_ops.inspect()["setup_complete"]:
			site_ops.setup_wizard(WIZARD_ARGS)  # not undoable: only on a site that is not set up yet
		# The VAT bench test's fixtures and work items (two stock Items, a Customer, stock on hand).
		self.kit = kit_module.TestVatPostingOnBench()
		self.kit.company = kit_module._posting_company()
		self.addCleanup(frappe.clear_cache)
		self.addCleanup(frappe.db.rollback)
		self._keep_in_test_transaction()
		ensure_fiscal_year(2026)
		self._nothing_waits()
		self.addCleanup(self._nothing_waits)
		self.warehouse = self.kit._prepare_site()
		self._configure(kit_module)

	def _keep_in_test_transaction(self):
		real_rollback = frappe.db.rollback

		def commit(*_args, **_kwargs):
			frappe.db.savepoint(SAVED)

		def rollback(*, save_point=None, chain=False):
			real_rollback(save_point=save_point or SAVED)

		for name, stand_in in (("commit", commit), ("rollback", rollback)):
			patcher = mock.patch.object(frappe.db, name, stand_in)
			patcher.start()
			self.addCleanup(patcher.stop)
		frappe.db.savepoint(SAVED)

	def _nothing_waits(self):
		"""The cache is not part of the test transaction."""
		for key in ("rt_posting_waiting_items", "rt_posting_item_in_work"):
			frappe.cache().delete_value(key)

	def _configure(self, kit_module):
		settings = frappe.get_doc("Connector Settings")
		settings.dp2_base_url = "https://backend-core.invalid"
		settings.dp2_token = "x"
		settings.posting_currency = "EGP"
		for table, row in (
			("uom_map", {"dp2_unit": "each", "erpnext_uom": "Nos"}),
			("warehouse_map", {"store_id": kit_module.STORE, "warehouse": self.warehouse}),
			("store_customer_map", {"store_id": kit_module.STORE, "customer": kit_module.CUSTOMER}),
			("tender_mode_map", {"tender_method": "cash", "mode_of_payment": "Cash"}),
		):
			settings.set(table, [row])
		settings.save(ignore_permissions=True)

	# ------------------------------------------------------------------ one run of the scheduled job

	def _run_job(self, feed, alarm=None, *, at=None):
		"""Frappe's scheduled posting job, once, under RQ's own time limit (and at the time ``at``, if given)."""
		from rq.timeouts import JobTimeoutException, UnixSignalDeathPenalty

		from retail_tower_erpnext_connector.connector import auth_circuit_store
		from retail_tower_erpnext_connector.connector.posting import poller
		from retail_tower_erpnext_connector.connector.scheduling import POSTING_POLL_METHOD

		if alarm is not None:
			feed.on_pull = alarm.start
		job = frappe.get_doc("Scheduled Job Type", {"method": POSTING_POLL_METHOD})
		statuses = []
		with (
			mock.patch.object(auth_circuit_store, "guarded_transport", lambda *_a, **_k: feed),
			mock.patch.object(poller, "_load_cursor", lambda: None),
			mock.patch.object(poller, "_save_cursor", lambda _cursor: None),
			mock.patch.object(poller, "_in_background_job", lambda: True),
			mock.patch.object(poller, "_job_enqueued_at", lambda: at or time.time()),
			mock.patch.object(poller, "_now", lambda: at or time.time()),
			mock.patch.object(type(job), "log_status", lambda _self, status: statuses.append(status)),
			UnixSignalDeathPenalty(300, JobTimeoutException),
		):
			try:
				job.execute()
			finally:
				if alarm is not None:
					alarm.stop()
		feed.on_pull = lambda: None
		return statuses[-1]

	def _rows(self):
		return {table: frappe.db.count(table) for table in TABLES}

	@contextmanager
	def _undone(self):
		"""Undo everything the block posted, so every point starts from the same books."""
		frappe.db.savepoint(BASE)
		frappe.db.savepoint(SAVED)  # after BASE: a rollback to an earlier savepoint would drop BASE
		try:
			yield
		finally:
			# A limit inside Frappe's hook runner, between its ``try`` and its ``+= 1``, leaves this counter at -1, and
			# every later full rollback on the connection is then skipped. A real job's connection ends with the job.
			frappe.db._disable_transaction_control = 0
			frappe.db.rollback(save_point=BASE)
			frappe.db.savepoint(SAVED)

	# ------------------------------------------------------------------ work items

	def _wire(self, kind, number):
		"""One feed item. A void or a return reverses the sale of the same number, which must be posted."""
		external_id = f"POS-RTV138-{number:04d}"
		item = {
			"workItemRef": f"13800000-0000-4000-8000-{'0' if kind == 'sale' else '1'}{number:011d}",
			"kind": "sale_post" if kind == "sale" else "reversal",
			"sourceSystem": "pos-pulse",
			"externalId": external_id,
			"payloadHash": "c" * 64,
			"businessDate": "2026-06-01",
			"itemCursor": f"c-{kind}-{number}",
			"sale": self.kit._sale(external_id),
		}
		if kind == "sale":
			return item
		reversal = {
			"sourceSystem": "pos-pulse",
			"externalId": external_id,
			"reversalKind": kind,
			"recordedAt": "2026-06-05T09:10:00Z",
			"businessDate": "2026-06-05",
		}
		if kind == "return":
			line = item["sale"]["lines"][0]
			reversal["returnLines"] = [{"lineRef": line["lineRef"], "quantity": "1", "lineAmount": "10.49"}]
			reversal["refundTenders"] = [{"method": "cash", "amount": "10.49"}]
		return {**item, "reversalOf": reversal}

	def _original(self, kind, number):
		if kind == "sale":
			return
		feed = _Feed([self._wire("sale", number)])
		self.assertEqual(self._run_job(feed), "Complete")
		self.assertEqual([a["outcome"] for _ref, a in feed.answers], ["posted"], feed.answers)

	# ------------------------------------------------------------------ the check of one point

	def _hit(self, kind, alarm, before, whole):
		"""Let the limit hit one item, then offer it again. Returns what went wrong, ``None`` when nothing did."""
		with self._undone():
			feed = _Feed([self._wire(kind, 1)])
			told_before = []
			alarm.on_fire = lambda: told_before.extend(feed.answers)
			status = self._run_job(feed, alarm)
			if not alarm.fired:
				return "the limit never hit"
			told = [a["outcome"] for _ref, a in feed.answers]
			if len(told) > len(told_before):
				return f"told {told[-1]} after the limit"
			if status != "Failed":
				return f"the job went on and ended as {status}"
			held = self._rows()
			if held not in (before, whole):
				return f"half done: {held}"
			self._run_job(feed)
			told = [a["outcome"] for _ref, a in feed.answers]
			if told != ["posted"]:
				return f"the next offer: {told}"
			if self._rows() != whole:
				return f"after the next offer: {self._rows()}"
		return None

	def _baseline(self, kind):
		"""(rows before, rows with the item posted, function calls between the pull and the end of the run)."""
		self._original(kind, 1)
		before = self._rows()
		for _warm_up in range(2):  # the first run also fills ERPNext's caches: count the second
			with self._undone():
				feed, counter = _Feed([self._wire(kind, 1)]), _Alarm(call_number=-1)
				self.assertEqual(self._run_job(feed, counter), "Complete")
				self.assertEqual([a["outcome"] for _ref, a in feed.answers], ["posted"], feed.answers)
				whole = self._rows()
		self.assertEqual(whole["Sales Invoice"], before["Sales Invoice"] + 1)
		self.assertEqual(self._rows(), before)
		return before, whole, counter.calls

	def _check(self, kind):
		before, whole, calls = self._baseline(kind)
		steps = {**STEPS, **(SALE_STEPS if kind == "sale" else REVERSAL_STEPS)}
		alarms = {name: _Alarm(step=step) for name, step in steps.items()}
		for n in range(1, SWEEP_POINTS + 1):
			at = calls * n // (SWEEP_POINTS + 1)
			alarms[f"call {at} of {calls}"] = _Alarm(call_number=at)
		problems = {name: self._hit(kind, alarm, before, whole) for name, alarm in alarms.items()}
		found = {name: problem for name, problem in problems.items() if problem}
		print(f"RTV-138 {kind}: {len(alarms)} points, {len(found)} wrong {Counter(found.values())}")
		self.assertEqual(found, {})

	# ------------------------------------------------------------------ the proof

	def test_a_sale(self):
		self._check("sale")

	def test_a_void(self):
		self._check("void")

	def test_a_partial_return(self):
		self._check("return")

	def test_the_items_around_it_are_kept_and_offered_again(self):
		"""Three sales on a page, the limit hits the second: the first stays, the next run posts the other two."""
		feed = _Feed([self._wire("sale", n) for n in (1, 2, 3)])
		alarm = _Alarm(step=STEPS["general_ledger"])
		first_answer = feed.post

		def post(path, *, json, headers):
			reply = first_answer(path, json=json, headers=headers)
			if len(feed.answers) == 1:
				alarm.start()  # only the second sale is hit
			return reply

		feed.post = post
		self.assertEqual(self._run_job(feed), "Failed")
		alarm.stop()
		self.assertTrue(alarm.fired)
		self.assertEqual(len(feed.answers), 1, feed.answers)
		self.assertEqual(self._run_job(feed), "Complete")
		self.assertEqual([a["outcome"] for _ref, a in feed.answers], ["posted"] * 3)
		self.assertEqual(len({a["documentRef"]["name"] for _ref, a in feed.answers}), 3)

	def test_a_limit_while_the_database_answers(self):
		"""The likeliest moment. The undo of the sale fails with the connection; still nothing may be told."""
		for kind in ("sale", "void", "return"):
			with self.subTest(kind), self._undone():
				before, whole, _calls = self._baseline(kind)
				feed, alarm = _Feed([self._wire(kind, 1)]), _AlarmBeforeTheRowsAreRead()
				# Frappe rolls the failed run back, and that fails too: the run ends with the driver's error.
				with self.assertRaisesRegex(Exception, "out of sync"):
					self._run_job(feed, alarm)
				self.assertTrue(alarm.fired)
				self.assertEqual(feed.answers, [])
				alarm.read_them()  # in real life the connection is closed, which also undoes what was not saved
				frappe.db.rollback()
				self.assertEqual(self._rows(), before)
				feed.on_pull = lambda: None
				self.assertEqual(self._run_job(feed), "Complete")
				self.assertEqual([a["outcome"] for _ref, a in feed.answers], ["posted"])
				self.assertEqual(self._rows(), whole)

	def test_a_sale_that_never_fits_does_not_hold_up_the_sales_behind_it(self):
		"""RTV-140. It is cut off on every run. The sales behind it are posted, a return of it is not refused, a
		person can see which one it is, and once it fits it is posted, one time."""
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import SalesInvoice

		slow, slow_return = self._wire("sale", 1), self._wire("return", 1)
		feed = _Feed([slow, slow_return, self._wire("sale", 2), self._wire("sale", 3)])
		real, too_slow, hits = SalesInvoice.make_gl_entries, True, []

		def make_gl_entries(invoice, *args, **kwargs):
			if too_slow and invoice.get("rt_external_id") == slow["externalId"]:
				hits.append(invoice.name)
				signal.raise_signal(signal.SIGALRM)
			return real(invoice, *args, **kwargs)

		def told():
			return [(ref, answer["outcome"]) for ref, answer in feed.answers]

		good = [(self._wire("sale", n)["workItemRef"], "posted") for n in (2, 3)]
		now = time.time()
		with mock.patch.object(SalesInvoice, "make_gl_entries", make_gl_entries):
			self.assertEqual([self._run_job(feed, at=now + 60 * n) for n in range(2)], ["Failed", "Failed"])
			self.assertEqual(told(), [])
			self.assertEqual(self._run_job(feed, at=now + 120), "Complete")
			self.assertEqual(told(), good)
			waiting = frappe.parse_json(
				frappe.db.get_single_value("Connector Settings", "posting_waiting_items")
			)
			self.assertEqual(
				{ref: entry["reason"] for ref, entry in waiting.items()},
				{slow["workItemRef"]: "slow", slow_return["workItemRef"]: "behind"},
			)
			self.assertTrue(
				frappe.db.exists("Error Log", {"method": ["like", f"%{slow['externalId']} waits%"]})
			)
			self.assertEqual(self._run_job(feed, at=now + 180), "Complete")
			self.assertEqual(len(hits), 2, "it is not tried again on every run")
			self.assertEqual(self._run_job(feed, at=now + 2 * 3600), "Failed")  # its turn: still too slow
			self.assertEqual(told(), good)
			too_slow = False
			for minutes in (121, 300, 301):  # the run after the cut plans the next try, 2 hours later
				self.assertEqual(self._run_job(feed, at=now + minutes * 60), "Complete")
		self.assertEqual(
			told(), [*good, (slow["workItemRef"], "posted"), (slow_return["workItemRef"], "posted")]
		)
		self.assertEqual(
			frappe.db.count(
				"Sales Invoice", {"rt_external_id": slow["externalId"], "is_return": 0, "docstatus": 1}
			),
			1,
		)
		self.assertEqual(frappe.db.get_single_value("Connector Settings", "posting_waiting_items"), "{}")

	def test_the_items_inside_a_product_bundle_are_found(self):
		"""RTV-140: behind a waiting item a bundle is compared by what is inside it."""
		from retail_tower_erpnext_connector.connector.posting.poller import _bundle_components

		inside = sorted(line["erpnextItemRef"]["name"] for line in self._wire("sale", 1)["sale"]["lines"])
		box = frappe.copy_doc(frappe.get_doc("Item", inside[0]))
		box.update({"item_code": "RTV140-BOX", "item_name": "RTV140-BOX", "is_stock_item": 0, "barcodes": []})
		box.insert(ignore_permissions=True)
		self.assertEqual(_bundle_components(frozenset({"RTV140-BOX", *inside})), frozenset())
		items = [{"item_code": code, "qty": 1} for code in inside]
		frappe.get_doc({"doctype": "Product Bundle", "new_item_code": "RTV140-BOX", "items": items}).insert(
			ignore_permissions=True
		)
		self.assertEqual(_bundle_components(frozenset({"RTV140-BOX"})), frozenset(inside))
		self.assertEqual(_bundle_components(frozenset(inside)), frozenset())
