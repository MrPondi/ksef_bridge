"""
Phase 2: KSeF Invoices copied into Purchase Invoices, one way. The KSeF Invoice is the record of what KSeF holds
and stays as it is; the Purchase Invoice is a copy of it, which staff may change, cancel or delete, touching
nothing of the KSeF Invoice but its status: Copied once the copy is submitted, Needs Review once it is
cancelled (`copy_submitted`, `copy_cancelled`). Each links to the other: the Purchase Invoice by its
`ksef_number`, the KSeF Invoice by its `purchase_invoice`, the copy last made of it (written when it is made,
re-checked or submitted). Staff make it again from the KSeF Invoice once its copy is cancelled or deleted.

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
  invoice's VAT in full: Partly Copied, the lines left out said on both documents. Only when all else is as
  for a submitted copy (the totals, less the lines left out, the bank account, the receipts, the currency);
  when no line matches, none is made (Not Copied). The draft is the copy: nothing makes another while it
  stands, and once deleted the app may copy the invoice again.
- **Re-check** (the owner's workflow): staff fix in ERPNext's data what kept the lines out, and re-check the
  draft (`recheck_draft`): updated in place, submitted as it is when staff completed it, else its lines copied
  again with the data as it is now, submitted once every line matches, else saved with why.
- **One registry, the KSeF number:** a Purchase Invoice carries it, and only one that isn't cancelled may. One
  that carries it, a draft included, is the copy: no other is made. A Purchase Invoice staff made by hand, of
  the Supplier and with the invoice's number as its `bill_no` (case, spaces and separators aside), keeps any
  copy from being made, lest the invoice be booked twice, and isn't linked on its own (the owner's rule: the
  app links a KSeF Invoice only to a copy it made): the KSeF Invoice is Needs Review, naming it, and a person
  links it (`link_by_hand`), told what differs from KSeF, or ignores it.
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
  the company received it, which is when its VAT may be deducted); the due date is the invoice's. One due
  before its issue date, which a Purchase Invoice can't be, is for a person (Needs Review): made by hand, due
  on its issue date, said, for them to correct; Re-check doesn't submit it while it is still due on its
  issue date (`check_due_date_set`).
- **The seller's bank account** is compared with the Supplier's known ones and with the VAT white list, and
  what doesn't agree is said.

Only a PROD connection's invoices are copied, but on a site in developer mode (the owner's rule): DEMO's have no
legal effect, and are pulled and stored only.

Corrections, advance invoices and their settlements, and invoices priced gross (lines with a gross value and
no net value), are left for a person (Needs Review) for now.
"""

import re
from collections import defaultdict
from dataclasses import dataclass
from dataclasses import field as default

import frappe
from frappe import _
from frappe.model.meta import get_field_precision
from frappe.utils import cint, cstr, flt, getdate, strip_html, today

from ksef_bridge.units import UnitNotFound, find_unit, get_item_units
from ksef_bridge.utils import (
	TRANSIENT_ERRORS,
	IntegrationsOff,
	developer_mode,
	integrations_live,
	normalise_nip,
	skipped,
)
from ksef_bridge.white_list import is_account_on_white_list, normalise_account

KSEF_INVOICE = "KSeF Invoice"
CONNECTION = "KSeF Connection"
# The KSeF environment whose invoices have legal effect: the only one whose invoices go into the books, but on a
# site in developer mode
PROD = "PROD"
DRAFTABLE_TYPES = ("VAT", "UPR")
# A difference between the Purchase Invoice's totals and the invoice's that is worth a word
TOTAL_TOLERANCE = 0.005

NEW = "New"
NO_SUPPLIER = "No Supplier"
COPIED = "Copied"
LINKED = "Linked"
NOT_COPIED = "Not Copied"
# Made on its own as a draft of the lines that match an Item, for staff to fix the others' cause and re-check
PARTLY_COPIED = "Partly Copied"
NEEDS_REVIEW = "Needs Review"
IGNORED = "Ignored"
STORING_FAILED = "Storing Failed"
# Stored clean and not yet copied: what the app copies on its own
WAITING = (NEW, NO_SUPPLIER)
# And those it couldn't submit, tried again
TO_MAKE = (*WAITING, NOT_COPIED)
# Those whose draft copy may be re-checked: the app's partial draft, or one made by hand from the KSeF Invoice
RECHECKED = (PARTLY_COPIED, COPIED)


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


def may_make_purchase_invoices(environment: str | None) -> bool:
	"""
	Whether a connection of this KSeF environment makes Purchase Invoices (the owner's rule): PROD always, any
	other only on a site in developer mode. DEMO's invoices have no legal effect, and anyone (a real supplier
	trying its own integration) may send one to the company's real NIP: they are pulled and stored, but never
	copied into a production site's books.
	"""
	return environment == PROD or developer_mode()


def describe_not_prod(environment: str | None) -> str:
	return _(
		"A KSeF Connection on {0} makes no Purchase Invoices, as the site isn't in developer mode: only PROD's "
		"invoices have legal effect and go into the books. {0}'s are pulled and stored all the same."
	).format(environment or _("no environment"))


