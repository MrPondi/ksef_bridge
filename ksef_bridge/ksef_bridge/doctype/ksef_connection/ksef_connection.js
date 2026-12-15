// Copyright (c) 2026, Karol Parzonka and contributors
// For license information, please see license.txt

frappe.ui.form.on("KSeF Connection", {
	setup(frm) {
		frm.set_query("input_vat_account", () => ({
			filters: { company: frm.doc.company, is_group: 0 },
		}));
	},

	ksef_token(frm) {
		read_token_expiry(frm);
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
		show_alerts(frm);
	},
});

// What needs someone about the connection (ksef_bridge.status, as the workspace shows it), the worst first
function show_alerts(frm) {
	const alerts = frm.doc.__onload?.alerts || [];
	if (!alerts.length) return;
	frm.dashboard.set_headline_alert(
		alerts.map((alert) => frappe.utils.escape_html(alert.message)).join("<br>"),
		{ error: "red", warning: "orange" }[alerts[0].level] || "blue"
	);
}

// A token pasted that carries its last day (`exp-YYYYMMDD`) gives it; else staff enter it from the KSeF portal
function read_token_expiry(frm) {
	const token = (frm.doc.ksef_token || "").trim();
	if (!token || /^\*+$/.test(token)) return;
	const match = token.match(/\|exp-(\d{4})(\d{2})(\d{2})\|/);
	if (match) {
		frm.set_value("token_valid_to_read", 1);
		frm.set_value("token_valid_to", `${match[1]}-${match[2]}-${match[3]}`);
	} else {
		// The last day of the token before, read or entered: this one's is entered
		frm.set_value("token_valid_to_read", 0);
		frm.set_value("token_valid_to", null);
	}
}
