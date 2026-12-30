// Copyright (c) 2026, Karol Parzonka and contributors
// For license information, please see license.txt

// A draft Purchase Invoice of a KSeF invoice says why it is a draft (its KSeF Invoice's reason: the lines
// left out and how to make them match), where staff work, and offers Re-check once they have fixed the cause
frappe.ui.form.on("Purchase Invoice", {
	refresh(frm) {
		const ksef = frm.doc.__onload?.ksef_invoice;
		if (!ksef || frm.doc.docstatus !== 0 || frm.is_new()) {
			return;
		}
		if (ksef.reason) {
			const reason = frappe.utils.escape_html(ksef.reason).replace(/\n/g, "<br>");
			frm.set_intro(
				`<b>${__("KSeF invoice {0}: {1}", [
					frappe.utils.escape_html(ksef.name),
					__(ksef.status),
				])}</b><br>${reason}`,
				"orange"
			);
		}
		if (ksef.recheck) {
			frm.add_custom_button(__("Re-check"), () => {
				if (frm.is_dirty()) {
					frappe.msgprint(__("Save or discard your changes first"));
					return;
				}
				ksef_bridge.recheck(ksef.name).then((result) => {
					frm.reload_doc();
					if (result.docstatus === 1) {
						frappe.show_alert({
							message: __("Submitted: it is as in KSeF"),
							indicator: "green",
						});
					} else {
						ksef_bridge.show_still_draft(result);
					}
				});
			});
		}
	},
});
