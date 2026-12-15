from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from ksef_bridge import purchase_invoice
from ksef_bridge.ksef_bridge.doctype.ksef_invoice import ksef_invoice
from ksef_bridge.patches import supplier_decides
from ksef_bridge.store import store_invoice
from ksef_bridge.tests.fixtures import (
	COMPANY,
	CORRECTION,
	ITEMS,
	SELLER_ACCOUNT,
	SELLER_NIP,
	SPLIT_PAYMENT,
	SUPPLIER,
	VAT,
	clear_stored_invoices,
	get_leaf,
	make_bank_account,
	make_company,
	make_connection,
	make_fiscal_year,
	make_items,
	make_supplier,
	read_metadata,
	read_xml,
)

# Sellers' NIPs made up for the tests (their check digits right), as data/'s are
OTHER_NIP = "7315820007"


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
		self.enqueue = self.patch(frappe, "enqueue")

	def patch(self, target, attribute, **kwargs):
		patcher = patch.object(target, attribute, **kwargs)
		mock = patcher.start()
		self.addCleanup(patcher.stop)
		return mock

	def store(self, kind=VAT, xml=None, **meta):
		if xml is not None:
			# An invoice changed here: KSeF's hash is the original's
			meta.setdefault("invoiceHash", None)
		return store_invoice(self.connection, read_metadata(kind, **meta), xml or read_xml(kind))

	def store_changed(self, *replacements, kind=VAT):
		xml = read_xml(kind).decode()
		for old, new in replacements:
			self.assertIn(old, xml)
			xml = xml.replace(old, new)
		return self.store(kind, xml=xml.encode())

	def assertQueued(self, seller_nip):
		queued = [
			call.kwargs.get("seller_nip")
			for call in self.enqueue.call_args_list
			if call.args and call.args[0] == "ksef_bridge.purchase_invoice.pick_up_seller"
		]
		self.assertEqual(queued, [seller_nip] if seller_nip else [])

	def assertKSeFInvoiceUnchanged(self, invoice):
		"""
		Nothing done to the Purchase Invoice has changed the KSeF Invoice
		"""
		self.assertEqual(frappe.db.get_value("KSeF Invoice", invoice.name, "modified"), invoice.modified)
		self.assertEqual(
			frappe.db.get_value(
				"KSeF Invoice", invoice.name, ["status", "status_reason", "purchase_invoice"], as_dict=True
			),
			{
				"status": invoice.status,
				"status_reason": invoice.status_reason,
				"purchase_invoice": invoice.purchase_invoice,
			},
		)

	def assertNotMade(self, invoice, *reasons):
		"""
		Made on its own, no Purchase Invoice was made, as it couldn't be submitted: the KSeF Invoice says why
		"""
		self.assertEqual(invoice.status, "Not Copied")
		self.assertIn("No Purchase Invoice made, as it couldn't be submitted", invoice.status_reason)
		for reason in reasons:
			self.assertIn(reason, invoice.status_reason)
		self.assertIsNone(invoice.purchase_invoice)
		self.assertFalse(frappe.db.exists("Purchase Invoice", {"ksef_number": invoice.name}))

	def make_by_hand(self, invoice):
		"""
		A person makes the Purchase Invoice from the KSeF Invoice: a draft
		"""
		result = ksef_invoice.make_purchase_invoice(invoice.name)
		self.assertEqual(result["status"], "Copied", result["reason"])
		self.assertTrue(result["reason"].startswith("Copied as a draft"))
		copy = frappe.get_doc("Purchase Invoice", result["purchase_invoice"])
		self.assertEqual((copy.docstatus, copy.ksef_number), (0, invoice.name))
		invoice.reload()
		return copy

	def get_comments(self, purchase_invoice_name):
		return frappe.get_all(
			"Comment",
			filters={"reference_doctype": "Purchase Invoice", "reference_name": purchase_invoice_name},
			pluck="content",
		)


