"""
The fields this app adds to ERPNext's doctypes, made on install and after every migrate
"""

from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

CUSTOM_FIELDS = {
	"Purchase Invoice": [
		{
			"fieldname": "ksef_number",
			"fieldtype": "Link",
			"options": "KSeF Invoice",
			"label": "KSeF Number",
			"insert_after": "bill_date",
			"read_only": 1,
			"no_copy": 1,
			"search_index": 1,
			"in_standard_filter": 1,
			"description": "The invoice in KSeF this Purchase Invoice books",
		},
		{
			"fieldname": "ksef_split_payment",
			"fieldtype": "Check",
			"label": "Split Payment (MPP)",
			"insert_after": "ksef_number",
			"read_only": 1,
			"no_copy": 1,
			"depends_on": "ksef_number",
			"description": "The invoice says mechanizm podzielonej płatności: pay its VAT to the seller's VAT account",
		},
	],
}


def make_custom_fields() -> None:
	create_custom_fields(CUSTOM_FIELDS, update=True)
