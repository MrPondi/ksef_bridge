# Copyright (c) 2026, Karol Parzonka and contributors
# For license information, please see license.txt

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, getdate, today

from ksef_bridge import purchase_invoice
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
		# The site may call KSeF; the client is mocked where it is asked
		self.integrations_live = self.patch(ksef_connection, "integrations_live", return_value=True)
		# The connection is on DEMO, which makes Purchase Invoices only on a site in developer mode
		self.patch(purchase_invoice, "developer_mode", return_value=True)

	def patch(self, target, attribute, **kwargs):
		patcher = patch.object(target, attribute, **kwargs)
		mock = patcher.start()
		self.addCleanup(patcher.stop)
		return mock

	def test_the_token_says_its_reference_and_expiry(self):
		self.assertEqual(self.connection.token_reference, "20261201-EC-0000000000-0000000000-00")
		self.assertEqual(str(self.connection.token_valid_to), "2027-12-13")
		self.assertTrue(self.connection.token_valid_to_read)
		self.assertEqual(self.connection.get_password("ksef_token"), make_token())

	def test_a_token_without_its_expiry_needs_one_entered(self):
		self.connection.ksef_token = make_token(expires=None)
		# The last day read from the token before isn't this one's
		self.assertRaisesRegex(
			frappe.ValidationError, "Enter the KSeF token's Valid To", self.connection.save
		)

		self.connection.reload()
		self.connection.ksef_token = make_token(expires=None)
		self.connection.token_valid_to = "2027-03-31"
		self.connection.save()
		self.assertEqual(getdate(self.connection.token_valid_to), getdate("2027-03-31"))
		self.assertFalse(self.connection.token_valid_to_read)

		# Entered, it may be corrected without pasting the token again, but not to a day gone
		self.connection.token_valid_to = "2027-04-30"
		self.connection.save()
		self.connection.token_valid_to = "2026-01-01"
		self.assertRaisesRegex(frappe.ValidationError, "expired", self.connection.save)

	def test_a_new_token_never_keeps_the_date_entered_for_the_one_before(self):
		self.connection.ksef_token = make_token(expires=None)
		self.connection.token_valid_to = "2027-03-31"
		self.connection.save()
		self.assertFalse(self.connection.token_valid_to_read)

		# The renewal pasted without touching the date: the old token's date isn't the new one's
		self.connection.ksef_token = make_token(expires=None)
		self.assertRaisesRegex(
			frappe.ValidationError, "Enter the KSeF token's Valid To", self.connection.save
		)

		# Pasted with its own date, it is taken
		self.connection.reload()
		self.connection.ksef_token = make_token(expires=None)
		self.connection.token_valid_to = "2027-09-30"
		self.connection.save()
		self.assertEqual(getdate(self.connection.token_valid_to), getdate("2027-09-30"))

	def test_a_new_connection_with_a_token_without_its_expiry_needs_one(self):
		self.assertRaisesRegex(
			frappe.ValidationError,
			"Enter the KSeF token's Valid To",
			make_connection,
			ksef_token=make_token(expires=None),
		)
		connection = make_connection(ksef_token=make_token(expires=None), token_valid_to="2027-03-31")
		self.assertEqual(getdate(connection.token_valid_to), getdate("2027-03-31"))

	def test_a_connection_saved_before_without_an_expiry_needs_one_once_saved_again(self):
		self.connection.db_set({"token_valid_to": None, "token_valid_to_read": 0})
		self.connection.reload()
		self.connection.log_all_requests = 1
		self.assertRaisesRegex(
			frappe.ValidationError, "Enter the KSeF token's Valid To", self.connection.save
		)
		# Disabled, it is saved as it is
		self.connection.reload()
		self.connection.enabled = 0
		self.connection.save()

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
		self.connection.db_set("token_valid_to_read", 0)
		with patch.object(ksef_connection.KSeFClient, "from_connection", return_value=client):
			result = ksef_connection.test_connection(self.connection.name)
		self.assertTrue(result["ok"])
		self.assertIn("valid until", result["message"])
		self.assertEqual(
			frappe.db.get_value(
				"KSeF Connection", self.connection.name, ["token_valid_to", "token_valid_to_read"]
			),
			(getdate("2027-06-30"), 1),
		)

		client.authenticate.side_effect = KSeFAuthenticationError("KSeF refused the authentication: 450")
		with patch.object(ksef_connection.KSeFClient, "from_connection", return_value=client):
			result = ksef_connection.test_connection(self.connection.name)
		self.assertEqual(result, {"ok": False, "message": "KSeF refused the authentication: 450"})

	def test_a_site_whose_integrations_are_off_asks_ksef_nothing(self):
		self.integrations_live.return_value = False
		with patch.object(ksef_connection.KSeFClient, "from_connection") as from_connection:
			result = ksef_connection.test_connection(self.connection.name)
		from_connection.assert_not_called()
		self.assertFalse(result["ok"])
		self.assertIn("integrations are off", result["message"])

		self.connection.db_set("draft_purchase_invoices", 1)
		with patch.object(frappe, "enqueue") as enqueue:
			self.assertRaisesRegex(
				frappe.ValidationError,
				"integrations are off",
				ksef_connection.make_purchase_invoices,
				self.connection.name,
			)
		enqueue.assert_not_called()

		with patch("ksef_bridge.pull.enqueue_pull") as enqueue_pull:
			self.assertRaisesRegex(
				frappe.ValidationError,
				"integrations are off",
				ksef_connection.fetch_now,
				self.connection.name,
			)
			enqueue_pull.assert_not_called()
			self.integrations_live.return_value = True
			ksef_connection.fetch_now(self.connection.name)
			enqueue_pull.assert_called_once_with(self.connection.name)

	def test_the_form_shows_what_needs_someone(self):
		self.connection.db_set("token_valid_to", add_days(today(), 3))
		doc = frappe.get_doc("KSeF Connection", self.connection.name)
		doc.run_method("onload")
		alerts = doc.get_onload().alerts
		self.assertIn("token_expiring", [alert["code"] for alert in alerts])
