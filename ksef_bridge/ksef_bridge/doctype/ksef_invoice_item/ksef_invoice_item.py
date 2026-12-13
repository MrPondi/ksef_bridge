# Copyright (c) 2026, Karol Parzonka and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class KSeFInvoiceItem(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		before_correction: DF.Check
		description: DF.SmallText | None
		discount: DF.Float
		exchange_rate: DF.Float
		gross_amount: DF.Currency
		gross_rate: DF.Float
		gtin: DF.Data | None
		item: DF.Link | None
		line_no: DF.Int
		net_amount: DF.Currency
		net_rate: DF.Float
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		qty: DF.Float
		seller_code: DF.Data | None
		unit: DF.Data | None
		vat_amount: DF.Currency
		vat_rate: DF.Data | None
	# end: auto-generated types

	pass
