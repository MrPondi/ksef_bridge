from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.purchase_invoice.purchase_invoice import make_debit_note
from frappe.tests import IntegrationTestCase

from ksef_bridge import purchase_invoice, status
from ksef_bridge.ksef_bridge.doctype.ksef_connection import ksef_connection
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
from ksef_bridge.utils import IntegrationsOff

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
		# The site may ask the VAT white list (its site config's integrations_live): it is mocked
		self.integrations_live = self.patch(purchase_invoice, "integrations_live", return_value=True)
		# The tests' connection is on DEMO, which makes Purchase Invoices only on a site in developer mode: the
		# test site is taken to be one, and the tests of the rule say otherwise
		self.developer_mode = self.patch(purchase_invoice, "developer_mode", return_value=True)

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

	def assertCopySubmitted(self, invoice, copy):
		"""
		Its copy submitted, by staff or a Re-check: the KSeF Invoice is Copied, and links to it
		"""
		self.assertEqual(
			frappe.db.get_value(
				"KSeF Invoice", invoice.name, ["status", "status_reason", "purchase_invoice"], as_dict=True
			),
			{"status": "Copied", "status_reason": None, "purchase_invoice": copy.name},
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

	def assertPartlyCopied(self, invoice, *reasons):
		"""
		Made on its own as a draft of the lines that match an Item: the lines left out said on both documents
		"""
		invoice.reload()
		self.assertEqual(invoice.status, "Partly Copied", invoice.status_reason)
		self.assertTrue(
			invoice.status_reason.startswith("Copied as a draft without the lines that match no Item"),
			invoice.status_reason,
		)
		for reason in reasons:
			self.assertIn(reason, invoice.status_reason)
		draft = frappe.get_doc("Purchase Invoice", invoice.purchase_invoice)
		self.assertEqual((draft.docstatus, draft.ksef_number), (0, invoice.name))
		self.assertEqual(draft.remarks, invoice.status_reason)
		self.assertTrue(
			any(
				"Copied as a draft without the lines" in comment and all(r in comment for r in reasons)
				for comment in self.get_comments(draft.name)
			)
		)
		return draft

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

		# A person makes it, as a draft, changes it and submits it: warned, and the KSeF Invoice is Copied
		copy = self.make_by_hand(invoice)
		self.assertIn("no bank account", invoice.status_reason)
		self.assertIn("no bank account", invoice.bank_account_check)
		self.assertTrue(any("no bank account" in comment for comment in self.get_comments(copy.name)))
		copy.items[0].rate = 50
		with patch.object(frappe, "msgprint") as msgprint:
			copy.submit()
		self.assertTrue(any("net total is 256.5" in str(call.args[0]) for call in msgprint.call_args_list))
		self.assertCopySubmitted(invoice, copy)

	def test_an_account_off_the_white_list_makes_none(self):
		make_items()
		make_bank_account()
		self.white_list.return_value = False
		self.assertNotMade(self.store(), "isn't on the VAT white list")

	def test_a_site_whose_integrations_are_off_asks_no_white_list_and_makes_none(self):
		make_items()
		make_bank_account()
		self.white_list.side_effect = IntegrationsOff("The VAT white list isn't called")
		self.assertNotMade(self.store(), "isn't checked on the VAT white list: integrations are off")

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

		# Staff pick the Items on the copy and submit it: the KSeF Invoice is Copied
		for row, code in zip(copy.items, ITEMS, strict=True):
			row.item_code = ITEMS[code]
		copy.submit()
		self.assertCopySubmitted(invoice, copy)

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

	def make_booked_by_hand(self, rate=248.3, bill_no="FV/D40A2D/1", supplier=SUPPLIER):
		"""
		A Purchase Invoice staff entered themselves from the supplier's PDF, before the KSeF invoice was pulled
		"""
		return frappe.get_doc(
			{
				"doctype": "Purchase Invoice",
				"company": self.connection.company,
				"supplier": supplier,
				"bill_no": bill_no,
				"bill_date": "2026-12-13",
				"set_posting_time": 1,
				"posting_date": "2026-12-13",
				"items": [{"item_code": ITEMS["SEK-PRO-200"], "qty": 1, "rate": rate}],
			}
		).insert()

	def assertBookedByHand(self, invoice, by_hand):
		"""
		Nothing made, nothing linked: the KSeF Invoice Needs Review, naming the Purchase Invoice made by hand
		"""
		invoice.reload()
		self.assertEqual((invoice.status, invoice.purchase_invoice), ("Needs Review", None))
		self.assertIn(
			f"The Purchase Invoice {by_hand.name} of {SUPPLIER}, made by hand", invoice.status_reason
		)
		self.assertIn("lest it be booked twice", invoice.status_reason)
		self.assertIsNone(frappe.db.get_value("Purchase Invoice", by_hand.name, "ksef_number"))
		self.assertEqual(
			frappe.get_all(
				"Purchase Invoice",
				filters={"supplier": SUPPLIER, "docstatus": ("<", 2)},
				pluck="name",
			),
			[by_hand.name],
		)

	def test_a_purchase_invoice_made_by_hand_is_neither_linked_nor_made_again(self):
		make_items()
		make_bank_account()
		by_hand = self.make_booked_by_hand()
		invoice = self.store()
		self.assertBookedByHand(invoice, by_hand)

		# No path makes a second: the jobs, the connection's button, Parse Again then the button, by hand
		purchase_invoice.try_again()
		purchase_invoice.make_waiting(self.connection.name)
		purchase_invoice.make_each([invoice.name])
		purchase_invoice.pick_up_waiting()
		self.assertBookedByHand(invoice, by_hand)
		ksef_invoice.parse_again(invoice.name)
		purchase_invoice.make_waiting(self.connection.name)
		self.assertBookedByHand(invoice, by_hand)
		result = ksef_invoice.make_purchase_invoice(invoice.name)
		self.assertEqual((result["purchase_invoice"], result["status"]), (None, "Needs Review"))
		self.assertBookedByHand(invoice, by_hand)

		# The form offers it to link
		doc = frappe.get_doc("KSeF Invoice", invoice.name)
		doc.run_method("onload")
		self.assertEqual(doc.get_onload().purchase_invoice_to_link, by_hand.name)

	def test_a_return_of_one_made_by_hand_isnt_another(self):
		make_items()
		make_bank_account()
		by_hand = self.make_booked_by_hand()
		by_hand.submit()
		# A debit note of it: ERPNext gives it the invoice's bill number
		debit_note = make_debit_note(by_hand.name)
		debit_note.insert()
		debit_note.submit()
		self.assertEqual(debit_note.bill_no, by_hand.bill_no)

		invoice = self.store()
		invoice.reload()
		self.assertEqual((invoice.status, invoice.purchase_invoice), ("Needs Review", None))
		self.assertIn(
			f"The Purchase Invoice {by_hand.name} of {SUPPLIER}, made by hand", invoice.status_reason
		)
		self.assertNotIn(debit_note.name, invoice.status_reason)
		self.assertFalse(frappe.db.exists("Purchase Invoice", {"ksef_number": invoice.name}))
		# The form offers the invoice, not its return, which isn't linked
		doc = frappe.get_doc("KSeF Invoice", invoice.name)
		doc.run_method("onload")
		self.assertEqual(doc.get_onload().purchase_invoice_to_link, by_hand.name)
		self.assertRaisesRegex(
			frappe.ValidationError,
			"is a return",
			ksef_invoice.link_purchase_invoice,
			invoice.name,
			debit_note.name,
		)
		ksef_invoice.link_purchase_invoice(invoice.name, by_hand.name)
		self.assertEqual(frappe.db.get_value("KSeF Invoice", invoice.name, "status"), "Linked")
		self.assertIsNone(frappe.db.get_value("Purchase Invoice", debit_note.name, "ksef_number"))

	def test_staff_link_it_by_hand_told_what_differs(self):
		make_items()
		# The PDF typed with one line, and the Supplier has no bank account in ERPNext
		by_hand = self.make_booked_by_hand()
		by_hand.submit()
		invoice = self.store()
		self.assertBookedByHand(invoice, by_hand)

		result = ksef_invoice.link_purchase_invoice(invoice.name, by_hand.name)
		invoice.reload()
		self.assertEqual((invoice.status, invoice.purchase_invoice), ("Linked", by_hand.name))
		self.assertEqual(frappe.db.get_value("Purchase Invoice", by_hand.name, "ksef_number"), invoice.name)
		self.assertTrue(result["differs"])
		self.assertEqual(result["reason"], invoice.status_reason)
		reason = invoice.status_reason
		self.assertTrue(
			reason.startswith(f"Linked by hand to {by_hand.name}, which isn't as in KSeF:"), reason
		)
		self.assertIn("The Purchase Invoice's VAT total is 0.0, the KSeF invoice's 43.23", reason)
		self.assertIn("The Supplier has no bank account in ERPNext", reason)
		self.assertIn("The Supplier has no bank account in ERPNext", invoice.bank_account_check)
		self.assertTrue(
			any(
				f"Linked by hand to {by_hand.name}" in comment and "VAT total" in comment
				for comment in self.get_comments(by_hand.name)
			)
		)
		# The link made, nothing else of the Purchase Invoice changed, and it is not made again
		self.assertEqual(frappe.db.get_value("Purchase Invoice", by_hand.name, "docstatus"), 1)
		purchase_invoice.try_again()
		purchase_invoice.make_waiting(self.connection.name)
		self.assertEqual(
			frappe.get_all("Purchase Invoice", filters={"ksef_number": invoice.name}, pluck="name"),
			[by_hand.name],
		)
		# While it stands, none other is linked nor made
		self.assertRaisesRegex(
			frappe.ValidationError,
			"cancel or delete it first",
			ksef_invoice.link_purchase_invoice,
			invoice.name,
			self.make_booked_by_hand(bill_no="other").name,
		)

	def test_whoever_may_write_the_purchase_invoice_may_link_it(self):
		make_items()
		make_bank_account()
		by_hand = self.make_booked_by_hand()
		invoice = self.store()
		self.assertBookedByHand(invoice, by_hand)
		manager = make_user("ksef-link-manager@example.com", "Accounts Manager")
		check = frappe.permissions.has_controller_permissions

		def not_this_one(doc, ptype, user=None, debug=False):
			# As a rule of the document's would (if owner, a User Permission): read, but not write, this one
			if doc.doctype == "Purchase Invoice" and doc.name == by_hand.name and ptype == "write":
				return False
			return check(doc, ptype, user=user, debug=debug)

		self.addCleanup(frappe.set_user, frappe.session.user)
		frappe.set_user(manager)
		with patch("frappe.permissions.has_controller_permissions", side_effect=not_this_one):
			self.assertTrue(frappe.has_permission("Purchase Invoice", "write"))
			self.assertRaises(
				frappe.PermissionError, ksef_invoice.link_purchase_invoice, invoice.name, by_hand.name
			)
		frappe.set_user("Administrator")
		self.assertBookedByHand(invoice, by_hand)
		frappe.set_user(manager)
		ksef_invoice.link_purchase_invoice(invoice.name, by_hand.name)
		frappe.set_user("Administrator")
		self.assertEqual(frappe.db.get_value("KSeF Invoice", invoice.name, "status"), "Linked")

	def test_one_as_in_ksef_is_linked_saying_so(self):
		make_items()
		make_bank_account()
		invoice = self.store()
		copy = frappe.get_doc("Purchase Invoice", invoice.purchase_invoice)
		self.assertEqual(copy.docstatus, 1)
		# As if staff had entered the KSeF invoice by hand: the app's copy, cancelled, amended by hand, unlinked
		copy.cancel()
		by_hand = frappe.copy_doc(copy)
		by_hand.docstatus = 0
		by_hand.ksef_number = None
		by_hand.insert()
		invoice.db_set({"status": "Needs Review", "purchase_invoice": None})
		result = ksef_invoice.link_purchase_invoice(invoice.name, by_hand.name)
		self.assertFalse(result["differs"])
		invoice.reload()
		self.assertEqual(
			(invoice.status, invoice.status_reason, invoice.bank_account_check),
			("Linked", f"Linked by hand to {by_hand.name}: its totals are the KSeF invoice's", None),
		)

	def test_what_isnt_linked_by_hand(self):
		make_items()
		make_bank_account()
		other = self.store(SPLIT_PAYMENT)
		by_hand = self.make_booked_by_hand()
		invoice = self.store()
		self.assertBookedByHand(invoice, by_hand)
		# One of another KSeF invoice
		of_other = self.make_booked_by_hand(bill_no="of-other")
		of_other.db_set("ksef_number", other.name)
		self.assertRaisesRegex(
			frappe.ValidationError,
			f"books the KSeF invoice {other.name}",
			ksef_invoice.link_purchase_invoice,
			invoice.name,
			of_other.name,
		)
		# One cancelled
		cancelled = self.make_booked_by_hand(bill_no="cancelled")
		cancelled.submit()
		cancelled.cancel()
		self.assertRaisesRegex(
			frappe.ValidationError,
			"is cancelled",
			ksef_invoice.link_purchase_invoice,
			invoice.name,
			cancelled.name,
		)
		# Ignored, it isn't linked; it may be ignored instead
		ksef_invoice.ignore(invoice.name, "Booked by hand as another invoice")
		self.assertRaisesRegex(
			frappe.ValidationError,
			"is Ignored",
			ksef_invoice.link_purchase_invoice,
			invoice.name,
			by_hand.name,
		)
		self.assertIsNone(frappe.db.get_value("Purchase Invoice", by_hand.name, "ksef_number"))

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

	def test_a_copy_cancelled_needs_review_and_staff_make_it_again(self):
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
		frappe.get_doc("Purchase Invoice", first).cancel()
		invoice.reload()
		self.assertEqual(invoice.status, "Needs Review")
		self.assertIn(f"Its Purchase Invoice {first} was cancelled", invoice.status_reason)
		# Never copied again on its own
		purchase_invoice.make_waiting(self.connection.name)
		purchase_invoice.try_again()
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


class TestOnlyProd(PurchaseInvoiceTestCase):
	"""
	Only a PROD connection's invoices go into the books, but on a site in developer mode: DEMO's are stored only
	"""

	def setUp(self):
		super().setUp()
		self.connection = make_connection(make_invoices=True)
		make_items()
		make_bank_account()
		self.developer_mode.return_value = False

	def assertNotCopied(self, invoice):
		invoice.reload()
		self.assertEqual((invoice.status, invoice.purchase_invoice), ("New", None))
		self.assertFalse(frappe.db.exists("Purchase Invoice", {"ksef_number": invoice.name}))

	def test_a_demo_connection_makes_none_outside_developer_mode(self):
		invoice = self.store()
		self.assertNotCopied(invoice)
		# No path copies it: the jobs, the connection's button, the KSeF Invoice's button
		purchase_invoice.try_again()
		purchase_invoice.make_waiting(self.connection.name)
		purchase_invoice.make_each([invoice.name])
		self.assertNotCopied(invoice)
		self.assertRaisesRegex(
			frappe.ValidationError,
			"on DEMO makes no Purchase Invoices",
			ksef_invoice.make_purchase_invoice,
			invoice.name,
		)
		self.assertNotCopied(invoice)
		self.assertRaisesRegex(
			frappe.ValidationError,
			"on DEMO makes no Purchase Invoices",
			ksef_connection.make_purchase_invoices,
			self.connection.name,
		)
		# Nor may it be ticked
		connection = frappe.get_doc("KSeF Connection", self.connection.name)
		connection.sync_from = "2026-12-02"
		self.assertRaisesRegex(
			frappe.ValidationError,
			"on DEMO makes no Purchase Invoices.*Untick Make Purchase Invoices to save",
			connection.save,
		)
		# The connection says why its invoices stay New, until it is unticked
		connection.reload()
		self.assertIn(
			{"level": "warning", "code": "purchase_invoices_not_prod"},
			[{"level": a["level"], "code": a["code"]} for a in status.get_alerts(connection)],
		)
		connection.draft_purchase_invoices = 0
		connection.save()
		self.assertNotIn("purchase_invoices_not_prod", [a["code"] for a in status.get_alerts(connection)])

		# In developer mode it does
		self.developer_mode.return_value = True
		connection.draft_purchase_invoices = 1
		connection.save()
		self.assertNotIn("purchase_invoices_not_prod", [a["code"] for a in status.get_alerts(connection)])
		purchase_invoice.make_waiting(self.connection.name)
		invoice.reload()
		self.assertEqual(invoice.status, "Copied")

	def test_a_draft_of_a_demo_invoice_isnt_re_checked_outside_developer_mode(self):
		self.developer_mode.return_value = True
		self.connection.db_set("draft_purchase_invoices", 0)
		invoice = self.store()
		draft = ksef_invoice.make_purchase_invoice(invoice.name)["purchase_invoice"]
		self.developer_mode.return_value = False
		self.assertRaisesRegex(
			frappe.ValidationError, "on DEMO makes no Purchase Invoices", ksef_invoice.recheck, invoice.name
		)
		self.assertEqual(frappe.db.get_value("Purchase Invoice", draft, "docstatus"), 0)

	def test_a_prod_connection_makes_them(self):
		self.connection.db_set("environment", "PROD")
		invoice = self.store()
		invoice.reload()
		self.assertEqual(invoice.status, "Copied")
		self.assertEqual(frappe.db.get_value("Purchase Invoice", invoice.purchase_invoice, "docstatus"), 1)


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

	def test_the_jobs_that_copy_on_their_own_skip_while_integrations_are_off(self):
		make_items()
		make_bank_account()
		self.white_list.side_effect = IntegrationsOff("The VAT white list isn't called")
		invoice = self.store()
		self.assertNotMade(invoice, "integrations are off")
		modified = frappe.db.get_value("KSeF Invoice", invoice.name, "modified")

		self.integrations_live.return_value = False
		self.white_list.reset_mock()
		with patch.object(purchase_invoice, "skipped") as skipped:
			purchase_invoice.try_again()
			purchase_invoice.pick_up_waiting()
			purchase_invoice.pick_up_seller(SELLER_NIP)
		self.assertEqual(skipped.call_count, 3)
		self.white_list.assert_not_called()
		self.assertEqual(frappe.db.get_value("KSeF Invoice", invoice.name, "modified"), modified)

		# Once on, the daily try copies it
		self.integrations_live.return_value = True
		self.white_list.side_effect = None
		purchase_invoice.try_again()
		self.assertSubmitted(invoice)

	def test_the_daily_tries_run_on_the_long_queue(self):
		# The default queue's jobs are cut off after 5 minutes, and a backlog asks the VAT white list once each
		from ksef_bridge import hooks

		daily_long = hooks.scheduler_events.get("daily_long", [])
		for method in ("pick_up_waiting", "try_again"):
			self.assertIn(f"ksef_bridge.purchase_invoice.{method}", daily_long)
		self.assertNotIn("daily", hooks.scheduler_events)
		job = frappe.new_doc("Scheduled Job Type")
		job.frequency = "Daily Long"
		self.assertEqual(job.get_queue_name(), "long")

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


# A line of data/'s VAT invoice, as written, to change in a test
LINE_1_UNIT = "<P_8A>szt.</P_8A>\n      <P_8B>2</P_8B>"
LINE_3_PRICE = "<P_8B>1</P_8B>\n      <P_9A>64.00</P_9A>"
PACK = "_Test KSeF Opakowanie"


def make_pack_uom() -> str:
	"""
	A UOM of the site's own name, whose symbol is the way invoices write a pack
	"""
	if not frappe.db.exists("UOM", PACK):
		frappe.get_doc(
			{"doctype": "UOM", "uom_name": PACK, "symbol": "opak", "must_be_whole_number": 1}
		).insert()
	return PACK


def add_pack(item_code: str, factor: float = 10) -> None:
	item = frappe.get_doc("Item", item_code)
	item.append("uoms", {"uom": make_pack_uom(), "conversion_factor": factor})
	item.save()


class TestDrafts(PurchaseInvoiceTestCase):
	"""
	Drafts are a person's: none is left by anything the app does on its own (but a draft of the lines that
	match, TestPartlyCopied), a draft made by hand is the only copy, and nothing done to it writes to the KSeF
	Invoice
	"""

	def setUp(self):
		super().setUp()
		self.connection = make_connection(make_invoices=True)

	def assertOneCopy(self, invoice, name, docstatus=0):
		self.assertEqual(
			frappe.get_all(
				"Purchase Invoice",
				filters={"ksef_number": invoice.name, "docstatus": ("<", 2)},
				fields=["name", "docstatus"],
			),
			[{"name": name, "docstatus": docstatus}],
		)

	def test_an_invoice_due_before_its_issue_needs_review_and_is_made_by_hand(self):
		make_items()
		make_bank_account()
		# Issued on 13 December, due on 10 December: paid before it was issued
		invoice = self.store_changed(("<Termin>2026-12-27</Termin>", "<Termin>2026-12-10</Termin>"))
		invoice.reload()
		self.assertEqual(invoice.status, "Needs Review")
		self.assertIn("due date, 2026-12-10, is before its issue date, 2026-12-13", invoice.status_reason)
		self.assertFalse(frappe.db.exists("Purchase Invoice", {"ksef_number": invoice.name}))
		# Not adjusted on its own, nor tried again
		purchase_invoice.try_again()
		purchase_invoice.make_waiting(self.connection.name)
		self.assertEqual(frappe.db.get_value("KSeF Invoice", invoice.name, "status"), "Needs Review")
		self.assertFalse(frappe.db.exists("Purchase Invoice", {"ksef_number": invoice.name}))

		# By hand: a draft, due on the issue date, saying so, for the person to correct
		result = ksef_invoice.make_purchase_invoice(invoice.name)
		draft = frappe.get_doc("Purchase Invoice", result["purchase_invoice"])
		self.assertEqual(
			(draft.docstatus, str(draft.bill_date), str(draft.due_date)), (0, "2026-12-13", "2026-12-13")
		)
		self.assertEqual(result["status"], "Copied")
		self.assertIn("its due date is the issue date, 2026-12-13", result["reason"])
		self.assertTrue(
			any("its due date is the issue date" in comment for comment in self.get_comments(draft.name))
		)
		# Re-check doesn't submit it with the date the app chose
		result = ksef_invoice.recheck(invoice.name)
		self.assertEqual((result["status"], result["docstatus"]), ("Copied", 0))
		self.assertIn("Its due date is still the issue date, 2026-12-13", result["reason"])
		self.assertEqual(frappe.db.get_value("Purchase Invoice", draft.name, "docstatus"), 0)
		# Once corrected, it is
		draft.reload()
		# As the form does: its one payment schedule row follows the due date, which ERPNext sets from it
		draft.due_date = "2026-12-20"
		draft.payment_schedule[0].due_date = "2026-12-20"
		draft.save()
		result = ksef_invoice.recheck(invoice.name)
		self.assertEqual((result["status"], result["docstatus"]), ("Copied", 1))
		draft.reload()
		self.assertEqual(str(draft.due_date), "2026-12-20")
		self.assertCopySubmitted(invoice, draft)

	def test_no_path_on_its_own_leaves_a_draft_when_the_submit_fails_unforeseen(self):
		make_items()
		make_bank_account()
		submit = "erpnext.accounts.doctype.purchase_invoice.purchase_invoice.PurchaseInvoice.on_submit"
		# The pull
		with patch(submit, side_effect=RuntimeError("a bug in ERPNext")):
			invoice = self.store()
		invoice.reload()
		self.assertEqual(invoice.status, "Needs Review")
		self.assertIn("a bug in ERPNext", invoice.status_reason)
		self.assertFalse(frappe.db.exists("Purchase Invoice", {"ksef_number": invoice.name}))
		self.assertFalse(frappe.db.exists("Purchase Invoice", {"bill_no": "FV/D40A2D/1"}))

		# The daily try, the connection's button and a Supplier's pick-up, whose job's rollback the test
		# patches: try_make itself leaves nothing
		invoice.db_set("status", "Not Copied")
		for make in (
			purchase_invoice.try_again,
			lambda: purchase_invoice.make_waiting(self.connection.name),
			lambda: purchase_invoice.make_each([invoice.name]),
		):
			with patch(submit, side_effect=RuntimeError("a bug in ERPNext")):
				make()
			self.assertFalse(frappe.db.exists("Purchase Invoice", {"bill_no": "FV/D40A2D/1"}))
		invoice.db_set("status", "No Supplier")
		with patch(submit, side_effect=RuntimeError("a bug in ERPNext")):
			purchase_invoice.pick_up_seller(SELLER_NIP)
		self.assertFalse(frappe.db.exists("Purchase Invoice", {"bill_no": "FV/D40A2D/1"}))
		# Each logged, the pull's once
		self.assertEqual(self.log_error.call_count, 5)

	def test_a_draft_made_by_hand_is_never_made_again_on_its_own(self):
		make_items(with_supplier_codes=False)
		make_bank_account()
		invoice = self.store()
		self.assertNotMade(invoice)
		draft = self.make_by_hand(invoice)

		# The Items are given their codes, which queues a try again; and a try listed it before the draft
		# was made (it was Not Copied then)
		for code, name in ITEMS.items():
			item = frappe.get_doc("Item", name)
			item.append("supplier_items", {"supplier": SUPPLIER, "supplier_part_no": code})
			item.save()
		purchase_invoice.try_again()
		purchase_invoice.make_waiting(self.connection.name)
		purchase_invoice.make_each([invoice.name])
		self.assertOneCopy(invoice, draft.name)
		self.assertKSeFInvoiceUnchanged(invoice)

		# Even were its status still Not Copied, and its link lost, the draft carrying its KSeF number is its copy
		frappe.db.set_value("KSeF Invoice", invoice.name, {"status": "Not Copied", "purchase_invoice": None})
		purchase_invoice.try_again()
		self.assertOneCopy(invoice, draft.name)
		self.assertEqual(
			frappe.db.get_value("KSeF Invoice", invoice.name, ["status", "purchase_invoice"]),
			("Linked", draft.name),
		)

	def test_a_stale_listing_makes_no_second_copy(self):
		make_items()
		make_bank_account()
		self.connection.db_set("draft_purchase_invoices", 0)
		invoice = self.store()
		self.connection.db_set("draft_purchase_invoices", 1)
		# Two workers listed it while it was New: the first makes it, the second finds it made
		first, second = (
			frappe.get_doc("KSeF Invoice", invoice.name),
			frappe.get_doc("KSeF Invoice", invoice.name),
		)
		made = purchase_invoice.try_make(first)
		self.assertTrue(made)
		self.assertIsNone(purchase_invoice.try_make(second))
		self.assertOneCopy(invoice, made, docstatus=1)

	def test_the_ksef_invoice_is_locked_while_its_copy_is_made(self):
		make_items()
		make_bank_account()
		self.connection.db_set("draft_purchase_invoices", 0)
		invoice = self.store()
		get_value = frappe.db.get_value
		calls = []

		def record(*args, **kwargs):
			calls.append((args, kwargs))
			return get_value(*args, **kwargs)

		with patch.object(frappe.db, "get_value", side_effect=record):
			purchase_invoice.try_make(invoice)
		self.assertEqual(calls[0][0][:2], ("KSeF Invoice", invoice.name))
		self.assertTrue(calls[0][1].get("for_update"))

	def test_the_white_list_is_asked_before_the_purchase_invoice_is_inserted(self):
		make_items()
		make_bank_account()

		def on_white_list(*args):
			# Nothing inserted yet, so no lock of an insert's is held while it answers
			self.assertFalse(frappe.db.exists("Purchase Invoice", {"bill_no": "FV/D40A2D/1"}))
			return True

		self.white_list.side_effect = on_white_list
		invoice = self.store()
		self.assertEqual(invoice.status, "Copied", invoice.status_reason)
		self.white_list.assert_called_once()

	def test_a_draft_deleted_is_offered_again_and_only_submit_and_cancel_write_to_the_ksef_invoice(self):
		make_items(with_supplier_codes=False)
		invoice = self.store()
		draft = self.make_by_hand(invoice)

		# What staff do to the draft leaves the KSeF Invoice as it was
		draft.items[0].description = "Donica, changed"
		draft.save()
		self.assertKSeFInvoiceUnchanged(invoice)
		frappe.delete_doc("Purchase Invoice", draft.name)
		self.assertKSeFInvoiceUnchanged(invoice)

		# The form shows no copy standing, so its button is Make Purchase Invoice Again
		form = frappe.get_doc("KSeF Invoice", invoice.name)
		form.run_method("onload")
		self.assertIsNone(form.get_onload().get("purchase_invoice_docstatus"))
		self.assertEqual((form.status, form.purchase_invoice), ("Copied", draft.name))
		self.assertIsNone(purchase_invoice.get_current_purchase_invoice(form))
		# Nothing makes it again on its own
		purchase_invoice.try_again()
		purchase_invoice.make_waiting(self.connection.name)
		self.assertFalse(frappe.db.exists("Purchase Invoice", {"ksef_number": invoice.name}))

		again = self.make_by_hand(invoice)
		self.assertOneCopy(invoice, again.name)

		# Submitted it is Copied, cancelled Partly Copied again; an amendment's draft, or its deletion, writes
		# nothing
		for row, code in zip(again.items, ITEMS, strict=True):
			row.item_code = ITEMS[code]
		again.save()
		self.assertKSeFInvoiceUnchanged(invoice)
		again.submit()
		self.assertCopySubmitted(invoice, again)
		again.cancel()
		invoice.reload()
		self.assertEqual((invoice.status, invoice.purchase_invoice), ("Needs Review", again.name))
		amended = frappe.copy_doc(again)
		amended.amended_from = again.name
		amended.docstatus = 0
		amended.insert()
		self.assertKSeFInvoiceUnchanged(invoice)
		frappe.delete_doc("Purchase Invoice", amended.name)
		self.assertKSeFInvoiceUnchanged(invoice)

	def test_purchase_invoice_events_write_only_the_status(self):
		from ksef_bridge import hooks

		self.assertEqual(
			hooks.doc_events["Purchase Invoice"],
			{
				"validate": "ksef_bridge.purchase_invoice.validate_ksef_number",
				"before_submit": "ksef_bridge.purchase_invoice.warn_of_a_difference_from_ksef",
				"on_submit": "ksef_bridge.purchase_invoice.copy_submitted",
				"on_cancel": "ksef_bridge.purchase_invoice.copy_cancelled",
				"onload": "ksef_bridge.purchase_invoice.show_ksef_invoice",
			},
		)

	def make_by_hand_elsewhere(self, bill_no, ksef_number=None):
		"""
		A Purchase Invoice staff entered themselves, before the KSeF invoice was pulled
		"""
		doc = frappe.get_doc(
			{
				"doctype": "Purchase Invoice",
				"company": self.connection.company,
				"supplier": SUPPLIER,
				"bill_no": bill_no,
				"bill_date": "2026-12-13",
				"set_posting_time": 1,
				"posting_date": "2026-12-13",
				"items": [{"item_code": ITEMS["SEK-PRO-200"], "qty": 1, "rate": 248.3}],
			}
		).insert()
		if ksef_number:
			doc.db_set("ksef_number", ksef_number)
		return doc

	def test_a_purchase_invoice_entered_by_hand_is_found_by_its_number_written_another_way(self):
		make_items()
		make_bank_account()
		self.make_by_hand_elsewhere("FV/D40A2D/11")
		by_hand = self.make_by_hand_elsewhere(" fv d40a2d - 1 ")
		invoice = self.store()
		self.assertEqual((invoice.status, invoice.purchase_invoice), ("Needs Review", None))
		self.assertIn(
			f"The Purchase Invoice {by_hand.name} of {SUPPLIER}, made by hand", invoice.status_reason
		)
		self.assertIsNone(frappe.db.get_value("Purchase Invoice", by_hand.name, "ksef_number"))
		self.assertEqual(frappe.db.count("Purchase Invoice", {"supplier": SUPPLIER, "docstatus": 1}), 0)

	def test_two_purchase_invoices_of_the_number_are_for_a_person(self):
		make_items()
		make_bank_account()
		self.make_by_hand_elsewhere("FV/D40A2D/1")
		self.make_by_hand_elsewhere("FV-D40A2D-1")
		invoice = self.store()
		self.assertEqual(invoice.status, "Needs Review")
		self.assertIn("all have the bill number", invoice.status_reason)

	def test_a_purchase_invoice_of_the_number_booking_another_ksef_invoice_is_for_a_person(self):
		make_items()
		make_bank_account()
		other = self.store(SPLIT_PAYMENT)
		self.make_by_hand_elsewhere("FV/D40A2D/1", ksef_number=other.name)
		invoice = self.store()
		self.assertEqual(invoice.status, "Needs Review")
		self.assertIn(f"books the KSeF invoice {other.name}", invoice.status_reason)

	def test_bill_numbers_are_compared_without_case_spaces_or_separators(self):
		normalise = purchase_invoice.normalise_bill_no
		for written in (
			"FV/12/2026",
			"fv 12 2026",
			"FV-12-2026",
			"FV12/2026",
			"Fv_12.2026",
			" FV / 12 / 2026 ",
		):
			self.assertEqual(normalise(written), "fv/12/2026", written)
		# Nor leading zeros, in any run of digits
		for written in ("FV/012/2026", "FV/0012/02026", "fv 12 2026"):
			self.assertEqual(normalise(written), "fv/12/2026", written)
		self.assertEqual(normalise("FV/0/2026"), normalise("FV/000/2026"))
		# What must still differ
		for written in ("FV/1/22026", "FV/120/2026", "FV/1/2026", "FV/102/2026", "FV/0/122026"):
			self.assertNotEqual(normalise(written), normalise("FV/12/2026"), written)
		self.assertNotEqual(normalise("FV/0/12"), normalise("FV/12"))

	def test_a_purchase_invoice_entered_by_hand_is_found_without_its_leading_zeros(self):
		make_items()
		make_bank_account()
		# Typed with a leading zero KSeF's number hasn't: not 10, nor 11
		self.make_by_hand_elsewhere("FV/D40A2D/10")
		self.make_by_hand_elsewhere("FV/D040A2D/11")
		by_hand = self.make_by_hand_elsewhere("FV/D040A2D/01")
		invoice = self.store()
		self.assertEqual((invoice.status, invoice.purchase_invoice), ("Needs Review", None))
		self.assertIn(
			f"The Purchase Invoice {by_hand.name} of {SUPPLIER}, made by hand", invoice.status_reason
		)
		self.assertFalse(frappe.db.exists("Purchase Invoice", {"ksef_number": invoice.name}))

	def test_a_purchase_invoice_entered_by_hand_is_found_without_the_ksef_numbers_leading_zeros(self):
		make_items()
		make_bank_account()
		self.make_by_hand_elsewhere("FV/D40A2D/120")
		by_hand = self.make_by_hand_elsewhere("FV/D40A2D/12")
		# KSeF's number has the leading zero the one typed by hand hasn't
		xml = read_xml(VAT).replace(b"<P_2>FV/D40A2D/1</P_2>", b"<P_2>FV/D40A2D/012</P_2>")
		invoice = self.store(VAT, xml=xml, invoiceNumber="FV/D40A2D/012")
		invoice.reload()
		self.assertEqual(invoice.invoice_number, "FV/D40A2D/012")
		self.assertEqual((invoice.status, invoice.purchase_invoice), ("Needs Review", None))
		self.assertIn(
			f"The Purchase Invoice {by_hand.name} of {SUPPLIER}, made by hand", invoice.status_reason
		)
		self.assertFalse(frappe.db.exists("Purchase Invoice", {"ksef_number": invoice.name}))


class TestUnits(PurchaseInvoiceTestCase):
	"""
	A line's quantity is copied in the unit the invoice writes (P_8A), one of its Item's units, or not at all
	"""

	def setUp(self):
		super().setUp()
		self.connection = make_connection(make_invoices=True)
		make_items()
		make_bank_account()
		self.item = ITEMS["DON-30-ANT"]

	def test_polish_spellings_of_a_unit(self):
		from ksef_bridge.units import unit_of

		for unit, spellings in {
			"piece": ("szt", "szt.", "SZT", "Szt.", "sztuk", "Nos", "Unit", "pcs"),
			"pack": ("op", "op.", "OP", "opak.", "Opak", "opakowanie", "Pack"),
			"set": ("kpl", "kpl.", "KPL", "komplet", "zestaw", "Set"),
			"metre": ("m", "m.", "mb", "m.b.", "MB", "mb.", "metr", "Meter"),
			"kilogram": ("kg", "kg.", "KG", "Kg", "kilogram"),
			"square metre": ("m2", "m²", "m kw.", "Square Meter"),
			"litre": ("l", "litr", "Litre"),
		}.items():
			for spelling in spellings:
				self.assertEqual(unit_of(spelling), unit, spelling)
		# Any other is itself, without case, dots, spaces or Polish letters
		self.assertEqual(unit_of("Usł."), "usl")
		self.assertEqual(unit_of("USL"), "usl")
		self.assertIsNone(unit_of("  "))

	def test_a_line_in_packs_is_copied_in_packs(self):
		add_pack(self.item)
		invoice = self.store_changed((LINE_1_UNIT, "<P_8A>op.</P_8A>\n      <P_8B>2</P_8B>"))
		self.assertEqual(invoice.status, "Copied", invoice.status_reason)
		row = frappe.get_doc("Purchase Invoice", invoice.purchase_invoice).items[0]
		self.assertEqual(
			(row.item_code, row.qty, row.uom, row.conversion_factor, row.stock_qty, row.rate),
			(self.item, 2, PACK, 10, 20, 45.9),
		)

	def test_the_items_units_spelled_as_the_invoice_writes_them(self):
		# The data's lines say szt., and the Items are in Nos
		invoice = self.store()
		self.assertEqual(invoice.status, "Copied", invoice.status_reason)
		made = frappe.get_doc("Purchase Invoice", invoice.purchase_invoice)
		self.assertEqual([(row.uom, row.conversion_factor) for row in made.items], [("Nos", 1)] * 3)

	def test_a_unit_none_of_the_items_leaves_the_line_out_of_a_draft(self):
		add_pack(self.item)
		invoice = self.store_changed((LINE_1_UNIT, "<P_8A>beczka</P_8A>\n      <P_8B>2</P_8B>"))
		draft = self.assertPartlyCopied(
			invoice,
			"Line 1, Donica ceramiczna 30 cm, antracyt (seller's code DON-30-ANT, GTIN 5905363359473): 2 "
			"beczka, net 91.80, VAT 23%; its unit “beczka” is none of",
			f"{PACK} of 10",
		)
		self.assertEqual([row.item_code for row in draft.items], [ITEMS["ZIE-UNI-20L"], ITEMS["SEK-PRO-200"]])
		# Made by hand once the draft is deleted: in the Item's default unit, said, for the person to check
		frappe.delete_doc("Purchase Invoice", draft.name)
		copy = self.make_by_hand(invoice)
		self.assertEqual(copy.items[0].uom, "Nos")
		self.assertIn("its unit “beczka”", invoice.status_reason)
		self.assertIn("Copied in Nos: check its unit and quantity", invoice.status_reason)

	def test_a_unit_the_item_has_once_given_is_tried_again_once_the_draft_is_deleted(self):
		invoice = self.store_changed((LINE_1_UNIT, "<P_8A>op.</P_8A>\n      <P_8B>2</P_8B>"))
		draft = self.assertPartlyCopied(invoice, "its unit “op.”")

		def queued():
			return any(
				call.args[0] == "ksef_bridge.purchase_invoice.try_again"
				for call in self.enqueue.call_args_list
			)

		# While the draft stands, it is the copy: nothing is queued, nor made again
		self.enqueue.reset_mock()
		add_pack(self.item)
		self.assertFalse(queued())
		purchase_invoice.try_again()
		self.assertEqual(frappe.db.count("Purchase Invoice", {"ksef_number": invoice.name}), 1)
		self.assertKSeFInvoiceUnchanged(invoice)

		# Deleted, it is copied again: whole and submitted, as every line matches now
		frappe.delete_doc("Purchase Invoice", draft.name)
		self.enqueue.reset_mock()
		item = frappe.get_doc("Item", self.item)
		item.append("barcodes", {"barcode": "5905363359473", "barcode_type": "EAN"})
		item.save()
		self.assertTrue(queued())
		purchase_invoice.try_again()
		invoice.reload()
		self.assertEqual((invoice.status, invoice.status_reason), ("Copied", None))
		self.assertEqual(frappe.db.get_value("Purchase Invoice", invoice.purchase_invoice, "docstatus"), 1)

	def test_a_unit_that_could_be_several_is_not_copied(self):
		add_pack(self.item, 10)
		if not frappe.db.exists("UOM", "_Test KSeF Pack 6"):
			frappe.get_doc({"doctype": "UOM", "uom_name": "_Test KSeF Pack 6", "symbol": "op"}).insert()
		item = frappe.get_doc("Item", self.item)
		item.append("uoms", {"uom": "_Test KSeF Pack 6", "conversion_factor": 6})
		item.save()
		invoice = self.store_changed((LINE_1_UNIT, "<P_8A>op.</P_8A>\n      <P_8B>2</P_8B>"))
		self.assertPartlyCopied(invoice, "its unit “op.” could be several")

	def test_a_line_without_a_unit(self):
		# Its Item bought in one unit only: that one
		invoice = self.store_changed((LINE_1_UNIT, "<P_8B>2</P_8B>"))
		self.assertEqual(invoice.status, "Copied", invoice.status_reason)

	def test_a_line_without_a_unit_whose_item_has_several(self):
		add_pack(self.item)
		invoice = self.store_changed((LINE_1_UNIT, "<P_8B>2</P_8B>"))
		self.assertPartlyCopied(
			invoice, f"net 91.80, VAT 23%; it gives no unit, and {self.item} is bought in several"
		)

	def test_the_unit_of_the_lines_gtin(self):
		add_pack(self.item)
		item = frappe.get_doc("Item", self.item)
		item.append("barcodes", {"barcode": "5905363359473", "barcode_type": "EAN", "uom": PACK})
		item.save()
		# The GTIN is a pack's, the line says pieces: one of them is wrong
		invoice = self.store()
		self.assertPartlyCopied(invoice, "its unit “szt.” isn't _Test KSeF Opakowanie, the unit of its GTIN")

	def test_the_unit_of_the_gtin_when_the_line_gives_none(self):
		add_pack(self.item)
		item = frappe.get_doc("Item", self.item)
		item.append("barcodes", {"barcode": "5905363359473", "barcode_type": "EAN", "uom": PACK})
		item.save()
		invoice = self.store_changed((LINE_1_UNIT, "<P_8B>2</P_8B>"))
		self.assertEqual(invoice.status, "Copied", invoice.status_reason)
		row = frappe.get_doc("Purchase Invoice", invoice.purchase_invoice).items[0]
		self.assertEqual((row.uom, row.stock_qty), (PACK, 20))

	def test_a_disabled_item_is_not_matched(self):
		frappe.db.set_value("Item", self.item, "disabled", 1)
		self.assertPartlyCopied(
			self.store(), "it matches no Item: give one the Supplier Part Number DON-30-ANT"
		)


class TestUnitPrices(PurchaseInvoiceTestCase):
	"""
	A unit price with more decimals than a Purchase Invoice's rate holds: for a person, not tried again
	"""

	def setUp(self):
		super().setUp()
		self.connection = make_connection(make_invoices=True)
		make_items()
		make_bank_account()

	def store_three_at_a_third(self):
		# 64.00 for three: 21.333… each, which a rate of two decimals makes 63.99
		return self.store_changed((LINE_3_PRICE, "<P_8B>3</P_8B>\n      <P_9A>21.3333</P_9A>"))

	def test_it_needs_review_and_is_made_by_hand(self):
		invoice = self.store_three_at_a_third()
		self.assertEqual(invoice.status, "Needs Review")
		self.assertIn("No Purchase Invoice made: make it here by hand", invoice.status_reason)
		self.assertIn("Line 3's unit price, 21.3333, has more than 2 decimals", invoice.status_reason)
		self.assertIn("its amount would be 63.99, not the invoice's 64.0", invoice.status_reason)
		self.assertFalse(frappe.db.exists("Purchase Invoice", {"ksef_number": invoice.name}))

		# Not tried again
		modified = frappe.db.get_value("KSeF Invoice", invoice.name, "modified")
		purchase_invoice.try_again()
		purchase_invoice.make_waiting(self.connection.name)
		self.assertEqual(frappe.db.get_value("KSeF Invoice", invoice.name, "modified"), modified)

		copy = self.make_by_hand(invoice)
		self.assertIn("more than 2 decimals", invoice.status_reason)
		self.assertTrue(any("more than 2 decimals" in comment for comment in self.get_comments(copy.name)))

	def test_a_price_whose_amount_comes_out_right_is_copied(self):
		# 0.10 for 0.3 kg: 0.33 a kg makes 0.099, 0.10 again
		self.assertEqual(
			purchase_invoice.check_unit_prices(
				frappe._dict(currency="PLN"),
				[frappe._dict(qty=0.3, net_amount=0.1, net_rate=0.3333, line_no=1)],
			),
			[],
		)


class TestNewItems(PurchaseInvoiceTestCase):
	def setUp(self):
		super().setUp()
		self.connection = make_connection(make_invoices=True)
		make_bank_account()

	def queued(self):
		return [
			call
			for call in self.enqueue.call_args_list
			if call.args and call.args[0] == "ksef_bridge.purchase_invoice.try_again"
		]

	def make_item(self, name, **values):
		return frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": name,
				"item_group": get_leaf("Item Group"),
				"stock_uom": "Nos",
				"is_stock_item": 0,
				**values,
			}
		).insert()

	def test_only_a_new_item_with_codes_tries_again(self):
		make_items(with_supplier_codes=False)
		self.assertNotMade(self.store())
		self.enqueue.reset_mock()
		self.make_item("_Test KSeF Plain")
		self.assertEqual(self.queued(), [])
		self.make_item(
			"_Test KSeF Coded", supplier_items=[{"supplier": SUPPLIER, "supplier_part_no": "NEW-1"}]
		)
		self.assertEqual(len(self.queued()), 1)
		self.make_item("_Test KSeF Barcoded", barcodes=[{"barcode": "5901234123457", "barcode_type": "EAN"}])
		self.assertEqual(len(self.queued()), 2)


