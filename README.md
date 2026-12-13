### KSeF Bridge

Brings the invoices your company receives in [KSeF](https://ksef.podatki.gov.pl/) (Krajowy System e-Faktur, Poland's National e-Invoice System) into ERPNext: each one as a record of what KSeF holds, with its original XML, and then as a draft Purchase Invoice for the accountant.

> **Status:** incoming invoices are pulled from KSeF every hour into KSeF Invoices, with their XML, and become draft Purchase Invoices for the suppliers you tick. Sending your own invoices to KSeF is planned only: see [ROADMAP.md](ROADMAP.md).

To start, make a KSeF Connection for your Company: the environment, the NIP, a KSeF token with the `InvoiceRead` permission (made in the Ministry's taxpayer app; it lasts up to a year), the date to pull from, and your input VAT account. Test Connection checks the token. Each seller met in KSeF is added to the connection's Suppliers table: pick its Supplier and tick Import to have its invoices drafted.

It needs ERPNext alone.

### Installation

You can install this app using the [bench](https://github.com/frappe/bench) CLI:

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app erpnext --branch version-16
bench get-app $URL_OF_THIS_REPO --branch version-16
bench install-app ksef_bridge
```

### Contributing

This app uses `pre-commit` for code formatting and linting. Please [install pre-commit](https://pre-commit.com/#installation) and enable it for this repository:

```bash
cd apps/ksef_bridge
pre-commit install
```

Pre-commit is configured to use the following tools for checking and formatting your code:

- ruff
- eslint
- prettier
- pyupgrade

### CI

This app can use GitHub Actions for CI. The following workflows are configured:

- CI: Installs this app and runs unit tests on every push to `version-16` branch.
- Linters: Runs [Frappe Semgrep Rules](https://github.com/frappe/semgrep-rules) and [pip-audit](https://pypi.org/project/pip-audit/) on every pull request.

### License

gpl-3.0
