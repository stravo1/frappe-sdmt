from unittest import SkipTest

import psycopg

import frappe
from frappe.tests import IntegrationTestCase


class TestAbortedTransactionRecovery(IntegrationTestCase):
	"""The tests run in name order: the first leaves the transaction aborted, the second needs a usable one."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if frappe.db.db_type != "postgres":
			raise SkipTest("only Postgres aborts a transaction on a failed query")

	def test_1_leave_the_transaction_aborted(self):
		with self.assertRaises(psycopg.errors.UndefinedTable):
			frappe.db.sql('SELECT 1 FROM "tabNo Such Table For Recovery"')

	def test_2_the_next_test_gets_a_usable_transaction(self):
		self.assertEqual(frappe.db.sql("SELECT 1")[0][0], 1)
