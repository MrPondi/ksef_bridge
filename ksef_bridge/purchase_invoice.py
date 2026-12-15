"""
Phase 2: KSeF Invoices copied into Purchase Invoices, one way. The KSeF Invoice is the record of what KSeF holds
and stays as it is; the Purchase Invoice is a copy of it, which staff may change, cancel or delete without
touching the KSeF Invoice. Each links to the other: the Purchase Invoice by its `ksef_number`, the KSeF Invoice
by its `purchase_invoice`, the copy last made of it (written only when it is made, from the KSeF side). Staff
make it again from the KSeF Invoice once its copy is cancelled or deleted.

- **The Supplier** is the one enabled Supplier whose tax ID is the seller's NIP (user's decision: Supplier
  data is kept with care, so it is trusted). An invoice of a seller no Supplier has, or several have, is No
  Supplier, with the reason, and is copied nowhere. It is picked up once a Supplier gets that NIP
  (`supplier_changed`, and daily `pick_up_waiting`).
- **Made on its own, it is submitted, or not made** (user's decision). Made on its own (the pull, a
  Supplier given the NIP, the connection's button), a copy is made only when every line has an Item, the net,
  VAT and gross totals are the invoice's, nothing is said of it (the bank account, a receipt it couldn't be
  linked to, another currency) and ERPNext takes the submit. Otherwise none is made, and the KSeF Invoice is
  Not Copied, with why. It is tried again once the cause may be fixed (an Item's supplier codes or barcodes
  changed, a bank account of the Supplier saved, daily, the connection's button: `try_again`), or a person
  makes it from the KSeF Invoice: a draft, lines without an Item copied without one, for them to finish and
  submit.
- **But lines that match no Item make a draft of those that do** (the owner's decision, which replaces the
  rule above for them only). A line without an Item, or whose unit isn't one of its Item's for certain, is
  left out, and the lines that match are copied into a draft, as a submitted copy would have them, with the
  invoice's VAT in full: Partly Copied, the lines left out said on both documents, for staff to add them and
  submit it. Only when all else is as for a submitted copy (the totals, less the lines left out, the bank
  account, the receipts, the currency); when no line matches, none is made (Not Copied). The draft is the
  copy: nothing is made again while it stands, and once deleted the app may copy the invoice again.
- **One registry, the KSeF number:** a Purchase Invoice carries it, and only one that isn't cancelled may. One
  that carries it, a draft included, is the copy: no other is made. A Purchase Invoice made by hand, of the
  Supplier and with the invoice's number as its `bill_no` (case, spaces and separators aside), is linked
  instead of copied again.
- **One at a time:** the KSeF Invoice's row is locked while its copy is made, and its status and copy read
  again once locked, so two workers (the daily try, an Item's, a Supplier's) never make two.
- **Lines:** each line's Item is found by the seller's code (the Item's Supplier part number for that
  Supplier) or by GTIN (an Item Barcode), among the enabled Items; its unit (P_8A) is one of the Item's units
  (units.py), and its quantity and rate are in that unit. A unit not found for certain is said. A unit price
  with more decimals than a Purchase Invoice's rate holds (its amount would miss the invoice's) is for a
  person: Needs Review, made by hand.
- **Receipts and orders:** each line is linked to the Supplier's Purchase Receipt of its Item still to bill,
  the oldest first, else to its Purchase Order still to bill (those the invoice names by number first), when
  the row is in the line's unit and its unbilled quantity covers the line's.
- **VAT** is one Actual row per rate on the connection's input VAT account, with the invoice's own amounts,
  so the VAT is the invoice's to the grosz. Lines are its net values.
- **Dates:** `bill_date` is the issue date; the posting date is when KSeF gave the invoice its number (when
  the company received it, which is when its VAT may be deducted); the due date is the invoice's.
- **The seller's bank account** is compared with the Supplier's known ones and with the VAT white list, and
  what doesn't agree is said.

Corrections, advance invoices and their settlements are left for a person (Needs Review) for now.
"""

import re
from collections import defaultdict

import frappe
from frappe import _
from frappe.model.meta import get_field_precision
from frappe.utils import cint, cstr, flt, getdate, strip_html, today

from ksef_bridge.units import UnitNotFound, find_unit
from ksef_bridge.utils import TRANSIENT_ERRORS, IntegrationsOff, integrations_live, normalise_nip, skipped
from ksef_bridge.white_list import is_account_on_white_list, normalise_account

KSEF_INVOICE = "KSeF Invoice"
CONNECTION = "KSeF Connection"
DRAFTABLE_TYPES = ("VAT", "UPR")
# A difference between the Purchase Invoice's totals and the invoice's that is worth a word
TOTAL_TOLERANCE = 0.005

NEW = "New"
NO_SUPPLIER = "No Supplier"
COPIED = "Copied"
LINKED = "Linked"
NOT_COPIED = "Not Copied"
# Made on its own as a draft of the lines that match an Item, for staff to add the others
PARTLY_COPIED = "Partly Copied"
NEEDS_REVIEW = "Needs Review"
IGNORED = "Ignored"
STORING_FAILED = "Storing Failed"
# Stored clean and not yet copied: what the app copies on its own
WAITING = (NEW, NO_SUPPLIER)
# And those it couldn't submit, tried again
TO_MAKE = (*WAITING, NOT_COPIED)


class DraftError(Exception):
	"""
	A KSeF Invoice can't be copied into a Purchase Invoice as it is: the reason is for a person
	"""


