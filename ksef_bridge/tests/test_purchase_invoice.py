from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from ksef_bridge import purchase_invoice
from ksef_bridge.ksef_bridge.doctype.ksef_invoice import ksef_invoice
from ksef_bridge.store import store_invoice
from ksef_bridge.tests.fixtures import (
	CORRECTION,
	ITEMS,
	SELLER_NIP,
	SUPPLIER,
	VAT,
	clear_stored_invoices,
	make_company,
	make_connection,
	make_fiscal_year,
	make_items,
	make_supplier,
	read_metadata,
	read_xml,
)


class PurchaseInvoiceTestCase(IntegrationTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# The company, which the class rolls back once done
		make_company()
		make_fiscal_year("2026-12-13")
		make_supplier()
		clear_stored_invoices()

	def setUp(self):
		frappe.db.savepoint("purchase_invoice_test")
		self.addCleanup(frappe.db.rollback, save_point="purchase_invoice_test")
		self.patch(purchase_invoice, "commit")
		self.patch(purchase_invoice, "rollback")
		self.white_list = self.patch(purchase_invoice, "is_account_on_white_list", return_value=True)
		self.log_error = self.patch(frappe, "log_error")

	def patch(self, target, attribute, **kwargs):
		patcher = patch.object(target, attribute, **kwargs)
		mock = patcher.start()
		self.addCleanup(patcher.stop)
		return mock

	def store(self, kind=VAT, **meta):
		return store_invoice(self.connection, read_metadata(kind, **meta), read_xml(kind))


class TestDrafting(PurchaseInvoiceTestCase):
	def setUp(self):
		super().setUp()
		self.connection = make_connection(import_seller=True, draft=True)

	def test_an_invoice_of_an_imported_seller_is_drafted(self):
		make_items()
		invoice = self.store()
		self.assertEqual(invoice.status, "Purchase Invoice Drafted", invoice.status_reason)
		draft = frappe.get_doc("Purchase Invoice", invoice.purchase_invoice)
		self.assertEqual(draft.docstatus, 0)
		self.assertEqual(draft.supplier, SUPPLIER)
		self.assertEqual(draft.company, self.connection.company)
		self.assertEqual(draft.ksef_number, invoice.name)
		self.assertEqual(draft.bill_no, "FV/D40A2D/1")
		self.assertEqual(str(draft.bill_date), "2026-12-13")
		self.assertEqual(str(draft.posting_date), "2026-12-13")
		self.assertEqual(str(draft.due_date), "2026-12-27")
		self.assertEqual(
			[(item.item_code, item.qty, item.rate, item.description) for item in draft.items],
			[
				(ITEMS["DON-30-ANT"], 2, 45.9, "Donica ceramiczna 30 cm, antracyt"),
				(ITEMS["ZIE-UNI-20L"], 5, 18.5, "Ziemia uniwersalna 20 l"),
				(ITEMS["SEK-PRO-200"], 1, 64, "Sekator ogrodowy 200 mm"),
			],
		)
		self.assertEqual(
			[(tax.charge_type, tax.account_head, tax.tax_amount) for tax in draft.taxes],
			[
				("Actual", self.connection.input_vat_account, 35.83),
				("Actual", self.connection.input_vat_account, 7.4),
			],
		)
		self.assertEqual(
			(draft.net_total, draft.total_taxes_and_charges, draft.grand_total), (248.3, 43.23, 291.53)
		)
		self.white_list.assert_called_once_with(
			SELLER_NIP, "34141506133293878941564600", frappe.utils.today()
		)
		# The Supplier has no bank account to compare the invoice's with
		self.assertIn("no bank account", invoice.bank_account_check)

	def test_a_line_without_an_item_needs_review_until_a_person_picks_one(self):
		make_items(with_supplier_codes=False)
		invoice = self.store()
		self.assertEqual(invoice.status, "Needs Review")
		self.assertIn("No Item for line 1, 2, 3", invoice.status_reason)
		self.assertFalse(frappe.db.exists("Purchase Invoice", {"ksef_number": invoice.name}))

		for line in invoice.items:
			line.item = ITEMS[line.seller_code]
		invoice.save()
		result = ksef_invoice.draft_purchase_invoice(invoice.name)
		self.assertEqual(result["status"], "Purchase Invoice Drafted", result["reason"])
		# The pick is remembered as the seller's code
		self.assertEqual(
			purchase_invoice.find_item(SUPPLIER, frappe._dict(seller_code="ZIE-UNI-20L")),
			ITEMS["ZIE-UNI-20L"],
		)

	def test_an_item_is_found_by_gtin(self):
		make_items(with_supplier_codes=False)
		item = frappe.get_doc("Item", ITEMS["DON-30-ANT"])
		item.append("barcodes", {"barcode": "5905363359473", "barcode_type": "EAN"})
		item.save()
		self.assertEqual(
			purchase_invoice.find_item(
				SUPPLIER, frappe._dict(seller_code="DON-30-ANT", gtin="5905363359473")
			),
			ITEMS["DON-30-ANT"],
		)

	def test_a_purchase_invoice_made_by_hand_is_linked_not_made_again(self):
		make_items()
		by_hand = frappe.get_doc(
			{
				"doctype": "Purchase Invoice",
				"company": self.connection.company,
				"supplier": SUPPLIER,
				"bill_no": "FV/D40A2D/1",
				"bill_date": "2026-12-13",
				"set_posting_time": 1,
				"posting_date": "2026-12-13",
				"items": [{"item_code": ITEMS["SEK-PRO-200"], "qty": 1, "rate": 248.3}],
			}
		).insert()
		invoice = self.store()
		self.assertEqual((invoice.status, invoice.purchase_invoice), ("Linked", by_hand.name))
		self.assertEqual(frappe.db.get_value("Purchase Invoice", by_hand.name, "ksef_number"), invoice.name)
		self.assertEqual(frappe.db.count("Purchase Invoice", {"supplier": SUPPLIER, "docstatus": 0}), 1)

	def test_a_correction_is_left_for_a_person(self):
		make_items()
		invoice = self.store(CORRECTION)
		self.assertEqual(invoice.status, "Needs Review")
		self.assertIn("KOR invoices", invoice.status_reason)

	def test_an_account_off_the_white_list_is_said(self):
		make_items()
		self.white_list.return_value = False
		invoice = self.store()
		self.assertIn("isn't on the VAT white list", invoice.bank_account_check)
		comments = frappe.get_all(
			"Comment",
			filters={"reference_doctype": "Purchase Invoice", "reference_name": invoice.purchase_invoice},
			pluck="content",
		)
		self.assertTrue(any("white list" in comment for comment in comments))

	def test_one_purchase_invoice_per_ksef_number(self):
		make_items()
		invoice = self.store()
		other = frappe.copy_doc(frappe.get_doc("Purchase Invoice", invoice.purchase_invoice))
		other.bill_no = "other"
		other.ksef_number = invoice.name
		self.assertRaisesRegex(frappe.ValidationError, "already has the KSeF number", other.insert)

	def test_a_deleted_purchase_invoice_frees_its_ksef_invoice(self):
		make_items()
		invoice = self.store()
		frappe.delete_doc("Purchase Invoice", invoice.purchase_invoice)
		invoice.reload()
		self.assertEqual(invoice.status, "New")
		self.assertIsNone(invoice.purchase_invoice)
		self.assertIn("was deleted", invoice.status_reason)
		self.assertTrue(ksef_invoice.draft_purchase_invoice(invoice.name)["purchase_invoice"])

	def test_an_ignored_invoice_is_not_drafted(self):
		make_items(with_supplier_codes=False)
		invoice = self.store()
		ksef_invoice.ignore(invoice.name, "A duplicate of a paper invoice")
		invoice.reload()
		self.assertEqual(
			(invoice.status, invoice.status_reason), ("Ignored", "A duplicate of a paper invoice")
		)
		self.assertIsNone(purchase_invoice.try_draft(invoice))
		ksef_invoice.restore(invoice.name)
		self.assertEqual(frappe.db.get_value("KSeF Invoice", invoice.name, "status"), "New")


class TestSellersNotImported(PurchaseInvoiceTestCase):
	def setUp(self):
		super().setUp()
		self.connection = make_connection(draft=True)

	def test_an_invoice_of_a_seller_not_ticked_stays_new(self):
		make_items()
		invoice = self.store()
		self.assertEqual(invoice.status, "New")
		self.assertIsNone(invoice.purchase_invoice)
		self.assertIn("isn't ticked", invoice.status_reason)

	def test_ticking_a_seller_drafts_its_invoices(self):
		make_items()
		invoice = self.store()
		self.connection.reload()
		row = self.connection.suppliers[0]
		row.supplier = SUPPLIER
		row.import_invoices = 1
		with patch.object(frappe, "enqueue") as enqueue:
			self.connection.save()
		self.assertEqual(enqueue.call_args.kwargs["seller_nip"], SELLER_NIP)
		self.assertEqual(enqueue.call_args.args[0], "ksef_bridge.purchase_invoice.draft_for_seller")

		purchase_invoice.draft_for_seller(self.connection.name, SELLER_NIP)
		self.assertEqual(
			frappe.db.get_value("KSeF Invoice", invoice.name, "status"), "Purchase Invoice Drafted"
		)
