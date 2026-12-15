"""
The Supplier whose Tax ID is the seller's NIP now decides which KSeF invoices are copied into Purchase
Invoices, not a tick in the KSeF Connection's Suppliers table, which goes; and a KSeF Invoice's status says what
became of it when copied, never what happened to its Purchase Invoice since. What the table said is kept:

- A Supplier a person picked and ticked for import, without a Tax ID, is given the seller's NIP as its Tax ID
  (unless another enabled Supplier has it), so its invoices go on being made.
- Each row is written in a comment on its KSeF Connection, with what became of it: one that couldn't be
  carried (the Supplier has another Tax ID, the NIP is another Supplier's) says why, for a person.
- KSeF Invoices Purchase Invoice Drafted are Copied; those New of a seller no one Supplier has are No
  Supplier; the reason "isn't ticked" goes.

Nothing is made or submitted here, and the drafts made before stay drafts: the connection's button Make Purchase Invoices does it for the invoices
pulled before, when a person chooses.
"""

from collections import defaultdict

import frappe
from frappe.utils import escape_html

from ksef_bridge.purchase_invoice import (
	COPIED,
	KSEF_INVOICE,
	NEW,
	NO_SUPPLIER,
	describe_no_supplier,
	find_suppliers_by_nip,
)
from ksef_bridge.utils import normalise_nip

OLD_TABLE = "KSeF Connection Supplier"
CONNECTION = "KSeF Connection"
NOT_TICKED = "The seller isn't ticked for import on the KSeF Connection"
# The status of a KSeF Invoice drafted before
DRAFTED = "Purchase Invoice Drafted"


def execute():
	migrate(get_old_rows())
	frappe.delete_doc("DocType", OLD_TABLE, ignore_missing=True, force=True)
	frappe.db.sql_ddl("drop table if exists `tabKSeF Connection Supplier`")


def get_old_rows() -> list:
	if not frappe.db.table_exists(OLD_TABLE):
		return []
	return frappe.db.sql(
		"""
		select parent, seller_nip, seller_name, supplier, import_invoices
		from `tabKSeF Connection Supplier`
		where parenttype = %s
		order by parent, idx
		""",
		CONNECTION,
		as_dict=True,
	)


def migrate(rows: list) -> None:
	by_connection = defaultdict(list)
	for row in rows:
		by_connection[row.parent].append(row)
	for connection, connection_rows in by_connection.items():
		if not frappe.db.exists(CONNECTION, connection):
			continue
		lines = [f"{describe(row)}: {escape_html(carry(row))}" for row in connection_rows]
		frappe.get_doc(CONNECTION, connection).add_comment(
			"Comment",
			"The Suppliers table, removed: the Supplier whose Tax ID is a seller's NIP now decides which "
			"invoices become Purchase Invoices.<br>" + "<br>".join(lines),
		)
	migrate_invoices()


def describe(row) -> str:
	ticked = "ticked" if row.import_invoices else "not ticked"
	return escape_html(
		f"{normalise_nip(row.seller_nip)} ({row.seller_name or 'no name'}), Supplier {row.supplier or 'none'}, "
		f"{ticked}"
	)


def carry(row) -> str:
	"""
	Carry a row of the old table onto its Supplier's Tax ID, where it can be, and say what became of it
	"""
	nip = normalise_nip(row.seller_nip)
	matches = find_suppliers_by_nip(nip)
	if not row.supplier:
		if len(matches) == 1:
			return f"its invoices are now made for {matches[0]}, whose Tax ID it is"
		return describe_no_supplier(nip, matches)
	if matches == [row.supplier]:
		if row.import_invoices:
			return "its Supplier's Tax ID is the NIP already: nothing changes"
		return "its Supplier's Tax ID is the NIP: its invoices are now made, though it wasn't ticked"
	if matches:
		return f"not carried: {', '.join(matches)} has the NIP. {describe_no_supplier(nip, matches)}"
	supplier = frappe.db.get_value("Supplier", row.supplier, ["tax_id", "disabled"], as_dict=True)
	if not supplier:
		return "not carried: the Supplier no longer exists"
	if supplier.disabled:
		return "not carried: the Supplier is disabled"
	if supplier.tax_id:
		return f"not carried: the Supplier's Tax ID is {supplier.tax_id}. Correct it to make the seller's invoices"
	if not row.import_invoices:
		return (
			"not carried, as it wasn't ticked: give the Supplier the NIP as its Tax ID to make its invoices"
		)
	frappe.db.set_value("Supplier", row.supplier, "tax_id", nip)
	frappe.get_doc("Supplier", row.supplier).add_comment(
		"Comment",
		f"Tax ID set to {nip}, the seller's NIP it was picked for on the KSeF Connection {row.parent}",
	)
	return "the Supplier was given the NIP as its Tax ID: its invoices go on being made"


def migrate_invoices() -> None:
	frappe.db.set_value(KSEF_INVOICE, {"status": DRAFTED}, "status", COPIED, update_modified=False)
	for invoice in frappe.get_all(
		KSEF_INVOICE, filters={"status": NEW}, fields=["name", "seller_nip", "status_reason"]
	):
		suppliers = find_suppliers_by_nip(invoice.seller_nip)
		if len(suppliers) != 1:
			values = {
				"status": NO_SUPPLIER,
				"status_reason": describe_no_supplier(invoice.seller_nip, suppliers),
			}
		elif invoice.status_reason == NOT_TICKED:
			values = {"status_reason": None}
		else:
			continue
		frappe.db.set_value(KSEF_INVOICE, invoice.name, values, update_modified=False)
