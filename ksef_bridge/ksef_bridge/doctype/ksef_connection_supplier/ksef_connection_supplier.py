# Copyright (c) 2026, Karol Parzonka and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class KSeFConnectionSupplier(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		import_invoices: DF.Check
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		seller_name: DF.Data | None
		seller_nip: DF.Data
		supplier: DF.Link | None
	# end: auto-generated types

	pass