class NotSubmittable(DraftError):
	"""
	Made on its own, a KSeF Invoice's Purchase Invoice couldn't be submitted, so none is made: the reason may be
	fixed in ERPNext's data (an Item's supplier code, the Supplier's bank account), and it is tried again
	"""


def process_stored_invoice(doc) -> None:
	"""
	Copy a newly stored KSeF Invoice into its Purchase Invoice, when the connection makes them
	"""
	if frappe.db.get_value(CONNECTION, doc.ksef_connection, "draft_purchase_invoices"):
		try_make(doc)


def try_make(doc, by_hand: bool = False) -> str | None:
	"""
	Copy a KSeF Invoice into its Purchase Invoice (or link the one made by hand): submitted when made on its
	own, a draft when `by_hand`. One whose seller is no one Supplier is No Supplier; one that couldn't be
	submitted, made on its own, is Not Copied; one that can't be copied is Needs Review; each with the reason.
	An ignored one stays ignored, and one set aside (Storing Failed) is stored in full first. Made on its own,
	only one still waiting (New, No Supplier, Not Copied) is made: another worker may have made it since it was
	listed.
	"""
	# One worker at a time per KSeF Invoice, the lock held until the job commits. What it is now is read with
	# the lock: a plain read sees the transaction's snapshot, older than a copy another worker just committed
	now = frappe.db.get_value(
		KSEF_INVOICE,
		doc.name,
		["status", "status_reason", "purchase_invoice", "bank_account_check"],
		as_dict=True,
		for_update=True,
	)
	if not now:
		return None
	doc.update(now)
	if doc.status in (IGNORED, STORING_FAILED):
		return None
	if not by_hand and not is_to_make(doc):
		return None
	savepoint = "ksef_make_purchase_invoice"
	frappe.db.savepoint(savepoint)
	try:
		return make_purchase_invoice_of(doc, by_hand)
	except TRANSIENT_ERRORS:
		# The transaction is lost: the job rolls it back, and the invoice is tried again
		raise
	except (DraftError, frappe.ValidationError) as error:
		frappe.db.rollback(save_point=savepoint)
		frappe.clear_messages()
		doc.reload()
		values = {
			"status": NOT_COPIED if isinstance(error, NotSubmittable) else NEEDS_REVIEW,
			"status_reason": strip_html(str(error)) or error.__class__.__name__,
		}
		# Tried again as it was: left as it is, so a daily try doesn't change it
		if (doc.status, doc.status_reason) != (values["status"], values["status_reason"]):
			doc.db_set(values)
		return None
	except Exception:
		# Whatever failed, nothing made on its own stays: no draft is left behind
		frappe.db.rollback(save_point=savepoint)
		raise


def is_to_make(doc) -> bool:
	"""
	Whether the app makes a KSeF Invoice's copy on its own: still waiting (New, No Supplier, Not Copied), or
	Partly Copied and its draft deleted since (read as committed). A copy cancelled is a person's to make again.
	"""
	if doc.status in TO_MAKE:
		return True
	return doc.status == PARTLY_COPIED and not (
		doc.purchase_invoice
		and frappe.db.get_value("Purchase Invoice", doc.purchase_invoice, "name", for_update=True)
	)


def list_to_make(statuses: tuple, **filters) -> list[str]:
	"""
	The KSeF Invoices the app makes on its own, the oldest first: those of the statuses, and those Partly Copied
	whose draft was deleted since
	"""
	invoice = frappe.qb.DocType(KSEF_INVOICE)
	copy = frappe.qb.DocType("Purchase Invoice")
	query = (
		frappe.qb.from_(invoice)
		.left_join(copy)
		.on(copy.name == invoice.purchase_invoice)
		.select(invoice.name)
		.where(invoice.status.isin(statuses) | ((invoice.status == PARTLY_COPIED) & copy.name.isnull()))
		.orderby(invoice.permanent_storage_date)
	)
	for field, value in filters.items():
		query = query.where(getattr(invoice, field) == value)
	return query.run(pluck=True)


def get_current_purchase_invoice(doc) -> str | None:
	"""
	The copy of a KSeF Invoice that still stands: the one it links to, unless cancelled or deleted. Read as
	committed (a locking read), not as the transaction's snapshot: another worker may have just made it.
	"""
	if doc.purchase_invoice and frappe.db.get_value(
		"Purchase Invoice", doc.purchase_invoice, "docstatus", for_update=True
	) in (0, 1):
		return doc.purchase_invoice
	return None


