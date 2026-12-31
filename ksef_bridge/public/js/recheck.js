// Copyright (c) 2026, Karol Parzonka and contributors
// For license information, please see license.txt

frappe.provide("ksef_bridge");

// Re-check a KSeF Invoice's draft copy, once confirmed (its lines may be copied again): what became of it
ksef_bridge.recheck = (name) =>
	new Promise((resolve) =>
		frappe.confirm(
			__(
				"Re-check this draft against the KSeF invoice? If it matches the KSeF invoice line by line, it is submitted as it is. Otherwise its lines and its VAT rows are copied again from the KSeF invoice, with the Items as they are now: whatever was changed by hand in them, links to Purchase Receipts and Purchase Orders included, is replaced."
			),
			resolve
		)
	)
		.then(() =>
			frappe.call({
				method: "ksef_bridge.ksef_bridge.doctype.ksef_invoice.ksef_invoice.recheck",
				args: { name },
				freeze: true,
			})
		)
		.then(({ message }) => message);

// Why a re-checked draft wasn't submitted
ksef_bridge.show_still_draft = (result) =>
	frappe.msgprint({
		title: __("Still a draft"),
		message: frappe.utils.escape_html(result.reason || "").replace(/\n/g, "<br>"),
		indicator: "orange",
	});