# Lines of data/'s VAT invoice, as written, to change in a test
LINE_2_UNIT = "<P_8A>szt.</P_8A>\n      <P_8B>5</P_8B>"
LINE_3_UNIT = "<P_8A>szt.</P_8A>\n      <P_8B>1</P_8B>"
LINE_2_NET = "<P_11>92.50</P_11>"
LEFT_OUT_LINE_1 = (
	"Line 1, Donica ceramiczna 30 cm, antracyt (seller's code DON-30-ANT, GTIN 5905363359473): 2 szt., net "
	f"91.80, VAT 23%; it matches no Item: give one the Supplier Part Number DON-30-ANT for {SUPPLIER}, or the "
	"barcode 5905363359473"
)


class TestPartlyCopied(PurchaseInvoiceTestCase):
	"""
	Made on its own, an invoice whose lines match no Item for certain (none, or not in their unit) is copied
	into a draft of those that do (the owner's decision): the copy, for staff to add the others and submit
	"""

	def setUp(self):
		super().setUp()
		self.connection = make_connection(make_invoices=True)
		# The Items of lines 2 and 3 have the seller's codes; line 1's has none
		make_items(with_supplier_codes=False)
		for code in ("ZIE-UNI-20L", "SEK-PRO-200"):
			self.give_code(code)
		make_bank_account()
		self.enqueue.reset_mock()

	def give_code(self, code):
		item = frappe.get_doc("Item", ITEMS[code])
		item.append("supplier_items", {"supplier": SUPPLIER, "supplier_part_no": code})
		item.save()

	def queued(self):
		return [
			call.kwargs.get("seller_nip")
			for call in self.enqueue.call_args_list
			if call.args and call.args[0] == "ksef_bridge.purchase_invoice.try_again"
		]

	def assertOneCopy(self, invoice, name=None, docstatus=0):
		copies = frappe.get_all(
			"Purchase Invoice",
			filters={"ksef_number": invoice.name, "docstatus": ("<", 2)},
			fields=["name", "docstatus"],
		)
		self.assertEqual(len(copies), 1, copies)
		if name:
			self.assertEqual(copies[0].name, name)
		self.assertEqual(copies[0].docstatus, docstatus)
		return copies[0].name

	def test_the_lines_that_match_are_copied_into_a_draft(self):
		invoice = self.store()
		draft = self.assertPartlyCopied(invoice, LEFT_OUT_LINE_1)
		self.assertNotIn("Line 2", invoice.status_reason)
		self.assertIn("Its VAT is the invoice's in full", invoice.status_reason)
		# Its lines, units, VAT and dates as a submitted copy's
		self.assertEqual(
			[(row.item_code, row.qty, row.uom, row.rate) for row in draft.items],
			[(ITEMS["ZIE-UNI-20L"], 5, "Nos", 18.5), (ITEMS["SEK-PRO-200"], 1, "Nos", 64)],
		)
		self.assertEqual(
			[(tax.charge_type, tax.account_head, tax.tax_amount) for tax in draft.taxes],
			[
				("Actual", self.connection.input_vat_account, 35.83),
				("Actual", self.connection.input_vat_account, 7.4),
			],
		)
		self.assertEqual(
			(draft.net_total, draft.total_taxes_and_charges, draft.grand_total), (156.5, 43.23, 199.73)
		)
		self.assertEqual(
			(draft.supplier, draft.bill_no, str(draft.bill_date), str(draft.due_date)),
			(SUPPLIER, "FV/D40A2D/1", "2026-12-13", "2026-12-27"),
		)
		self.assertIsNone(invoice.bank_account_check)
		self.white_list.assert_called_once()

	def test_staff_add_the_lines_left_out_and_submit_it(self):
		invoice = self.store()
		draft = self.assertPartlyCopied(invoice)
		draft.append("items", {"item_code": ITEMS["DON-30-ANT"], "qty": 2, "rate": 45.9})
		draft.save()
		with patch.object(frappe, "msgprint") as msgprint:
			draft.submit()
		self.assertFalse(any("Not as in KSeF" in str(call) for call in msgprint.call_args_list))
		self.assertEqual((draft.net_total, draft.grand_total), (248.3, 291.53))
		# The KSeF Invoice is Copied: its copy is finished
		self.assertCopySubmitted(invoice, draft)

	def test_submitted_short_of_its_lines_it_is_warned(self):
		invoice = self.store()
		draft = self.assertPartlyCopied(invoice)
		with patch.object(frappe, "msgprint") as msgprint:
			draft.submit()
		warnings = " ".join(str(call.args[0]) for call in msgprint.call_args_list)
		self.assertIn("net total is 156.5, the KSeF invoice's 248.3", warnings)
		self.assertIn("gross total is 199.73, the KSeF invoice's 291.53", warnings)
		# Submitted, it is Copied all the same: staff were warned
		self.assertCopySubmitted(invoice, draft)

	def test_no_line_matching_makes_no_draft(self):
		# Line 1 has no Item, and lines 2 and 3 not in their unit: nothing to copy
		invoice = self.store_changed(
			(LINE_2_UNIT, "<P_8A>beczka</P_8A>\n      <P_8B>5</P_8B>"),
			(LINE_3_UNIT, "<P_8A>beczka</P_8A>\n      <P_8B>1</P_8B>"),
		)
		self.assertNotMade(
			invoice,
			"Line 1 matches no Item: give one the Supplier Part Number DON-30-ANT",
			"Line 2: its unit “beczka” is none of",
			"Line 3: its unit “beczka” is none of",
		)
		# Tried again as any Not Copied: once line 1 has its Item, a draft of it is made
		self.give_code("DON-30-ANT")
		self.assertEqual(self.queued(), [None])
		purchase_invoice.try_again()
		draft = self.assertPartlyCopied(invoice, "Line 2, Ziemia", "Line 3, Sekator")
		self.assertEqual([row.item_code for row in draft.items], [ITEMS["DON-30-ANT"]])

	def test_a_bank_account_not_the_suppliers_makes_no_draft(self):
		frappe.db.delete("Bank Account", {"party_type": "Supplier", "party": SUPPLIER})
		invoice = self.store()
		self.assertNotMade(invoice, "Line 1 matches no Item", "The Supplier has no bank account in ERPNext")

	def test_totals_that_differ_for_another_reason_make_no_draft(self):
		invoice = self.store_changed((LINE_2_NET, "<P_11>93.50</P_11>"))
		self.assertNotMade(
			invoice,
			"Line 1 matches no Item",
			"net total is 157.5, not the KSeF invoice's 248.3 less the lines left out, 156.5",
		)

	def test_a_price_of_more_decimals_makes_no_draft(self):
		invoice = self.store_changed((LINE_3_PRICE, "<P_8B>3</P_8B>\n      <P_9A>21.3333</P_9A>"))
		self.assertEqual(invoice.status, "Needs Review")
		self.assertIn("more than 2 decimals", invoice.status_reason)
		self.assertFalse(frappe.db.exists("Purchase Invoice", {"ksef_number": invoice.name}))

	def test_a_correction_makes_no_draft(self):
		invoice = self.store(CORRECTION)
		self.assertEqual(invoice.status, "Needs Review")
		self.assertFalse(frappe.db.exists("Purchase Invoice", {"ksef_number": invoice.name}))

	def test_nothing_makes_a_second_copy_while_the_draft_stands(self):
		invoice = self.store()
		draft = self.assertPartlyCopied(invoice)

		# What would try it again queues nothing: the Item given its code, the Supplier's bank account saved
		self.give_code("DON-30-ANT")
		bank_account = frappe.get_doc("Bank Account", {"party_type": "Supplier", "party": SUPPLIER})
		bank_account.save()
		self.assertEqual(self.queued(), [])
		# Nor does anything make one, run all the same: the daily tries, the connection's button, a pick-up
		purchase_invoice.try_again()
		purchase_invoice.try_again(SELLER_NIP)
		purchase_invoice.make_waiting(self.connection.name)
		purchase_invoice.make_each([invoice.name])
		purchase_invoice.pick_up_seller(SELLER_NIP)
		purchase_invoice.pick_up_waiting()
		self.assertIsNone(purchase_invoice.try_make(frappe.get_doc("KSeF Invoice", invoice.name)))
		self.assertOneCopy(invoice, draft.name)
		self.assertKSeFInvoiceUnchanged(invoice)
		# Nor a person, while it stands
		self.assertRaisesRegex(
			frappe.ValidationError,
			"cancel or delete it first",
			ksef_invoice.make_purchase_invoice,
			invoice.name,
		)

	def test_a_deleted_draft_is_copied_again_in_part_while_lines_still_match_no_item(self):
		invoice = self.store()
		first = self.assertPartlyCopied(invoice)
		first.items[0].description = "Ziemia, changed"
		first.save()
		frappe.delete_doc("Purchase Invoice", first.name)
		self.assertKSeFInvoiceUnchanged(invoice)

		purchase_invoice.try_again()
		again = self.assertPartlyCopied(invoice, LEFT_OUT_LINE_1)
		self.assertOneCopy(invoice, again.name)

	def test_a_deleted_draft_is_copied_whole_once_its_lines_match(self):
		invoice = self.store()
		draft = self.assertPartlyCopied(invoice)
		frappe.delete_doc("Purchase Invoice", draft.name)
		self.give_code("DON-30-ANT")
		self.assertEqual(self.queued(), [None])
		purchase_invoice.try_again()
		invoice.reload()
		self.assertEqual((invoice.status, invoice.status_reason), ("Copied", None))
		self.assertOneCopy(invoice, invoice.purchase_invoice, docstatus=1)

	def test_a_deleted_draft_is_copied_again_by_the_connections_button(self):
		invoice = self.store()
		frappe.delete_doc("Purchase Invoice", self.assertPartlyCopied(invoice).name)
		purchase_invoice.make_waiting(self.connection.name)
		self.assertOneCopy(invoice, self.assertPartlyCopied(invoice).name)

	def test_a_deleted_draft_is_made_again_by_hand(self):
		invoice = self.store()
		draft = self.assertPartlyCopied(invoice)
		frappe.delete_doc("Purchase Invoice", draft.name)
		# The form offers Make Purchase Invoice Again
		form = frappe.get_doc("KSeF Invoice", invoice.name)
		form.run_method("onload")
		self.assertIsNone(form.get_onload().get("purchase_invoice_docstatus"))
		# Made by hand, a draft of every line, the one without an Item copied without one
		copy = self.make_by_hand(invoice)
		self.assertEqual(
			[row.item_code for row in copy.items], [None, ITEMS["ZIE-UNI-20L"], ITEMS["SEK-PRO-200"]]
		)
		self.assertIn("Line 1 has no Item", invoice.status_reason)
		self.assertOneCopy(invoice, copy.name)

	def test_a_cancelled_copy_is_not_copied_again_on_its_own(self):
		invoice = self.store()
		draft = self.assertPartlyCopied(invoice)
		draft.append("items", {"item_code": ITEMS["DON-30-ANT"], "qty": 2, "rate": 45.9})
		draft.submit()
		draft.cancel()
		invoice.reload()
		self.give_code("DON-30-ANT")
		self.assertEqual(self.queued(), [])
		purchase_invoice.try_again()
		purchase_invoice.make_waiting(self.connection.name)
		self.assertFalse(
			frappe.db.exists("Purchase Invoice", {"ksef_number": invoice.name, "docstatus": ("<", 2)})
		)
		self.assertEqual(invoice.status, "Needs Review")
		self.assertKSeFInvoiceUnchanged(invoice)

	def test_a_deleted_draft_whose_supplier_is_gone_waits_for_one(self):
		invoice = self.store()
		frappe.delete_doc("Purchase Invoice", self.assertPartlyCopied(invoice).name)
		frappe.db.set_value("Supplier", SUPPLIER, "disabled", 1)
		purchase_invoice.try_again()
		invoice.reload()
		self.assertEqual(invoice.status, "No Supplier")
		self.assertIn(f"No Supplier has the NIP {SELLER_NIP}", invoice.status_reason)

	def test_a_stale_listing_makes_no_second_draft(self):
		self.connection.db_set("draft_purchase_invoices", 0)
		invoice = self.store()
		self.connection.db_set("draft_purchase_invoices", 1)
		# Two workers listed it while it was New: the first makes the draft, the second finds it made
		first, second = (
			frappe.get_doc("KSeF Invoice", invoice.name),
			frappe.get_doc("KSeF Invoice", invoice.name),
		)
		made = purchase_invoice.try_make(first)
		self.assertTrue(made)
		self.assertIsNone(purchase_invoice.try_make(second))
		self.assertOneCopy(invoice, made)

		# Its draft deleted, two workers list it again: one draft again
		frappe.delete_doc("Purchase Invoice", made)
		first, second = (
			frappe.get_doc("KSeF Invoice", invoice.name),
			frappe.get_doc("KSeF Invoice", invoice.name),
		)
		again = purchase_invoice.try_make(first)
		self.assertTrue(again)
		self.assertIsNone(purchase_invoice.try_make(second))
		self.assertOneCopy(invoice, again)

	def test_whether_the_draft_stands_is_read_with_a_lock(self):
		invoice = self.store()
		draft = self.assertPartlyCopied(invoice).name
		get_value = frappe.db.get_value
		calls = []

		def record(*args, **kwargs):
			calls.append((args, kwargs))
			return get_value(*args, **kwargs)

		for deleted in (False, True):
			if deleted:
				frappe.delete_doc("Purchase Invoice", draft)
			calls.clear()
			with patch.object(frappe.db, "get_value", side_effect=record):
				purchase_invoice.try_make(frappe.get_doc("KSeF Invoice", invoice.name))
			# The KSeF Invoice's row locked first, then its draft read as committed
			self.assertEqual(calls[0][0][:2], ("KSeF Invoice", invoice.name))
			self.assertTrue(calls[0][1].get("for_update"))
			self.assertEqual(calls[1][0][:2], ("Purchase Invoice", draft))
			self.assertTrue(calls[1][1].get("for_update"))
		self.assertPartlyCopied(invoice)


