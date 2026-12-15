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
- **Made on its own, it is submitted, or not made** (user's decision: drafts are a person's). Made on its own
  (the pull, a Supplier given the NIP, the connection's button), a copy is made only when every line has an
  Item, the net, VAT and gross totals are the invoice's, nothing is said of it (the bank account, a receipt it
  couldn't be linked to, another currency) and ERPNext takes the submit. Otherwise none is made, and the KSeF
  Invoice is Not Copied, with why. It is tried again once the cause may be fixed (an Item's supplier codes or
  barcodes changed, a bank account of the Supplier saved, daily, the connection's button: `try_again`), or a
  person makes it from the KSeF Invoice: a draft, lines without an Item copied without one, for them to finish
  and submit.
- **One registry, the KSeF number:** a Purchase Invoice carries it, and only one that isn't cancelled may. A
  Purchase Invoice made by hand, of the Supplier and with the invoice's number as its `bill_no`, is linked
  instead of copied again.
- **Lines:** each line's Item is found by the seller's code (the Item's Supplier part number for that
  Supplier) or by GTIN (an Item Barcode).
- **Receipts and orders:** each line is linked to the Supplier's Purchase Receipt of its Item still to bill,
  the oldest first, else to its Purchase Order still to bill (those the invoice names by number first), when
  the row's unbilled quantity covers the line's.
- **VAT** is one Actual row per rate on the connection's input VAT account, with the invoice's own amounts,
  so the VAT is the invoice's to the grosz. Lines are its net values.
- **Dates:** `bill_date` is the issue date; the posting date is when KSeF gave the invoice its number (when
  the company received it, which is when its VAT may be deducted); the due date is the invoice's.
- **The seller's bank account** is compared with the Supplier's known ones and with the VAT white list, and
  what doesn't agree is said.

Corrections, advance invoices and their settlements are left for a person (Needs Review) for now.
"""

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, strip_html, today

from ksef_bridge.utils import normalise_nip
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
	An ignored one stays ignored, and one set aside (Storing Failed) is stored in full first.
	"""
	if doc.status in (IGNORED, STORING_FAILED):
		return None
	savepoint = "ksef_make_purchase_invoice"
	frappe.db.savepoint(savepoint)
	try:
		return make_purchase_invoice_of(doc, by_hand)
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


def get_current_purchase_invoice(doc) -> str | None:
	"""
	The copy of a KSeF Invoice that still stands: the one it links to, unless cancelled or deleted
	"""
	if doc.purchase_invoice and frappe.db.get_value(
		"Purchase Invoice", doc.purchase_invoice, "docstatus"
	) in (
		0,
		1,
	):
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

	suppliers = find_suppliers_by_nip(doc.seller_nip)
	if len(suppliers) != 1:
		reason = describe_no_supplier(doc.seller_nip, suppliers)
		if doc.status not in TO_MAKE:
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
	# An Item picked on a line before KSeF Invoices were read-only still counts
	items = {line.name: line.item or find_item(supplier, line) for line in lines}
	if not by_hand and (
		unmatched := [describe_unmatched_line(line, supplier) for line in lines if not items[line.name]]
	):
		raise NotSubmittable(describe_not_made(unmatched))

	purchase_invoice, notes = make_purchase_invoice(doc, connection, supplier, lines, items)
	notes.extend(check_totals(doc, purchase_invoice))
	if currency_note := check_currency(doc):
		notes.append(currency_note)
	bank_account_check = check_bank_account(doc, supplier)
	if bank_account_check:
		notes.append(bank_account_check)

	if by_hand:
		for note in notes:
			purchase_invoice.add_comment("Comment", note)
		reason = (
			"\n".join([_("Copied as a draft, for a person:"), *notes]) if notes else _("Copied as a draft")
		)
	elif notes:
		# Undone with the savepoint: on its own, a copy is submitted or not made
		raise NotSubmittable(describe_not_made(notes))
	else:
		submit_purchase_invoice(purchase_invoice)
		reason = None

	doc.db_set(
		{
			"purchase_invoice": purchase_invoice.name,
			"status": COPIED,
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


def describe_unmatched_line(line, supplier: str) -> str:
	number = line.line_no or line.idx
	if line.seller_code:
		return _(
			"Line {0} matches no Item: give one the Supplier Part Number {1} for {2}, or the line's GTIN"
		).format(number, line.seller_code, supplier)
	if line.gtin:
		return _("Line {0} matches no Item: give one the barcode {1}").format(number, line.gtin)
	return _("Line {0} matches no Item, and the invoice gives no code for it").format(number)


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


def make_purchase_invoice(doc, connection, supplier: str, lines: list, items: dict):
	"""
	A draft Purchase Invoice of the lines, inserted, and what is to be said of it. `items` gives each line's
	Item; a line without one (made by hand) is copied without it, for staff to pick.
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
	return purchase_invoice, notes


def link_receipts_and_orders(doc, purchase_invoice, supplier: str) -> list[str]:
	"""
	Link each line to the Supplier's Purchase Receipt row of its Item still to bill, the oldest first, and so to
	that row's Purchase Order; else to the Supplier's Purchase Order row of the Item still to bill, those of
	the orders the invoice names by number first, then the oldest. Only a row in the line's unit, whose
	quantity still to bill covers the whole line. A line whose Item has receipts to bill, none covering it, is
	said, as billing it without them leaves the receipts and Stock Received But Not Billed open.
	"""
	notes = []
	currency = doc.currency or frappe.get_cached_value("Company", doc.company, "default_currency")
	named_orders = {number.strip() for number in (doc.order_numbers or "").splitlines() if number.strip()}
	# What this invoice's lines take of each row, as two lines may bill the same one
	taken = defaultdict(float)
	for item in purchase_invoice.items:
		if not item.item_code:
			continue
		qty = flt(item.qty)
		filters = {
			"company": doc.company,
			"supplier": supplier,
			"currency": currency,
			"item_code": item.item_code,
			"uom": get_buying_uom(item.item_code),
		}
		receipts = get_receipt_rows(filters)
		if row := next((row for row in receipts if covers(row, taken, qty)), None):
			item.purchase_receipt, item.pr_detail = row.parent, row.name
			taken[row.name] += qty
			if row.purchase_order and row.purchase_order_item:
				item.purchase_order, item.po_detail = row.purchase_order, row.purchase_order_item
				taken[row.purchase_order_item] += qty
			continue
		if receipts:
			notes.append(
				_(
					"Line {0}: the Purchase Receipts of {1} still to bill ({2}) don't cover its quantity {3}: "
					"link them by hand"
				).format(item.idx, item.item_code, ", ".join(sorted({row.parent for row in receipts})), qty)
			)
			continue
		orders = sorted(
			get_order_rows(filters),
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


def get_buying_uom(item_code: str) -> str:
	"""
	The unit ERPNext gives the item on a Purchase Invoice
	"""
	purchase_uom, stock_uom = frappe.get_cached_value("Item", item_code, ["purchase_uom", "stock_uom"])
	return purchase_uom or stock_uom


def get_receipt_rows(filters: dict) -> list:
	"""
	The submitted Purchase Receipts' rows of the Item still to bill, the oldest first, each with its quantity
	still to bill: received, less what was returned and what Purchase Invoices (drafts too) bill
	"""
	rows = frappe.db.sql(
		"""
		select item.name, item.parent, item.qty, item.purchase_order, item.purchase_order_item
		from `tabPurchase Receipt Item` item
		inner join `tabPurchase Receipt` receipt on receipt.name = item.parent
		where receipt.docstatus = 1 and receipt.is_return = 0 and receipt.status != 'Closed'
			and receipt.per_billed < 100 and receipt.company = %(company)s and receipt.supplier = %(supplier)s
			and receipt.currency = %(currency)s and item.item_code = %(item_code)s and item.uom = %(uom)s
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
	doc.db_set({"purchase_invoice": name, "status": LINKED, "status_reason": None})


def check_totals(doc, purchase_invoice) -> list[str]:
	notes = []
	for label, invoice_total, made_total in (
		(_("net"), doc.net_total, purchase_invoice.net_total),
		(_("VAT"), doc.vat_total, purchase_invoice.total_taxes_and_charges),
		(_("gross"), doc.grand_total, purchase_invoice.grand_total),
	):
		if invoice_total is not None and abs(flt(invoice_total) - flt(made_total)) > TOTAL_TOLERANCE:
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
	on_white_list = is_account_on_white_list(normalise_nip(doc.seller_nip), account, today())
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
	suppliers = get_suppliers_by_nip()
	for nip in frappe.get_all(
		KSEF_INVOICE, filters={"status": NO_SUPPLIER}, pluck="seller_nip", distinct=True
	):
		if len(suppliers.get(normalise_nip(nip), [])) == 1:
			pick_up_seller(nip)


def make_waiting(connection: str) -> None:
	"""
	Make the Purchase Invoices of a connection's invoices waiting (New, No Supplier, Not Copied), the oldest
	first: those stored while it made none, before a Supplier had their NIP, or that couldn't be submitted
	"""
	names = frappe.get_all(
		KSEF_INVOICE,
		filters={"ksef_connection": connection, "status": ("in", TO_MAKE)},
		pluck="name",
		order_by="permanent_storage_date asc",
	)
	make_each(names)


def try_again(seller_nip: str | None = None) -> None:
	"""
	Try again the invoices not copied, as they couldn't be submitted (Not Copied), the oldest first: those of
	one seller, or all. Daily, and queued once what stopped them may be fixed. As the system, as the pull.
	"""
	# Queued by whoever saved a Supplier, an Item or a bank account, who may not make Purchase Invoices: the
	# job runs as the system, as the pull does, and does only what the pull would
	frappe.set_user("Administrator")  # nosemgrep: frappe-semgrep-rules.rules.security.frappe-setuser
	filters = {"status": NOT_COPIED}
	if seller_nip:
		filters["seller_nip"] = normalise_nip(seller_nip)
	make_each(
		frappe.get_all(KSEF_INVOICE, filters=filters, pluck="name", order_by="permanent_storage_date asc")
	)


def enqueue_try_again(seller_nip: str | None = None) -> None:
	filters = {"status": NOT_COPIED}
	if seller_nip:
		filters["seller_nip"] = seller_nip
	if not frappe.db.exists(KSEF_INVOICE, filters):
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
	An Item whose supplier codes or barcodes changed tries again the invoices not copied: a line of theirs may
	match it now. Any seller's, as a barcode is no one Supplier's.
	"""
	before = doc.get_doc_before_save()
	if before and get_item_codes(before) == get_item_codes(doc):
		return
	enqueue_try_again()


def get_item_codes(item) -> tuple:
	return (
		sorted((row.supplier or "", row.supplier_part_no or "") for row in item.get("supplier_items") or []),
		sorted(row.barcode or "" for row in item.get("barcodes") or []),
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
