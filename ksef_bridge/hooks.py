app_name = "ksef_bridge"
app_title = "KSeF Bridge"
app_publisher = "Karol Parzonka"
app_description = "Pulls the purchase invoices received in KSeF, the National e-Invoice System, into ERPNext"
app_email = "me@pondi.dev"
app_license = "gpl-3.0"

# Purchase Invoices, Suppliers and Companies are ERPNext's
required_apps = ["erpnext"]

# A draft Purchase Invoice of a KSeF invoice says why it is a draft; its Re-check is offered there and on the
# KSeF Invoice
doctype_js = {
	"Purchase Invoice": ["public/js/recheck.js", "public/js/purchase_invoice.js"],
	"KSeF Invoice": "public/js/recheck.js",
}

after_install = "ksef_bridge.install.after_install"
after_migrate = "ksef_bridge.install.after_migrate"

export_python_type_annotations = True

doc_events = {
	"Purchase Invoice": {
		# One registry, the KSeF number: one Purchase Invoice that isn't cancelled per KSeF Invoice. A Purchase
		# Invoice is a copy of its KSeF Invoice, one way: nothing done to it changes the KSeF Invoice, but its
		# status, kept true to the copy when it is submitted or cancelled.
		"validate": "ksef_bridge.purchase_invoice.validate_ksef_number",
		"before_submit": "ksef_bridge.purchase_invoice.warn_of_a_difference_from_ksef",
		"on_submit": "ksef_bridge.purchase_invoice.copy_submitted",
		"on_cancel": "ksef_bridge.purchase_invoice.copy_cancelled",
		# A draft shows why it is one, and offers Re-check
		"onload": "ksef_bridge.purchase_invoice.show_ksef_invoice",
	},
	"Supplier": {
		# The Supplier whose Tax ID is the seller's NIP decides which invoices become Purchase Invoices
		"validate": "ksef_bridge.purchase_invoice.warn_of_a_shared_nip",
		"on_update": "ksef_bridge.purchase_invoice.supplier_changed",
	},
	# What may let an invoice not copied (Not Copied, or Partly Copied and its draft deleted) be made now: tried
	# again
	"Item": {
		"on_update": "ksef_bridge.purchase_invoice.item_changed",
	},
	"Bank Account": {
		"on_update": "ksef_bridge.purchase_invoice.bank_account_changed",
	},
}

# A Purchase Invoice draft is deleted as any, though its KSeF Invoice links to it: the copy is staff's, and
# the KSeF Invoice makes it again. A KSeF Connection with invoices isn't deleted (its on_trash).
ignore_links_on_delete = ["KSeF Invoice"]

scheduler_events = {
	# KSeF asks low-volume integrations not to ask more often than every 15 minutes
	"hourly_long": [
		"ksef_bridge.pull.pull_all",
	],
	# On the long queue (25 minutes a run, not the default queue's 5): a backlog of invoices Not Copied asks the
	# VAT white list once each, oldest first, and a run cut off would stop at the same one every day
	"daily_long": [
		"ksef_bridge.purchase_invoice.pick_up_waiting",
		"ksef_bridge.purchase_invoice.try_again",
	],
}

# Other apps implement `ksef_invoice_stored = ["their_app.module.function"]` in their hooks.py: each is
# called with a KSeF Invoice once it is stored (and made a Purchase Invoice, if its seller is a Supplier),
# inside a savepoint, so one that fails is logged and the invoice stays stored. prestige_garden reads a
# supplier's own data from it (ROADMAP.md, phase 3).