class TestMaking(PurchaseInvoiceTestCase):
	def setUp(self):
		super().setUp()
		self.connection = make_connection(make_invoices=True)

	def test_an_invoice_of_a_supplier_is_submitted(self):
		make_items()
		make_bank_account()
		invoice = self.store()
		self.assertEqual((invoice.status, invoice.status_reason), ("Copied", None))
		self.assertIsNone(invoice.bank_account_check)
		made = frappe.get_doc("Purchase Invoice", invoice.purchase_invoice)
		self.assertEqual(made.docstatus, 1)
		self.assertEqual(made.supplier, SUPPLIER)
		self.assertEqual(made.company, self.connection.company)
		self.assertEqual(made.ksef_number, invoice.name)
		self.assertEqual(made.bill_no, "FV/D40A2D/1")
		self.assertEqual(str(made.bill_date), "2026-12-13")
		self.assertEqual(str(made.posting_date), "2026-12-13")
		self.assertEqual(str(made.due_date), "2026-12-27")
		self.assertEqual(
			[(item.item_code, item.qty, item.rate, item.description) for item in made.items],
			[
				(ITEMS["DON-30-ANT"], 2, 45.9, "Donica ceramiczna 30 cm, antracyt"),
				(ITEMS["ZIE-UNI-20L"], 5, 18.5, "Ziemia uniwersalna 20 l"),
				(ITEMS["SEK-PRO-200"], 1, 64, "Sekator ogrodowy 200 mm"),
			],
		)
		self.assertEqual(
			[(tax.charge_type, tax.account_head, tax.tax_amount) for tax in made.taxes],
			[
				("Actual", self.connection.input_vat_account, 35.83),
				("Actual", self.connection.input_vat_account, 7.4),
			],
		)
		self.assertEqual(
			(made.net_total, made.total_taxes_and_charges, made.grand_total, made.outstanding_amount),
			(248.3, 43.23, 291.53, 291.53),
		)
		self.white_list.assert_called_once_with(SELLER_NIP, SELLER_ACCOUNT, frappe.utils.today())

	def test_an_account_the_supplier_hasnt_makes_none_until_a_person_does(self):
		make_items()
		invoice = self.store()
		self.assertNotMade(invoice, "The Supplier has no bank account in ERPNext")

		# A person makes it, as a draft, changes it and submits it: warned, and the KSeF Invoice stays
		copy = self.make_by_hand(invoice)
		self.assertIn("no bank account", invoice.status_reason)
		self.assertIn("no bank account", invoice.bank_account_check)
		self.assertTrue(any("no bank account" in comment for comment in self.get_comments(copy.name)))
		copy.items[0].rate = 50
		with patch.object(frappe, "msgprint") as msgprint:
			copy.submit()
		self.assertTrue(any("net total is 256.5" in str(call.args[0]) for call in msgprint.call_args_list))
		self.assertKSeFInvoiceUnchanged(invoice)

	def test_an_account_off_the_white_list_makes_none(self):
		make_items()
		make_bank_account()
		self.white_list.return_value = False
		self.assertNotMade(self.store(), "isn't on the VAT white list")

	def test_totals_that_differ_make_none(self):
		make_items()
		make_bank_account()
		invoice = self.store_changed(("<P_11>91.80</P_11>", "<P_11>92.80</P_11>"))
		self.assertNotMade(invoice, "net total is 249.3, the KSeF invoice's 248.3", "gross total is 292.53")

	def test_a_line_without_an_item_makes_none_until_a_person_does(self):
		make_items(with_supplier_codes=False)
		make_bank_account()
		invoice = self.store()
		self.assertNotMade(
			invoice,
			f"Line 1 matches no Item: give one the Supplier Part Number DON-30-ANT for {SUPPLIER}",
			"Line 3 matches no Item",
		)

		# A person makes it: the lines without an Item copied without one, for them to pick
		copy = self.make_by_hand(invoice)
		self.assertIn(
			"Line 1 has no Item: pick it on the Purchase Invoice, and give the Item the Supplier Part Number "
			"DON-30-ANT",
			invoice.status_reason,
		)
		self.assertEqual(
			[(row.item_code, row.item_name, row.qty, row.rate) for row in copy.items],
			[
				(None, "Donica ceramiczna 30 cm, antracyt", 2, 45.9),
				(None, "Ziemia uniwersalna 20 l", 5, 18.5),
				(None, "Sekator ogrodowy 200 mm", 1, 64),
			],
		)
		self.assertEqual((copy.net_total, copy.grand_total), (248.3, 291.53))

		# Staff pick the Items on the copy and submit it; the KSeF Invoice stays as it was
		for row, code in zip(copy.items, ITEMS, strict=True):
			row.item_code = ITEMS[code]
		copy.submit()
		self.assertKSeFInvoiceUnchanged(invoice)

	def test_a_ksef_invoice_is_read_only(self):
		make_items()
		invoice = frappe.get_doc("KSeF Invoice", self.store().name)
		invoice.items[0].item = ITEMS["ZIE-UNI-20L"]
		self.assertRaisesRegex(frappe.ValidationError, "what KSeF holds", invoice.save)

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

	def test_one_purchase_invoice_per_ksef_number(self):
		make_items()
		make_bank_account()
		invoice = self.store()
		other = frappe.copy_doc(frappe.get_doc("Purchase Invoice", invoice.purchase_invoice))
		other.bill_no = "other"
		other.ksef_number = invoice.name
		self.assertRaisesRegex(frappe.ValidationError, "already has the KSeF number", other.insert)

	def test_cancelling_the_copy_leaves_the_ksef_invoice_and_staff_make_it_again(self):
		make_items()
		make_bank_account()
		invoice = self.store()
		first = invoice.purchase_invoice
		self.assertEqual(frappe.db.get_value("Purchase Invoice", first, "docstatus"), 1)
		# While the copy stands, none is made again
		self.assertRaisesRegex(
			frappe.ValidationError,
			"cancel or delete it first",
			ksef_invoice.make_purchase_invoice,
			invoice.name,
		)
		invoice.reload()
		frappe.get_doc("Purchase Invoice", first).cancel()
		self.assertKSeFInvoiceUnchanged(invoice)
		# Never copied again on its own
		purchase_invoice.make_waiting(self.connection.name)
		self.assertKSeFInvoiceUnchanged(invoice)

		copy = self.make_by_hand(invoice)
		self.assertNotEqual(copy.name, first)
		self.assertEqual((invoice.status, invoice.status_reason), ("Copied", "Copied as a draft"))
		self.assertEqual(invoice.purchase_invoice, copy.name)

	def test_a_draft_copy_is_deleted_from_its_side_and_made_again(self):
		make_items(with_supplier_codes=False)
		invoice = self.store()
		draft = self.make_by_hand(invoice)
		self.assertRaisesRegex(
			frappe.ValidationError,
			"cancel or delete it first",
			ksef_invoice.make_purchase_invoice,
			invoice.name,
		)

		# Deleted as any draft, though the KSeF Invoice links to it, which stays as it was
		frappe.delete_doc("Purchase Invoice", draft.name)
		self.assertKSeFInvoiceUnchanged(invoice)
		# Parsed again with its link to the copy deleted
		ksef_invoice.parse_again(invoice.name)
		invoice.reload()

		again = self.make_by_hand(invoice)
		self.assertEqual(frappe.db.count("Purchase Invoice", {"ksef_number": invoice.name}), 1)
		self.assertEqual(invoice.purchase_invoice, again.name)

	def test_a_connection_with_invoices_is_not_deleted(self):
		self.store()
		self.assertRaisesRegex(
			frappe.ValidationError,
			"has KSeF Invoices",
			frappe.delete_doc,
			"KSeF Connection",
			self.connection.name,
		)

	def test_an_ignored_invoice_is_not_made(self):
		make_items()
		self.connection.db_set("draft_purchase_invoices", 0)
		invoice = self.store()
		ksef_invoice.ignore(invoice.name, "A duplicate of a paper invoice")
		invoice.reload()
		self.assertEqual(
			(invoice.status, invoice.status_reason), ("Ignored", "A duplicate of a paper invoice")
		)
		self.assertIsNone(purchase_invoice.try_make(invoice))
		ksef_invoice.restore(invoice.name)
		self.assertEqual(frappe.db.get_value("KSeF Invoice", invoice.name, "status"), "New")

	def test_a_submit_erpnext_refuses_makes_none(self):
		make_items()
		make_bank_account()
		with patch(
			"erpnext.accounts.doctype.purchase_invoice.purchase_invoice.PurchaseInvoice.on_submit",
			side_effect=frappe.ValidationError("The period is closed"),
		):
			invoice = self.store()
		self.assertNotMade(invoice, "ERPNext refused it: The period is closed")


