# Copyright (c) 2026, Karol Parzonka and contributors
# For license information, please see license.txt

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, today

from ksef_bridge.client import KSeFAuthenticationError
from ksef_bridge.ksef_bridge.doctype.ksef_connection import ksef_connection
from ksef_bridge.tests.fixtures import BUYER_NIP, SELLER_NIP, make_company, make_connection, make_token

# Frappe would make test records of every doctype a KSeF Connection links to, and so ERPNext's whole set,
# committed: the tests make their own (tests/fixtures.py)
IGNORE_TEST_RECORD_DEPENDENCIES = ["Company", "Account", "Supplier"]


class TestKSeFConnection(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# The company, which the class rolls back once done
		make_company()

	def setUp(self):
		frappe.db.savepoint("ksef_connection_test")
		self.addCleanup(frappe.db.rollback, save_point="ksef_connection_test")
		self.connection = make_connection()

	def test_the_token_says_its_reference_and_expiry(self):
		self.assertEqual(self.connection.token_reference, "20261201-EC-0000000000-0000000000-00")
		self.assertEqual(str(self.connection.token_valid_to), "2027-12-13")
		self.assertEqual(self.connection.get_password("ksef_token"), make_token())

	def test_a_token_of_another_nip_is_refused(self):
		self.connection.ksef_token = make_token(SELLER_NIP)
		self.assertRaisesRegex(frappe.ValidationError, "made for the NIP", self.connection.save)

	def test_an_expired_token_is_refused(self):
		self.connection.ksef_token = make_token(expires="20260101")
		self.assertRaisesRegex(frappe.ValidationError, "expired", self.connection.save)

	def test_the_nip_is_normalised_and_checked(self):
		self.connection.nip = f"PL {BUYER_NIP[:3]}-{BUYER_NIP[3:]}"
		self.connection.save()
		self.assertEqual(self.connection.nip, BUYER_NIP)
		self.connection.nip = "1234567890"
		self.assertRaisesRegex(frappe.ValidationError, "isn't a valid NIP", self.connection.save)

	def test_the_nip_must_be_the_companys(self):
		self.connection.nip = SELLER_NIP
		self.connection.ksef_token = make_token(SELLER_NIP)
		self.assertRaisesRegex(frappe.ValidationError, "must be the Company's", self.connection.save)

	def test_make_purchase_invoices_queues_those_waiting_once_making_is_on(self):
		self.assertRaisesRegex(
			frappe.ValidationError,
			"Tick Make Purchase Invoices first",
			ksef_connection.make_purchase_invoices,
			self.connection.name,
		)
		self.connection.db_set("draft_purchase_invoices", 1)
		with patch.object(frappe, "enqueue") as enqueue:
			ksef_connection.make_purchase_invoices(self.connection.name)
		self.assertEqual(enqueue.call_args.args[0], "ksef_bridge.purchase_invoice.make_waiting")
		self.assertEqual(enqueue.call_args.kwargs["connection"], self.connection.name)

	def test_test_connection_says_how_long_the_token_lasts(self):
		client = MagicMock()
		client.get_token_status.return_value = {"status": "Active", "validTo": "2027-06-30T00:00:00+00:00"}
		with patch.object(ksef_connection.KSeFClient, "from_connection", return_value=client):
			result = ksef_connection.test_connection(self.connection.name)
		self.assertTrue(result["ok"])
		self.assertIn("valid until", result["message"])
		self.assertEqual(
			str(frappe.db.get_value("KSeF Connection", self.connection.name, "token_valid_to")), "2027-06-30"
		)

		client.authenticate.side_effect = KSeFAuthenticationError("KSeF refused the authentication: 450")
		with patch.object(ksef_connection.KSeFClient, "from_connection", return_value=client):
			result = ksef_connection.test_connection(self.connection.name)
		self.assertEqual(result, {"ok": False, "message": "KSeF refused the authentication: 450"})

	def test_managers_are_reminded_of_a_token_about_to_expire(self):
		self.connection.db_set("token_valid_to", add_days(today(), 7))
		with patch.object(frappe, "sendmail") as sendmail:
			ksef_connection.notify_expiring_tokens()
		self.assertTrue(
			frappe.db.exists(
				"Notification Log",
				{"document_type": "KSeF Connection", "document_name": self.connection.name},
			)
		)
		if sendmail.called:
			self.assertIn("expires in 7 days", sendmail.call_args.kwargs["subject"])

		self.connection.db_set("token_valid_to", add_days(today(), 8))
		frappe.db.delete("Notification Log", {"document_name": self.connection.name})
		ksef_connection.notify_expiring_tokens()
		self.assertFalse(frappe.db.exists("Notification Log", {"document_name": self.connection.name}))