def make_purchase_invoice_of(doc, by_hand: bool) -> str | None:
	"""
	The name of the Purchase Invoice of a KSeF Invoice: the copy it has, one made by hand (or an amendment)
	and linked, or a new copy: submitted, made on its own, or a draft, `by_hand`. None when the seller is no
	one Supplier. DraftError when it can't be made, or, on its own, submitted.
	"""
	if current := get_current_purchase_invoice(doc):
		return current
	# A Purchase Invoice that carries its KSeF number, a draft included, is its copy: never a second
	if existing := frappe.db.get_value(
		"Purchase Invoice", {"ksef_number": doc.name, "docstatus": ("<", 2)}, for_update=True
	):
		link_purchase_invoice(doc, existing)
		return existing

	suppliers = find_suppliers_by_nip(doc.seller_nip)
	if len(suppliers) != 1:
		reason = describe_no_supplier(doc.seller_nip, suppliers)
		if by_hand and doc.status not in TO_MAKE:
			raise DraftError(reason)
		doc.db_set({"status": NO_SUPPLIER, "status_reason": reason})
		return None
	supplier = suppliers[0]

	if existing := find_purchase_invoice(doc, supplier):
		link_purchase_invoice(doc, existing)
		return existing

	connection = frappe.get_doc(CONNECTION, doc.ksef_connection)
	if doc.form_code != "FA (3)":
		raise DraftError(
			_("{0} invoices aren't copied: make the Purchase Invoice by hand").format(doc.form_code)
		)
	if doc.invoice_type not in DRAFTABLE_TYPES:
		raise DraftError(
			_(
				"{0} invoices (corrections, advance invoices and their settlements) aren't copied for now: "
				"make the Purchase Invoice by hand"
			).format(doc.invoice_type)
		)
	if not connection.input_vat_account:
		raise DraftError(_("The KSeF Connection has no input VAT account"))

	lines = [line for line in doc.items if not line.before_correction]
	if not lines:
		raise DraftError(_("The invoice has no lines"))
	# A price the Purchase Invoice can't hold: for a person, and not tried again, as no data of ERPNext's fixes it
	notes = check_unit_prices(doc, lines)
	if notes and not by_hand:
		raise DraftError(describe_made_by_hand(notes))

	# An Item picked on a line before KSeF Invoices were read-only still counts, while enabled
	picked = get_enabled_items([line.item for line in lines if line.item])
	items = {line.name: line.item if line.item in picked else find_item(supplier, line) for line in lines}
	units, unit_notes = find_units(lines, items)
	# Made on its own, the lines without an Item, or whose unit isn't found for certain, are left out of a draft
	# of the others (the owner's decision), unless none is left; made by hand, they are copied, for staff to fix
	left_out, problems = [], []
	if not by_hand:
		left_out = [line for line in lines if not items[line.name] or line.name in unit_notes]
		problems = [describe_unmatched_line(line, supplier, unit_notes) for line in left_out]
		if len(left_out) == len(lines):
			raise NotSubmittable(describe_not_made(problems))
		left_out_names = {line.name for line in left_out}
		lines = [line for line in lines if line.name not in left_out_names]
	left_out_note = describe_left_out(left_out, supplier, unit_notes) if left_out else None

	# Asked before the Purchase Invoice is inserted, so that no lock its insert takes is held while the VAT
	# white list answers
	bank_account_check = check_bank_account(doc, supplier)
	currency_note = check_currency(doc)

	purchase_invoice, made_notes = make_purchase_invoice(
		doc, connection, supplier, lines, items, units, unit_notes, remarks=left_out_note
	)
	notes.extend(made_notes)
	notes.extend(check_totals(doc, purchase_invoice, sum(get_net_amount(line) for line in left_out)))
	if currency_note:
		notes.append(currency_note)
	if bank_account_check:
		notes.append(bank_account_check)

	status = COPIED
	if by_hand:
		for note in notes:
			purchase_invoice.add_comment("Comment", note)
		reason = (
			"\n".join([_("Copied as a draft, for a person:"), *notes]) if notes else _("Copied as a draft")
		)
	elif notes:
		# Undone with the savepoint: on its own, a copy is submitted, a draft only short of lines, or not made
		raise NotSubmittable(describe_not_made(problems + notes))
	elif left_out:
		# The copy, a draft: staff add the lines left out and submit it
		purchase_invoice.add_comment("Comment", left_out_note)
		status, reason = PARTLY_COPIED, left_out_note
	else:
		submit_purchase_invoice(purchase_invoice)
		reason = None

	doc.db_set(
		{
			"purchase_invoice": purchase_invoice.name,
			"status": status,
			"status_reason": reason,
			"bank_account_check": bank_account_check,
		}
	)
	return purchase_invoice.name


def describe_not_made(notes: list[str]) -> str:
	heading = _(
		"No Purchase Invoice made, as it couldn't be submitted: fix what follows (it is tried again), or "
		"make it here as a draft and finish it there"
	)
	return "\n".join([heading, *notes])


def describe_made_by_hand(notes: list[str]) -> str:
	heading = _("No Purchase Invoice made: make it here by hand, and give its lines the invoice's amounts")
	return "\n".join([heading, *notes])


def check_unit_prices(doc, lines: list) -> list[str]:
	"""
	What is said of the lines whose unit price has more decimals than a Purchase Invoice's rate holds: ERPNext
	rounds the rate, so the line's amount, and the totals, would miss the invoice's
	"""
	meta = frappe.get_meta("Purchase Invoice Item")
	rate_precision = get_field_precision(meta.get_field("rate"), currency=doc.currency)
	amount_precision = get_field_precision(meta.get_field("amount"), currency=doc.currency)
	notes = []
	for line in lines:
		net_amount = flt(get_net_amount(line), amount_precision)
		qty = flt(line.qty) or 1
		amount = flt(flt(net_amount / qty, rate_precision) * qty, amount_precision)
		if amount != net_amount:
			notes.append(
				_(
					"Line {0}'s unit price, {1}, has more than {2} decimals: copied, its amount would be {3}, "
					"not the invoice's {4}"
				).format(
					line.line_no or line.idx,
					flt(line.net_rate) or flt(net_amount / qty, 6),
					rate_precision,
					amount,
					net_amount,
				)
			)
	return notes


def find_units(lines: list, items: dict) -> tuple[dict, dict]:
	"""
	The unit and conversion factor of each line with an Item, and why the unit of the others with one isn't
	found for certain, by line
	"""
	units, notes = {}, {}
	for line in lines:
		if not (item := items[line.name]):
			continue
		try:
			units[line.name] = find_unit(item, line.unit, line.gtin)
		except UnitNotFound as error:
			notes[line.name] = str(error)
	return units, notes