class TestRecheck(PurchaseInvoiceTestCase):
	"""
	A draft copy re-checked once staff have fixed its cause in ERPNext's data (the owner's workflow): updated in
	place, submitted as it is when complete, else its lines copied again, submitted once all match
	"""

	def setUp(self):
		super().setUp()
		self.connection = make_connection(make_invoices=True)
		# The Items of lines 2 and 3 have the seller's codes; line 1's has none
		make_items(with_supplier_codes=False)
		for code in ("ZIE-UNI-20L", "SEK-PRO-200"):
			self.give_code(code)
		make_bank_account()

	def give_code(self, code):
		item = frappe.get_doc("Item", ITEMS[code])
		item.append("supplier_items", {"supplier": SUPPLIER, "supplier_part_no": code})
		item.save()

	def take_code(self, code):
		item = frappe.get_doc("Item", ITEMS[code])
		item.supplier_items = []
		item.save()

	def draft(self):
		"""
		A draft Partly Copied (line 1 matches no Item), with what staff keep on it: a comment and a file
		"""
		invoice = self.store()
		draft = self.assertPartlyCopied(invoice, LEFT_OUT_LINE_1)
		draft.add_comment("Comment", "Asked the seller about line 1")
		frappe.get_doc(
			{
				"doctype": "File",
				"file_name": "ksef-recheck-note.txt",
				"content": b"a note",
				"attached_to_doctype": "Purchase Invoice",
				"attached_to_name": draft.name,
				"is_private": 1,
			}
		).insert()
		self.white_list.reset_mock()
		return invoice, draft

	def assertKept(self, draft):
		"""
		The draft updated in place: its name, comments and file kept
		"""
		self.assertEqual(
			frappe.get_all("Purchase Invoice", filters={"ksef_number": draft.ksef_number}, pluck="name"),
			[draft.name],
		)
		self.assertIn("Asked the seller about line 1", self.get_comments(draft.name))
		self.assertTrue(
			frappe.db.exists(
				"File", {"attached_to_doctype": "Purchase Invoice", "attached_to_name": draft.name}
			)
		)

	def assertSubmittedCopy(self, invoice, result, draft, kept=True):
		invoice.reload()
		self.assertEqual((invoice.status, invoice.status_reason), ("Copied", None))
		self.assertEqual(invoice.purchase_invoice, draft.name)
		self.assertEqual((result["status"], result["docstatus"]), ("Copied", 1))
		copy = frappe.get_doc("Purchase Invoice", draft.name)
		self.assertEqual(copy.docstatus, 1)
		self.assertEqual((copy.net_total, copy.grand_total), (248.3, 291.53))
		self.assertNotIn("Copied as a draft without the lines", copy.remarks or "")
		if kept:
			self.assertKept(draft)
		return copy

	def test_a_draft_staff_completed_is_submitted_as_it_is(self):
		invoice, draft = self.draft()
		draft.append(
			"items",
			{"item_code": ITEMS["DON-30-ANT"], "qty": 2, "rate": 45.9, "description": "Added by hand"},
		)
		draft.save()
		result = ksef_invoice.recheck(invoice.name)
		copy = self.assertSubmittedCopy(invoice, result, draft)
		# Its lines staff's, as they were: not copied again
		self.assertEqual(copy.items[-1].description, "Added by hand")
		self.assertTrue(any("is submitted" in comment for comment in self.get_comments(draft.name)))
		# Nothing asked of the white list: the bank account was found right when the draft was made
		self.white_list.assert_not_called()

	def test_a_draft_whose_lines_all_match_now_is_copied_again_and_submitted(self):
		invoice, draft = self.draft()
		# Edited by hand, short all the same
		draft.items[0].description = "Ziemia, changed"
		draft.save()
		self.give_code("DON-30-ANT")
		result = ksef_invoice.recheck(invoice.name)
		copy = self.assertSubmittedCopy(invoice, result, draft)
		self.assertEqual(
			[(row.item_code, row.qty, row.rate) for row in copy.items],
			[(ITEMS["DON-30-ANT"], 2, 45.9), (ITEMS["ZIE-UNI-20L"], 5, 18.5), (ITEMS["SEK-PRO-200"], 1, 64)],
		)
		# The lines are the KSeF invoice's: the hand edit replaced, the header kept
		self.assertNotIn("Ziemia, changed", [row.description for row in copy.items])
		self.assertEqual((copy.bill_no, str(copy.bill_date)), ("FV/D40A2D/1", "2026-12-13"))
		self.assertEqual(copy.total_taxes_and_charges, 43.23)
		self.white_list.assert_not_called()

	def test_a_draft_still_short_is_saved_with_why(self):
		invoice, draft = self.draft()
		draft.append("items", {"item_code": ITEMS["DON-30-ANT"], "qty": 1, "rate": 1})
		draft.save()
		# Line 1 matches now, and line 3 no longer does
		self.give_code("DON-30-ANT")
		self.take_code("SEK-PRO-200")
		result = ksef_invoice.recheck(invoice.name)
		self.assertEqual((result["status"], result["docstatus"]), ("Partly Copied", 0))
		again = self.assertPartlyCopied(invoice, "Line 3, Sekator")
		self.assertNotIn("Line 1, Donica", invoice.status_reason)
		self.assertEqual(again.name, draft.name)
		self.assertEqual(
			[(row.item_code, row.qty) for row in again.items],
			[(ITEMS["DON-30-ANT"], 2), (ITEMS["ZIE-UNI-20L"], 5)],
		)
		self.assertKept(draft)
		self.assertEqual(result["reason"], invoice.status_reason)

	def test_a_draft_re_checked_unchanged_stays_as_it_is(self):
		invoice, draft = self.draft()
		ksef_invoice.recheck(invoice.name)
		again = self.assertPartlyCopied(invoice, LEFT_OUT_LINE_1)
		self.assertEqual(
			[(row.item_code, row.qty) for row in again.items],
			[(ITEMS["ZIE-UNI-20L"], 5), (ITEMS["SEK-PRO-200"], 1)],
		)
		self.assertKept(draft)

	def test_what_fails_leaves_the_draft_as_it_was(self):
		invoice, draft = self.draft()
		draft.items[0].description = "Ziemia, changed"
		draft.save()
		rows = [(row.name, row.item_code, row.description) for row in draft.items]

		def assertAsItWas(*reasons):
			invoice.reload()
			self.assertEqual(invoice.status, "Partly Copied")
			self.assertTrue(invoice.status_reason.startswith("Re-checked, and the draft is left as it was"))
			for reason in reasons:
				self.assertIn(reason, invoice.status_reason)
			kept = frappe.get_doc("Purchase Invoice", draft.name)
			self.assertEqual(kept.docstatus, 0)
			self.assertEqual([(row.name, row.item_code, row.description) for row in kept.items], rows)
			self.assertKept(draft)

		# Unforeseen: rolled back, and logged
		self.give_code("DON-30-ANT")
		with patch.object(purchase_invoice, "check_totals", side_effect=RuntimeError("a bug")):
			result = ksef_invoice.recheck(invoice.name)
		self.assertEqual(result["status"], "Partly Copied")
		assertAsItWas("a bug")
		self.log_error.assert_called_once()

		# No line matching now: nothing to copy, so the draft is kept
		for code in ITEMS:
			self.take_code(code)
		ksef_invoice.recheck(invoice.name)
		assertAsItWas("No line matches an Item now", "Line 1 matches no Item", "Line 3 matches no Item")

	def test_a_submit_erpnext_refuses_leaves_a_draft_with_why(self):
		invoice, draft = self.draft()
		self.give_code("DON-30-ANT")
		submit = "erpnext.accounts.doctype.purchase_invoice.purchase_invoice.PurchaseInvoice.on_submit"
		with patch(submit, side_effect=frappe.ValidationError("the period is closed")):
			result = ksef_invoice.recheck(invoice.name)
		self.assertEqual((result["status"], result["docstatus"]), ("Partly Copied", 0))
		self.assertIn("ERPNext refused its submit: the period is closed", result["reason"])
		# Its lines copied again all the same, for a person to submit once ERPNext takes it
		kept = frappe.get_doc("Purchase Invoice", draft.name)
		self.assertEqual((kept.docstatus, len(kept.items)), (0, 3))
		self.assertEqual(kept.remarks, result["reason"])
		self.assertKept(draft)

	def test_the_draft_doesnt_count_its_own_lines_as_billed(self):
		warehouse = frappe.db.get_value("Warehouse", {"company": COMPANY, "is_group": 0}, "name")
		item = frappe.get_doc("Item", ITEMS["ZIE-UNI-20L"])
		item.is_stock_item = 1
		item.save()
		receipt = frappe.get_doc(
			{
				"doctype": "Purchase Receipt",
				"company": COMPANY,
				"supplier": SUPPLIER,
				"set_posting_time": 1,
				"posting_date": "2026-12-10",
				"items": [{"item_code": item.name, "qty": 5, "rate": 18.5, "warehouse": warehouse}],
			}
		).insert()
		receipt.submit()
		order = frappe.get_doc(
			{
				"doctype": "Purchase Order",
				"company": COMPANY,
				"supplier": SUPPLIER,
				"transaction_date": "2026-12-01",
				"schedule_date": "2026-12-10",
				"items": [
					{
						"item_code": ITEMS["SEK-PRO-200"],
						"qty": 1,
						"rate": 64,
						"warehouse": warehouse,
						"schedule_date": "2026-12-10",
					}
				],
			}
		).insert()
		order.submit()

		invoice, draft = self.draft()
		links = [(row.item_code, row.pr_detail, row.po_detail) for row in draft.items]
		self.assertEqual(
			links,
			[(item.name, receipt.items[0].name, None), (ITEMS["SEK-PRO-200"], None, order.items[0].name)],
		)
		# What the draft bills is its own: copied again, its lines bill the same receipt and order
		self.give_code("DON-30-ANT")
		copy = self.assertSubmittedCopy(invoice, ksef_invoice.recheck(invoice.name), draft)
		self.assertEqual([(row.item_code, row.pr_detail, row.po_detail) for row in copy.items][1:], links)
		self.assertEqual(frappe.db.get_value("Purchase Receipt", receipt.name, "per_billed"), 100)
		self.assertEqual(frappe.db.get_value("Purchase Order", order.name, "per_billed"), 100)

	def test_a_draft_made_by_hand_is_re_checked(self):
		self.connection.db_set("draft_purchase_invoices", 0)
		invoice = self.store()
		copy = self.make_by_hand(invoice)
		self.assertIsNone(copy.items[0].item_code)
		# Re-checked: line 1 still matches no Item, so the draft is as the app would have made it
		ksef_invoice.recheck(invoice.name)
		again = self.assertPartlyCopied(invoice, LEFT_OUT_LINE_1)
		self.assertEqual(again.name, copy.name)
		self.assertEqual([row.item_code for row in again.items], [ITEMS["ZIE-UNI-20L"], ITEMS["SEK-PRO-200"]])
		self.give_code("DON-30-ANT")
		self.assertSubmittedCopy(invoice, ksef_invoice.recheck(invoice.name), copy, kept=False)

	def test_only_a_draft_the_app_copied_is_re_checked(self):
		invoice, draft = self.draft()
		# A Purchase Invoice staff made by hand and linked (Linked) is theirs to finish
		invoice.db_set("status", "Linked")
		self.assertRaisesRegex(
			frappe.ValidationError, "only a draft the app copied", ksef_invoice.recheck, invoice.name
		)
		invoice.db_set("status", "Partly Copied")
		# A copy submitted has no draft to re-check
		draft.append("items", {"item_code": ITEMS["DON-30-ANT"], "qty": 2, "rate": 45.9})
		draft.submit()
		self.assertRaisesRegex(frappe.ValidationError, "no draft", ksef_invoice.recheck, invoice.name)

	def test_whoever_may_submit_it_may_re_check_it(self):
		invoice, draft = self.draft()
		self.give_code("DON-30-ANT")
		accounts_user = make_user("ksef-recheck-accounts@example.com", "Accounts User")
		auditor = make_user("ksef-recheck-auditor@example.com", "Auditor")
		self.addCleanup(frappe.set_user, frappe.session.user)
		frappe.set_user(auditor)
		self.assertRaises(frappe.PermissionError, ksef_invoice.recheck, invoice.name)
		frappe.set_user(accounts_user)
		result = ksef_invoice.recheck(invoice.name)
		frappe.set_user("Administrator")
		self.assertSubmittedCopy(invoice, result, draft)

	def test_matching_asks_no_outside_service(self):
		invoice, draft = self.draft()
		self.integrations_live.return_value = False
		self.give_code("DON-30-ANT")
		self.assertSubmittedCopy(invoice, ksef_invoice.recheck(invoice.name), draft)
		self.white_list.assert_not_called()

	def test_a_bank_account_said_of_isnt_asked_while_integrations_are_off(self):
		# A draft made by hand, its bank account said of: the white list would be asked again
		self.connection.db_set("draft_purchase_invoices", 0)
		self.white_list.return_value = False
		invoice = self.store()
		self.give_code("DON-30-ANT")
		copy = self.make_by_hand(invoice)
		self.assertIn("isn't on the VAT white list", invoice.bank_account_check)
		# Integrations off: the white list refuses to be asked (white_list.py raises IntegrationsOff)
		self.white_list.reset_mock(return_value=True)
		self.white_list.side_effect = IntegrationsOff("The VAT white list isn't called")
		result = ksef_invoice.recheck(invoice.name)
		self.white_list.assert_called_once()
		self.assertEqual((result["status"], result["docstatus"]), ("Copied", 0))
		self.assertIn("isn't checked on the VAT white list: integrations are off", result["reason"])
		self.assertEqual(frappe.db.get_value("Purchase Invoice", copy.name, "docstatus"), 0)

	def test_the_white_list_is_asked_before_anything_is_locked(self):
		self.connection.db_set("draft_purchase_invoices", 0)
		frappe.db.delete("Bank Account", {"party_type": "Supplier", "party": SUPPLIER})
		invoice = self.store()
		self.make_by_hand(invoice)
		make_bank_account()
		get_value = frappe.db.get_value
		events = []

		def record(*args, **kwargs):
			if kwargs.get("for_update"):
				events.append(("lock", args[0]))
			return get_value(*args, **kwargs)

		self.white_list.side_effect = lambda *args: events.append(("white list", None)) or True
		with patch.object(frappe.db, "get_value", side_effect=record):
			ksef_invoice.recheck(invoice.name)
		self.assertEqual(events[0], ("white list", None))
		self.assertEqual(events.count(("white list", None)), 1)
		self.assertIn(("lock", "KSeF Invoice"), events[1:])

	def test_a_bank_account_said_of_is_asked_again(self):
		self.connection.db_set("draft_purchase_invoices", 0)
		frappe.db.delete("Bank Account", {"party_type": "Supplier", "party": SUPPLIER})
		invoice = self.store()
		self.give_code("DON-30-ANT")
		copy = self.make_by_hand(invoice)
		self.assertIn("The Supplier has no bank account", invoice.bank_account_check)
		# Still none: every line has its Item, but it isn't submitted
		result = ksef_invoice.recheck(invoice.name)
		self.assertEqual((result["status"], result["docstatus"]), ("Copied", 0))
		self.assertIn("isn't submitted", result["reason"])
		self.assertIn("The Supplier has no bank account", result["reason"])
		# The Supplier's account entered: submitted
		make_bank_account()
		self.white_list.reset_mock()
		self.assertSubmittedCopy(invoice, ksef_invoice.recheck(invoice.name), copy, kept=False)
		self.white_list.assert_called_once()
		self.assertIsNone(frappe.db.get_value("KSeF Invoice", invoice.name, "bank_account_check"))

	def test_the_draft_shows_why_it_is_one(self):
		invoice, draft = self.draft()
		form = frappe.get_doc("Purchase Invoice", draft.name)
		form.run_method("onload")
		self.assertEqual(
			form.get_onload().get("ksef_invoice"),
			{
				"name": invoice.name,
				"status": "Partly Copied",
				"reason": invoice.status_reason,
				"recheck": True,
			},
		)
		# Submitted, it shows nothing
		draft.append("items", {"item_code": ITEMS["DON-30-ANT"], "qty": 2, "rate": 45.9})
		draft.submit()
		form = frappe.get_doc("Purchase Invoice", draft.name)
		form.run_method("onload")
		self.assertIsNone(form.get_onload().get("ksef_invoice"))

	def make_stock_receipt(self, code, qty, rate):
		"""
		A Purchase Receipt of the Item of a line, made a stock Item, still to bill
		"""
		warehouse = frappe.db.get_value("Warehouse", {"company": COMPANY, "is_group": 0}, "name")
		item = frappe.get_doc("Item", ITEMS[code])
		item.is_stock_item = 1
		item.save()
		receipt = frappe.get_doc(
			{
				"doctype": "Purchase Receipt",
				"company": COMPANY,
				"supplier": SUPPLIER,
				"set_posting_time": 1,
				"posting_date": "2026-12-10",
				"items": [{"item_code": item.name, "qty": qty, "rate": rate, "warehouse": warehouse}],
			}
		).insert()
		receipt.submit()
		return receipt

	def assertStillADraft(self, invoice, draft, *reasons):
		invoice.reload()
		self.assertEqual(frappe.db.get_value("Purchase Invoice", draft.name, "docstatus"), 0)
		self.assertNotEqual(invoice.status, "Copied", invoice.status_reason)
		for reason in reasons:
			self.assertIn(reason, invoice.status_reason)

	def test_a_row_of_another_quantity_isnt_submitted_as_it_is(self):
		# Staff add line 1 as one at the line's net: the totals agree, the quantity doesn't
		invoice, draft = self.draft()
		draft.append("items", {"item_code": ITEMS["DON-30-ANT"], "qty": 1, "rate": 91.8})
		draft.save()
		self.assertEqual(draft.grand_total, 291.53)
		ksef_invoice.recheck(invoice.name)
		# Copied again: line 1 still matches no Item
		again = self.assertPartlyCopied(invoice, LEFT_OUT_LINE_1)
		self.assertEqual([row.item_code for row in again.items], [ITEMS["ZIE-UNI-20L"], ITEMS["SEK-PRO-200"]])

	def test_a_row_whose_unit_isnt_found_isnt_submitted_as_it_is(self):
		# Made by hand, line 2's unit, none of its Item's, is copied in the Item's default unit
		self.connection.db_set("draft_purchase_invoices", 0)
		invoice = self.store_changed((LINE_2_UNIT, "<P_8A>beczka</P_8A>\n      <P_8B>5</P_8B>"))
		self.give_code("DON-30-ANT")
		copy = self.make_by_hand(invoice)
		self.assertTrue(all(row.item_code for row in copy.items))
		self.assertEqual(copy.grand_total, 291.53)
		ksef_invoice.recheck(invoice.name)
		again = self.assertPartlyCopied(invoice, "Line 2, Ziemia", "its unit “beczka” is none of")
		self.assertEqual(again.name, copy.name)
		self.assertEqual([row.item_code for row in again.items], [ITEMS["DON-30-ANT"], ITEMS["SEK-PRO-200"]])

	def test_a_row_that_bills_none_of_its_receipts_isnt_submitted_as_it_is(self):
		self.connection.db_set("draft_purchase_invoices", 0)
		invoice = self.store()
		self.give_code("DON-30-ANT")
		copy = self.make_by_hand(invoice)
		# Received after the draft was made: its row bills no receipt
		receipt = self.make_stock_receipt("ZIE-UNI-20L", 5, 18.5)
		copy.items[1].description = "Ziemia, by hand"
		copy.save()
		# Copied again: the receipt linked, so submitted, the row's description the invoice's
		submitted = self.assertSubmittedCopy(invoice, ksef_invoice.recheck(invoice.name), copy, kept=False)
		self.assertEqual(submitted.items[1].pr_detail, receipt.items[0].name)
		self.assertEqual(submitted.items[1].description, "Ziemia uniwersalna 20 l")

	def test_a_receipt_staff_linked_by_hand_is_submitted_as_it_is(self):
		self.connection.db_set("draft_purchase_invoices", 0)
		invoice = self.store()
		self.give_code("DON-30-ANT")
		copy = self.make_by_hand(invoice)
		receipt = self.make_stock_receipt("ZIE-UNI-20L", 5, 18.5)
		copy.items[1].description = "Ziemia, by hand"
		copy.items[1].purchase_receipt = receipt.name
		copy.items[1].pr_detail = receipt.items[0].name
		copy.save()
		submitted = self.assertSubmittedCopy(invoice, ksef_invoice.recheck(invoice.name), copy, kept=False)
		self.assertEqual(submitted.items[1].description, "Ziemia, by hand")
		self.assertEqual(frappe.db.get_value("Purchase Receipt", receipt.name, "per_billed"), 100)

	def test_a_line_left_out_of_no_value_isnt_submitted_without_it(self):
		# Line 1 free of charge: the draft without it has the KSeF invoice's totals all the same
		invoice = self.store_changed(
			("<P_9A>45.90</P_9A>\n      <P_11>91.80</P_11>", "<P_9A>0.00</P_9A>\n      <P_11>0.00</P_11>"),
			(
				"<P_13_1>155.80</P_13_1>\n    <P_14_1>35.83</P_14_1>",
				"<P_13_1>64.00</P_13_1>\n    <P_14_1>14.72</P_14_1>",
			),
			("<P_15>291.53</P_15>", "<P_15>178.62</P_15>"),
		)
		draft = self.assertPartlyCopied(invoice, "Line 1, Donica")
		self.assertEqual(
			(draft.net_total, draft.total_taxes_and_charges, draft.grand_total),
			(invoice.net_total, invoice.vat_total, invoice.grand_total),
		)
		# Re-checked with nothing fixed: still a draft, short of line 1
		result = ksef_invoice.recheck(invoice.name)
		self.assertEqual((result["status"], result["docstatus"]), ("Partly Copied", 0))
		self.assertPartlyCopied(invoice, "Line 1, Donica")
		# Staff add line 1: submitted as it is
		draft.reload()
		draft.append("items", {"item_code": ITEMS["DON-30-ANT"], "qty": 2, "rate": 0})
		draft.save()
		result = ksef_invoice.recheck(invoice.name)
		self.assertEqual((result["status"], result["docstatus"]), ("Copied", 1))
		self.assertCopySubmitted(invoice, draft)

	def test_the_re_check_is_offered_to_whoever_may_submit_the_draft(self):
		invoice, draft = self.draft()
		form = frappe.get_doc("KSeF Invoice", invoice.name)
		form.run_method("onload")
		self.assertTrue(form.get_onload().get("can_recheck"))
		purchase_user = make_user("ksef-recheck-purchase@example.com", "Purchase User")
		self.addCleanup(frappe.set_user, frappe.session.user)
		frappe.set_user(purchase_user)
		form = frappe.get_doc("Purchase Invoice", draft.name)
		form.run_method("onload")
		frappe.set_user("Administrator")
		self.assertEqual(form.get_onload().get("ksef_invoice")["recheck"], False)


