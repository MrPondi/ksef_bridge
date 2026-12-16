// Copyright (c) 2026, Karol Parzonka and contributors
// For license information, please see license.txt

const KSEF_INVOICE = "ksef_bridge.ksef_bridge.doctype.ksef_invoice.ksef_invoice";

// Re-check a KSeF Invoice's draft copy, once confirmed (its lines may be copied again), and say what became of it
function ksef_bridge_recheck(name) {
	return new Promise((resolve) =>
		frappe.confirm(
			__(
				"Re-check this draft against the KSeF invoice? If it matches the KSeF invoice line by line, it is submitted as it is. Otherwise its lines and its VAT rows are copied again from the KSeF invoice, with the Items as they are now: whatever was changed by hand in them, links to Purchase Receipts and Purchase Orders included, is replaced."
			),
			() => resolve()
		)
	).then(() =>
		frappe
			.call({ method: `${KSEF_INVOICE}.recheck`, args: { name }, freeze: true })
			.then(({ message }) => {
				if (message.docstatus === 1) {
					frappe.show_alert({
						message: __("{0} is submitted", [message.purchase_invoice]),
						indicator: "green",
					});
				} else {
					frappe.msgprint({
						title: __("Still a draft"),
						message: frappe.utils
							.escape_html(message.reason || "")
							.replace(/\n/g, "<br>"),
						indicator: "orange",
					});
				}
				return message;
			})
	);
}

frappe.ui.form.on("KSeF Invoice", {
	refresh(frm) {
		// What KSeF holds: read only. Its Purchase Invoice is a copy, changed there
		frm.disable_form();
		// The copy's docstatus: 0 draft, 1 submitted, 2 cancelled, none deleted
		const docstatus = frm.doc.__onload?.purchase_invoice_docstatus;
		const standing = frm.doc.purchase_invoice && [0, 1].includes(docstatus);
		const stored = !["Ignored", "Storing Failed"].includes(frm.doc.status);
		// One button: the copy while it stands (and Re-check while it is a draft of the app's); else the
		// Supplier to create; else a copy to make, by hand
		if (standing) {
			frm.add_custom_button(__("Purchase Invoice"), () =>
				frappe.set_route("Form", "Purchase Invoice", frm.doc.purchase_invoice)
			);
			if (frm.doc.__onload?.can_recheck) {
				frm.add_custom_button(__("Re-check"), () =>
					ksef_bridge_recheck(frm.doc.name).then(() => frm.reload_doc())
				).addClass("btn-primary");
			}
		} else if (frm.doc.status === "No Supplier") {
			frm.add_custom_button(__("Create Supplier"), () =>
				frappe.new_doc("Supplier", {
					supplier_name: frm.doc.seller_name,
					tax_id: frm.doc.seller_nip,
				})
			);
		} else if (stored) {
			const label = frm.doc.purchase_invoice
				? __("Make Purchase Invoice Again")
				: __("Make Purchase Invoice");
			frm.add_custom_button(label, () =>
				frappe
					.call({
						method: `${KSEF_INVOICE}.make_purchase_invoice`,
						args: { name: frm.doc.name },
						freeze: true,
					})
					.then(({ message }) => {
						if (message.purchase_invoice) {
							frappe.set_route("Form", "Purchase Invoice", message.purchase_invoice);
						} else {
							frm.reload_doc();
							frappe.msgprint({
								title: __("No Purchase Invoice"),
								message: message.reason,
								indicator: "orange",
							});
						}
					})
			).addClass("btn-primary");
		}
		if (
			[
				"New",
				"No Supplier",
				"Not Copied",
				"Needs Review",
				"Copied",
				"Partly Copied",
				"Linked",
			].includes(frm.doc.status) &&
			!standing
		) {
			frm.add_custom_button(
				__("Ignore"),
				() =>
					frappe.prompt(
						{
							fieldname: "reason",
							fieldtype: "Small Text",
							label: __("Reason"),
							reqd: 1,
						},
						({ reason }) =>
							frappe
								.call({
									method: `${KSEF_INVOICE}.ignore`,
									args: { name: frm.doc.name, reason },
								})
								.then(() => frm.reload_doc()),
						__("Ignore this invoice")
					),
				__("Actions")
			);
		}
		// A Purchase Invoice entered by hand for it: linked only by a person (the app links its own copies),
		// told what differs from KSeF
		if (stored && !standing) {
			frm.add_custom_button(
				__("Link Purchase Invoice"),
				() =>
					frappe.prompt(
						{
							fieldname: "purchase_invoice",
							fieldtype: "Link",
							options: "Purchase Invoice",
							label: __("Purchase Invoice"),
							reqd: 1,
							default: frm.doc.__onload?.purchase_invoice_to_link,
							description: __(
								"One entered by hand for this invoice: it is given the KSeF number, and what differs from KSeF is said"
							),
							get_query: () => ({
								filters: {
									company: frm.doc.company,
									docstatus: ["<", 2],
									is_return: 0,
									ksef_number: ["is", "not set"],
								},
							}),
						},
						({ purchase_invoice }) =>
							frappe
								.call({
									method: `${KSEF_INVOICE}.link_purchase_invoice`,
									args: { name: frm.doc.name, purchase_invoice },
									freeze: true,
								})
								.then(({ message }) => {
									frm.reload_doc();
									frappe.msgprint({
										title: __("Linked"),
										message: frappe.utils
											.escape_html(message.reason || "")
											.replace(/\n/g, "<br>"),
										indicator: message.differs ? "orange" : "green",
									});
								}),
						__("Link a Purchase Invoice entered by hand"),
						__("Link")
					),
				__("Actions")
			);
		}
		if (frm.doc.status === "Storing Failed") {
			frm.add_custom_button(__("Store Again"), () =>
				frappe
					.call({
						method: `${KSEF_INVOICE}.store_again`,
						args: { name: frm.doc.name },
						freeze: true,
					})
					.then(({ message }) => {
						frm.reload_doc();
						if (message.status === "Storing Failed") {
							frappe.msgprint({
								title: __("Not stored"),
								message: message.reason,
								indicator: "red",
							});
						}
					})
			).addClass("btn-primary");
		}
		if (frm.doc.status === "Ignored") {
			frm.add_custom_button(__("Restore"), () =>
				frappe
					.call({ method: `${KSEF_INVOICE}.restore`, args: { name: frm.doc.name } })
					.then(() => frm.reload_doc())
			);
		}
		if (!standing && frm.doc.xml_file && frm.doc.status !== "Storing Failed") {
			frm.add_custom_button(
				__("Parse Again"),
				() =>
					frappe
						.call({
							method: `${KSEF_INVOICE}.parse_again`,
							args: { name: frm.doc.name },
							freeze: true,
						})
						.then(() => frm.reload_doc()),
				__("Actions")
			);
		}
	},
});
