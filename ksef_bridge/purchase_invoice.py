"""
Phase 2: a draft Purchase Invoice of each KSeF Invoice from a seller the KSeF Connection ticks for import. The
accountant submits it.

- **The Supplier** is the one the KSeF Connection's Suppliers table gives the seller's NIP: a person picks it,
  nothing is matched by guess.
- **One registry, the KSeF number:** a Purchase Invoice carries it (`ksef_number`, a link to the KSeF
  Invoice), and only one that isn't cancelled may. A Purchase Invoice made by hand, of the Supplier and with
  the invoice's number as its `bill_no`, is linked instead of made again.
- **Lines:** each line's Item is found by the seller's code (the Item's Supplier part number for that
  Supplier) or by GTIN (an Item Barcode), or is the one a person picked on the KSeF Invoice's line. A line
  without one stops the draft, as Needs Review. An Item picked for a seller's code is remembered on the Item.
- **VAT** is one Actual row per rate on the connection's input VAT account, with the invoice's own amounts,
  so the VAT is the invoice's to the grosz. Lines are its net values.
- **Dates:** `bill_date` is the issue date; the posting date is when KSeF gave the invoice its number (when
  the company received it, which is when its VAT may be deducted); the due date is the invoice's.
- **The seller's bank account** is compared with the Supplier's known ones and with the VAT white list, and
  what doesn't agree is said on the KSeF Invoice and the Purchase Invoice.

Corrections, advance invoices and their settlements are left for a person (Needs Review) for now.
"""

import frappe
from frappe import _
from frappe.utils import flt, getdate, strip_html, today

from ksef_bridge.utils import normalise_nip
from ksef_bridge.white_list import is_account_on_white_list, normalise_account

KSEF_INVOICE = "KSeF Invoice"
CONNECTION = "KSeF Connection"
DRAFTABLE_TYPES = ("VAT", "UPR")
# A difference between the draft's totals and the invoice's that is worth a word
TOTAL_TOLERANCE = 0.005


class DraftError(Exception):
	"""
	A KSeF Invoice can't be drafted as it is: the reason is for a person
	"""


def process_stored_invoice(doc) -> None:
	"""
	Draft a newly stored KSeF Invoice when its seller is ticked for import, else say why not
	"""
	connection = frappe.get_doc(CONNECTION, doc.ksef_connection)
	row = get_supplier_row(connection, doc.seller_nip)
	if not row or not row.import_invoices:
		doc.db_set(
			"status_reason",
			_("The seller isn't ticked for import on the KSeF Connection"),
			update_modified=False,
		)
		return
	if not connection.draft_purchase_invoices:
		return
	try_draft(doc)


def try_draft(doc) -> str | None:
	"""
	Draft a KSeF Invoice's Purchase Invoice; one that can't be is Needs Review, with the reason. An ignored
	one stays ignored, and one set aside (Storing Failed) is stored in full first.
	"""
	if doc.status in ("Ignored", "Storing Failed"):
		return None
	savepoint = "ksef_draft_purchase_invoice"
	frappe.db.savepoint(savepoint)
	try:
		return draft_purchase_invoice(doc)
	except (DraftError, frappe.ValidationError) as error:
		frappe.db.rollback(save_point=savepoint)
		frappe.clear_messages()
		doc.reload()
		reason = strip_html(str(error)) or error.__class__.__name__
		doc.db_set({"status": "Needs Review", "status_reason": reason})
		return None


