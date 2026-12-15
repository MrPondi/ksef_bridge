"""
KSeF's DEMO environment, for real: the app's client (ksef2 in its own httpx.Client), Test Connection and
pull, with a KSeF token of the company's on DEMO (pre-production, signed in to as PROD is, so its token is
a secret). Read only: it sends nothing and drafts nothing, and what the pull stores is rolled back.

Secrets: KSEF_DEMO_NIP (the company's NIP) and KSEF_DEMO_TOKEN (a KSeF token with InvoiceRead, made on DEMO
in the Ministry's taxpayer app; it expires, at most a year on).
"""

import hashlib
from base64 import b64encode
from datetime import timedelta
from unittest.mock import patch

import frappe
from frappe.utils import add_days, getdate, today

from ksef_bridge import pull, purchase_invoice
from ksef_bridge.client import KSeFClient
from ksef_bridge.ksef_bridge.doctype.ksef_connection.ksef_connection import test_connection
from ksef_bridge.ksef_token import parse_token
from ksef_bridge.tests.fixtures import COMPANY, clear_stored_invoices, make_company
from ksef_bridge.tests.live import LiveTestCase
from ksef_bridge.utils import to_ksef_datetime

DAYS = 30


class TestKSeFDemo(LiveTestCase):
	secrets = ("KSEF_DEMO_NIP", "KSEF_DEMO_TOKEN")

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.nip = cls.secret("KSEF_DEMO_NIP").removeprefix("PL")
		token = cls.secret("KSEF_DEMO_TOKEN")
		valid_to = parse_token(token).valid_to
		if valid_to and getdate(valid_to) < getdate(today()):
			raise AssertionError(f"KSEF_DEMO_TOKEN expired on {valid_to}: make a new one on DEMO")
		# The test company is the DEMO NIP's, as a KSeF Connection takes the Company's NIP only
		make_company()
		frappe.db.set_value("Company", COMPANY, "tax_id", f"PL{cls.nip}")
		if frappe.db.exists("KSeF Connection", COMPANY):
			frappe.delete_doc("KSeF Connection", COMPANY, force=True)
		cls.connection = frappe.get_doc(
			{
				"doctype": "KSeF Connection",
				"company": COMPANY,
				"enabled": 1,
				"environment": "DEMO",
				"nip": cls.nip,
				"ksef_token": token,
				# A token that doesn't carry its last day needs one entered: any will do here, as signing in
				# says whether it still holds
				"token_valid_to": valid_to or add_days(today(), 1),
				"sync_from": add_days(today(), -DAYS),
			}
		).insert()

	def setUp(self):
		frappe.db.savepoint("ksef_demo_test")
		self.addCleanup(frappe.db.rollback, save_point="ksef_demo_test")
		for target, name in (
			(pull, "commit"),
			(pull, "rollback"),
			(purchase_invoice, "commit"),
			(purchase_invoice, "rollback"),
		):
			self.patch(target, name)
		self.log_error = self.patch(frappe, "log_error")

	def patch(self, target, attribute, **kwargs):
		patcher = patch.object(target, attribute, **kwargs)
		mock = patcher.start()
		self.addCleanup(patcher.stop)
		return mock

	def test_the_token_is_taken(self):
		result = test_connection(self.connection.name)
		self.assertTrue(result["ok"], result["message"])

	def test_an_invoice_is_listed_and_downloaded_as_ksef_says(self):
		client = KSeFClient.from_connection(self.connection)
		now = frappe.utils.now_datetime()
		listed = client.query_metadata(
			{
				"subjectType": "Subject2",
				"dateRange": {
					"dateType": "PermanentStorage",
					"from": to_ksef_datetime(now - timedelta(days=DAYS)),
					"to": to_ksef_datetime(now),
				},
			},
			0,
			10,
		)
		self.assertIn("invoices", listed)
		if not listed["invoices"]:
			self.skipTest(f"DEMO holds no invoice for {self.nip} from the last {DAYS} days")
		meta = listed["invoices"][0]
		xml, ksef_hash = client.get_invoice(meta["ksefNumber"])
		self.assertEqual(ksef_hash, b64encode(hashlib.sha256(xml).digest()).decode())
		self.assertEqual(ksef_hash, meta["invoiceHash"])

	def test_the_pull_stores_what_demo_holds(self):
		# What a site already pulled from DEMO for this NIP is set aside, for the pull to store it again
		clear_stored_invoices(frappe.get_all("KSeF Invoice", {"buyer_nip": self.nip}, pluck="name"))
		message = pull.pull(self.connection.name)
		self.assertFalse(self.log_error.called, self.log_error.call_args_list)
		for invoice in frappe.get_all(
			"KSeF Invoice",
			{"ksef_connection": self.connection.name},
			["name", "status", "status_reason"],
		):
			# What KSeF gave is the company's, and the XML is what KSeF says it is
			for reason in ("SHA-256", "not the company's"):
				self.assertNotIn(reason, invoice.status_reason or "", invoice.name)
		self.connection.reload()
		self.assertTrue(self.connection.last_pull_on, message)
		self.assertEqual(self.connection.last_successful_pull_on, self.connection.last_pull_on, message)