def describe_unit_note(line, unit_notes: dict) -> str:
	return _("Line {0}: {1}").format(line.line_no or line.idx, unit_notes[line.name])


def describe_unmatched_line(line, supplier: str, unit_notes: dict | None = None) -> str:
	"""
	Why a line wasn't copied on its own, and how to make it match: its Item, or its unit
	"""
	number = line.line_no or line.idx
	if line.name in (unit_notes or {}):
		return describe_unit_note(line, unit_notes)
	if line.seller_code:
		return _(
			"Line {0} matches no Item: give one the Supplier Part Number {1} for {2}, or the line's GTIN"
		).format(number, line.seller_code, supplier)
	if line.gtin:
		return _("Line {0} matches no Item: give one the barcode {1}").format(number, line.gtin)
	return _("Line {0} matches no Item, and the invoice gives no code for it").format(number)


def describe_left_out(left_out: list, supplier: str, unit_notes: dict) -> str:
	"""
	What is said of a draft made on its own without the lines that match no Item: each line left out, as the
	invoice gives it, and how to make it match next time
	"""
	heading = _(
		"Copied as a draft without the lines that match no Item, or whose unit isn't the Item's: add them to "
		"the Purchase Invoice and submit it. Its VAT is the invoice's in full, theirs included. Left out:"
	)
	return "\n".join([heading, *(describe_left_out_line(line, supplier, unit_notes) for line in left_out)])


def describe_left_out_line(line, supplier: str, unit_notes: dict) -> str:
	codes = []
	if line.seller_code:
		codes.append(_("seller's code {0}").format(line.seller_code))
	if line.gtin:
		codes.append(_("GTIN {0}").format(line.gtin))
	what = _("Line {0}, {1}").format(line.line_no or line.idx, line.description or _("no description"))
	if codes:
		what += f" ({', '.join(codes)})"
	quantity = " ".join(part for part in (f"{flt(line.qty) or 1:g}", cstr(line.unit).strip()) if part)
	vat = _("VAT {0}").format(f"{line.vat_rate}%" if cstr(line.vat_rate).strip().isdigit() else line.vat_rate)
	if flt(line.vat_amount):
		vat += f" {flt(line.vat_amount):.2f}"
	facts = _("{0}: {1}, net {2}, {3}").format(what, quantity, f"{get_net_amount(line):.2f}", vat)
	if line.name in unit_notes:
		how = unit_notes[line.name]
	elif line.seller_code:
		how = _("it matches no Item: give one the Supplier Part Number {0} for {1}").format(
			line.seller_code, supplier
		)
		if line.gtin:
			how += _(", or the barcode {0}").format(line.gtin)
	elif line.gtin:
		how = _("it matches no Item: give one the barcode {0}").format(line.gtin)
	else:
		how = _("it matches no Item, and the invoice gives no code for it")
	return f"{facts}; {how}"


def submit_purchase_invoice(purchase_invoice) -> None:
	"""
	Submit a Purchase Invoice just copied; when ERPNext refuses (a closed period, over-billing a receipt),
	NotSubmittable, so that none is made
	"""
	try:
		purchase_invoice.submit()
	except (frappe.ValidationError, frappe.PermissionError) as error:
		raise NotSubmittable(
			describe_not_made(
				[_("ERPNext refused it: {0}").format(strip_html(str(error)) or error.__class__.__name__)]
			)
		) from error


def make_purchase_invoice(
	doc,
	connection,
	supplier: str,
	lines: list,
	items: dict,
	units: dict,
	unit_notes: dict | None = None,
	remarks: str | None = None,
):
	"""
	A draft Purchase Invoice of the lines, inserted, and what is to be said of it. `items` gives each line's
	Item, and `units` its unit and conversion factor; a line without an Item (made by hand) is copied without
	it, for staff to pick, and one whose unit wasn't found (`unit_notes`, made by hand) in the Item's default,
	for staff to check.
	"""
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
			# What is owed is the invoice's total, to the grosz
			"disable_rounded_total": 1,
		}
	)
	if remarks:
		purchase_invoice.remarks = remarks
	company_currency = frappe.get_cached_value("Company", doc.company, "default_currency")
	if doc.currency and doc.currency != company_currency:
		rate = doc.exchange_rate or next((line.exchange_rate for line in lines if line.exchange_rate), None)
		if rate:
			purchase_invoice.conversion_rate = rate
	if doc.due_date:
		purchase_invoice.due_date = doc.due_date

	notes = []
	for line in lines:
		net_amount = get_net_amount(line)
		qty = flt(line.qty) or 1
		row = {"qty": qty, "rate": net_amount / qty, "description": line.description or None}
		if item := items.get(line.name):
			row["item_code"] = item
			if unit := units.get(line.name):
				row["uom"], row["conversion_factor"] = unit
		else:
			row.update(get_row_without_item(doc, line))
			notes.append(describe_line_without_item(line))
		purchase_invoice.append("items", row)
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

	notes.extend(link_receipts_and_orders(doc, purchase_invoice, supplier))
	linked = any(item.purchase_receipt or item.purchase_order for item in purchase_invoice.items)
	savepoint = "ksef_link_receipts"
	frappe.db.savepoint(savepoint)
	try:
		purchase_invoice.insert()
	except frappe.ValidationError as error:
		if not linked:
			raise
		# Made without its receipts and orders, for a person to link them
		frappe.db.rollback(save_point=savepoint)
		frappe.clear_messages()
		for item in purchase_invoice.items:
			item.purchase_receipt = item.pr_detail = item.purchase_order = item.po_detail = None
		purchase_invoice.insert()
		notes.append(_("Its receipts and orders couldn't be linked: {0}").format(strip_html(str(error))))
	for line, row in zip(lines, purchase_invoice.items, strict=True):
		if line.name in (unit_notes or {}):
			notes.append(
				_("{0}. Copied in {1}: check its unit and quantity").format(
					describe_unit_note(line, unit_notes), row.uom
				)
			)
	return purchase_invoice, notes


