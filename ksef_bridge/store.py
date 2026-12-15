"""
Stores one invoice KSeF holds as a KSeF Invoice: what its metadata and its XML say, the XML itself attached
unchanged (a private File), and the seller listed on the KSeF Connection. Then the invoice becomes a draft
Purchase Invoice when its seller is ticked for import (purchase_invoice.py), and the apps that implement the
hook `ksef_invoice_stored` are called with it.

An invoice that can't be read, or isn't what KSeF says it is, is stored all the same, as Needs Review, with
the reason: never dropped. One whose storing fails all the same (a bug, a value the doctype can't hold) is
set aside: kept as far as it can be, its KSeF number, what KSeF's list says of it and its XML, as Storing
Failed, with the error, for the pull to carry on past it. Store Again, or the next pull, stores it in full.
"""

import hashlib
from base64 import b64encode

import frappe
from frappe import _
from frappe.utils import cstr, strip_html

from ksef_bridge.invoice_xml import parse_invoice
from ksef_bridge.utils import normalise_nip, parse_ksef_datetime, to_system_datetime

KSEF_INVOICE = "KSeF Invoice"
STORING_FAILED = "Storing Failed"
HOOK = "ksef_invoice_stored"
# KSeF's invoice types in the metadata, as FA(3) names them
INVOICE_TYPES = {
	"Vat": "VAT",
	"Zal": "ZAL",
	"Kor": "KOR",
	"Roz": "ROZ",
	"Upr": "UPR",
	"KorZal": "KOR_ZAL",
	"KorRoz": "KOR_ROZ",
}


def store_invoice(connection, meta: dict, xml: bytes, ksef_hash: str | None = None):
	"""
	The KSeF Invoice of an invoice KSeF listed (`meta`, an InvoiceMetadata) and its XML, inserted
	"""
	doc = frappe.new_doc(KSEF_INVOICE)
	doc.update(fields_from_metadata(meta))
	doc.company = connection.company
	doc.ksef_connection = connection.name
	fill_and_save(doc, connection, xml, (meta.get("invoiceHash"), ksef_hash))
	return doc


def store_again(connection, doc, xml: bytes, ksef_hash: str | None = None):
	"""
	Store in full a KSeF Invoice that was set aside (Storing Failed), from its XML
	"""
	if doc.status != STORING_FAILED:
		frappe.throw(_("{0} is stored already").format(doc.name))
	# A set-aside invoice keeps the hash KSeF gave, to check its XML against
	fill_and_save(doc, connection, xml, (doc.xml_hash, ksef_hash))
	return doc


def fill_and_save(doc, connection, xml: bytes, expected_hashes) -> None:
	reasons = apply_xml(doc, xml, connection.nip, expected_hashes)
	doc.status = "Needs Review" if reasons else "New"
	doc.status_reason = "\n".join(reasons) or None
	if doc.is_new():
		doc.insert(ignore_permissions=True)
	else:
		doc.flags.ignore_permissions = True
		doc.save()
	if not doc.xml_file:
		attach_xml(doc, xml)
	note_seller(connection, doc.seller_nip, doc.seller_name)

	if doc.status == "New":
		draft_stored_invoice(doc)
	run_stored_hooks(doc)


def draft_stored_invoice(doc) -> None:
	"""
	Draft a newly stored invoice's Purchase Invoice, when its seller is ticked. One that fails for a reason
	nobody foresaw (try_draft keeps those it foresaw) is rolled back alone and logged: the invoice stays
	stored, Needs Review, for a person to draft once the cause is fixed.
	"""
	from ksef_bridge.purchase_invoice import process_stored_invoice

	savepoint = "ksef_process_stored_invoice"
	frappe.db.savepoint(savepoint)
	try:
		process_stored_invoice(doc)
	except Exception as error:
		frappe.db.rollback(save_point=savepoint)
		frappe.clear_messages()
		frappe.log_error(
			title=_("The Purchase Invoice of {0} couldn't be drafted").format(doc.name),
			reference_doctype=KSEF_INVOICE,
			reference_name=doc.name,
		)
		doc.reload()
		doc.db_set(
			{
				"status": "Needs Review",
				"status_reason": _("The Purchase Invoice couldn't be drafted: {0}").format(
					describe_error(error)
				),
			}
		)


