# Copyright (c) 2026, Karol Parzonka and contributors
# For license information, please see license.txt

"""
An invoice KSeF holds with the company as the buyer, named by its KSeF number: what it says, its lines, VAT by
rate and extra data, and its XML attached unchanged. Only the pull makes them, and nobody edits them: they are
what KSeF holds. One the pull couldn't store is Storing Failed: Store Again stores it in full, once the cause
is fixed. One whose seller is no one Supplier is No Supplier, and is copied into no Purchase Invoice until a
Supplier has its NIP; one whose Supplier has a Purchase Invoice of its number made by hand is Needs Review,
for a person to link it here (Link Purchase Invoice) or ignore it. Its Purchase Invoice is a copy, one way:
nothing done to the copy changes it but its status (Copied once the copy is submitted, Needs Review once it
is cancelled); staff re-check a draft copy here (Re-check), and make the copy again from here once it is
cancelled or deleted.
"""

import frappe
from frappe import _
from frappe.model.document import Document

from ksef_bridge.client import KSeFError
from ksef_bridge.purchase_invoice import (
	IGNORED,
	NEEDS_REVIEW,
	NEW,
	NO_SUPPLIER,
	NOT_COPIED,
	PARTLY_COPIED,
	RECHECKED,
	STORING_FAILED,
	describe_copy_cancelled,
	get_purchase_invoice_to_link,
	link_by_hand,
	may_submit,
	recheck_draft,
	refuse_while_copied,
	try_make,
)
from ksef_bridge.store import apply_xml, read_xml
from ksef_bridge.utils import CONNECTION, KSEF_INVOICE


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
			"New",
			"No Supplier",
			"Copied",
			"Partly Copied",
			"Not Copied",
			"Linked",
			"Ignored",
			"Needs Review",
			"Storing Failed",
		]
		status_reason: DF.SmallText | None
		taxes: DF.Table[KSeFInvoiceTax]
		vat_total: DF.Currency
		xml_file: DF.Attach | None
		xml_hash: DF.Data | None
	# end: auto-generated types

	def onload(self):
		docstatus = None
		if self.purchase_invoice:
			docstatus = frappe.db.get_value("Purchase Invoice", self.purchase_invoice, "docstatus")
			self.set_onload("purchase_invoice_docstatus", docstatus)
			# Re-check is offered to whoever may submit the draft, as it may submit it
			self.set_onload(
				"can_recheck",
				docstatus == 0 and self.status in RECHECKED and may_submit(self.purchase_invoice),
			)
		if self.status == NEEDS_REVIEW and docstatus not in (0, 1):
			# A Purchase Invoice made by hand of its number, which kept it from being copied: offered to Link
			self.set_onload("purchase_invoice_to_link", get_purchase_invoice_to_link(self))

	def validate(self):
		# Only the app changes a KSeF Invoice (storing it, Parse Again), never a person: it is what KSeF holds
		if not self.is_new() and not self.flags.ignore_permissions:
			frappe.throw(_("A KSeF Invoice is what KSeF holds: change its Purchase Invoice instead"))


@frappe.whitelist(methods=["POST"])
def make_purchase_invoice(name: str) -> dict:
	"""
	Copy a KSeF Invoice into its Purchase Invoice now, as a draft for the person to finish and submit: one the
	app didn't make on its own (Not Copied or Needs Review, with why), or again, once its copy (a draft Partly
	Copied included) is cancelled or deleted
	"""
	doc = frappe.get_doc(KSEF_INVOICE, name)
	doc.check_permission("write")
	frappe.has_permission("Purchase Invoice", "create", throw=True)
	refuse_while_copied(doc)
	purchase_invoice = try_make(doc, by_hand=True)
	doc.reload()
	return {"purchase_invoice": purchase_invoice, "status": doc.status, "reason": doc.status_reason}


@frappe.whitelist(methods=["POST"])
def link_purchase_invoice(name: str, purchase_invoice: str) -> dict:
	"""
	Link a KSeF Invoice to a Purchase Invoice entered by hand for it, by a person (the app links one only to a
	copy it made): the Purchase Invoice is given its KSeF number, and what differs from KSeF, and the bank
	account's check, are the KSeF Invoice's reason and a comment on the Purchase Invoice
	"""
	doc = frappe.get_doc(KSEF_INVOICE, name)
	doc.check_permission("write")
	return link_by_hand(doc, purchase_invoice)