def link_receipts_and_orders(doc, purchase_invoice, supplier: str) -> list[str]:
	"""
	Link each line to the Supplier's Purchase Receipt row of its Item still to bill, the oldest first, and so to
	that row's Purchase Order; else to the Supplier's Purchase Order row of the Item still to bill, those of
	the orders the invoice names by number first, then the oldest. Only a row in the line's unit (ERPNext
	bills a row only in its own), whose quantity still to bill, in that unit, covers the whole line. A line
	whose Item has receipts to bill, in any unit, none covering it, is said, as billing it without them leaves
	the receipts and Stock Received But Not Billed open. A line whose unit isn't known (made by hand) is left
	for staff.
	"""
	notes = []
	currency = doc.currency or frappe.get_cached_value("Company", doc.company, "default_currency")
	named_orders = {number.strip() for number in (doc.order_numbers or "").splitlines() if number.strip()}
	# What this invoice's lines take of each row, as two lines may bill the same one
	taken = defaultdict(float)
	for item in purchase_invoice.items:
		if not item.item_code or not item.uom:
			continue
		qty = flt(item.qty)
		filters = {
			"company": doc.company,
			"supplier": supplier,
			"currency": currency,
			"item_code": item.item_code,
		}
		receipts = get_receipt_rows(filters)
		if row := next((row for row in receipts if row.uom == item.uom and covers(row, taken, qty)), None):
			item.purchase_receipt, item.pr_detail = row.parent, row.name
			taken[row.name] += qty
			if row.purchase_order and row.purchase_order_item:
				item.purchase_order, item.po_detail = row.purchase_order, row.purchase_order_item
				taken[row.purchase_order_item] += qty
			continue
		if receipts:
			notes.append(
				_(
					"Line {0}: the Purchase Receipts of {1} still to bill ({2}) don't cover its quantity, {3} {4}: "
					"link them by hand"
				).format(
					item.idx,
					item.item_code,
					", ".join(sorted({row.parent for row in receipts})),
					f"{qty:g}",
					item.uom,
				)
			)
			continue
		orders = sorted(
			get_order_rows({**filters, "uom": item.uom}),
			key=lambda row: (row.parent not in named_orders, row.transaction_date, row.parent, row.idx),
		)
		if row := next((row for row in orders if covers(row, taken, qty)), None):
			item.purchase_order, item.po_detail = row.parent, row.name
			taken[row.name] += qty
	return notes


def get_row_without_item(doc, line) -> dict:
	"""
	What a Purchase Invoice row needs without an Item: a name, a unit, and an account to book it on
	"""
	description = line.description or _("Line {0}").format(line.line_no or line.idx)
	return {
		"item_name": description[:140],
		"uom": frappe.db.get_single_value("Stock Settings", "stock_uom") or "Nos",
		"conversion_factor": 1,
		"expense_account": frappe.get_cached_value("Company", doc.company, "default_expense_account"),
	}


def describe_line_without_item(line) -> str:
	number = line.line_no or line.idx
	if line.seller_code:
		return _(
			"Line {0} has no Item: pick it on the Purchase Invoice, and give the Item the Supplier Part Number "
			"{1}, so the next invoices find it"
		).format(number, line.seller_code)
	return _(
		"Line {0} has no Item, and the invoice gives no code for it: pick it on the Purchase Invoice"
	).format(number)


def covers(row, taken: dict, qty: float) -> bool:
	return flt(row.pending - taken[row.name], 6) >= flt(qty, 6)


def get_receipt_rows(filters: dict) -> list:
	"""
	The submitted Purchase Receipts' rows of the Item still to bill, in any unit, the oldest first, each with its
	quantity still to bill, in its unit: received, less what was returned and what Purchase Invoices (drafts
	too) bill, which ERPNext keeps in the row's unit
	"""
	rows = frappe.db.sql(
		"""
		select item.name, item.parent, item.qty, item.uom, item.purchase_order, item.purchase_order_item
		from `tabPurchase Receipt Item` item
		inner join `tabPurchase Receipt` receipt on receipt.name = item.parent
		where receipt.docstatus = 1 and receipt.is_return = 0 and receipt.status != 'Closed'
			and receipt.per_billed < 100 and receipt.company = %(company)s and receipt.supplier = %(supplier)s
			and receipt.currency = %(currency)s and item.item_code = %(item_code)s
		order by receipt.posting_date, receipt.posting_time, receipt.name, item.idx
		""",
		filters,
		as_dict=True,
	)
	if not rows:
		return []
	names = [row.name for row in rows]
	billed = dict(
		frappe.db.sql(
			"""
			select pr_detail, sum(qty) from `tabPurchase Invoice Item`
			where pr_detail in %(names)s and docstatus < 2
			group by pr_detail
			""",
			{"names": names},
		)
	)
	returned = dict(
		frappe.db.sql(
			"""
			select item.purchase_receipt_item, sum(abs(item.qty))
			from `tabPurchase Receipt Item` item
			inner join `tabPurchase Receipt` receipt on receipt.name = item.parent
			where receipt.docstatus = 1 and receipt.is_return = 1 and item.purchase_receipt_item in %(names)s
			group by item.purchase_receipt_item
			""",
			{"names": names},
		)
	)
	for row in rows:
		row.pending = flt(row.qty) - flt(billed.get(row.name)) - flt(returned.get(row.name))
	return [row for row in rows if row.pending > 0]


