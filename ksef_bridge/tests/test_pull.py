from base64 import b64encode
from datetime import UTC, timedelta
from hashlib import sha256
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from ksef_bridge import pull, store
from ksef_bridge.client import KSeFError, KSeFRateLimited
from ksef_bridge.pull import WINDOW_DAYS, Limits
from ksef_bridge.tests.fixtures import (
	BUYER_NIP,
	SELLER_NIP,
	SPLIT_PAYMENT,
	SUPPLIER,
	VAT,
	clear_stored_invoices,
	make_company,
	make_connection,
	make_supplier,
	read_metadata,
	read_xml,
)
from ksef_bridge.utils import from_system_datetime, parse_ksef_datetime, to_ksef_datetime, to_system_datetime

HWM = "2026-12-13T12:30:00+00:00"


class FakeClient:
	"""
	KSeF as the pull sees it: pages of metadata, and each invoice's XML
	"""

	def __init__(self, pages=None, invoices=None):
		self.pages = list(pages or [])
		self.invoices = invoices or {}
		self.queries = []
		self.downloads = []

	def query_metadata(self, filters, page_offset=0, page_size=250):
		self.queries.append((frappe.parse_json(frappe.as_json(filters)), page_offset))
		if self.pages:
			return self.pages.pop(0)
		return {"invoices": [], "hasMore": False, "isTruncated": False, "permanentStorageHwmDate": None}

	def get_invoice(self, ksef_number):
		self.downloads.append(ksef_number)
		xml = self.invoices[ksef_number]
		if isinstance(xml, Exception):
			raise xml
		return xml, b64encode(sha256(xml).digest()).decode()


def page(*metas, has_more=False, truncated=False, hwm=HWM):
	return {
		"invoices": list(metas),
		"hasMore": has_more,
		"isTruncated": truncated,
		"permanentStorageHwmDate": hwm,
	}


class PullTestCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# The company, which the class rolls back once done
		make_company()
		clear_stored_invoices()

	def setUp(self):
		frappe.db.savepoint("pull_test")
		self.addCleanup(frappe.db.rollback, save_point="pull_test")
		self.connection = make_connection(sync_from="2026-12-13")
		for kind in ("queries", "downloads"):
			frappe.cache.delete_value(f"ksef_bridge:budget:DEMO:{BUYER_NIP}:{kind}")
		# A test's documents are rolled back after it, not committed, and its errors aren't logged: Error Logs
		# outlive a rollback
		self.patch(pull, "commit")
		self.patch(pull, "rollback")
		self.patch(pull, "sleep")
		self.patch(pull, "get_now", return_value=parse_ksef_datetime("2026-12-13T13:00:00Z"))
		self.log_error = self.patch(frappe, "log_error")
		self.vat = read_metadata(VAT)
		self.split_payment = read_metadata(SPLIT_PAYMENT)
		self.client = FakeClient(
			invoices={
				self.vat["ksefNumber"]: read_xml(VAT),
				self.split_payment["ksefNumber"]: read_xml(SPLIT_PAYMENT),
			}
		)
		self.patch(pull.KSeFClient, "from_connection", return_value=self.client)

	def patch(self, target, attribute, **kwargs):
		patcher = patch.object(target, attribute, **kwargs)
		mock = patcher.start()
		self.addCleanup(patcher.stop)
		return mock

	def run_pull(self):
		message = pull.pull(self.connection.name)
		self.connection.reload()
		return message

	def synced_up_to(self, moment):
		return to_system_datetime(parse_ksef_datetime(moment))


