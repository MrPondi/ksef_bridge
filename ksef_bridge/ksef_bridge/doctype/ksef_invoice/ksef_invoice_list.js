// Copyright (c) 2026, Karol Parzonka and contributors
// For license information, please see license.txt

frappe.listview_settings["KSeF Invoice"] = {
	add_fields: ["status"],
	get_indicator(doc) {
		const colors = {
			New: "blue",
			"No Supplier": "darkgrey",
			Copied: "green",
			"Partly Copied": "orange",
			"Not Copied": "yellow",
			Linked: "green",
			Ignored: "gray",
			"Needs Review": "orange",
			"Storing Failed": "red",
		};
		return [__(doc.status), colors[doc.status] || "gray", `status,=,${doc.status}`];
	},
};