def get_order_rows(filters: dict) -> list:
	"""
	The submitted Purchase Orders' rows of the Item still to bill, each with its quantity still to bill:
	ordered, less what Purchase Invoices (drafts too) bill
	"""
	rows = frappe.db.sql(
		"""
		select item.name, item.parent, item.idx, item.qty, purchase_order.transaction_date
		from `tabPurchase Order Item` item
		inner join `tabPurchase Order` purchase_order on purchase_order.name = item.parent
		where purchase_order.docstatus = 1 and purchase_order.status not in ('Closed', 'On Hold', 'Completed')
			and purchase_order.per_billed < 100 and purchase_order.company = %(company)s
			and purchase_order.supplier = %(supplier)s and purchase_order.currency = %(currency)s
			and item.item_code = %(item_code)s and item.uom = %(uom)s
		""",
		filters,
		as_dict=True,
	)
	if not rows:
		return []
	billed = dict(
		frappe.db.sql(
			"""
			select po_detail, sum(qty) from `tabPurchase Invoice Item`
			where po_detail in %(names)s and docstatus < 2
			group by po_detail
			""",
			{"names": [row.name for row in rows]},
		)
	)
	for row in rows:
		row.pending = flt(row.qty) - flt(billed.get(row.name))
	return [row for row in rows if row.pending > 0]


def get_net_amount(line) -> float:
	if line.net_amount is not None and (line.net_amount or not line.gross_amount):
		return flt(line.net_amount)
	if line.gross_amount and line.vat_amount is not None:
		return flt(line.gross_amount) - flt(line.vat_amount)
	raise DraftError(_("Line {0} gives no net value").format(line.line_no or line.idx))


def find_item(supplier: str, line) -> str | None:
	"""
	The one enabled Item the seller's code (for this Supplier) or the GTIN names, else None
	"""
	if line.seller_code:
		items = get_enabled_items(
			frappe.get_all(
				"Item Supplier",
				filters={"parenttype": "Item", "supplier": supplier, "supplier_part_no": line.seller_code},
				pluck="parent",
			)
		)
		if len(items) == 1:
			return items.pop()
	if line.gtin:
		items = get_enabled_items(
			frappe.get_all(
				"Item Barcode", filters={"parenttype": "Item", "barcode": line.gtin}, pluck="parent"
			)
		)
		if len(items) == 1:
			return items.pop()
	return None


def get_enabled_items(names: list[str]) -> set[str]:
	if not names:
		return set()
	return set(
		frappe.get_all("Item", filters={"name": ("in", list(set(names))), "disabled": 0}, pluck="name")
	)


def normalise_bill_no(value) -> str:
	"""
	An invoice number without case, spaces or separators, its runs of letters and of digits kept apart:
	"FV/12/2026", "fv 12-2026" and "FV12/2026" are one number, "FV/1/22026" another
	"""
	return "/".join(re.findall(r"[^\W\d_]+|\d+", cstr(value).casefold()))


def find_purchase_invoice(doc, supplier: str) -> str | None:
	"""
	The Supplier's Purchase Invoice that isn't cancelled and has the invoice's number as its bill_no, case,
	spaces and separators aside: made by hand, before the KSeF invoice was pulled
	"""
	number = normalise_bill_no(doc.invoice_number)
	if not number:
		return None
	filters = {
		"company": doc.company,
		"supplier": supplier,
		"docstatus": ("<", 2),
		"bill_no": ("is", "set"),
	}
	# Only those that have the number's longest run of digits are read
	if digits := max(re.findall(r"\d+", number), key=len, default=None):
		filters["bill_no"] = ("like", f"%{digits}%")
	found = [
		invoice
		for invoice in frappe.get_all(
			"Purchase Invoice", filters=filters, fields=["name", "bill_no", "ksef_number"], order_by="name"
		)
		if normalise_bill_no(invoice.bill_no) == number
	]
	if len(found) > 1:
		raise DraftError(
			_("The Purchase Invoices {0} all have the bill number {1}").format(
				", ".join(invoice.name for invoice in found), doc.invoice_number
			)
		)
	if not found:
		return None
	if found[0].ksef_number:
		# Another KSeF invoice's: the seller sent two of one number
		raise DraftError(
			_("The Purchase Invoice {0} has the bill number {1}, and books the KSeF invoice {2}").format(
				found[0].name, found[0].bill_no, found[0].ksef_number
			)
		)
	return found[0].name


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
	doc.db_set({"purchase_invoice": name, "status": LINKED, "status_reason": None})