def make_user(email: str, role: str) -> str:
	if not frappe.db.exists("User", email):
		user = frappe.get_doc(
			{"doctype": "User", "email": email, "first_name": "KSeF test", "send_welcome_email": 0}
		)
		user.append("roles", {"role": role})
		user.insert(ignore_permissions=True)
	return email


class TestStatusOfTheCopy(PurchaseInvoiceTestCase):
	"""
	The KSeF Invoice's status kept true to its copy: Copied once submitted, Partly Copied again once cancelled;
	and the drafts still unfinished, for the workspace
	"""

	def setUp(self):
		super().setUp()
		self.connection = make_connection(make_invoices=True)
		make_items(with_supplier_codes=False)
		for code in ("ZIE-UNI-20L", "SEK-PRO-200"):
			item = frappe.get_doc("Item", ITEMS[code])
			item.append("supplier_items", {"supplier": SUPPLIER, "supplier_part_no": code})
			item.save()
		make_bank_account()

	def test_submitted_it_is_copied_and_cancelled_it_needs_review(self):
		invoice = self.store()
		draft = self.assertPartlyCopied(invoice)
		draft.append("items", {"item_code": ITEMS["DON-30-ANT"], "qty": 2, "rate": 45.9})
		draft.submit()
		invoice.reload()
		self.assertEqual((invoice.status, invoice.status_reason), ("Copied", None))

		draft.cancel()
		invoice.reload()
		self.assertEqual(invoice.status, "Needs Review")
		self.assertIn(f"Its Purchase Invoice {draft.name} was cancelled", invoice.status_reason)
		# Not made again on its own
		purchase_invoice.try_again()
		purchase_invoice.make_waiting(self.connection.name)
		self.assertFalse(
			frappe.db.exists("Purchase Invoice", {"ksef_number": invoice.name, "docstatus": ("<", 2)})
		)

		# Amended and submitted: the amendment is its copy
		amended = frappe.copy_doc(draft)
		amended.amended_from = draft.name
		amended.docstatus = 0
		amended.insert()
		self.assertEqual(amended.ksef_number, invoice.name)
		amended.submit()
		invoice.reload()
		self.assertEqual(
			(invoice.status, invoice.status_reason, invoice.purchase_invoice), ("Copied", None, amended.name)
		)

	def test_a_draft_made_by_hand_and_submitted_is_copied(self):
		self.connection.db_set("draft_purchase_invoices", 0)
		invoice = self.store()
		copy = self.make_by_hand(invoice)
		copy.items[0].item_code = ITEMS["DON-30-ANT"]
		copy.save()
		copy.submit()
		invoice.reload()
		self.assertEqual((invoice.status, invoice.status_reason), ("Copied", None))

	def test_a_linked_copy_stays_linked(self):
		self.connection.db_set("draft_purchase_invoices", 0)
		invoice = self.store()
		purchase_invoice.link_purchase_invoice(invoice, self.make_by_hand(invoice).name)
		copy = frappe.get_doc("Purchase Invoice", invoice.purchase_invoice)
		copy.items[0].item_code = ITEMS["DON-30-ANT"]
		copy.save()
		copy.submit()
		copy.cancel()
		invoice.reload()
		self.assertEqual(invoice.status, "Linked")

	def test_a_copy_cancelled_then_deleted_is_never_made_again_on_its_own(self):
		invoice = self.store()
		draft = self.assertPartlyCopied(invoice)
		draft.append("items", {"item_code": ITEMS["DON-30-ANT"], "qty": 2, "rate": 45.9})
		draft.submit()
		draft.cancel()
		# As ERPNext deletes a cancelled invoice: with its ledger entries
		frappe.db.set_single_value("Accounts Settings", "delete_linked_ledger_entries", 1)
		frappe.delete_doc("Purchase Invoice", draft.name)
		# Every line matches now, and every path that copies on its own runs: nothing is made
		item = frappe.get_doc("Item", ITEMS["DON-30-ANT"])
		item.append("supplier_items", {"supplier": SUPPLIER, "supplier_part_no": "DON-30-ANT"})
		item.save()
		purchase_invoice.try_again()
		purchase_invoice.make_waiting(self.connection.name)
		purchase_invoice.make_each([invoice.name])
		purchase_invoice.pick_up_waiting()
		self.assertNotIn(invoice.name, purchase_invoice.list_to_make(purchase_invoice.TO_MAKE))
		self.assertFalse(frappe.db.exists("Purchase Invoice", {"ksef_number": invoice.name}))
		# Parsed again, it stays for a person
		ksef_invoice.parse_again(invoice.name)
		invoice.reload()
		self.assertEqual(invoice.status, "Needs Review")
		self.assertIn("Nothing makes it again on its own", invoice.status_reason)
		# The form offers Make Purchase Invoice Again, which a person makes
		form = frappe.get_doc("KSeF Invoice", invoice.name)
		form.run_method("onload")
		self.assertIsNone(form.get_onload().get("purchase_invoice_docstatus"))
		self.make_by_hand(invoice)

	def test_an_ignored_invoice_stays_ignored_when_a_purchase_invoice_of_it_is_submitted(self):
		invoice = self.store()
		draft = self.assertPartlyCopied(invoice)
		draft.append("items", {"item_code": ITEMS["DON-30-ANT"], "qty": 2, "rate": 45.9})
		draft.submit()
		draft.cancel()
		ksef_invoice.ignore(invoice.name, "Booked elsewhere")
		amended = frappe.copy_doc(draft)
		amended.amended_from = draft.name
		amended.docstatus = 0
		amended.insert()
		amended.submit()
		invoice.reload()
		self.assertEqual(
			(invoice.status, invoice.status_reason, invoice.purchase_invoice),
			("Ignored", "Booked elsewhere", draft.name),
		)

	def test_one_storing_failed_keeps_store_again(self):
		invoice = self.store()
		draft = self.assertPartlyCopied(invoice)
		invoice.db_set({"status": "Storing Failed", "status_reason": "a bug"})
		draft.append("items", {"item_code": ITEMS["DON-30-ANT"], "qty": 2, "rate": 45.9})
		draft.submit()
		invoice.reload()
		self.assertEqual((invoice.status, invoice.status_reason), ("Storing Failed", "a bug"))
		draft.cancel()
		invoice.reload()
		self.assertEqual(invoice.status, "Storing Failed")

	def test_the_drafts_a_user_may_read(self):
		from ksef_bridge.status import get_draft_purchase_invoices

		invoice = self.store()
		self.assertPartlyCopied(invoice)
		other = frappe.get_doc(
			{
				"doctype": "Supplier",
				"supplier_name": "_Test KSeF Other Seller",
				"supplier_group": get_leaf("Supplier Group"),
			}
		).insert()
		limited = make_user("ksef-drafts-limited@example.com", "Accounts User")
		frappe.get_doc(
			{"doctype": "User Permission", "user": limited, "allow": "Supplier", "for_value": other.name}
		).insert(ignore_permissions=True)
		everyone = make_user("ksef-drafts-all@example.com", "Accounts User")
		self.addCleanup(frappe.set_user, frappe.session.user)

		frappe.set_user(everyone)
		drafts = get_draft_purchase_invoices(COMPANY)
		self.assertIn(invoice.name, [row.ksef_invoice for row in drafts["invoices"]])
		frappe.set_user(limited)
		drafts = get_draft_purchase_invoices(COMPANY)
		frappe.set_user("Administrator")
		self.assertEqual(drafts, {"count": 0, "invoices": []})

	def test_the_drafts_still_unfinished(self):
		from ksef_bridge.status import get_draft_purchase_invoices

		before = get_draft_purchase_invoices(COMPANY)["count"]
		invoice = self.store()
		draft = self.assertPartlyCopied(invoice)
		drafts = get_draft_purchase_invoices(COMPANY)
		self.assertEqual(drafts["count"], before + 1)
		self.assertIn(
			{
				"ksef_invoice": invoice.name,
				"purchase_invoice": draft.name,
				"status": "Partly Copied",
				"company": COMPANY,
				"supplier": SUPPLIER,
				"invoice_number": "FV/D40A2D/1",
			},
			[
				{
					key: row[key]
					for key in (
						"ksef_invoice",
						"purchase_invoice",
						"status",
						"company",
						"supplier",
						"invoice_number",
					)
				}
				for row in drafts["invoices"]
			],
		)
		self.assertEqual(get_draft_purchase_invoices("Another company")["count"], 0)
		# A draft made by hand counts too, and a submitted one not
		draft.append("items", {"item_code": ITEMS["DON-30-ANT"], "qty": 2, "rate": 45.9})
		draft.submit()
		self.assertEqual(get_draft_purchase_invoices(COMPANY)["count"], before)
		draft.cancel()
		copy = self.make_by_hand(invoice)
		self.assertEqual(
			[
				row.purchase_invoice
				for row in get_draft_purchase_invoices(COMPANY)["invoices"]
				if row.ksef_invoice == invoice.name
			],
			[copy.name],
		)