def draft_purchase_invoice(doc) -> str:
	"""
	The name of the Purchase Invoice of a KSeF Invoice: one made by hand and linked, or a new draft
	"""
	if doc.status in ("Purchase Invoice Drafted", "Linked") and doc.purchase_invoice:
		return doc.purchase_invoice

	connection = frappe.get_doc(CONNECTION, doc.ksef_connection)
	row = get_supplier_row(connection, doc.seller_nip)
	if not row or not row.import_invoices or not row.supplier:
		raise DraftError(
			_("The seller {0} isn't ticked for import, with its Supplier, on the KSeF Connection").format(
				doc.seller_nip
			)
		)
	supplier = row.supplier

	if existing := find_purchase_invoice(doc, supplier):
		link_purchase_invoice(doc, existing)
		return existing

	if doc.form_code != "FA (3)":
		raise DraftError(
			_("{0} invoices aren't drafted: make the Purchase Invoice by hand").format(doc.form_code)
		)
	if doc.invoice_type not in DRAFTABLE_TYPES:
		raise DraftError(
			_(
				"{0} invoices (corrections, advance invoices and their settlements) are drafted by hand for now"
			).format(doc.invoice_type)
		)
	if not connection.input_vat_account:
		raise DraftError(_("The KSeF Connection has no input VAT account"))

	lines = [line for line in doc.items if not line.before_correction]
	if not lines:
		raise DraftError(_("The invoice has no lines"))
	unmatched = []
	for line in lines:
		line.item = line.item or find_item(supplier, line)
		if not line.item:
			unmatched.append(str(line.line_no or line.idx))
	if unmatched:
		raise DraftError(
			_("No Item for line {0}: pick it on the line, then draft the Purchase Invoice").format(
				", ".join(unmatched)
			)
		)

	purchase_invoice = make_purchase_invoice(doc, connection, supplier, lines)
	notes = check_totals(doc, purchase_invoice)
	bank_account_check = check_bank_account(doc, supplier)
	if bank_account_check:
		notes.append(bank_account_check)
	for note in notes:
		purchase_invoice.add_comment("Comment", note)

	remember_items(supplier, lines)
	doc.purchase_invoice = purchase_invoice.name
	doc.status = "Purchase Invoice Drafted"
	doc.status_reason = "\n".join(notes) or None
	doc.bank_account_check = bank_account_check
	doc.flags.ignore_permissions = True
	doc.save()
	return purchase_invoice.name


def make_purchase_invoice(doc, connection, supplier: str, lines: list):
	purchase_invoice = frappe.new_doc("Purchase Invoice")
	purchase_invoice.update(
		{
			"company": doc.company,
			"supplier": supplier,
			"bill_no": doc.invoice_number,
			"bill_date": doc.issue_date,
			"set_posting_time": 1,
			"posting_date": getdate(doc.acquisition_date or doc.issue_date),
			"currency": doc.currency,
			"ksef_number": doc.name,
			"ksef_split_payment": doc.split_payment,
			"taxes_and_charges": "",
		}
	)
	# The KSeF Invoice is saved with it by draft_purchase_invoice
	purchase_invoice.flags.drafted_from_ksef = True
	company_currency = frappe.get_cached_value("Company", doc.company, "default_currency")
	if doc.currency and doc.currency != company_currency:
		rate = doc.exchange_rate or next((line.exchange_rate for line in lines if line.exchange_rate), None)
		if rate:
			purchase_invoice.conversion_rate = rate
	if doc.due_date:
		purchase_invoice.due_date = doc.due_date

	for line in lines:
		net_amount = get_net_amount(line)
		qty = flt(line.qty) or 1
		purchase_invoice.append(
			"items",
			{
				"item_code": line.item,
				"qty": qty,
				"rate": net_amount / qty,
				"description": line.description or None,
			},
		)
	for tax in doc.taxes:
		if not flt(tax.tax_amount):
			continue
		purchase_invoice.append(
			"taxes",
			{
				"charge_type": "Actual",
				"account_head": connection.input_vat_account,
				"description": _("VAT {0}").format(tax.vat_rate),
				"tax_amount": flt(tax.tax_amount),
				"category": "Total",
				"add_deduct_tax": "Add",
			},
		)

	purchase_order_note = link_purchase_order(doc, purchase_invoice, supplier)
	savepoint = "ksef_purchase_order"
	frappe.db.savepoint(savepoint)
	try:
		purchase_invoice.insert()
	except frappe.ValidationError as error:
		if not purchase_order_note:
			raise
		# The Purchase Order is only a convenience: draft without it
		frappe.db.rollback(save_point=savepoint)
		frappe.clear_messages()
		for item in purchase_invoice.items:
			item.purchase_order = item.po_detail = None
		purchase_invoice.insert()
		purchase_invoice.add_comment(
			"Comment",
			_("The Purchase Order couldn't be linked: {0}").format(strip_html(str(error))),
		)
	return purchase_invoice


def get_net_amount(line) -> float:
	if line.net_amount is not None and (line.net_amount or not line.gross_amount):
		return flt(line.net_amount)
	if line.gross_amount and line.vat_amount is not None:
		return flt(line.gross_amount) - flt(line.vat_amount)
	raise DraftError(_("Line {0} gives no net value").format(line.line_no or line.idx))