def try_make(doc, by_hand: bool = False) -> str | None:
	"""
	Copy a KSeF Invoice into its Purchase Invoice (or link the one made by hand): submitted when made on its
	own, a draft when `by_hand`. One whose seller is no one Supplier is No Supplier; one that couldn't be
	submitted, made on its own, is Not Copied; one that can't be copied is Needs Review; each with the reason.
	An ignored one stays ignored, and one set aside (Storing Failed) is stored in full first. One of a connection
	that isn't on PROD is copied only on a site in developer mode (by hand, refused). Made on its own,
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
	environment = frappe.db.get_value(CONNECTION, doc.ksef_connection, "environment")
	if not may_make_purchase_invoices(environment):
		# Stored, never copied into the books: DEMO's invoices on a production site
		if by_hand:
			frappe.throw(describe_not_prod(environment))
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
	The name of the Purchase Invoice of a KSeF Invoice: the copy it has, one that carries its KSeF number (an
	amendment of its copy) and linked, or a new copy: submitted, made on its own, or a draft, `by_hand`. None
	when the seller is no one Supplier. DraftError when it can't be made, or, on its own, submitted, or when
	the Supplier has a Purchase Invoice of its number made by hand, which a person links.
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

	# Booked by hand already, maybe: nothing is made, lest it be booked twice, and nothing linked (a person's)
	check_booked_by_hand(doc, supplier)

	connection = frappe.get_doc(CONNECTION, doc.ksef_connection)
	check_copyable(doc, connection)
	if is_due_before_issue(doc) and not by_hand:
		# Not adjusted on its own (the owner's decision): for a person, who makes it by hand and corrects it
		raise DraftError(describe_due_before_issue(doc))
	matched = match_lines(doc, supplier, by_hand)
	if not matched.lines:
		raise NotSubmittable(describe_not_made(matched.problems))
	notes, left_out = matched.notes, matched.left_out
	left_out_note = describe_left_out(left_out, supplier, matched.unit_notes) if left_out else None

	# Asked before the Purchase Invoice is inserted, so that no lock its insert takes is held while the VAT
	# white list answers
	bank_account_check = check_bank_account(doc, supplier)
	currency_note = check_currency(doc)

	purchase_invoice, made_notes = make_purchase_invoice(
		doc, connection, supplier, matched, remarks=left_out_note
	)
	notes.extend(made_notes)
	notes.extend(check_totals(doc, purchase_invoice, matched.left_out_net))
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
		raise NotSubmittable(describe_not_made(matched.problems + notes))
	elif left_out:
		# The copy, a draft: staff fix what kept the lines out and re-check it, or add them and submit it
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


def check_copyable(doc, connection) -> None:
	"""
	DraftError when a KSeF Invoice's kind isn't copied, or its connection can't book its VAT
	"""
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
	if gross := [line for line in doc.items if is_priced_gross(line)]:
		raise DraftError(describe_priced_gross(gross))
	if not connection.input_vat_account:
		raise DraftError(_("The KSeF Connection has no input VAT account"))


def is_priced_gross(line) -> bool:
	"""
	Whether a line is priced gross (the gross method, art. 106e ust. 7-8): its gross value (P_11A), and no net
	value (P_11). Told by the amounts, not by None: read from the database, a value the XML hasn't is 0
	"""
	return bool(flt(line.gross_amount)) and not flt(line.net_amount)


def describe_priced_gross(lines: list) -> str:
	"""
	Why an invoice priced gross isn't copied: a Purchase Invoice's rates are net, and its lines give none
	"""
	numbers = ", ".join(str(line.line_no or line.idx) for line in lines)
	which = (
		_("lines {0} give their gross value").format(numbers)
		if len(lines) > 1
		else _("line {0} gives its gross value").format(numbers)
	)
	return _(
		"The invoice is priced gross ({0}, P_11A, and no net value, P_11), and invoices priced gross aren't copied "
		"for now, as a Purchase Invoice's rates are net: make the Purchase Invoice by hand, from the invoice's "
		"net and VAT by rate, with its number as the Supplier Invoice No, and link it here (Link Purchase Invoice)"
	).format(which)


@dataclass
class Matched:
	"""
	An invoice's lines matched to Items: those to copy (`lines`), each one's Item (`items`, by line) and unit
	(`units`), why a unit wasn't found for certain (`unit_notes`), and, made on its own, the lines left out
	with why (`problems`); `notes` are what is said of the lines copied (by hand: their unit prices)
	"""

	lines: list
	items: dict
	units: dict
	unit_notes: dict
	left_out: list = default(default_factory=list)
	problems: list = default(default_factory=list)
	notes: list = default(default_factory=list)

	@property
	def left_out_net(self) -> float:
		return sum(get_net_amount(line) for line in self.left_out)


def match_lines(doc, supplier: str, by_hand: bool = False) -> Matched:
	"""
	Match a KSeF Invoice's lines to the Supplier's Items and their units, with ERPNext's data as it is now:
	the first copy and a Re-check of its draft alike. Made on its own, the lines without an Item, or whose unit
	isn't found for certain, are left out (`lines` is empty when none matches); made by hand, they are copied,
	for staff to fix. DraftError when there is nothing to copy, or, on its own, a unit price the Purchase
	Invoice can't hold.
	"""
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
	matched = Matched(lines, items, units, unit_notes, notes=notes)
	# Made on its own, the lines without an Item, or whose unit isn't found for certain, are left out of a draft
	# of the others (the owner's decision); made by hand, they are copied, for staff to fix
	if not by_hand:
		matched.left_out = [line for line in lines if not items[line.name] or line.name in unit_notes]
		matched.problems = [describe_unmatched_line(line, supplier, unit_notes) for line in matched.left_out]
		left_out_names = {line.name for line in matched.left_out}
		matched.lines = [line for line in lines if line.name not in left_out_names]
	return matched


# Re-check: a draft copy brought up to date in place, once staff have fixed what kept it a draft


def recheck_draft(doc) -> dict:
	"""
	Re-check the draft copy of a KSeF Invoice (Partly Copied, or made here by hand) in place: its name,
	header, comments and attachments kept (the owner's workflow: staff fix in ERPNext's data what kept its
	lines out, then re-check it). The KSeF Invoice and the draft are locked.

	- A draft staff completed is submitted as it is, when it matches the KSeF Invoice line by line
	  (`compare_with_ksef`: each line a row of its Item, in its unit, of its net, and none of what keeps the
	  first copy from being submitted still standing) and nothing else is said of it.
	- Any other has its lines and VAT copied again from the KSeF Invoice, with ERPNext's Items, Supplier Part
	  Numbers and units as they are now, in place of its own (hand edits to its lines included): submitted
	  when every line matches and nothing is said of it, else saved, Partly Copied, with why (the KSeF
	  Invoice's reason, the draft's remarks and a comment).
	- Whatever fails, the draft is left as it was, and only the KSeF Invoice's reason says why.

	Matching is local: the VAT white list is asked again only when something was said of the bank account when
	the draft was made (integrations off, it says so, and the draft isn't submitted), and before anything is
	locked, so no lock is held while it answers. The status is written here, past the KSeF Invoice's
	permissions: whoever may submit the draft may re-check it.
	"""
	# Asked before the locks, as the first copy asks before its insert: the seller's account and NIP are
	# KSeF's, and don't change; the Supplier is the draft's, read again once locked
	asked = ask_bank_account_again(doc)
	now = frappe.db.get_value(
		KSEF_INVOICE,
		doc.name,
		["status", "status_reason", "purchase_invoice", "bank_account_check"],
		as_dict=True,
		for_update=True,
	)
	doc.update(now)
	# The registry is the KSeF number: the draft that carries it is the copy (an amendment's included)
	draft_name = frappe.db.get_value(
		"Purchase Invoice", {"ksef_number": doc.name, "docstatus": 0}, "name", for_update=True
	)
	if not draft_name:
		frappe.throw(_("{0} has no draft Purchase Invoice to re-check").format(doc.name))
	if doc.status not in RECHECKED:
		frappe.throw(
			_(
				"{0} is {1}: only a draft the app copied (Partly Copied, or made by hand from the KSeF Invoice) is "
				"re-checked. Finish {2} by hand."
			).format(doc.name, _(doc.status), draft_name)
		)
	draft = frappe.get_doc("Purchase Invoice", draft_name)
	draft.check_permission("submit")
	connection = frappe.get_doc(CONNECTION, doc.ksef_connection)
	if not may_make_purchase_invoices(connection.environment):
		frappe.throw(describe_not_prod(connection.environment))
	try:
		check_copyable(doc, connection)
		matched = match_lines(doc, draft.supplier)
	except DraftError as error:
		frappe.throw(
			_("{0} isn't re-checked: finish {1} by hand. {2}").format(
				doc.name, draft_name, strip_html(str(error))
			)
		)

	savepoint = "ksef_recheck"
	frappe.db.savepoint(savepoint)
	try:
		if doc.bank_account_check and asked.get("supplier") != draft.supplier:
			# Said of since it was read, or the draft's Supplier changed: asked now, rarely, under the locks
			asked = {"supplier": draft.supplier, "check": check_bank_account(doc, draft.supplier)}
		bank_account_check = asked.get("check") if doc.bank_account_check else None
		status, reason = recheck_lines(doc, connection, draft, matched, bank_account_check)
	except TRANSIENT_ERRORS:
		raise
	except frappe.PermissionError:
		frappe.db.rollback(save_point=savepoint)
		raise
	except Exception as error:
		# The draft as it was, still the copy: only the reason says what the re-check found
		frappe.db.rollback(save_point=savepoint)
		frappe.clear_messages()
		if not isinstance(error, DraftError | frappe.ValidationError):
			frappe.log_error(
				title=_("The draft of {0} couldn't be re-checked").format(doc.name),
				reference_doctype=KSEF_INVOICE,
				reference_name=doc.name,
			)
		reason = "\n".join(
			[
				_("Re-checked, and the draft is left as it was:"),
				strip_html(str(error)) or error.__class__.__name__,
			]
		)
		doc.db_set("status_reason", reason)
		return {"status": doc.status, "reason": reason, "purchase_invoice": draft_name, "docstatus": 0}

	doc.db_set(
		{
			"purchase_invoice": draft.name,
			"status": status,
			"status_reason": reason,
			"bank_account_check": bank_account_check,
		}
	)
	return {
		"status": status,
		"reason": reason,
		"purchase_invoice": draft.name,
		"docstatus": draft.docstatus,
	}


def ask_bank_account_again(doc) -> dict:
	"""
	What is amiss with the account the invoice asks to be paid to, asked again only when something was said of
	it when the draft was made, for the Supplier of the draft as it is now; read without locks
	"""
	if not frappe.db.get_value(KSEF_INVOICE, doc.name, "bank_account_check"):
		return {}
	supplier = frappe.db.get_value("Purchase Invoice", {"ksef_number": doc.name, "docstatus": 0}, "supplier")
	if not supplier:
		return {}
	return {"supplier": supplier, "check": check_bank_account(doc, supplier)}


def recheck_lines(
	doc, connection, draft, matched: Matched, bank_account_check: str | None
) -> tuple[str, str | None]:
	"""
	Submit a draft staff completed, when it matches the KSeF Invoice line by line, or copy its lines again; the
	KSeF Invoice's status and reason then. DraftError, for the caller to roll back, when no line matches now.
	"""
	supplier = draft.supplier
	others = [
		note for note in (check_currency(doc), bank_account_check, check_due_date_set(doc, draft)) if note
	]

	if not compare_with_ksef(doc, connection, draft):
		# Completed by hand, as the KSeF invoice is: submitted as it is, its lines staff's
		if others:
			reason = describe_not_submitted(others)
			draft.add_comment("Comment", reason)
			return doc.status, reason
		if cstr(draft.remarks) == cstr(doc.status_reason):
			draft.remarks = None
		if refused := try_submit(draft):
			reason = describe_not_submitted([refused])
			draft.add_comment("Comment", reason)
			return doc.status, reason
		draft.add_comment("Comment", _("Re-checked: it has every line of the KSeF invoice, and is submitted"))
		return COPIED, None

	if not matched.lines:
		raise DraftError("\n".join([_("No line matches an Item now:"), *matched.problems]))
	left_out = matched.left_out
	notes = set_lines(doc, connection, draft, matched)
	if cstr(draft.remarks) == cstr(doc.status_reason):
		draft.remarks = None
	notes.extend(save_lines(doc, draft, supplier, matched))
	notes.extend(check_totals(doc, draft, matched.left_out_net))
	notes.extend(others)

	if not left_out and not notes:
		if not (refused := try_submit(draft)):
			draft.add_comment(
				"Comment",
				_(
					"Re-checked: every line matches an Item now, so its lines are copied again and it is submitted"
				),
			)
			return COPIED, None
		notes.append(refused)

	if left_out:
		reason = "\n".join([describe_left_out(left_out, supplier, matched.unit_notes), *notes])
	else:
		reason = describe_not_submitted(notes)
	draft.db_set("remarks", reason)
	draft.add_comment("Comment", reason)
	return PARTLY_COPIED, reason


def compare_with_ksef(doc, connection, draft) -> list[str]:
	"""
	Why a draft isn't its KSeF Invoice, line by line, if it isn't (nothing when it is): as many rows as the
	invoice has lines, each line accounted for by a row of its own with an Item (the one the line's code finds,
	if it finds one), its quantity in the line's unit (that Item's for certain, through the Item's conversion
	factor), and its net; a row whose Item has Purchase Receipts still to bill linked to one (the first copy
	says so of it, else); the VAT rows the invoice's, by rate, on the connection's account; and the totals the
	invoice's. A Purchase Invoice's rows carry no VAT rate (its VAT is one row per rate), so the rates are
	compared by the VAT rows. When in doubt, it isn't: then the draft is copied again.
	"""
	lines = [line for line in doc.items if not line.before_correction]
	rows = list(draft.items)
	if len(rows) != len(lines):
		return [_("It has {0} lines, the KSeF invoice {1}").format(len(rows), len(lines))]
	picked = get_enabled_items([line.item for line in lines if line.item])
	unused = list(rows)
	notes = []
	for position, line in enumerate(lines):
		expected = line.item if line.item in picked else find_item(draft.supplier, line)
		reasons = {}
		for row in list(unused):
			reasons[row.name] = describe_row_mismatch(doc, draft, line, row, expected)
			if not reasons[row.name]:
				unused.remove(row)
				break
		else:
			# None is the line: what is wrong with the row in its place, if still unpaired, says why
			same = rows[position] if rows[position] in unused else None
			notes.append(
				reasons[same.name]
				if same
				else _("Line {0}: no row of the draft is it").format(line.line_no or line.idx)
			)
	if notes:
		return notes

	expected_vat = sorted(
		(connection.input_vat_account, flt(tax.tax_amount, 2)) for tax in doc.taxes if flt(tax.tax_amount)
	)
	draft_vat = sorted(
		(tax.account_head, flt(tax.tax_amount, 2))
		for tax in draft.taxes
		if flt(tax.tax_amount) or tax.charge_type != "Actual"
	)
	if draft_vat != expected_vat or any(
		tax.charge_type != "Actual" or tax.add_deduct_tax != "Add" for tax in draft.taxes
	):
		notes.append(_("Its VAT rows aren't the KSeF invoice's, one per rate"))
	return notes + check_totals(doc, draft)


def describe_row_mismatch(doc, draft, line, row, expected: str | None) -> str | None:
	"""
	Why a draft's row isn't a KSeF invoice's line, or None when it is
	"""
	number = line.line_no or line.idx
	if not row.item_code:
		return _("Line {0}: the row has no Item").format(number)
	if expected and row.item_code != expected:
		return _("Line {0}: its code finds {1}, not {2}").format(number, expected, row.item_code)
	try:
		_uom, factor = find_unit(row.item_code, line.unit, line.gtin)
	except UnitNotFound as error:
		return _("Line {0}: {1}").format(number, str(error))
	units = get_item_units(row.item_code)
	if row.uom not in units or abs(flt(units[row.uom]) - flt(row.conversion_factor)) > 1e-9:
		return _("Line {0}: its row's unit, {1}, isn't one of {2}'s at its conversion factor").format(
			number, row.uom, row.item_code
		)
	if abs(flt(row.qty) * flt(row.conversion_factor) - (flt(line.qty) or 1) * flt(factor)) > 1e-6:
		return _("Line {0}: its row's quantity isn't the line's, {1} {2}").format(
			number, f"{flt(line.qty) or 1:g}", cstr(line.unit).strip()
		)
	if abs(flt(row.net_amount or row.amount) - get_net_amount(line)) > TOTAL_TOLERANCE:
		return _("Line {0}: its row's net isn't the line's, {1}").format(
			number, f"{get_net_amount(line):.2f}"
		)
	if not row.pr_detail and get_receipt_rows(
		{
			"company": doc.company,
			"supplier": draft.supplier,
			"currency": doc.currency or frappe.get_cached_value("Company", doc.company, "default_currency"),
			"item_code": row.item_code,
			"this": draft.name,
		}
	):
		return _("Line {0}: {1} has Purchase Receipts still to bill, and its row bills none").format(
			number, row.item_code
		)
	return None


def try_submit(purchase_invoice) -> str | None:
	"""
	Submit a draft re-checked; when ERPNext refuses, it stays a draft as it was saved, and what ERPNext said
	"""
	savepoint = "ksef_recheck_submit"
	frappe.db.savepoint(savepoint)
	try:
		purchase_invoice.submit()
	except frappe.ValidationError as error:
		frappe.db.rollback(save_point=savepoint)
		frappe.clear_messages()
		purchase_invoice.reload()
		return _("ERPNext refused its submit: {0}").format(strip_html(str(error)) or error.__class__.__name__)
	return None


def describe_not_submitted(notes: list[str]) -> str:
	heading = _("Re-checked: every line has its Item, but the draft isn't submitted, as:")
	return "\n".join([heading, *notes])


def describe_not_made(notes: list[str]) -> str:
	heading = _(
		"No Purchase Invoice made, as it couldn't be submitted: fix what follows (it is tried again), or "
		"make it here as a draft and finish it there"
	)
	return "\n".join([heading, *notes])


def is_due_before_issue(doc) -> bool:
	"""
	Whether the invoice is due before it was issued (issued after it was paid, or for a month gone by): a
	Purchase Invoice's due date can't be before its Supplier Invoice Date, the issue date
	"""
	return bool(doc.due_date and doc.issue_date and getdate(doc.due_date) < getdate(doc.issue_date))


def describe_due_before_issue(doc) -> str:
	return _(
		"The invoice's due date, {0}, is before its issue date, {1}, and a Purchase Invoice's due date can't be "
		"before its Supplier Invoice Date: make it here by hand, as a draft, and set its due date there"
	).format(getdate(doc.due_date), getdate(doc.issue_date))


def describe_due_date_set(doc) -> str:
	return _(
		"The invoice's due date, {0}, is before its issue date, {1}, which a Purchase Invoice can't have: its due "
		"date is the issue date, {1}. Correct it if need be."
	).format(getdate(doc.due_date), getdate(doc.issue_date))


def check_due_date_set(doc, draft) -> str | None:
	"""
	What is said of a draft whose due date is still the issue date the app gave it, as the invoice is due before
	it was issued: a date the app chose, never submitted on a re-check. Staff set the due date, or submit it as it
	is.
	"""
	if (
		not is_due_before_issue(doc)
		or not draft.due_date
		or getdate(draft.due_date) != getdate(doc.issue_date)
	):
		return None
	return _(
		"Its due date is still the issue date, {1}, which the app gave it, as the invoice's due date, {0}, is before "
		"its issue date: set its due date, then re-check it, or submit it as it is if the issue date is right"
	).format(getdate(doc.due_date), getdate(doc.issue_date))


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
		"Copied as a draft without the lines that match no Item, or whose unit isn't the Item's: fix what "
		"follows in the Items and Re-check it, or add them to the Purchase Invoice and submit it. Its VAT is the "
		"invoice's in full, theirs included. Left out:"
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


def make_purchase_invoice(doc, connection, supplier: str, matched: Matched, remarks: str | None = None):
	"""
	A draft Purchase Invoice of the matched lines, inserted, and what is to be said of it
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
		rate = doc.exchange_rate or next(
			(line.exchange_rate for line in matched.lines if line.exchange_rate), None
		)
		if rate:
			purchase_invoice.conversion_rate = rate
	notes = []
	if doc.due_date:
		purchase_invoice.due_date = doc.due_date
		if is_due_before_issue(doc):
			# ERPNext refuses a due date before the Supplier Invoice Date: made by hand, a draft of the issue date's,
			# for the person to correct
			purchase_invoice.due_date = doc.issue_date
			notes.append(describe_due_date_set(doc))

	notes.extend(set_lines(doc, connection, purchase_invoice, matched))
	notes.extend(save_lines(doc, purchase_invoice, supplier, matched))
	return purchase_invoice, notes


