// Copyright (c) 2026, Karol Parzonka and contributors
// For license information, please see license.txt

const KSEF_INVOICE = "ksef_bridge.ksef_bridge.doctype.ksef_invoice.ksef_invoice";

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
					ksef_bridge.recheck(frm.doc.name).then((result) => {
						if (result.docstatus === 1) {
							frappe.show_alert({
								message: __("{0} is submitted", [result.purchase_invoice]),
								indicator: "green",
							});
						} else {
							ksef_bridge.show_still_draft(result);
						}
						frm.reload_doc();
					})
				).addClass("btn-primary");
			}
		} else if (frm.doc.status === "No Supplier") {
			frm.add_custom_button(__("Create Supplier"), () =>
				// The name is set afterwards: new_doc leaves out a no-copy field. On the quick entry dialog, or
				// on the new document when the full form opens
				frappe.new_doc("Supplier", { tax_id: frm.doc.seller_nip }, (target) =>
					target.set_value
						? target.set_value("supplier_name", frm.doc.seller_name)
						: frappe.model.set_value(
								target.doctype,
								target.name,
								"supplier_name",
								frm.doc.seller_name
						  )
				)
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
		if (stored && !standing) {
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
			// A Purchase Invoice entered by hand for it: linked only by a person (the app links its own copies),
			// told what differs from KSeF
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