def check_totals(doc, purchase_invoice, left_out_net: float = 0) -> list[str]:
	"""
	What is said of a Purchase Invoice whose totals aren't the KSeF invoice's: less the net of the lines left
	out of it (a draft of the lines that match an Item, whose VAT is the invoice's in full)
	"""
	notes = []
	for label, invoice_total, made_total, less in (
		(_("net"), doc.net_total, purchase_invoice.net_total, left_out_net),
		(_("VAT"), doc.vat_total, purchase_invoice.total_taxes_and_charges, 0),
		(_("gross"), doc.grand_total, purchase_invoice.grand_total, left_out_net),
	):
		if invoice_total is None:
			continue
		expected = flt(invoice_total) - flt(less)
		if abs(expected - flt(made_total)) <= TOTAL_TOLERANCE:
			continue
		if less:
			notes.append(
				_(
					"The Purchase Invoice's {0} total is {1}, not the KSeF invoice's {2} less the lines left out, "
					"{3}: check its lines"
				).format(label, flt(made_total, 2), flt(invoice_total, 2), flt(expected, 2))
			)
		else:
			notes.append(
				_("The Purchase Invoice's {0} total is {1}, the KSeF invoice's {2}: check its lines").format(
					label, flt(made_total, 2), flt(invoice_total, 2)
				)
			)
	return notes


def check_currency(doc) -> str | None:
	"""
	An invoice in another currency is for a person: its rate, and its VAT in złoty, are theirs to check
	"""
	company_currency = frappe.get_cached_value("Company", doc.company, "default_currency")
	if doc.currency and doc.currency != company_currency:
		return _("The invoice is in {0}: check the exchange rate and the VAT in {1}").format(
			doc.currency, company_currency
		)
	return None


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
	try:
		on_white_list = is_account_on_white_list(normalise_nip(doc.seller_nip), account, today())
	except IntegrationsOff:
		# A site that calls no outside service (integrations_live): the invoice is tried again once it does
		notes.append(
			_("{0} isn't checked on the VAT white list: integrations are off on this site").format(
				doc.bank_account
			)
		)
		return "\n".join(notes)
	if on_white_list is False:
		notes.append(
			_("{0} isn't on the VAT white list for the NIP {1}").format(doc.bank_account, doc.seller_nip)
		)
	elif on_white_list is None:
		notes.append(_("The VAT white list couldn't be asked about {0}").format(doc.bank_account))
	return "\n".join(notes) or None


def find_suppliers_by_nip(nip) -> list[str]:
	"""
	The enabled Suppliers whose tax ID is this NIP (with or without PL, spaces, dashes)
	"""
	nip = normalise_nip(nip)
	if not nip:
		return []
	return get_suppliers_by_nip().get(nip, [])


def get_suppliers_by_nip() -> dict[str, list[str]]:
	suppliers = defaultdict(list)
	for supplier in frappe.get_all(
		"Supplier",
		filters={"tax_id": ("is", "set"), "disabled": 0},
		fields=["name", "tax_id"],
		order_by="name",
	):
		suppliers[normalise_nip(supplier.tax_id)].append(supplier.name)
	return suppliers


def describe_no_supplier(seller_nip, suppliers: list[str]) -> str:
	if suppliers:
		return _(
			"The Suppliers {0} all have the NIP {1}: disable or correct all but one to make its Purchase Invoices"
		).format(", ".join(suppliers), seller_nip)
	return _(
		"No Supplier has the NIP {0}: create one with it as its Tax ID to make its Purchase Invoices"
	).format(seller_nip)


def pick_up_seller(seller_nip: str) -> None:
	"""
	Make the Purchase Invoices of a seller's invoices that wait for a Supplier (No Supplier), now that a
	Supplier may have its NIP. As the pull does, as the system: whoever saved the Supplier may not make
	Purchase Invoices.
	"""
	if not integrations_live():
		# The VAT white list can't be asked: each would be Not Copied for it. Once a run, quietly
		skipped("Picking up a seller's KSeF invoices")
		return
	# Queued by whoever saved a Supplier, an Item or a bank account, who may not make Purchase Invoices: the
	# job runs as the system, as the pull does, and does only what the pull would
	frappe.set_user("Administrator")  # nosemgrep: frappe-semgrep-rules.rules.security.frappe-setuser
	names = frappe.get_all(
		KSEF_INVOICE,
		filters={"seller_nip": normalise_nip(seller_nip), "status": NO_SUPPLIER},
		pluck="name",
		order_by="permanent_storage_date asc",
	)
	make_each(names)


def pick_up_waiting() -> None:
	"""
	Daily: the invoices waiting for a Supplier (No Supplier) whose NIP one Supplier now has, should a change to
	the Suppliers have missed `supplier_changed` (made in the database, or while the worker was down)
	"""
	if not integrations_live():
		# The VAT white list can't be asked: each would be Not Copied for it. Once a run, quietly
		skipped("Picking up the KSeF invoices waiting for a Supplier")
		return
	suppliers = get_suppliers_by_nip()
	for nip in frappe.get_all(
		KSEF_INVOICE, filters={"status": NO_SUPPLIER}, pluck="seller_nip", distinct=True
	):
		if len(suppliers.get(normalise_nip(nip), [])) == 1:
			pick_up_seller(nip)


def make_waiting(connection: str) -> None:
	"""
	Make the Purchase Invoices of a connection's invoices waiting (New, No Supplier, Not Copied, Partly Copied
	whose draft was deleted), the oldest first: those stored while it made none, before a Supplier had their
	NIP, or that couldn't be submitted
	"""
	make_each(list_to_make(TO_MAKE, ksef_connection=connection))


def try_again(seller_nip: str | None = None) -> None:
	"""
	Try again the invoices not copied, as they couldn't be submitted (Not Copied), and those Partly Copied whose
	draft was deleted, the oldest first: those of one seller, or all. Daily, and queued once what stopped them
	may be fixed. As the system, as the pull.
	"""
	if not integrations_live():
		# The VAT white list can't be asked: each would be Not Copied for it. Once a run, quietly
		skipped("Trying again the KSeF invoices not copied")
		return
	# Queued by whoever saved a Supplier, an Item or a bank account, who may not make Purchase Invoices: the
	# job runs as the system, as the pull does, and does only what the pull would
	frappe.set_user("Administrator")  # nosemgrep: frappe-semgrep-rules.rules.security.frappe-setuser
	filters = {"seller_nip": normalise_nip(seller_nip)} if seller_nip else {}
	make_each(list_to_make((NOT_COPIED,), **filters))