def set_lines(doc, connection, purchase_invoice, matched: Matched) -> list[str]:
	"""
	Give a Purchase Invoice the matched lines and the invoice's VAT, in place of any it has: what the first copy
	and a Re-check share. A line without an Item (made by hand) is copied without it, for staff to pick, and
	one whose unit wasn't found (made by hand) in the Item's default, for staff to check. What is said of them.
	"""
	purchase_invoice.set("items", [])
	purchase_invoice.set("taxes", [])
	items, units = matched.items, matched.units
	notes = []
	for line in matched.lines:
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
	return notes


def save_lines(doc, purchase_invoice, supplier: str, matched: Matched) -> list[str]:
	"""
	Link a Purchase Invoice's lines to their receipts and orders and save it (insert a new one), without them
	when ERPNext refuses them; what is said of it
	"""
	notes = link_receipts_and_orders(doc, purchase_invoice, supplier)
	linked = any(item.purchase_receipt or item.purchase_order for item in purchase_invoice.items)
	save = purchase_invoice.insert if purchase_invoice.is_new() else purchase_invoice.save
	savepoint = "ksef_link_receipts"
	frappe.db.savepoint(savepoint)
	try:
		save()
	except frappe.ValidationError as error:
		if not linked:
			raise
		# Made without its receipts and orders, for a person to link them
		frappe.db.rollback(save_point=savepoint)
		frappe.clear_messages()
		for item in purchase_invoice.items:
			item.purchase_receipt = item.pr_detail = item.purchase_order = item.po_detail = None
		save()
		notes.append(_("Its receipts and orders couldn't be linked: {0}").format(strip_html(str(error))))
	for line, row in zip(matched.lines, purchase_invoice.items, strict=True):
		if line.name in matched.unit_notes:
			notes.append(
				_("{0}. Copied in {1}: check its unit and quantity").format(
					describe_unit_note(line, matched.unit_notes), row.uom
				)
			)
	return notes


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
	# A draft re-checked bills nothing yet of what its lines are given again: its own rows aren't counted
	this = "" if purchase_invoice.is_new() else purchase_invoice.name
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
			"this": this,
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
	too, but `this`, the one being made) bill, which ERPNext keeps in the row's unit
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
			where pr_detail in %(names)s and docstatus < 2 and parent != %(this)s
			group by pr_detail
			""",
			{"names": names, "this": filters.get("this") or ""},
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
	ordered, less what Purchase Invoices (drafts too, but `this`, the one being made) bill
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
			where po_detail in %(names)s and docstatus < 2 and parent != %(this)s
			group by po_detail
			""",
			{"names": [row.name for row in rows], "this": filters.get("this") or ""},
		)
	)
	for row in rows:
		row.pending = flt(row.qty) - flt(billed.get(row.name))
	return [row for row in rows if row.pending > 0]