class TestTryingAgain(PurchaseInvoiceTestCase):
	"""
	An invoice not copied, as it couldn't be submitted, is tried again once what stopped it may be fixed
	"""

	def setUp(self):
		super().setUp()
		self.connection = make_connection(make_invoices=True)

	def get_queued(self):
		return [
			call.kwargs.get("seller_nip")
			for call in self.enqueue.call_args_list
			if call.args and call.args[0] == "ksef_bridge.purchase_invoice.try_again"
		]

	def assertSubmitted(self, invoice):
		invoice.reload()
		self.assertEqual((invoice.status, invoice.status_reason), ("Copied", None))
		self.assertEqual(frappe.db.get_value("Purchase Invoice", invoice.purchase_invoice, "docstatus"), 1)

	def test_items_given_the_sellers_codes_try_it_again(self):
		make_items(with_supplier_codes=False)
		make_bank_account()
		invoice = self.store()
		self.assertNotMade(invoice, "Line 1 matches no Item")

		# Tried again as it is: it stays as it was, its modified too
		modified = frappe.db.get_value("KSeF Invoice", invoice.name, "modified")
		purchase_invoice.try_again()
		self.assertEqual(frappe.db.get_value("KSeF Invoice", invoice.name, "modified"), modified)

		# An Item saved with its codes as they were: nothing is queued
		self.enqueue.reset_mock()
		item = frappe.get_doc("Item", ITEMS["DON-30-ANT"])
		item.description = "Donica"
		item.save()
		self.assertEqual(self.get_queued(), [])

		for code, name in ITEMS.items():
			item = frappe.get_doc("Item", name)
			item.append("supplier_items", {"supplier": SUPPLIER, "supplier_part_no": code})
			item.save()
		self.assertEqual(self.get_queued(), [None, None, None])
		purchase_invoice.try_again()
		self.assertSubmitted(invoice)

	def test_a_bank_account_of_the_supplier_tries_its_invoices_again(self):
		make_items()
		invoice = self.store()
		self.assertNotMade(invoice, "The Supplier has no bank account in ERPNext")
		make_bank_account()
		self.assertEqual(self.get_queued(), [SELLER_NIP])
		purchase_invoice.try_again(SELLER_NIP)
		self.assertSubmitted(invoice)

	def test_the_connections_button_tries_them_again(self):
		make_items()
		invoice = self.store()
		self.assertNotMade(invoice)
		make_bank_account()
		purchase_invoice.make_waiting(self.connection.name)
		self.assertSubmitted(invoice)

	def test_an_invoice_needing_review_is_not_tried_again(self):
		make_items()
		make_bank_account()
		invoice = self.store(CORRECTION)
		self.assertEqual(invoice.status, "Needs Review")
		purchase_invoice.try_again()
		purchase_invoice.make_waiting(self.connection.name)
		self.assertEqual(frappe.db.get_value("KSeF Invoice", invoice.name, "status"), "Needs Review")


