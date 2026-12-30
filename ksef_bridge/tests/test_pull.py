from base64 import b64encode
from datetime import UTC, timedelta
from hashlib import sha256
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from ksef_bridge import pull, purchase_invoice, store
from ksef_bridge.client import KSeFAuthenticationError, KSeFError, KSeFRateLimited
from ksef_bridge.ksef_bridge.doctype.ksef_invoice import ksef_invoice
from ksef_bridge.pull import WINDOW_DAYS, Limits
from ksef_bridge.tests.fixtures import (
	BUYER_NIP,
	CORRECTION,
	SELLER_NIP,
	SPLIT_PAYMENT,
	VAT,
	clear_stored_invoices,
	make_company,
	make_connection,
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
		for kind in (VAT, SPLIT_PAYMENT):
			ksef_number = read_metadata(kind)["ksefNumber"]
			frappe.cache.delete_value(f"ksef_bridge:download-failures:DEMO:{BUYER_NIP}:{ksef_number}")
		# A test's documents are rolled back after it, not committed, and its errors aren't logged: Error Logs
		# outlive a rollback
		self.patch(pull, "commit")
		self.patch(pull, "rollback")
		self.patch(pull, "sleep")
		self.patch(pull, "get_now", return_value=parse_ksef_datetime("2026-12-13T13:00:00Z"))
		self.log_error = self.patch(frappe, "log_error")
		# The site may call KSeF (its site config's integrations_live): KSeF is the FakeClient
		self.patch(pull, "integrations_live", return_value=True)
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
		# The connection makes no Purchase Invoices
		self.assertEqual((invoice.status, invoice.status_reason), ("New", None))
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

		self.assertEqual(self.connection.synced_up_to, self.synced_up_to(HWM))
		self.assertEqual(self.connection.last_pull_message, message)

	def test_a_run_again_stores_and_downloads_nothing_new(self):
		self.client.pages = [page(self.vat)]
		self.run_pull()
		self.client.pages = [page(self.vat, self.split_payment)]
		message = self.run_pull()
		self.assertIn("1 new invoices stored", message)
		self.assertEqual(self.client.downloads, [self.vat["ksefNumber"], self.split_payment["ksefNumber"]])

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
		self.patch(pull, "LIMITS", new=Limits(10, 10, 0, 1))
		self.client.pages = [page(self.vat, self.split_payment)]
		message = self.run_pull()
		self.assertIn("1 new invoices stored", message)
		self.assertIn("Stopped", message)
		self.assertEqual(self.client.downloads, [self.vat["ksefNumber"]])
		self.assertEqual(self.connection.synced_up_to, self.synced_up_to(self.vat["permanentStorageDate"]))

	def test_the_hours_budget_is_kept_across_runs(self):
		self.patch(pull, "LIMITS", new=Limits(10, 1, 0, 50))
		self.client.pages = [page(self.vat)]
		self.run_pull()
		self.client.pages = [page(self.split_payment)]
		message = self.run_pull()
		self.assertIn("are spent", message)
		self.assertEqual(len(self.client.downloads), 1)

	def fail_to_store(self, *ksef_numbers, error=None):
		"""
		Make storing the invoices of these KSeF numbers fail, as a bug would, while the patch lasts
		"""
		real_store_invoice = store.store_invoice

		def store_invoice(connection, meta, xml, ksef_hash=None):
			if meta["ksefNumber"] in ksef_numbers:
				raise error or ValueError("a bug")
			return real_store_invoice(connection, meta, xml, ksef_hash)

		return patch.object(pull, "store_invoice", side_effect=store_invoice)

	def test_an_invoice_that_cant_be_stored_is_set_aside_and_the_run_goes_on(self):
		self.client.pages = [page(self.vat, self.split_payment)]
		with self.fail_to_store(self.vat["ksefNumber"]):
			message = self.run_pull()
		self.assertIn("1 new invoices stored", message)
		self.assertIn(f"set aside, Storing Failed: {self.vat['ksefNumber']}", message)
		self.assertEqual(self.connection.synced_up_to, self.synced_up_to(HWM))
		self.assertTrue(frappe.db.exists("KSeF Invoice", self.split_payment["ksefNumber"]))
		self.log_error.assert_called_once()

		# Kept as far as it can be: its KSeF number, what KSeF's list says, the error and the XML
		invoice = frappe.get_doc("KSeF Invoice", self.vat["ksefNumber"])
		self.assertEqual(invoice.status, "Storing Failed")
		self.assertIn("ValueError('a bug')", invoice.status_reason)
		self.assertEqual(invoice.invoice_number, "FV/D40A2D/1")
		self.assertEqual(invoice.seller_nip, SELLER_NIP)
		self.assertEqual(invoice.company, self.connection.company)
		self.assertEqual(invoice.xml_hash, self.vat["invoiceHash"])
		self.assertEqual(store.read_xml(invoice), read_xml(VAT))
		self.assertEqual(invoice.items, [])

	def test_the_next_run_stores_an_invoice_set_aside(self):
		files = {"attached_to_doctype": "KSeF Invoice", "attached_to_name": self.vat["ksefNumber"]}
		# A site that pulled the invoice for real has its File already
		files_before = frappe.db.count("File", files)
		self.client.pages = [page(self.vat)]
		with self.fail_to_store(self.vat["ksefNumber"]):
			self.run_pull()
		message = self.run_pull()
		self.assertIn("1 set aside before stored now", message)
		# From the XML it kept: not downloaded again
		self.assertEqual(self.client.downloads, [self.vat["ksefNumber"]])
		invoice = frappe.get_doc("KSeF Invoice", self.vat["ksefNumber"])
		self.assertEqual((invoice.status, invoice.status_reason), ("New", None))
		self.assertEqual(len(invoice.items), 3)
		self.assertEqual(invoice.xml_hash, self.vat["invoiceHash"])
		# Its XML is attached once only
		self.assertEqual(frappe.db.count("File", files), files_before + 1)

	def test_an_invoice_still_failing_stays_set_aside_without_a_new_error_log(self):
		self.client.pages = [page(self.vat)]
		with self.fail_to_store(self.vat["ksefNumber"]):
			self.run_pull()
		with patch.object(pull, "store_again", side_effect=ValueError("the same bug")):
			message = self.run_pull()
		self.assertIn(f"1 set aside before still couldn't be stored: {self.vat['ksefNumber']}", message)
		invoice = frappe.get_doc("KSeF Invoice", self.vat["ksefNumber"])
		self.assertEqual(invoice.status, "Storing Failed")
		self.assertIn("the same bug", invoice.status_reason)
		self.log_error.assert_called_once()

	def test_store_again_stores_an_invoice_set_aside_at_once(self):
		self.client.pages = [page(self.vat)]
		with self.fail_to_store(self.vat["ksefNumber"]):
			self.run_pull()
		result = ksef_invoice.store_again(self.vat["ksefNumber"])
		self.assertEqual(result["status"], "New")
		self.assertEqual(len(frappe.get_doc("KSeF Invoice", self.vat["ksefNumber"]).items), 3)
		self.assertRaises(frappe.ValidationError, ksef_invoice.store_again, self.vat["ksefNumber"])

	def test_an_invoice_set_aside_without_its_xml_is_downloaded_again(self):
		self.client.pages = [page(self.vat)]
		with (
			self.fail_to_store(self.vat["ksefNumber"]),
			patch.object(store, "attach_xml", side_effect=OSError("disk full")),
		):
			self.run_pull()
		invoice = frappe.get_doc("KSeF Invoice", self.vat["ksefNumber"])
		self.assertEqual(invoice.status, "Storing Failed")
		self.assertFalse(invoice.xml_file)
		self.assertIn("disk full", invoice.status_reason)

		message = self.run_pull()
		self.assertIn("1 set aside before stored now", message)
		self.assertEqual(self.client.downloads, [self.vat["ksefNumber"]] * 2)
		invoice.reload()
		self.assertEqual(invoice.status, "New")
		self.assertEqual(store.read_xml(invoice), read_xml(VAT))

	def test_an_invoice_that_cant_even_be_set_aside_stops_the_run_before_it(self):
		self.client.pages = [page(self.vat, self.split_payment)]
		with (
			self.fail_to_store(self.split_payment["ksefNumber"]),
			patch.object(pull, "set_aside", side_effect=ValueError("the database is full")),
		):
			message = self.run_pull()
		self.assertIn("nor set aside", message)
		self.assertTrue(frappe.db.exists("KSeF Invoice", self.vat["ksefNumber"]))
		self.assertFalse(frappe.db.exists("KSeF Invoice", self.split_payment["ksefNumber"]))
		self.assertEqual(self.connection.synced_up_to, self.synced_up_to(self.vat["permanentStorageDate"]))

	def test_the_database_failing_for_a_moment_stops_the_run_before_the_invoice(self):
		self.client.pages = [page(self.vat)]
		with self.fail_to_store(self.vat["ksefNumber"], error=frappe.QueryDeadlockError("deadlock")):
			message = self.run_pull()
		self.assertIn("couldn't be stored", message)
		self.assertFalse(frappe.db.exists("KSeF Invoice", self.vat["ksefNumber"]))
		self.assertIsNone(self.connection.synced_up_to)

	def test_ksef_failing_stops_the_run_and_is_logged(self):
		self.client.invoices[self.vat["ksefNumber"]] = KSeFError("KSeF answered 500")
		self.client.pages = [page(self.vat)]
		message = self.run_pull()
		self.assertIn("KSeF answered 500", message)
		self.assertIsNone(self.connection.synced_up_to)
		self.log_error.assert_called_once()

	def test_an_invoice_ksef_wont_give_is_set_aside_after_a_few_runs(self):
		ksef_number = self.vat["ksefNumber"]
		self.client.invoices[ksef_number] = KSeFError("KSeF answered 404: no such invoice", 404)
		# The first runs stop before it: KSeF may give it next time
		for _run in range(pull.DOWNLOAD_ATTEMPTS - 1):
			self.client.pages = [page(self.vat, self.split_payment)]
			message = self.run_pull()
			self.assertIn("no such invoice", message)
			self.assertIsNone(self.connection.synced_up_to)
			self.assertFalse(frappe.db.exists("KSeF Invoice", ksef_number))

		# Then it is set aside, without its XML, and the run goes on past it
		self.client.pages = [page(self.vat, self.split_payment)]
		message = self.run_pull()
		self.assertIn(f"set aside, Storing Failed: {ksef_number}", message)
		self.assertIn("1 new invoices stored", message)
		self.assertEqual(self.connection.synced_up_to, self.synced_up_to(HWM))
		invoice = frappe.get_doc("KSeF Invoice", ksef_number)
		self.assertEqual(invoice.status, "Storing Failed")
		self.assertFalse(invoice.xml_file)
		self.assertIn(f"didn't give its XML, {pull.DOWNLOAD_ATTEMPTS} runs in a row", invoice.status_reason)
		self.assertIn("no such invoice", invoice.status_reason)
		self.assertEqual(invoice.invoice_number, "FV/D40A2D/1")
		self.assertEqual(invoice.xml_hash, self.vat["invoiceHash"])

		# Once KSeF gives it, the next run stores it
		self.client.invoices[ksef_number] = read_xml(VAT)
		message = self.run_pull()
		self.assertIn("1 set aside before stored now", message)
		invoice.reload()
		self.assertEqual(invoice.status, "New")
		self.assertEqual(store.read_xml(invoice), read_xml(VAT))

	def test_what_fails_every_invoice_never_sets_one_aside(self):
		for error in (
			KSeFError("KSeF couldn't be reached: timed out"),
			KSeFError("KSeF answered 503", 503),
			KSeFError("KSeF answered 401", 401),
		):
			self.client.invoices[self.vat["ksefNumber"]] = error
			for _run in range(pull.DOWNLOAD_ATTEMPTS + 1):
				self.client.pages = [page(self.vat)]
				message = self.run_pull()
				self.assertIn(str(error), message)
			self.assertFalse(frappe.db.exists("KSeF Invoice", self.vat["ksefNumber"]))
			self.assertIsNone(self.connection.synced_up_to)

	def test_ksef_asking_to_wait_is_not_an_error(self):
		self.client.invoices[self.vat["ksefNumber"]] = KSeFRateLimited("KSeF asks to wait 600 seconds", 429)
		self.client.pages = [page(self.vat)]
		message = self.run_pull()
		self.assertIn("600 seconds", message)
		self.log_error.assert_not_called()

	def test_a_connection_without_a_token_says_so(self):
		error = KSeFAuthenticationError("The KSeF Connection has no KSeF token")
		with patch.object(pull.KSeFClient, "from_connection", side_effect=error):
			message = self.run_pull()
		self.assertIn("no KSeF token", message)
		self.connection.reload()
		self.assertEqual(self.connection.last_pull_message, message)
		self.log_error.assert_not_called()

	def test_an_expired_token_pulls_nothing(self):
		self.connection.db_set("token_valid_to", "2026-01-01")
		message = self.run_pull()
		self.assertIn("expired", message)
		self.assertEqual(self.client.queries, [])

	def test_an_expiry_entered_by_hand_warns_but_doesnt_stop_the_pull(self):
		# Entered by hand, it may be wrong: KSeF says whether the token holds
		self.connection.db_set({"token_valid_to": "2026-01-01", "token_valid_to_read": 0})
		self.client.pages = [page(self.vat)]
		message = self.run_pull()
		self.assertIn("1 new invoices stored", message)
		self.assertTrue(self.client.queries)

	def test_pull_all_queues_the_enabled_connections(self):
		with patch.object(pull, "enqueue_pull") as enqueue_pull:
			pull.pull_all()
		self.assertIn(self.connection.name, [call.args[0] for call in enqueue_pull.call_args_list])

	def test_a_site_whose_integrations_are_off_pulls_nothing_quietly(self):
		self.client.pages = [page(self.vat)]
		with (
			patch.object(pull, "integrations_live", return_value=False),
			patch.object(pull, "enqueue_pull") as enqueue_pull,
			patch.object(pull.KSeFClient, "from_connection") as from_connection,
			patch.object(pull, "skipped") as skipped,
		):
			pull.pull_all()
			message = self.run_pull()
		enqueue_pull.assert_not_called()
		from_connection.assert_not_called()
		self.assertEqual(skipped.call_count, 2)
		self.assertIn("integrations are off", message)
		self.assertEqual(self.client.queries, [])
		self.log_error.assert_not_called()
		# Nothing written: the connection says what its last real pull did
		self.assertIsNone(self.connection.last_pull_on)

	def test_a_pull_that_asked_ksef_to_the_end_is_the_last_successful_one(self):
		self.client.pages = [page(self.vat)]
		self.run_pull()
		self.assertTrue(self.connection.last_successful_pull_on)
		self.assertEqual(self.connection.last_successful_pull_on, self.connection.last_pull_on)

	def test_a_pull_that_stopped_isnt_successful(self):
		self.connection.db_set("last_successful_pull_on", "2026-12-13 08:00:00")
		self.client.invoices[self.vat["ksefNumber"]] = KSeFError("KSeF couldn't be reached: timeout")
		self.client.pages = [page(self.vat)]
		message = self.run_pull()
		self.assertIn("couldn't be reached", message)
		self.assertEqual(str(self.connection.last_successful_pull_on), "2026-12-13 08:00:00")
		self.assertNotEqual(self.connection.last_pull_on, self.connection.last_successful_pull_on)

	def test_a_pull_that_spent_the_hours_budget_is_successful(self):
		self.connection.db_set("last_successful_pull_on", "2026-12-13 08:00:00")
		with patch.object(pull, "LIMITS", Limits(18, 60, 0, 1)):
			self.client.pages = [page(self.vat, self.split_payment)]
			message = self.run_pull()
		self.assertIn("1 invoices are the most one run downloads", message)
		self.assertEqual(self.connection.last_successful_pull_on, self.connection.last_pull_on)


class TestStore(PullTestCase):
	def test_an_xml_that_isnt_what_ksef_says_needs_review(self):
		meta = read_metadata(VAT, invoiceHash="something else")
		invoice = store.store_invoice(self.connection, meta, read_xml(VAT))
		self.assertEqual(invoice.status, "Needs Review")
		self.assertIn("SHA-256", invoice.status_reason)
		# Read again, it still isn't, nor once it was ignored
		ksef_invoice.parse_again(invoice.name)
		invoice.reload()
		self.assertEqual((invoice.status, invoice.xml_hash), ("Needs Review", "something else"))
		ksef_invoice.ignore(invoice.name, "A test")
		ksef_invoice.restore(invoice.name)
		invoice.reload()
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

	def test_a_long_seller_name_and_invoice_number_are_stored(self):
		# FA(3) allows names of 512 characters and numbers of 256
		name = "Hurtownia Ogrodnicza " + "Bardzo Długa Nazwa " * 25
		name = name[:512].strip()
		number = "FV/" + "1234567890" * 25
		xml = (
			read_xml(VAT)
			.decode()
			.replace("<Nazwa>Testowa Hurtownia 7494126630 sp. z o.o.</Nazwa>", f"<Nazwa>{name}</Nazwa>")
			.replace("<P_2>FV/D40A2D/1</P_2>", f"<P_2>{number}</P_2>")
			.encode()
		)
		meta = read_metadata(
			VAT, invoiceHash=None, invoiceNumber=number, seller={"nip": SELLER_NIP, "name": name}
		)
		invoice = store.store_invoice(self.connection, meta, xml)
		invoice.reload()
		self.assertEqual(invoice.status, "New")
		self.assertEqual(invoice.seller_name, name)
		self.assertEqual(invoice.invoice_number, number)

	def test_a_correction_of_many_invoices_is_stored(self):
		# A year-end rebate corrects every invoice of the year: FA(3) allows 50,000
		corrected = [f"{SELLER_NIP}-20261213-5DF{index:03X}400000-E6" for index in range(120)]
		original = read_xml(CORRECTION).decode()
		start = original.index("<DaneFaKorygowanej>")
		end = original.index("</DaneFaKorygowanej>") + len("</DaneFaKorygowanej>")
		entries = "".join(
			"<DaneFaKorygowanej><DataWystFaKorygowanej>2026-12-13</DataWystFaKorygowanej>"
			f"<NrFaKorygowanej>FV/D40A2D/{index}</NrFaKorygowanej><NrKSeF>1</NrKSeF>"
			f"<NrKSeFFaKorygowanej>{number}</NrKSeFFaKorygowanej></DaneFaKorygowanej>"
			for index, number in enumerate(corrected, 1)
		)
		xml = (original[:start] + entries + original[end:]).encode()
		invoice = store.store_invoice(self.connection, read_metadata(CORRECTION, invoiceHash=None), xml)
		invoice.reload()
		self.assertEqual(invoice.status, "New")
		self.assertEqual(invoice.corrected_ksef_number.splitlines(), corrected)
		self.assertEqual(len(invoice.corrected_invoice_number.splitlines()), 120)

	def test_a_purchase_invoice_that_fails_to_be_made_leaves_the_invoice_stored(self):
		with patch.object(store, "make_on_its_own", side_effect=ValueError("a bug")):
			invoice = store.store_invoice(self.connection, read_metadata(VAT), read_xml(VAT))
		invoice.reload()
		self.assertEqual(invoice.status, "Needs Review")
		self.assertIn("couldn't be made", invoice.status_reason)
		self.assertEqual(len(invoice.items), 3)
		self.assertTrue(invoice.xml_file)
		self.log_error.assert_called_once()

	def test_the_database_failing_for_a_moment_while_copying_is_not_the_invoices_fault(self):
		for error in (frappe.QueryTimeoutError("Lock wait timeout"), frappe.QueryDeadlockError("Deadlock")):
			with patch.object(store, "make_on_its_own", side_effect=error):
				self.assertRaises(
					type(error), store.store_invoice, self.connection, read_metadata(VAT), read_xml(VAT)
				)
			clear_stored_invoices([self.vat["ksefNumber"]])

		# The pull stops before it, for the next run to store it again
		self.client.pages = [page(self.vat)]
		with patch.object(
			store,
			"make_on_its_own",
			side_effect=frappe.QueryTimeoutError("Lock wait timeout"),
		):
			message = self.run_pull()
		self.assertIn("Lock wait timeout", message)
		self.assertIsNone(self.connection.synced_up_to)
		self.assertNotEqual(
			frappe.db.get_value("KSeF Invoice", self.vat["ksefNumber"], "status"), "Needs Review"
		)
		self.log_error.assert_called_once()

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
