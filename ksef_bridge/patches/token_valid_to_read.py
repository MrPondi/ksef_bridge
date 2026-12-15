"""
A KSeF Connection's Token Valid To may now be entered by hand, for a token that doesn't carry its expiry;
`token_valid_to_read` says it was read from the token or from KSeF instead. Until now it was only ever read
so, so every connection that has one read it.
"""

import frappe


def execute():
	frappe.db.set_value(
		"KSeF Connection",
		{"token_valid_to": ("is", "set")},
		"token_valid_to_read",
		1,
		update_modified=False,
	)
