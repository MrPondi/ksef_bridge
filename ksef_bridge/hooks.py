app_name = "ksef_bridge"
app_title = "KSeF Bridge"
app_publisher = "Karol Parzonka"
app_description = "Pulls the purchase invoices received in KSeF, the National e-Invoice System, into ERPNext"
app_email = "me@pondi.dev"
app_license = "gpl-3.0"

# Purchase Invoices, Suppliers and Companies are ERPNext's
required_apps = ["erpnext"]

after_install = "ksef_bridge.install.after_install"
after_migrate = "ksef_bridge.install.after_migrate"

export_python_type_annotations = True

doc_events = {
	"Purchase Invoice": {
		# One registry, the KSeF number: one Purchase Invoice that isn't cancelled per KSeF Invoice
		"validate": "ksef_bridge.purchase_invoice.validate_ksef_number",
		"on_update": "ksef_bridge.purchase_invoice.link_ksef_invoice",
		"on_cancel": "ksef_bridge.purchase_invoice.release_ksef_invoice",
		"on_trash": "ksef_bridge.purchase_invoice.release_ksef_invoice",
	},
}

scheduler_events = {
	# KSeF asks low-volume integrations not to ask more often than every 15 minutes
	"hourly_long": [
		"ksef_bridge.pull.pull_all",
	],
	"daily": [
		"ksef_bridge.ksef_bridge.doctype.ksef_connection.ksef_connection.notify_expiring_tokens",
	],
}

# Other apps implement `ksef_invoice_stored = ["their_app.module.function"]` in their hooks.py: each is
# called with a KSeF Invoice once it is stored (and drafted, if its seller is imported), inside a
# savepoint, so one that fails is logged and the invoice stays stored. prestige_garden reads a
# supplier's own data from it (ROADMAP.md, phase 3).