def set_aside(connection, meta: dict, xml: bytes, ksef_hash: str | None, error: Exception):
	"""
	Keep what can be kept of an invoice that couldn't be stored: a KSeF Invoice of its KSeF number, Storing
	Failed with the error, with what KSeF's list says of it when that can be saved, and its XML attached when
	that can be. Raises only when not even its KSeF number can be saved: storing anything fails then, not this
	invoice alone.
	"""
	reason = set_aside_reason(error)
	summary = {
		key: value
		for key, value in fields_from_metadata(meta).items()
		if key
		in (
			"invoice_number",
			"issue_date",
			"acquisition_date",
			"permanent_storage_date",
			"seller_nip",
			"seller_name",
			"grand_total",
			"invoice_type",
			"form_code",
		)
	}
	for fields in (summary, {}):
		savepoint = "ksef_set_aside"
		frappe.db.savepoint(savepoint)
		try:
			doc = frappe.new_doc(KSEF_INVOICE)
			doc.update(fields)
			doc.update(
				{
					"ksef_number": meta.get("ksefNumber"),
					"company": connection.company,
					"ksef_connection": connection.name,
					"status": STORING_FAILED,
					"status_reason": reason,
					"xml_hash": ksef_hash or meta.get("invoiceHash"),
				}
			)
			doc.insert(ignore_permissions=True)
			break
		except Exception:
			frappe.db.rollback(save_point=savepoint)
			frappe.clear_messages()
			if not fields:
				raise

	savepoint = "ksef_set_aside_xml"
	frappe.db.savepoint(savepoint)
	try:
		attach_xml(doc, xml)
	except Exception as attach_error:
		frappe.db.rollback(save_point=savepoint)
		frappe.clear_messages()
		doc.db_set(
			"status_reason",
			reason
			+ "\n"
			+ _("Its XML couldn't be attached either ({0}): Store Again downloads it again").format(
				describe_error(attach_error)
			),
			update_modified=False,
		)
	return doc


def set_aside_reason(error: Exception) -> str:
	return _(
		"The invoice couldn't be stored: {0}. Store Again, or the next pull, stores it once that's fixed."
	).format(describe_error(error))


def describe_error(error: Exception, max_length: int = 1000) -> str:
	if isinstance(error, frappe.ValidationError):
		text = strip_html(str(error)) or error.__class__.__name__
	else:
		text = repr(error)
	return text if len(text) <= max_length else text[: max_length - 1] + "…"


def apply_xml(doc, xml: bytes, company_nip: str, expected_hashes=()) -> list[str]:
	"""
	Fill a KSeF Invoice from its XML (which wins over the metadata), and say what is amiss with it
	"""
	parsed = parse_invoice(xml)
	reasons = []
	if parsed.error:
		reasons.append(parsed.error)
	elif not parsed.supported:
		reasons.append(
			_("{0} invoices aren't read in full: check what is shown here against the XML").format(
				parsed.form_code or doc.form_code
			)
		)
	doc.update({key: value for key, value in parsed.fields.items() if value not in (None, "")})
	if parsed.form_code:
		doc.form_code = parsed.form_code
	picked = {row.line_no: row.item for row in doc.get("items") or [] if row.item}
	for table in ("items", "taxes", "extra_data"):
		doc.set(table, [])
		for row in getattr(parsed, table):
			doc.append(table, row)
	for row in doc.items:
		row.item = picked.get(row.line_no)

	doc.xml_hash = b64encode(hashlib.sha256(xml).digest()).decode()
	for expected in filter(None, expected_hashes):
		if expected != doc.xml_hash:
			reasons.append(_("The XML's SHA-256 is {0}, but KSeF says {1}").format(doc.xml_hash, expected))
			break
	if doc.buyer_nip and normalise_nip(doc.buyer_nip) != normalise_nip(company_nip):
		reasons.append(_("The buyer's NIP is {0}, not the company's").format(doc.buyer_nip))
	return reasons