def enqueue_try_again(seller_nip: str | None = None) -> None:
	if not list_to_make((NOT_COPIED,), **({"seller_nip": seller_nip} if seller_nip else {})):
		return
	frappe.enqueue(
		"ksef_bridge.purchase_invoice.try_again",
		queue="long",
		job_id=f"ksef_bridge:try-again:{seller_nip or 'all'}",
		deduplicate=True,
		enqueue_after_commit=True,
		seller_nip=seller_nip,
	)


def make_each(names: list[str]) -> None:
	"""
	Make each KSeF Invoice's Purchase Invoice, where its connection makes them, each committed on its own
	"""
	making = {}
	for name in names:
		try:
			doc = frappe.get_doc(KSEF_INVOICE, name)
			if doc.ksef_connection not in making:
				making[doc.ksef_connection] = frappe.db.get_value(
					CONNECTION, doc.ksef_connection, "draft_purchase_invoices"
				)
			if making[doc.ksef_connection]:
				try_make(doc)
				commit()
		except Exception:
			rollback()
			frappe.log_error(
				title=_("The Purchase Invoice of {0} couldn't be made").format(name),
				reference_doctype=KSEF_INVOICE,
				reference_name=name,
			)


def commit() -> None:
	frappe.db.commit()


def rollback() -> None:
	frappe.db.rollback()


# Supplier events


def supplier_changed(doc, method=None) -> None:
	"""
	A Supplier given a NIP, or enabled or disabled, picks up the invoices of that NIP waiting for one Supplier
	"""
	nip = normalise_nip(doc.tax_id)
	if not nip:
		return
	before = doc.get_doc_before_save()
	if before and normalise_nip(before.tax_id) == nip and cint(before.disabled) == cint(doc.disabled):
		return
	if not frappe.db.exists(KSEF_INVOICE, {"seller_nip": nip, "status": NO_SUPPLIER}):
		return
	frappe.enqueue(
		"ksef_bridge.purchase_invoice.pick_up_seller",
		queue="long",
		job_id=f"ksef_bridge:seller:{nip}",
		deduplicate=True,
		enqueue_after_commit=True,
		seller_nip=nip,
	)


def bank_account_changed(doc, method=None) -> None:
	"""
	A Supplier's bank account saved tries again that Supplier's invoices not copied: the account may be the one
	they ask to be paid to
	"""
	if doc.party_type != "Supplier" or not doc.party:
		return
	if nip := normalise_nip(frappe.db.get_value("Supplier", doc.party, "tax_id")):
		enqueue_try_again(nip)


def item_changed(doc, method=None) -> None:
	"""
	An Item whose supplier codes, barcodes or units changed, or that was enabled or disabled, tries again the
	invoices not copied: a line of theirs may match it now. Any seller's, as a barcode is no one Supplier's. A
	new Item only when it has supplier codes or barcodes: else no line can match it, and an import of many
	would try them all again for each.
	"""
	before = doc.get_doc_before_save()
	if before is None:
		if not any(row.supplier_part_no for row in doc.get("supplier_items") or []) and not any(
			row.barcode for row in doc.get("barcodes") or []
		):
			return
	elif get_item_codes(before) == get_item_codes(doc):
		return
	enqueue_try_again()


def get_item_codes(item) -> tuple:
	"""
	What of an Item finds a line, and its unit
	"""
	return (
		sorted((row.supplier or "", row.supplier_part_no or "") for row in item.get("supplier_items") or []),
		sorted((row.barcode or "", row.uom or "") for row in item.get("barcodes") or []),
		sorted((row.uom or "", flt(row.conversion_factor)) for row in item.get("uoms") or []),
		item.stock_uom or "",
		cint(item.disabled),
	)


def warn_of_a_shared_nip(doc, method=None) -> None:
	"""
	Say when another enabled Supplier has the same NIP: neither gets KSeF's invoices of it then
	"""
	if doc.disabled or not doc.tax_id or not frappe.db.count(CONNECTION):
		return
	others = [name for name in find_suppliers_by_nip(doc.tax_id) if name != doc.name]
	if others:
		frappe.msgprint(
			_(
				"{0} has the same Tax ID: KSeF invoices of the NIP {1} become Purchase Invoices only while one "
				"enabled Supplier has it"
			).format(", ".join(others), normalise_nip(doc.tax_id)),
			indicator="orange",
			alert=True,
		)


# Purchase Invoice events: they read the KSeF Invoice, never write it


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


def warn_of_a_difference_from_ksef(doc, method=None) -> None:
	"""
	Before a Purchase Invoice of a KSeF invoice is submitted, say if its totals aren't the invoice's: staff
	may have changed the copy. Read only: the KSeF Invoice is never changed by its Purchase Invoice.
	"""
	if not doc.get("ksef_number"):
		return
	invoice = frappe.db.get_value(
		KSEF_INVOICE, doc.ksef_number, ["net_total", "vat_total", "grand_total"], as_dict=True
	)
	if not invoice:
		return
	if notes := check_totals(invoice, doc):
		frappe.msgprint("<br>".join(notes), title=_("Not as in KSeF"), indicator="orange")