def find_item(supplier: str, line) -> str | None:
	"""
	The one Item the seller's code (for this Supplier) or the GTIN names, else None
	"""
	if line.seller_code:
		items = set(
			frappe.get_all(
				"Item Supplier",
				filters={"parenttype": "Item", "supplier": supplier, "supplier_part_no": line.seller_code},
				pluck="parent",
			)
		)
		if len(items) == 1:
			return items.pop()
	if line.gtin:
		items = set(
			frappe.get_all(
				"Item Barcode", filters={"parenttype": "Item", "barcode": line.gtin}, pluck="parent"
			)
		)
		if len(items) == 1:
			return items.pop()
	return None


def remember_items(supplier: str, lines: list) -> None:
	"""
	Note the seller's code on the Item a person picked for it, so the next invoice finds it
	"""
	for line in lines:
		if not line.seller_code or not line.item:
			continue
		item = frappe.get_doc("Item", line.item)
		if any(
			row.supplier == supplier and row.supplier_part_no == line.seller_code
			for row in item.supplier_items
		):
			continue
		item.append("supplier_items", {"supplier": supplier, "supplier_part_no": line.seller_code})
		item.flags.ignore_permissions = True
		try:
			item.save()
		except frappe.ValidationError:
			frappe.clear_messages()


def find_purchase_invoice(doc, supplier: str) -> str | None:
	"""
	A Purchase Invoice that isn't cancelled and is already this invoice's: by its KSeF number, else the
	Supplier's with the invoice's number as its bill_no
	"""
	if name := frappe.db.get_value("Purchase Invoice", {"ksef_number": doc.name, "docstatus": ("<", 2)}):
		return name
	if not doc.invoice_number:
		return None
	names = frappe.get_all(
		"Purchase Invoice",
		filters={
			"company": doc.company,
			"supplier": supplier,
			"bill_no": doc.invoice_number,
			"docstatus": ("<", 2),
		},
		pluck="name",
	)
	if len(names) > 1:
		raise DraftError(
			_("The Purchase Invoices {0} all have the bill number {1}").format(
				", ".join(names), doc.invoice_number
			)
		)
	return names[0] if names else None


def link_purchase_invoice(doc, name: str) -> None:
	"""
	Give a Purchase Invoice made by hand its KSeF number, and link the KSeF Invoice to it
	"""
	if frappe.db.get_value("Purchase Invoice", name, "ksef_number") != doc.name:
		# Written past the lock a submitted invoice has: it books nothing
		frappe.db.set_value("Purchase Invoice", name, "ksef_number", doc.name, update_modified=False)
		frappe.get_doc("Purchase Invoice", name).add_comment(
			"Comment", _("Linked to the KSeF invoice {0}").format(doc.name)
		)
	doc.db_set({"purchase_invoice": name, "status": "Linked", "status_reason": None})


def link_purchase_order(doc, purchase_invoice, supplier: str) -> str | None:
	"""
	Link the lines to the Purchase Order the invoice names by its number, if it is the Supplier's and
	submitted, line by line by Item
	"""
	for number in (doc.order_numbers or "").splitlines():
		number = number.strip()
		if not number or not frappe.db.exists(
			"Purchase Order", {"name": number, "supplier": supplier, "docstatus": 1, "company": doc.company}
		):
			continue
		order_items = frappe.get_all(
			"Purchase Order Item", filters={"parent": number}, fields=["name", "item_code"]
		)
		linked = False
		for item in purchase_invoice.items:
			rows = [row for row in order_items if row.item_code == item.item_code]
			if len(rows) == 1:
				item.purchase_order = number
				item.po_detail = rows[0].name
				linked = True
		if linked:
			return number
	return None


def check_totals(doc, purchase_invoice) -> list[str]:
	notes = []
	for label, invoice_total, draft_total in (
		(_("net"), doc.net_total, purchase_invoice.net_total),
		(_("gross"), doc.grand_total, purchase_invoice.grand_total),
	):
		if invoice_total is not None and abs(flt(invoice_total) - flt(draft_total)) > TOTAL_TOLERANCE:
			notes.append(
				_("The draft's {0} total is {1}, the KSeF invoice's {2}: check its lines").format(
					label, flt(draft_total, 2), flt(invoice_total, 2)
				)
			)
	return notes