def fields_from_metadata(meta: dict) -> dict:
	seller = meta.get("seller") or {}
	buyer = meta.get("buyer") or {}
	form = meta.get("formCode") or {}
	invoice_type = cstr(meta.get("invoiceType"))
	return {
		"ksef_number": meta.get("ksefNumber"),
		"invoice_number": meta.get("invoiceNumber"),
		"issue_date": cstr(meta.get("issueDate"))[:10] or None,
		"acquisition_date": to_system_datetime(parse_ksef_datetime(meta.get("acquisitionDate"))),
		"permanent_storage_date": to_system_datetime(parse_ksef_datetime(meta.get("permanentStorageDate"))),
		"seller_nip": seller.get("nip"),
		"seller_name": seller.get("name"),
		"buyer_nip": (buyer.get("identifier") or {}).get("value"),
		"buyer_name": buyer.get("name"),
		"currency": meta.get("currency"),
		"net_total": meta.get("netAmount"),
		"vat_total": meta.get("vatAmount"),
		"grand_total": meta.get("grossAmount"),
		"invoice_type": INVOICE_TYPES.get(invoice_type, invoice_type) or None,
		"form_code": form.get("systemCode"),
	}


def attach_xml(doc, xml: bytes) -> None:
	"""
	Keep the XML, unchanged, as a private File of the KSeF Invoice
	"""
	file = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": f"{doc.name}.xml",
			"attached_to_doctype": KSEF_INVOICE,
			"attached_to_name": doc.name,
			"attached_to_field": "xml_file",
			"is_private": 1,
			"content": xml,
		}
	)
	file.save(ignore_permissions=True)
	doc.db_set("xml_file", file.file_url, update_modified=False)


def read_xml(doc) -> bytes:
	"""
	A KSeF Invoice's XML, as stored
	"""
	file_name = frappe.db.get_value(
		"File",
		{"attached_to_doctype": KSEF_INVOICE, "attached_to_name": doc.name, "file_url": doc.xml_file},
		"name",
	)
	if not file_name:
		frappe.throw(_("The XML of {0} isn't attached").format(doc.name))
	# As stored, byte for byte: File.get_content would decode it
	with open(frappe.get_doc("File", file_name).get_full_path(), "rb") as file:
		return file.read()


def note_seller(connection, seller_nip: str | None, seller_name: str | None) -> None:
	"""
	List a seller on the KSeF Connection, unticked, the first time the pull meets it, with the Supplier of
	that NIP when exactly one has it
	"""
	nip = normalise_nip(seller_nip)
	if not nip:
		return
	for row in connection.suppliers:
		if normalise_nip(row.seller_nip) == nip:
			if not row.seller_name and seller_name:
				row.db_set("seller_name", seller_name, update_modified=False)
			return
	row = connection.append(
		"suppliers",
		{"seller_nip": nip, "seller_name": seller_name, "supplier": find_supplier_by_nip(nip)},
	)
	row.db_insert()


def find_supplier_by_nip(nip: str) -> str | None:
	"""
	The one Supplier whose tax ID is this NIP (with or without PL, spaces, dashes), else None
	"""
	candidates = frappe.get_all(
		"Supplier", filters={"tax_id": ("is", "set"), "disabled": 0}, fields=["name", "tax_id"]
	)
	matches = [candidate.name for candidate in candidates if normalise_nip(candidate.tax_id) == nip]
	return matches[0] if len(matches) == 1 else None


def run_stored_hooks(doc) -> None:
	"""
	Call each app's `ksef_invoice_stored` with the stored KSeF Invoice. One that fails is rolled back alone and
	logged; the invoice stays stored.
	"""
	for method in frappe.get_hooks(HOOK):
		frappe.db.savepoint(HOOK)
		try:
			frappe.get_attr(method)(doc)
		except Exception:
			frappe.db.rollback(save_point=HOOK)
			frappe.log_error(
				title=_("{0} failed for {1}").format(method, doc.name),
				reference_doctype=KSEF_INVOICE,
				reference_name=doc.name,
			)
