// Copyright (c) 2026, Karol Parzonka and contributors
// For license information, please see license.txt

const KSEF_INVOICE = "ksef_bridge.ksef_bridge.doctype.ksef_invoice.ksef_invoice";

frappe.ui.form.on("KSeF Invoice", {
	refresh(frm) {
		frm.set_indicator_formatter?.("item", (row) => (row.item ? "green" : "orange"));
		const drafted = ["Purchase Invoice Drafted", "Linked"].includes(frm.doc.status);
		frm.set_df_property("items", "read_only", drafted ? 1 : 0);
		if (frm.doc.purchase_invoice) {
			frm.add_custom_button(__("Purchase Invoice"), () =>
				frappe.set_route("Form", "Purchase Invoice", frm.doc.purchase_invoice)
			);
		}
		if (["New", "Needs Review"].includes(frm.doc.status)) {
			frm.add_custom_button(__("Draft Purchase Invoice"), () => {
				const draft = () =>
					frappe
						.call({
							method: `${KSEF_INVOICE}.draft_purchase_invoice`,
							args: { name: frm.doc.name },
							freeze: true,
						})
						.then(({ message }) => {
							frm.reload_doc();
							if (message.purchase_invoice) {
								frappe.show_alert({
									message: __("Purchase Invoice {0}", [
										message.purchase_invoice,
									]),
									indicator: "green",
								});
							} else {
								frappe.msgprint({
									title: __("Not drafted"),
									message: message.reason,
									indicator: "orange",
								});
							}
						});
				frm.is_dirty() ? frm.save().then(draft) : draft();
			}).addClass("btn-primary");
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
		if (!frm.doc.purchase_invoice && frm.doc.xml_file && frm.doc.status !== "Storing Failed") {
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