@frappe.whitelist(methods=["POST"])
def recheck(name: str) -> dict:
	"""
	Re-check a KSeF Invoice's draft copy (Partly Copied, or made by hand) in place, once staff have fixed in
	ERPNext's data what kept it a draft: submitted when complete, else its lines copied again and saved, with
	why. Whoever may submit the draft may (its status is written past the KSeF Invoice's permissions).
	"""
	doc = frappe.get_doc(KSEF_INVOICE, name)
	doc.check_permission("read")
	return recheck_draft(doc)


@frappe.whitelist(methods=["POST"])
def ignore(name: str, reason: str) -> None:
	"""
	Leave a KSeF Invoice out of the Purchase Invoices, with the reason
	"""
	doc = frappe.get_doc(KSEF_INVOICE, name)
	doc.check_permission("write")
	refuse_while_copied(doc)
	if doc.status == STORING_FAILED:
		frappe.throw(_("{0} isn't stored in full: Store Again first").format(name))
	if not (reason or "").strip():
		frappe.throw(_("Say why it is ignored"))
	doc.db_set({"status": IGNORED, "status_reason": reason.strip()})
	doc.add_comment("Comment", _("Ignored: {0}").format(reason.strip()))


@frappe.whitelist(methods=["POST"])
def restore(name: str) -> None:
	"""
	Bring an ignored KSeF Invoice back: as New, or Needs Review when it had a copy, or its XML has something
	amiss, as it was before. As New, the connection's button would copy it on its own.
	"""
	doc = frappe.get_doc(KSEF_INVOICE, name)
	doc.check_permission("write")
	if doc.status != IGNORED:
		return
	doc.status = NEEDS_REVIEW
	doc.status_reason = describe_copy_cancelled(doc.purchase_invoice) if doc.purchase_invoice else None
	read_again(doc)


@frappe.whitelist(methods=["POST"])
def parse_again(name: str) -> None:
	"""
	Read a KSeF Invoice again from its stored XML
	"""
	doc = frappe.get_doc(KSEF_INVOICE, name)
	doc.check_permission("write")
	refuse_while_copied(doc)
	if doc.status == STORING_FAILED:
		frappe.throw(_("{0} isn't stored in full: Store Again instead").format(name))
	read_again(doc)


def read_again(doc) -> None:
	"""
	Fill a KSeF Invoice from its stored XML and save it, with the status what is amiss gives it. The XML is
	checked against the hash KSeF gave, which `xml_hash` keeps.
	"""
	company_nip = frappe.db.get_value(CONNECTION, doc.ksef_connection, "nip")
	reasons = apply_xml(doc, read_xml(doc), company_nip, (doc.xml_hash,))
	if reasons and doc.status in (NEW, NO_SUPPLIER, NOT_COPIED, PARTLY_COPIED, NEEDS_REVIEW):
		doc.status, doc.status_reason = NEEDS_REVIEW, "\n".join(reasons)
	elif doc.status == NEEDS_REVIEW and not doc.purchase_invoice:
		# One whose copy was cancelled stays for a person (purchase_invoice.copy_cancelled): never New, which the
		# connection's button would copy again
		doc.status, doc.status_reason = NEW, None
	doc.flags.ignore_permissions = True
	# Its copy may be deleted since: the link stays, as written when copying
	doc.flags.ignore_links = True
	doc.save()


@frappe.whitelist(methods=["POST"])
def store_again(name: str) -> dict:
	"""
	Store in full, now, a KSeF Invoice the pull set aside (Storing Failed), from its XML, downloaded again if
	it isn't attached
	"""
	from ksef_bridge.pull import BudgetSpent, store_set_aside_invoice

	doc = frappe.get_doc(KSEF_INVOICE, name)
	doc.check_permission("write")
	if doc.status != STORING_FAILED:
		frappe.throw(_("{0} is stored already").format(name))
	connection = frappe.get_doc(CONNECTION, doc.ksef_connection)
	try:
		error = store_set_aside_invoice(connection, doc)
	except (BudgetSpent, KSeFError) as download_error:
		frappe.throw(_("The XML couldn't be downloaded again: {0}").format(str(download_error)))
	if error:
		frappe.log_error(
			title=_("The KSeF invoice {0} couldn't be stored again").format(name),
			message=error,
			reference_doctype=KSEF_INVOICE,
			reference_name=name,
		)
	doc.reload()
	return {"status": doc.status, "reason": doc.status_reason}
