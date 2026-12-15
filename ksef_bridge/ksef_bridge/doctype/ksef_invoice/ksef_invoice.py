# Copyright (c) 2026, Karol Parzonka and contributors
# For license information, please see license.txt

"""
An invoice KSeF holds with the company as the buyer, named by its KSeF number: what it says, its lines, VAT by
rate and extra data, and its XML attached unchanged. Only the pull makes them. One the pull couldn't store
is Storing Failed: Store Again stores it in full, once the cause is fixed.
"""

import frappe
from frappe import _
from frappe.model.document import Document

from ksef_bridge.client import KSeFError
from ksef_bridge.purchase_invoice import try_draft
from ksef_bridge.store import STORING_FAILED, apply_xml, read_xml


class KSeFInvoice(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from ksef_bridge.ksef_bridge.doctype.ksef_invoice_extra_data.ksef_invoice_extra_data import (
			KSeFInvoiceExtraData,
		)
		from ksef_bridge.ksef_bridge.doctype.ksef_invoice_item.ksef_invoice_item import KSeFInvoiceItem
		from ksef_bridge.ksef_bridge.doctype.ksef_invoice_tax.ksef_invoice_tax import KSeFInvoiceTax

		acquisition_date: DF.Datetime | None
		bank_account: DF.Data | None
		bank_account_check: DF.SmallText | None
		buyer_address: DF.SmallText | None
		buyer_name: DF.Data | None
		buyer_nip: DF.Data | None
		company: DF.Link | None
		corrected_invoice_number: DF.LongText | None
		corrected_ksef_number: DF.LongText | None
		correction_reason: DF.SmallText | None
		currency: DF.Link | None
		due_date: DF.Date | None
		exchange_rate: DF.Float
		extra_data: DF.Table[KSeFInvoiceExtraData]
		form_code: DF.Data | None
		grand_total: DF.Currency
		invoice_number: DF.Data | None
		invoice_type: DF.Data | None
		issue_date: DF.Date | None
		items: DF.Table[KSeFInvoiceItem]
		ksef_connection: DF.Link | None
		ksef_number: DF.Data
		net_total: DF.Currency
		order_numbers: DF.LongText | None
		other_bank_accounts: DF.SmallText | None
		paid: DF.Check
		payment_date: DF.Date | None
		payment_form: DF.Data | None
		payment_terms: DF.SmallText | None
		permanent_storage_date: DF.Datetime | None
		purchase_invoice: DF.Link | None
		sale_date: DF.Date | None
		seller_address: DF.SmallText | None
		seller_name: DF.Data | None
		seller_nip: DF.Data | None
		split_payment: DF.Check
		status: DF.Literal[
			"New", "Purchase Invoice Drafted", "Linked", "Ignored", "Needs Review", "Storing Failed"
		]
		status_reason: DF.SmallText | None
		taxes: DF.Table[KSeFInvoiceTax]
		vat_total: DF.Currency
		xml_file: DF.Attach | None
		xml_hash: DF.Data | None
	# end: auto-generated types

	def validate(self):
		if self.is_new():
			return
		before = self.get_doc_before_save()
		if before and before.status in ("Purchase Invoice Drafted", "Linked"):
			picked_before = {row.name: row.item for row in before.items}
			if any(picked_before.get(row.name) != row.item for row in self.items):
				frappe.throw(_("The Purchase Invoice is drafted: change its lines there"))


@frappe.whitelist(methods=["POST"])
def draft_purchase_invoice(name: str) -> dict:
	"""
	Draft (or link) the Purchase Invoice of a KSeF Invoice, now
	"""
	doc = frappe.get_doc("KSeF Invoice", name)
	doc.check_permission("write")
	frappe.has_permission("Purchase Invoice", "create", throw=True)
	purchase_invoice = try_draft(doc)
	doc.reload()
	return {"purchase_invoice": purchase_invoice, "status": doc.status, "reason": doc.status_reason}


@frappe.whitelist(methods=["POST"])
def ignore(name: str, reason: str) -> None:
	"""
	Leave a KSeF Invoice out of the Purchase Invoices, with the reason
	"""
	doc = frappe.get_doc("KSeF Invoice", name)
	doc.check_permission("write")
	if doc.purchase_invoice:
		frappe.throw(_("{0} has the Purchase Invoice {1}").format(name, doc.purchase_invoice))
	if doc.status == STORING_FAILED:
		frappe.throw(_("{0} isn't stored in full: Store Again first").format(name))
	if not (reason or "").strip():
		frappe.throw(_("Say why it is ignored"))
	doc.db_set({"status": "Ignored", "status_reason": reason.strip()})
	doc.add_comment("Comment", _("Ignored: {0}").format(reason.strip()))


@frappe.whitelist(methods=["POST"])
def restore(name: str) -> None:
	"""
	Bring an ignored KSeF Invoice back, as New
	"""
	doc = frappe.get_doc("KSeF Invoice", name)
	doc.check_permission("write")
	if doc.status != "Ignored":
		return
	doc.db_set({"status": "New", "status_reason": None})


@frappe.whitelist(methods=["POST"])
def parse_again(name: str) -> None:
	"""
	Read a KSeF Invoice again from its stored XML, keeping the Items picked for its lines
	"""
	doc = frappe.get_doc("KSeF Invoice", name)
	doc.check_permission("write")
	if doc.purchase_invoice:
		frappe.throw(_("{0} has the Purchase Invoice {1}").format(name, doc.purchase_invoice))
	if doc.status == STORING_FAILED:
		frappe.throw(_("{0} isn't stored in full: Store Again instead").format(name))
	company_nip = frappe.db.get_value("KSeF Connection", doc.ksef_connection, "nip")
	reasons = apply_xml(doc, read_xml(doc), company_nip)
	if doc.status in ("New", "Needs Review"):
		doc.status = "Needs Review" if reasons else "New"
		doc.status_reason = "\n".join(reasons) or None
	doc.flags.ignore_permissions = True
	doc.save()


@frappe.whitelist(methods=["POST"])
def store_again(name: str) -> dict:
	"""
	Store in full, now, a KSeF Invoice the pull set aside (Storing Failed), from its XML, downloaded again if
	it isn't attached
	"""
	from ksef_bridge.pull import BudgetSpent, store_set_aside_invoice

	doc = frappe.get_doc("KSeF Invoice", name)
	doc.check_permission("write")
	if doc.status != STORING_FAILED:
		frappe.throw(_("{0} is stored already").format(name))
	connection = frappe.get_doc("KSeF Connection", doc.ksef_connection)
	try:
		error = store_set_aside_invoice(connection, doc)
	except (BudgetSpent, KSeFError) as download_error:
		frappe.throw(_("The XML couldn't be downloaded again: {0}").format(str(download_error)))
	if error:
		frappe.log_error(
			title=_("The KSeF invoice {0} couldn't be stored again").format(name),
			message=error,
			reference_doctype="KSeF Invoice",
			reference_name=name,
		)
	doc.reload()
	return {"status": doc.status, "reason": doc.status_reason}