class TestNoSupplier(PurchaseInvoiceTestCase):
	def setUp(self):
		super().setUp()
		self.connection = make_connection(make_invoices=True)
		make_items()
		make_bank_account()

	def test_a_seller_no_supplier_has_is_only_a_ksef_invoice(self):
		invoice = self.store_changed((f"<NIP>{SELLER_NIP}</NIP>", f"<NIP>{OTHER_NIP}</NIP>"))
		self.assertEqual(invoice.status, "No Supplier")
		self.assertIn(f"No Supplier has the NIP {OTHER_NIP}", invoice.status_reason)
		self.assertIsNone(invoice.purchase_invoice)
		self.assertFalse(frappe.db.exists("Purchase Invoice", {"ksef_number": invoice.name}))
		# The daily check finds no Supplier for it either
		purchase_invoice.pick_up_waiting()
		self.assertEqual(frappe.db.get_value("KSeF Invoice", invoice.name, "status"), "No Supplier")

	def test_two_suppliers_with_the_nip_make_none(self):
		other = frappe.get_doc(
			{
				"doctype": "Supplier",
				"supplier_name": "_Test KSeF Seller Twin",
				"supplier_group": get_leaf("Supplier Group"),
				"tax_id": SELLER_NIP,
			}
		)
		with patch.object(frappe, "msgprint") as msgprint:
			other.insert()
		self.assertTrue(any("same Tax ID" in str(call.args[0]) for call in msgprint.call_args_list))
		invoice = self.store()
		self.assertEqual(invoice.status, "No Supplier")
		self.assertIn(f"{SUPPLIER}, _Test KSeF Seller Twin all have the NIP", invoice.status_reason)
		self.assertIsNone(invoice.purchase_invoice)

		# Once one is disabled, the other's invoices are picked up
		other.disabled = 1
		other.save()
		self.assertQueued(SELLER_NIP)
		purchase_invoice.pick_up_seller(SELLER_NIP)
		self.assertEqual(frappe.db.get_value("KSeF Invoice", invoice.name, "status"), "Copied")

	def test_a_supplier_given_the_nip_later_picks_up_its_invoices(self):
		frappe.db.set_value("Supplier", SUPPLIER, "tax_id", None)
		invoice = self.store()
		self.assertEqual(invoice.status, "No Supplier")

		supplier = frappe.get_doc("Supplier", SUPPLIER)
		supplier.tax_id = f"PL{SELLER_NIP}"
		supplier.save()
		self.assertQueued(SELLER_NIP)
		# Saved again, unchanged: nothing more is queued
		self.enqueue.reset_mock()
		supplier.save()
		self.assertQueued(None)

		purchase_invoice.pick_up_seller(SELLER_NIP)
		invoice.reload()
		self.assertEqual(invoice.status, "Copied", invoice.status_reason)
		self.assertEqual(
			frappe.db.get_value("Purchase Invoice", invoice.purchase_invoice, "supplier"), SUPPLIER
		)

	def test_the_daily_check_picks_up_what_the_supplier_event_missed(self):
		frappe.db.set_value("Supplier", SUPPLIER, "disabled", 1)
		invoice = self.store()
		self.assertEqual(invoice.status, "No Supplier")
		# Enabled in the database: no event
		frappe.db.set_value("Supplier", SUPPLIER, "disabled", 0)
		purchase_invoice.pick_up_waiting()
		self.assertEqual(frappe.db.get_value("KSeF Invoice", invoice.name, "status"), "Copied")

	def test_nothing_is_made_with_making_off(self):
		self.connection.db_set("draft_purchase_invoices", 0)
		invoice = self.store()
		self.assertEqual(
			(invoice.status, invoice.status_reason, invoice.purchase_invoice), ("New", None, None)
		)
		purchase_invoice.make_waiting(self.connection.name)
		self.assertEqual(frappe.db.get_value("KSeF Invoice", invoice.name, "status"), "New")

		# Turned on, the button makes those pulled before
		self.connection.db_set("draft_purchase_invoices", 1)
		purchase_invoice.make_waiting(self.connection.name)
		self.assertEqual(frappe.db.get_value("KSeF Invoice", invoice.name, "status"), "Copied")