def get_net_amount(line) -> float:
	"""
	A line's net value (P_11). A line priced gross gives none: `check_copyable` keeps its invoice from being
	copied, and it is refused here all the same
	"""
	if is_priced_gross(line):
		raise DraftError(describe_priced_gross([line]))
	return flt(line.net_amount)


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
	An invoice number without case, spaces, separators or leading zeros, its runs of letters and of digits kept
	apart: "FV/12/2026", "fv 12-2026", "FV12/2026" and "FV/012/2026" are one number, "FV/1/22026" and
	"FV/120/2026" others. Loose on purpose: a number written another way by hand is found, which only ever makes
	nothing (Needs Review), never a second booking.
	"""
	return "/".join(
		run.lstrip("0") or "0" if run.isdigit() else run
		for run in re.findall(r"[^\W\d_]+|\d+", cstr(value).casefold())
	)


def find_purchase_invoices_by_number(doc, supplier: str) -> list:
	"""
	The Supplier's Purchase Invoices that aren't cancelled and have the invoice's number as their bill_no, case,
	spaces and separators aside: made by hand, before the KSeF invoice was pulled, or another KSeF invoice's.
	Returns (debit notes) aren't: ERPNext gives one its invoice's bill_no, and it is that invoice's, not one of its
	own.
	"""
	number = normalise_bill_no(doc.invoice_number)
	if not number:
		return []
	filters = {
		"company": doc.company,
		"supplier": supplier,
		"docstatus": ("<", 2),
		"is_return": 0,
		"bill_no": ("is", "set"),
	}
	# Only those that have the number's longest run of digits are read: without its leading zeros, it is in
	# every bill_no written with them
	if digits := max(re.findall(r"\d+", number), key=len, default=None):
		filters["bill_no"] = ("like", f"%{digits}%")
	return [
		invoice
		for invoice in frappe.get_all(
			"Purchase Invoice", filters=filters, fields=["name", "bill_no", "ksef_number"], order_by="name"
		)
		if normalise_bill_no(invoice.bill_no) == number
	]


def check_booked_by_hand(doc, supplier: str) -> None:
	"""
	DraftError when the Supplier has a Purchase Invoice of the invoice's number that isn't cancelled: one staff
	made by hand may be this invoice, booked already, so no copy is made (it would be booked twice), and it isn't
	linked on its own (the owner's rule: the app links a KSeF Invoice only to a copy it made). A person links it
	from the KSeF Invoice (`link_by_hand`), or ignores this one. A plain read, in the transaction's snapshot: one a
	person saves while the copy is being made isn't seen (CLAUDE.md, Gotchas).
	"""
	found = find_purchase_invoices_by_number(doc, supplier)
	if len(found) > 1:
		raise DraftError(
			_(
				"The Purchase Invoices {0} all have the bill number {1}: none is made, lest the invoice be booked "
				"twice. Link the one that is this invoice here (Link Purchase Invoice), or ignore this one."
			).format(", ".join(invoice.name for invoice in found), doc.invoice_number)
		)
	if not found:
		return
	if found[0].ksef_number:
		# Another KSeF invoice's: the seller sent two of one number
		raise DraftError(
			_("The Purchase Invoice {0} has the bill number {1}, and books the KSeF invoice {2}").format(
				found[0].name, found[0].bill_no, found[0].ksef_number
			)
		)
	raise DraftError(describe_booked_by_hand(found[0].name, supplier, found[0].bill_no))


def describe_booked_by_hand(name: str, supplier: str, bill_no: str) -> str:
	return _(
		"The Purchase Invoice {0} of {1}, made by hand, has the bill number {2}: it may be this invoice, booked "
		"already, so none is made, lest it be booked twice. If it is, link it here (Link Purchase Invoice), which "
		"says how it differs from KSeF; if it isn't, correct its bill number and make this one, or ignore this one."
	).format(name, supplier, bill_no)


def get_purchase_invoice_to_link(doc) -> str | None:
	"""
	The one Purchase Invoice made by hand that keeps a KSeF Invoice from being copied, if there is one: the
	Supplier's of its number, carrying no KSeF number; what Link Purchase Invoice offers first
	"""
	suppliers = find_suppliers_by_nip(doc.seller_nip)
	if len(suppliers) != 1:
		return None
	found = [
		invoice.name
		for invoice in find_purchase_invoices_by_number(doc, suppliers[0])
		if not invoice.ksef_number
	]
	return found[0] if len(found) == 1 else None


def link_purchase_invoice(doc, name: str) -> None:
	"""
	Link a KSeF Invoice to a Purchase Invoice that carries its KSeF number but isn't the copy it links to: an
	amendment of its copy (Frappe copies the KSeF number when amending)
	"""
	doc.db_set({"purchase_invoice": name, "status": LINKED, "status_reason": None})


def link_by_hand(doc, name: str) -> dict:
	"""
	Link a KSeF Invoice to a Purchase Invoice a person made by hand, by their hand (the owner's rule: the app
	links one only to a copy it made): the Purchase Invoice is given the KSeF number, and is otherwise left as it
	is. What differs from KSeF (the totals, the Supplier, the bill number, the currency) and what is amiss with
	the bank account are the KSeF Invoice's reason and a comment on the Purchase Invoice. Refused while the KSeF
	Invoice has a copy, and for a Purchase Invoice cancelled, a return, of another company, or of another KSeF
	number.
	"""
	purchase_invoice = frappe.get_doc("Purchase Invoice", name)
	purchase_invoice.check_permission("read")
	# Of this one: a rule such as "if owner" or a User Permission is the document's, not the doctype's
	purchase_invoice.check_permission("write")
	environment = frappe.db.get_value(CONNECTION, doc.ksef_connection, "environment")
	if not may_make_purchase_invoices(environment):
		frappe.throw(describe_not_prod(environment))
	# Asked before the locks, as a copy asks before its insert
	bank_account_check = check_bank_account(doc, purchase_invoice.supplier)

	now = frappe.db.get_value(
		KSEF_INVOICE,
		doc.name,
		["status", "status_reason", "purchase_invoice", "bank_account_check"],
		as_dict=True,
		for_update=True,
	)
	doc.update(now)
	if doc.status in (IGNORED, STORING_FAILED):
		frappe.throw(_("{0} is {1}: it isn't linked").format(doc.name, _(doc.status)))
	if current := get_current_purchase_invoice(doc):
		frappe.throw(
			_("{0} has the Purchase Invoice {1}: cancel or delete it first").format(doc.name, current)
		)
	linked = frappe.db.get_value(
		"Purchase Invoice",
		name,
		["docstatus", "company", "ksef_number", "is_return"],
		as_dict=True,
		for_update=True,
	)
	if linked.docstatus == 2:
		frappe.throw(_("The Purchase Invoice {0} is cancelled").format(name))
	if linked.is_return:
		frappe.throw(
			_("The Purchase Invoice {0} is a return (a debit note): link the invoice it returns").format(name)
		)
	if linked.company != doc.company:
		frappe.throw(_("The Purchase Invoice {0} isn't {1}'s").format(name, doc.company))
	if linked.ksef_number and linked.ksef_number != doc.name:
		frappe.throw(
			_("The Purchase Invoice {0} books the KSeF invoice {1}").format(name, linked.ksef_number)
		)
	if other := frappe.db.get_value(
		"Purchase Invoice",
		{"ksef_number": doc.name, "docstatus": ("<", 2), "name": ("!=", name)},
		for_update=True,
	):
		frappe.throw(_("The Purchase Invoice {0} already has the KSeF number {1}").format(other, doc.name))

	notes = describe_differences(doc, purchase_invoice)
	if bank_account_check:
		notes.append(bank_account_check)
	if notes:
		reason = "\n".join([_("Linked by hand to {0}, which isn't as in KSeF:").format(name), *notes])
	else:
		reason = _("Linked by hand to {0}: its totals are the KSeF invoice's").format(name)
	if linked.ksef_number != doc.name:
		# Written past the lock a submitted invoice has: it books nothing
		frappe.db.set_value("Purchase Invoice", name, "ksef_number", doc.name, update_modified=False)
	purchase_invoice.add_comment("Comment", reason)
	doc.db_set(
		{
			"purchase_invoice": name,
			"status": LINKED,
			"status_reason": reason,
			"bank_account_check": bank_account_check,
		}
	)
	return {"status": LINKED, "reason": reason, "purchase_invoice": name, "differs": bool(notes)}


def describe_differences(doc, purchase_invoice) -> list[str]:
	"""
	How a Purchase Invoice made by hand differs from its KSeF invoice: its Supplier, bill number, currency and
	totals
	"""
	notes = []
	supplier_nip = frappe.db.get_value("Supplier", purchase_invoice.supplier, "tax_id")
	if normalise_nip(supplier_nip) != normalise_nip(doc.seller_nip):
		notes.append(
			_("Its Supplier, {0}, hasn't the seller's NIP, {1}").format(
				purchase_invoice.supplier, doc.seller_nip
			)
		)
	if normalise_bill_no(purchase_invoice.bill_no) != normalise_bill_no(doc.invoice_number):
		notes.append(
			_("Its bill number, {0}, isn't the invoice's, {1}").format(
				purchase_invoice.bill_no or _("none"), doc.invoice_number
			)
		)
	currency = doc.currency or frappe.get_cached_value("Company", doc.company, "default_currency")
	if purchase_invoice.currency != currency:
		notes.append(_("It is in {0}, the invoice in {1}").format(purchase_invoice.currency, currency))
	return notes + check_totals(doc, purchase_invoice)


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


# Purchase Invoice events: they read the KSeF Invoice, but keep its status true to its copy on submit and cancel


def copy_submitted(doc, method=None) -> None:
	"""
	A Purchase Invoice of a KSeF invoice submitted is its copy, finished: the KSeF Invoice links to it and is
	Copied, its reason cleared, only where the Purchase Invoice is the app's copy: while Copied or Partly
	Copied (a draft the app made, or one made here by hand, completed or re-checked), or Needs Review as its
	copy was cancelled and this amends it. Linked (a Purchase Invoice staff made by hand and linked) stays Linked,
	linked to its amendment. Any other status is left as it is: Ignored is a person's decision, Storing Failed
	keeps Store Again, and New, No Supplier or Not Copied are linked to it (Linked) when next made.
	"""
	if not doc.get("ksef_number"):
		return
	invoice = frappe.db.get_value(
		KSEF_INVOICE,
		doc.ksef_number,
		["status", "status_reason", "purchase_invoice"],
		as_dict=True,
		for_update=True,
	)
	if not invoice:
		return
	amends_the_copy = bool(invoice.purchase_invoice) and doc.get("amended_from") == invoice.purchase_invoice
	if invoice.status in RECHECKED or (invoice.status == NEEDS_REVIEW and amends_the_copy):
		values = {"purchase_invoice": doc.name, "status": COPIED, "status_reason": None}
	elif invoice.status == LINKED and amends_the_copy:
		values = {"purchase_invoice": doc.name}
	else:
		return
	if any(invoice.get(field) != value for field, value in values.items()):
		frappe.db.set_value(KSEF_INVOICE, doc.ksef_number, values)


def copy_cancelled(doc, method=None) -> None:
	"""
	A KSeF Invoice's copy cancelled, by a person: it is Needs Review, saying so, and nothing makes it again on its
	own, the cancelled copy deleted or not (`is_to_make`, `list_to_make` and the daily jobs leave Needs Review
	alone), until the owner says otherwise; staff amend the copy (submitted, it is Copied again), or make it
	again from the KSeF Invoice (Make Purchase Invoice Again). A Linked copy is staff's own: left as it is.
	"""
	if not doc.get("ksef_number"):
		return
	invoice = frappe.db.get_value(
		KSEF_INVOICE, doc.ksef_number, ["status", "purchase_invoice"], as_dict=True, for_update=True
	)
	if not invoice or invoice.purchase_invoice != doc.name or invoice.status not in RECHECKED:
		return
	frappe.db.set_value(
		KSEF_INVOICE,
		doc.ksef_number,
		{"status": NEEDS_REVIEW, "status_reason": describe_copy_cancelled(doc.name)},
	)


def describe_copy_cancelled(name: str) -> str:
	return _(
		"Its Purchase Invoice {0} was cancelled: amend it, or make it again here (Make Purchase Invoice Again). "
		"Nothing makes it again on its own."
	).format(name)


def show_ksef_invoice(doc, method=None) -> None:
	"""
	A draft of a KSeF invoice shows why it is a draft (its KSeF Invoice's reason), and whether it may be
	re-checked
	"""
	if doc.docstatus != 0 or not doc.get("ksef_number"):
		return
	invoice = frappe.db.get_value(KSEF_INVOICE, doc.ksef_number, ["status", "status_reason"], as_dict=True)
	if not invoice:
		return
	doc.set_onload(
		"ksef_invoice",
		{
			"name": doc.ksef_number,
			"status": invoice.status,
			"reason": invoice.status_reason,
			# Offered to whoever may submit it, as Re-check may
			"recheck": invoice.status in RECHECKED and may_submit(doc),
		},
	)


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


def may_submit(purchase_invoice) -> bool:
	"""Whether the user may submit a Purchase Invoice (a document or its name), and so Re-check its draft"""
	allowed = frappe.has_permission("Purchase Invoice", "submit", doc=purchase_invoice)
	return bool(allowed)