# The invoice's lines priced gross (the gross method): P_9B and P_11A, no P_9A or P_11; 191.63 and 99.90 gross
# by rate, as P_13_x and P_14_x say
PRICED_GROSS = (
	("<P_9A>45.90</P_9A>\n      <P_11>91.80</P_11>", "<P_9B>56.46</P_9B>\n      <P_11A>112.91</P_11A>"),
	("<P_9A>18.50</P_9A>\n      <P_11>92.50</P_11>", "<P_9B>19.98</P_9B>\n      <P_11A>99.90</P_11A>"),
	("<P_9A>64.00</P_9A>\n      <P_11>64.00</P_11>", "<P_9B>78.72</P_9B>\n      <P_11A>78.72</P_11A>"),
)
PRICED_GROSS_REASON = (
	"The invoice is priced gross (lines 1, 2, 3 give their gross value, P_11A, and no net value"
)


class TestPricedGross(PurchaseInvoiceTestCase):
	"""
	An invoice priced gross (lines with a gross value and no net value) isn't copied: Needs Review, saying so,
	in every path, whether its lines are read as parsed (None) or from the database (0)
	"""

	def setUp(self):
		super().setUp()
		self.connection = make_connection(make_invoices=True)
		make_items()
		make_bank_account()

	def store_priced_gross(self):
		return self.store_changed(*PRICED_GROSS)

	def assertNeedsReview(self, name):
		values = frappe.db.get_value(
			"KSeF Invoice", name, ["status", "status_reason", "purchase_invoice"], as_dict=True
		)
		self.assertEqual(values.status, "Needs Review", values.status_reason)
		self.assertTrue(values.status_reason.startswith(PRICED_GROSS_REASON), values.status_reason)
		self.assertIsNone(values.purchase_invoice)
		self.assertFalse(frappe.db.exists("Purchase Invoice", {"ksef_number": name}))

	def test_a_line_read_from_the_database_is_still_priced_gross(self):
		# As parsed, an amount the XML hasn't is None; read from the database, it is 0
		for net, vat in ((None, None), (0, 0), (0, 21.11)):
			line = frappe._dict(line_no=1, net_amount=net, gross_amount=112.91, vat_amount=vat)
			self.assertTrue(purchase_invoice.is_priced_gross(line))
			self.assertRaisesRegex(
				purchase_invoice.DraftError,
				"line 1 gives its gross value",
				purchase_invoice.get_net_amount,
				line,
			)
		# A line of its net value, gross or not, and a line of no value, are not
		for net, gross in ((91.8, None), (91.8, 112.91), (0, 0), (None, None)):
			line = frappe._dict(line_no=1, net_amount=net, gross_amount=gross)
			self.assertFalse(purchase_invoice.is_priced_gross(line))
			self.assertEqual(purchase_invoice.get_net_amount(line), net or 0)

	def test_it_needs_review_and_is_not_tried_again(self):
		invoice = self.store_priced_gross()
		self.assertNeedsReview(invoice.name)
		reloaded = frappe.get_doc("KSeF Invoice", invoice.name)
		self.assertEqual([line.net_amount for line in reloaded.items], [0, 0, 0])

		modified = frappe.db.get_value("KSeF Invoice", invoice.name, "modified")
		purchase_invoice.try_again()
		purchase_invoice.make_waiting(self.connection.name)
		purchase_invoice.pick_up_waiting()
		self.assertEqual(frappe.db.get_value("KSeF Invoice", invoice.name, "modified"), modified)

	def test_picked_up_for_a_new_supplier_from_the_database_it_needs_review(self):
		frappe.db.set_value("Supplier", SUPPLIER, "tax_id", None)
		invoice = self.store_priced_gross()
		self.assertEqual(invoice.status, "No Supplier")
		frappe.db.set_value("Supplier", SUPPLIER, "tax_id", SELLER_NIP)
		# Read from the database: its lines' net values are 0, not None
		purchase_invoice.pick_up_seller(SELLER_NIP)
		self.assertNeedsReview(invoice.name)

	def test_made_by_hand_it_needs_review_and_a_purchase_invoice_entered_by_hand_is_linked_by_hand(self):
		self.connection.db_set("draft_purchase_invoices", 0)
		invoice = self.store_priced_gross()
		self.assertEqual(invoice.status, "New")
		result = ksef_invoice.make_purchase_invoice(invoice.name)
		self.assertIsNone(result["purchase_invoice"])
		self.assertEqual(result["status"], "Needs Review")
		self.assertTrue(result["reason"].startswith(PRICED_GROSS_REASON), result["reason"])
		self.assertNeedsReview(invoice.name)

		# Staff enter it by hand, with its number: Make Purchase Invoice makes nothing, and they link it
		by_hand = frappe.get_doc(
			{
				"doctype": "Purchase Invoice",
				"company": COMPANY,
				"supplier": SUPPLIER,
				"bill_no": invoice.invoice_number,
				"set_posting_time": 1,
				"posting_date": "2026-12-13",
				"items": [{"item_code": ITEMS["SEK-PRO-200"], "qty": 1, "rate": 64}],
			}
		).insert()
		result = ksef_invoice.make_purchase_invoice(invoice.name)
		self.assertEqual((result["status"], result["purchase_invoice"]), ("Needs Review", None))
		self.assertIn(f"The Purchase Invoice {by_hand.name} of {SUPPLIER}, made by hand", result["reason"])
		result = ksef_invoice.link_purchase_invoice(invoice.name, by_hand.name)
		self.assertEqual((result["status"], result["purchase_invoice"]), ("Linked", by_hand.name))

	def test_a_draft_made_before_is_not_rechecked(self):
		self.connection.db_set("draft_purchase_invoices", 0)
		invoice = self.store_priced_gross()
		# A draft made by hand from it before invoices priced gross were refused
		draft = frappe.get_doc(
			{
				"doctype": "Purchase Invoice",
				"company": COMPANY,
				"supplier": SUPPLIER,
				"bill_no": invoice.invoice_number,
				"ksef_number": invoice.name,
				"set_posting_time": 1,
				"posting_date": "2026-12-13",
				"items": [{"item_code": ITEMS["SEK-PRO-200"], "qty": 1, "rate": 78.72}],
			}
		).insert()
		invoice.db_set(
			{"status": "Copied", "status_reason": "Copied as a draft", "purchase_invoice": draft.name}
		)
		self.assertRaisesRegex(
			frappe.ValidationError,
			"isn't re-checked: finish .* by hand. The invoice is priced gross",
			ksef_invoice.recheck,
			invoice.name,
		)
		self.assertEqual(frappe.db.get_value("Purchase Invoice", draft.name, "docstatus"), 0)