def check_bank_account(doc, supplier: str) -> str | None:
	"""
	What is amiss with the account the invoice asks to be paid to, if anything
	"""
	if not doc.bank_account or doc.paid:
		return None
	account = normalise_account(doc.bank_account)
	notes = []
	known = {
		normalise_account(value)
		for row in frappe.get_all(
			"Bank Account",
			filters={"party_type": "Supplier", "party": supplier, "disabled": 0},
			fields=["iban", "bank_account_no"],
		)
		for value in (row.iban, row.bank_account_no)
		if value
	}
	if not known:
		notes.append(
			_("The Supplier has no bank account in ERPNext to compare {0} with").format(doc.bank_account)
		)
	elif account not in known:
		notes.append(_("{0} isn't one of the Supplier's bank accounts").format(doc.bank_account))
	on_white_list = is_account_on_white_list(normalise_nip(doc.seller_nip), account, today())
	if on_white_list is False:
		notes.append(
			_("{0} isn't on the VAT white list for the NIP {1}").format(doc.bank_account, doc.seller_nip)
		)
	elif on_white_list is None:
		notes.append(_("The VAT white list couldn't be asked about {0}").format(doc.bank_account))
	return "\n".join(notes) or None


def get_supplier_row(connection, seller_nip):
	nip = normalise_nip(seller_nip)
	return next((row for row in connection.suppliers if normalise_nip(row.seller_nip) == nip), None)


def draft_for_seller(connection: str, seller_nip: str) -> None:
	"""
	Draft the Purchase Invoices of a seller newly ticked for import: its invoices still New or Needs Review
	"""
	nip = normalise_nip(seller_nip)
	names = frappe.get_all(
		KSEF_INVOICE,
		filters={
			"ksef_connection": connection,
			"seller_nip": nip,
			"status": ("in", ("New", "Needs Review")),
		},
		pluck="name",
		order_by="permanent_storage_date asc",
	)
	for name in names:
		try:
			try_draft(frappe.get_doc(KSEF_INVOICE, name))
			commit()
		except Exception:
			rollback()
			frappe.log_error(
				title=_("The Purchase Invoice of {0} couldn't be drafted").format(name),
				reference_doctype=KSEF_INVOICE,
				reference_name=name,
			)


def commit() -> None:
	frappe.db.commit()


def rollback() -> None:
	frappe.db.rollback()


# Purchase Invoice events


def validate_ksef_number(doc, method=None) -> None:
	"""
	Only one Purchase Invoice that isn't cancelled may carry a KSeF number
	"""
	if not doc.get("ksef_number"):
		return
	other = frappe.db.get_value(
		"Purchase Invoice",
		{"ksef_number": doc.ksef_number, "docstatus": ("<", 2), "name": ("!=", doc.name)},
	)
	if other:
		frappe.throw(
			_("The Purchase Invoice {0} already has the KSeF number {1}").format(other, doc.ksef_number)
		)


def link_ksef_invoice(doc, method=None) -> None:
	"""
	A Purchase Invoice given a KSeF number (an amendment, or one made by hand) becomes its KSeF Invoice's
	"""
	if not doc.get("ksef_number") or doc.docstatus == 2 or doc.flags.drafted_from_ksef:
		return
	current = frappe.db.get_value(KSEF_INVOICE, doc.ksef_number, ["purchase_invoice", "status"], as_dict=True)
	if current and not current.purchase_invoice:
		frappe.db.set_value(
			KSEF_INVOICE,
			doc.ksef_number,
			{"purchase_invoice": doc.name, "status": "Linked", "status_reason": None},
		)


def release_ksef_invoice(doc, method=None) -> None:
	"""
	A KSeF Invoice whose Purchase Invoice is cancelled or deleted can be drafted again
	"""
	if not doc.get("ksef_number"):
		return
	if frappe.db.get_value(KSEF_INVOICE, doc.ksef_number, "purchase_invoice") != doc.name:
		return
	reason = (
		_("Its Purchase Invoice {0} was cancelled")
		if method == "on_cancel"
		else _("Its Purchase Invoice {0} was deleted")
	)
	frappe.db.set_value(
		KSEF_INVOICE,
		doc.ksef_number,
		{"purchase_invoice": None, "status": "New", "status_reason": reason.format(doc.name)},
	)