class TestPull(PullTestCase):
	def test_new_invoices_are_stored_with_their_xml_and_the_seller_listed(self):
		self.client.pages = [page(self.vat, self.split_payment)]
		message = self.run_pull()
		self.assertIn("2 new invoices stored", message)

		filters, page_offset = self.client.queries[0]
		self.assertEqual(page_offset, 0)
		self.assertEqual(filters["subjectType"], "Subject2")
		self.assertEqual(filters["dateRange"]["dateType"], "PermanentStorage")
		self.assertTrue(filters["dateRange"]["restrictToPermanentStorageHwmDate"])
		self.assertNotIn("to", filters["dateRange"])
		self.assertEqual(filters["dateRange"]["from"], to_ksef_datetime(from_system_datetime("2026-12-13")))

		invoice = frappe.get_doc("KSeF Invoice", self.vat["ksefNumber"])
		self.assertEqual(invoice.status, "New")
		self.assertIn("isn't ticked", invoice.status_reason)
		self.assertEqual(invoice.company, self.connection.company)
		self.assertEqual(invoice.invoice_number, "FV/D40A2D/1")
		self.assertEqual(invoice.seller_name, "Testowa Hurtownia 7494126630 sp. z o.o.")
		self.assertEqual(invoice.acquisition_date, self.synced_up_to(self.vat["acquisitionDate"]))
		self.assertEqual(len(invoice.items), 3)
		self.assertEqual(len(invoice.taxes), 2)
		self.assertEqual(len(invoice.extra_data), 3)
		self.assertEqual(invoice.xml_hash, self.vat["invoiceHash"])
		file = frappe.get_doc(
			"File", {"attached_to_doctype": "KSeF Invoice", "attached_to_name": invoice.name}
		)
		self.assertTrue(file.is_private)
		self.assertEqual(file.file_url, invoice.xml_file)
		self.assertEqual(store.read_xml(invoice), read_xml(VAT))
		self.assertEqual(frappe.get_doc("KSeF Invoice", self.split_payment["ksefNumber"]).split_payment, 1)

		self.assertEqual(len(self.connection.suppliers), 1)
		row = self.connection.suppliers[0]
		self.assertEqual((row.seller_nip, row.import_invoices), (SELLER_NIP, 0))
		self.assertEqual(row.seller_name, "Testowa Hurtownia 7494126630 sp. z o.o.")
		self.assertEqual(self.connection.synced_up_to, self.synced_up_to(HWM))
		self.assertEqual(self.connection.last_pull_message, message)

	def test_a_seller_listed_gets_the_supplier_of_its_nip(self):
		make_supplier()
		self.client.pages = [page(self.vat)]
		self.run_pull()
		self.assertEqual(self.connection.suppliers[0].supplier, SUPPLIER)

	def test_a_run_again_stores_and_downloads_nothing_new(self):
		self.client.pages = [page(self.vat)]
		self.run_pull()
		self.client.pages = [page(self.vat, self.split_payment)]
		message = self.run_pull()
		self.assertIn("1 new invoices stored", message)
		self.assertEqual(self.client.downloads, [self.vat["ksefNumber"], self.split_payment["ksefNumber"]])
		self.assertEqual(len(self.connection.suppliers), 1)

	def test_the_next_run_starts_where_the_last_ended(self):
		self.client.pages = [page(self.vat)]
		self.run_pull()
		self.run_pull()
		self.assertEqual(self.client.queries[-1][0]["dateRange"]["from"], "2026-12-13T12:30:00.000Z")

	@patch("ksef_bridge.utils.get_system_timezone", return_value="Europe/Warsaw")
	def test_a_long_backlog_is_asked_in_windows(self, _):
		self.connection.db_set("sync_from", "2026-08-01")
		self.client.pages = [page(hwm=None), page(self.vat)]
		self.run_pull()
		ranges = [filters["dateRange"] for filters, _ in self.client.queries]
		start = from_system_datetime("2026-08-01")
		self.assertEqual(ranges[0]["from"], to_ksef_datetime(start))
		# A window is WINDOW_DAYS of 24 hours, even across a change of the clocks (Poland's, on 25 October)
		end = start.astimezone(UTC) + timedelta(days=WINDOW_DAYS)
		self.assertEqual(ranges[0]["to"], to_ksef_datetime(end))
		self.assertEqual(ranges[0]["to"], "2026-10-29T22:00:00.000Z")
		# The next window starts where the last ended, and the last is open, up to KSeF's high-water mark
		self.assertEqual(ranges[1]["from"], ranges[0]["to"])
		self.assertNotIn("to", ranges[1])
		self.assertEqual(len(ranges), 2)
		self.assertEqual(self.connection.synced_up_to, self.synced_up_to(HWM))

	def test_a_window_ends_at_the_high_water_mark_when_it_lags(self):
		self.connection.db_set("sync_from", "2026-08-01")
		self.client.pages = [page(hwm="2026-09-01T00:00:00Z")]
		self.run_pull()
		self.assertEqual(len(self.client.queries), 1)
		self.assertEqual(self.connection.synced_up_to, self.synced_up_to("2026-09-01T00:00:00Z"))

	def test_pages_and_truncated_answers_are_followed(self):
		self.client.pages = [
			page(self.vat, has_more=True),
			page(self.split_payment, has_more=True, truncated=True),
			page(),
		]
		self.run_pull()
		self.assertEqual([offset for _, offset in self.client.queries], [0, 1, 0])
		self.assertEqual(
			self.client.queries[2][0]["dateRange"]["from"],
			to_ksef_datetime(parse_ksef_datetime(self.split_payment["permanentStorageDate"])),
		)
		self.assertEqual(len(self.client.downloads), 2)

	def test_a_spent_budget_stops_the_run_after_the_last_invoice_stored(self):
		self.patch(pull, "LIMITS", new={"DEMO": Limits(10, 10, 0, 1)})
		self.client.pages = [page(self.vat, self.split_payment)]
		message = self.run_pull()
		self.assertIn("1 new invoices stored", message)
		self.assertIn("Stopped", message)
		self.assertEqual(self.client.downloads, [self.vat["ksefNumber"]])
		self.assertEqual(self.connection.synced_up_to, self.synced_up_to(self.vat["permanentStorageDate"]))

	def test_the_hours_budget_is_kept_across_runs(self):
		self.patch(pull, "LIMITS", new={"DEMO": Limits(10, 1, 0, 50)})
		self.client.pages = [page(self.vat)]
		self.run_pull()
		self.client.pages = [page(self.split_payment)]
		message = self.run_pull()
		self.assertIn("are spent", message)
		self.assertEqual(len(self.client.downloads), 1)

	def test_an_invoice_that_cant_be_stored_stops_the_run_before_it(self):
		self.client.pages = [page(self.vat, self.split_payment)]
		real_store_invoice = store.store_invoice

		def store_invoice(connection, meta, xml, ksef_hash=None):
			if meta["ksefNumber"] == self.split_payment["ksefNumber"]:
				raise ValueError("a bug")
			return real_store_invoice(connection, meta, xml, ksef_hash)

		with patch.object(pull, "store_invoice", side_effect=store_invoice):
			message = self.run_pull()
		self.assertIn("couldn't be stored", message)
		self.assertTrue(frappe.db.exists("KSeF Invoice", self.vat["ksefNumber"]))
		self.assertFalse(frappe.db.exists("KSeF Invoice", self.split_payment["ksefNumber"]))
		self.assertEqual(self.connection.synced_up_to, self.synced_up_to(self.vat["permanentStorageDate"]))
		self.log_error.assert_called_once()

	def test_ksef_failing_stops_the_run_and_is_logged(self):
		self.client.invoices[self.vat["ksefNumber"]] = KSeFError("KSeF answered 500")
		self.client.pages = [page(self.vat)]
		message = self.run_pull()
		self.assertIn("KSeF answered 500", message)
		self.assertIsNone(self.connection.synced_up_to)
		self.log_error.assert_called_once()

	def test_ksef_asking_to_wait_is_not_an_error(self):
		self.client.invoices[self.vat["ksefNumber"]] = KSeFRateLimited("KSeF asks to wait 600 seconds", 600)
		self.client.pages = [page(self.vat)]
		message = self.run_pull()
		self.assertIn("600 seconds", message)
		self.log_error.assert_not_called()

	def test_an_expired_token_pulls_nothing(self):
		self.connection.db_set("token_valid_to", "2026-01-01")
		message = self.run_pull()
		self.assertIn("expired", message)
		self.assertEqual(self.client.queries, [])

	def test_pull_all_queues_the_enabled_connections(self):
		with patch.object(pull, "enqueue_pull") as enqueue_pull:
			pull.pull_all()
		self.assertIn(self.connection.name, [call.args[0] for call in enqueue_pull.call_args_list])


