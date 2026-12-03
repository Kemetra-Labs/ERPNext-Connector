# Copyright (c) 2026, Retail Tower OS and contributors
# For license information, please see license.txt

"""RT-1692 — real-database check of the purchase provenance indexes and the Supplier mirror key.

The unit tests (``tests/posting/test_purchase_provenance.py``) prove the wiring against fakes. This module proves
the constraints themselves on a real MariaDB: after install every index in ``PURCHASE_INDEXES`` exists and is
UNIQUE, and a second document with the same key is rejected by the database, the guarantee a crash-window
replay of a purchase kind relies on.

Runs only on a bench (``bench --site <site> run-tests --app retail_tower_erpnext_connector``). Without a
connected site it skips. Every row is inserted inside the test transaction and rolled back.
"""

import unittest
import uuid

try:
	import frappe
except ImportError:  # the frappe-free unit-test environment (ci.yml)
	frappe = None

SOURCE_SYSTEM = "rt1692-bench-test"


def _connected_site() -> bool:
	return frappe is not None and bool(getattr(getattr(frappe, "local", None), "site", None))


class TestPurchaseProvenanceUniqueIndexes(unittest.TestCase):
	"""The database rejects a duplicate purchase provenance pair and a second Supplier for one supplierRef."""

	def setUp(self):
		if not _connected_site():
			self.skipTest("needs a bench site with the app installed (bench run-tests)")
		from retail_tower_erpnext_connector.connector import schema
		from retail_tower_erpnext_connector.connector.posting.index_guard import PURCHASE_INDEXES

		self.schema = schema
		self.indexes = PURCHASE_INDEXES

	def tearDown(self):
		if _connected_site():
			frappe.db.rollback()

	def _insert(self, doctype, columns, key):
		# db_insert writes the row without ERPNext validation: the database constraint is under test, not a
		# posting flow. Each row gets its own name, so a PRIMARY-key collision never stands in for the index.
		values = dict(zip(columns, (SOURCE_SYSTEM, key) if len(columns) == 2 else (key,), strict=True))
		doc = frappe.get_doc({"doctype": doctype, "name": f"RT1692-{uuid.uuid4().hex}", **values})
		doc.db_insert()

	def test_every_purchase_index_is_installed_and_unique(self):
		for doctype, index, columns in self.indexes:
			with self.subTest(doctype=doctype):
				self.assertTrue(
					self.schema.index_present(doctype, index, columns),
					f"{index} is missing or not UNIQUE on {doctype} {columns} after install",
				)

	def test_a_duplicate_key_is_rejected_by_each_index(self):
		for doctype, index, columns in self.indexes:
			with self.subTest(doctype=doctype):
				key = str(uuid.uuid4())
				self._insert(doctype, columns, key)
				with self.assertRaises(frappe.UniqueValidationError) as ctx:
					self._insert(doctype, columns, key)
				self.assertIn(index, str(ctx.exception))
				frappe.db.rollback()
