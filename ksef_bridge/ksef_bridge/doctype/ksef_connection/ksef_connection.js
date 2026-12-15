// Copyright (c) 2026, Karol Parzonka and contributors
// For license information, please see license.txt

frappe.ui.form.on("KSeF Connection", {
	setup(frm) {
		frm.set_query("input_vat_account", () => ({
			filters: { company: frm.doc.company, is_group: 0 },
		}));
	},

	company(frm) {
		if (frm.doc.company && !frm.doc.nip) {
			frappe.db.get_value("Company", frm.doc.company, "tax_id").then(({ message }) => {
				const nip = (message?.tax_id || "").replace(/[\s-]/g, "").replace(/^PL/i, "");
				if (nip) frm.set_value("nip", nip);
			});
		}
	},

	refresh(frm) {
		if (frm.is_new()) return;
		frm.add_custom_button(__("Test Connection"), () =>
			frappe
				.call({
					method: "ksef_bridge.ksef_bridge.doctype.ksef_connection.ksef_connection.test_connection",
					args: { connection: frm.doc.name },
					freeze: true,
					freeze_message: __("Asking KSeF..."),
				})
				.then(({ message }) => {
					frappe.msgprint({
						title: message.ok ? __("Connected") : __("Not connected"),
						message: message.message,
						indicator: message.ok ? "green" : "red",
					});
					if (message.ok) frm.reload_doc();
				})
		);
		if (frm.doc.enabled) {
			frm.add_custom_button(__("Fetch Now"), () =>
				frappe
					.call({
						method: "ksef_bridge.ksef_bridge.doctype.ksef_connection.ksef_connection.fetch_now",
						args: { connection: frm.doc.name },
					})
					.then(({ message }) => frappe.show_alert({ message, indicator: "blue" }))
			);
		}
		if (frm.doc.draft_purchase_invoices) {
			frm.add_custom_button(
				__("Make Purchase Invoices"),
				() =>
					frappe.confirm(
						__(
							"Make and submit the Purchase Invoices of the invoices still New, No Supplier or Not Copied that agree with KSeF? One with lines that match no Item is made a draft of the others (Partly Copied); the rest are left Not Copied, with why."
						),
						() =>
							frappe
								.call({
									method: "ksef_bridge.ksef_bridge.doctype.ksef_connection.ksef_connection.make_purchase_invoices",
									args: { connection: frm.doc.name },
								})
								.then(({ message }) =>
									frappe.show_alert({ message, indicator: "blue" })
								)
					),
				__("Actions")
			);
		}
		frm.add_custom_button(__("KSeF Invoices"), () =>
			frappe.set_route("List", "KSeF Invoice", { ksef_connection: frm.doc.name })
		);
		show_token_expiry(frm);
	},
});

function show_token_expiry(frm) {
	if (!frm.doc.token_valid_to) return;
	const days = frappe.datetime.get_diff(frm.doc.token_valid_to, frappe.datetime.get_today());
	if (days < 0) {
		frm.dashboard.set_headline_alert(
			__("The KSeF token expired on {0}: paste a new one.", [
				frappe.datetime.str_to_user(frm.doc.token_valid_to),
			]),
			"red"
		);
	} else if (days <= 30) {
		frm.dashboard.set_headline_alert(
			__("The KSeF token expires in {0} days: make a new one and paste it here.", [days]),
			"orange"
		);
	}
}