class TestReceiptsAndOrders(PurchaseInvoiceTestCase):
	def setUp(self):
		super().setUp()
		self.connection = make_connection(make_invoices=True)
		make_items()
		make_bank_account()
		self.item = ITEMS["DON-30-ANT"]
		item = frappe.get_doc("Item", self.item)
		item.is_stock_item = 1
		item.save()
		self.warehouse = frappe.db.get_value("Warehouse", {"company": COMPANY, "is_group": 0}, "name")

	def make_receipt(self, qty, posting_date="2026-12-10", purchase_order=None):
		receipt = frappe.get_doc(
			{
				"doctype": "Purchase Receipt",
				"company": COMPANY,
				"supplier": SUPPLIER,
				"set_posting_time": 1,
				"posting_date": posting_date,
				"items": [
					{
						"item_code": self.item,
						"qty": qty,
						"rate": 45.9,
						"warehouse": self.warehouse,
						"purchase_order": purchase_order.name if purchase_order else None,
						"purchase_order_item": purchase_order.items[0].name if purchase_order else None,
					}
				],
			}
		).insert()
		receipt.submit()
		return receipt

	def make_order(self, qty):
		order = frappe.get_doc(
			{
				"doctype": "Purchase Order",
				"company": COMPANY,
				"supplier": SUPPLIER,
				"transaction_date": "2026-12-01",
				"schedule_date": "2026-12-10",
				"items": [
					{
						"item_code": self.item,
						"qty": qty,
						"rate": 45.9,
						"warehouse": self.warehouse,
						"schedule_date": "2026-12-10",
					}
				],
			}
		).insert()
		order.submit()
		return order

	def test_a_line_bills_the_oldest_receipt_that_covers_it(self):
		too_small = self.make_receipt(1, "2026-12-05")
		order = self.make_order(5)
		receipt = self.make_receipt(5, "2026-12-08", purchase_order=order)
		self.make_receipt(5, "2026-12-09")
		invoice = self.store()
		self.assertEqual(invoice.status, "Copied", invoice.status_reason)
		line = frappe.get_doc("Purchase Invoice", invoice.purchase_invoice).items[0]
		self.assertEqual(
			(line.purchase_receipt, line.pr_detail, line.purchase_order, line.po_detail),
			(receipt.name, receipt.items[0].name, order.name, order.items[0].name),
		)
		self.assertEqual(
			frappe.db.get_value("Purchase Receipt Item", receipt.items[0].name, "billed_amt"), 91.8
		)
		self.assertEqual(frappe.db.get_value("Purchase Receipt", too_small.name, "per_billed"), 0)

	def test_receipts_that_dont_cover_the_line_make_none(self):
		receipt = self.make_receipt(1)
		invoice = self.store()
		self.assertNotMade(invoice, f"Purchase Receipts of {self.item} still to bill ({receipt.name})")
		# Made by hand, the line bills no receipt, for the person to link
		self.assertIsNone(self.make_by_hand(invoice).items[0].purchase_receipt)

	def test_a_line_without_a_receipt_bills_its_order(self):
		order = self.make_order(2)
		invoice = self.store()
		self.assertEqual(invoice.status, "Copied", invoice.status_reason)
		line = frappe.get_doc("Purchase Invoice", invoice.purchase_invoice).items[0]
		self.assertEqual(
			(line.purchase_order, line.po_detail, line.purchase_receipt),
			(order.name, order.items[0].name, None),
		)
		self.assertEqual(frappe.db.get_value("Purchase Order", order.name, "per_billed"), 100)