class TestStore(PullTestCase):
	def test_an_xml_that_isnt_what_ksef_says_needs_review(self):
		meta = read_metadata(VAT, invoiceHash="something else")
		invoice = store.store_invoice(self.connection, meta, read_xml(VAT))
		self.assertEqual(invoice.status, "Needs Review")
		self.assertIn("SHA-256", invoice.status_reason)

	def test_an_invoice_that_cant_be_read_is_stored_for_review(self):
		meta = read_metadata(VAT, invoiceHash=None)
		invoice = store.store_invoice(self.connection, meta, b"<Invoice/>")
		self.assertEqual(invoice.status, "Needs Review")
		self.assertIn("Not an FA invoice", invoice.status_reason)
		# What the metadata says is kept
		self.assertEqual(invoice.invoice_number, "FV/D40A2D/1")
		self.assertEqual(invoice.grand_total, 291.53)
		self.assertTrue(invoice.xml_file)

	def test_the_stored_hook_is_called_and_one_that_fails_is_logged(self):
		calls = []
		frappe.local.ksef_test_hook_calls = calls
		hooks = {
			"ksef_invoice_stored": [
				"ksef_bridge.tests.test_pull.record_hook",
				"ksef_bridge.tests.test_pull.failing_hook",
			]
		}
		get_hooks = frappe.get_hooks

		def get_test_hooks(hook=None, *args, **kwargs):
			return hooks[hook] if hook in hooks else get_hooks(hook, *args, **kwargs)

		with patch.object(frappe, "get_hooks", side_effect=get_test_hooks):
			invoice = store.store_invoice(self.connection, read_metadata(VAT), read_xml(VAT))
		self.assertEqual(calls, [invoice.name])
		self.assertTrue(frappe.db.exists("KSeF Invoice", invoice.name))
		self.log_error.assert_called_once()


def record_hook(doc):
	frappe.local.ksef_test_hook_calls.append(doc.name)


def failing_hook(doc):
	frappe.db.set_value("KSeF Invoice", doc.name, "status_reason", "changed by a hook that then failed")
	raise ValueError("a hook's bug")