class TestMigration(PurchaseInvoiceTestCase):
	"""
	The patch supplier_decides, from the rows of the Suppliers table it removes
	"""

	def setUp(self):
		super().setUp()
		self.connection = make_connection(make_invoices=True)
		make_items()
		make_bank_account()

	def make_supplier(self, name, tax_id=None):
		return (
			frappe.get_doc(
				{
					"doctype": "Supplier",
					"supplier_name": name,
					"supplier_group": get_leaf("Supplier Group"),
					"tax_id": tax_id,
				}
			)
			.insert()
			.name
		)

	def row(self, seller_nip, supplier=None, ticked=0):
		return frappe._dict(
			parent=self.connection.name,
			seller_nip=seller_nip,
			seller_name=f"Seller {seller_nip}",
			supplier=supplier,
			import_invoices=ticked,
		)

	def test_what_was_ticked_and_matched_is_carried(self):
		picked = self.make_supplier("_Test KSeF Picked")
		other_tax_id = self.make_supplier("_Test KSeF Other Tax ID", "PL1111111111")
		unticked_supplier = self.make_supplier("_Test KSeF Not Ticked")
		ticked_nip, unticked_nip, conflict_nip = "8462030005", "9583140006", "6049270006"

		# Invoices as the old code left them
		drafted = self.store()
		drafted.db_set("status", supplier_decides.DRAFTED)
		self.connection.db_set("draft_purchase_invoices", 0)
		new_unknown = self.store_changed(
			(f"<NIP>{SELLER_NIP}</NIP>", f"<NIP>{OTHER_NIP}</NIP>"), kind=SPLIT_PAYMENT
		)
		frappe.db.set_value("KSeF Invoice", new_unknown.name, "status_reason", supplier_decides.NOT_TICKED)

		supplier_decides.migrate(
			[
				self.row(SELLER_NIP, SUPPLIER, ticked=1),
				self.row(ticked_nip, picked, ticked=1),
				self.row(conflict_nip, other_tax_id, ticked=1),
				self.row(unticked_nip, unticked_supplier),
				self.row(OTHER_NIP),
			]
		)

		# The Supplier picked and ticked takes the NIP; the others are left as they were, and said
		self.assertEqual(frappe.db.get_value("Supplier", picked, "tax_id"), ticked_nip)
		self.assertEqual(frappe.db.get_value("Supplier", other_tax_id, "tax_id"), "PL1111111111")
		self.assertIsNone(frappe.db.get_value("Supplier", unticked_supplier, "tax_id"))
		comment = frappe.get_all(
			"Comment",
			filters={
				"reference_doctype": "KSeF Connection",
				"reference_name": self.connection.name,
				"content": ("like", "%Suppliers table%"),
			},
			pluck="content",
		)[0]
		self.assertIn("The Suppliers table, removed", comment)
		self.assertIn(
			f"{ticked_nip} (Seller {ticked_nip}), Supplier {picked}, ticked: the Supplier was given", comment
		)
		self.assertIn("not carried: the Supplier's Tax ID is PL1111111111", comment)
		self.assertIn("not carried, as it wasn't ticked", comment)
		self.assertIn(f"No Supplier has the NIP {OTHER_NIP}", comment)

		self.assertEqual(frappe.db.get_value("KSeF Invoice", drafted.name, "status"), "Copied")
		self.assertEqual(
			frappe.db.get_value("KSeF Invoice", new_unknown.name, ["status", "status_reason"]),
			(
				"No Supplier",
				f"No Supplier has the NIP {OTHER_NIP}: create one with it as its Tax ID to make its Purchase Invoices",
			),
		)
		# Nothing was made or submitted
		self.assertFalse(frappe.db.exists("Purchase Invoice", {"ksef_number": new_unknown.name}))
