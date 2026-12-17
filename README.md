### KSeF Bridge

Brings the invoices your company receives in [KSeF](https://ksef.podatki.gov.pl/) (Krajowy System e-Faktur, Poland's National e-Invoice System) into ERPNext: each one as a read-only record of what KSeF holds, with its original XML, and then copied into a Purchase Invoice of your Supplier, submitted when it agrees with KSeF.

> **Status:** incoming invoices are pulled from KSeF every hour into KSeF Invoices, with their XML, and become Purchase Invoices of the Suppliers whose Tax ID is the seller's NIP: submitted when they agree with KSeF to the grosz. One with lines that match no Item becomes a draft of the lines that do, saying why: fix the Items and press Re-check, and it is completed and submitted (or add the rest yourself). Any other is left for you, with the reason, to make as a draft from its KSeF Invoice. Sending your own invoices to KSeF is planned only: see [ROADMAP.md](ROADMAP.md).

The site calls KSeF and the VAT white list only once its site config allows it (`bench --site <site> set-config -p integrations_live 1`, in the site's own config): a site restored or copied from another calls neither.

To start, make a KSeF Connection for your Company: the environment, the NIP, a KSeF token with the `InvoiceRead` permission (made in the Ministry's taxpayer app; it lasts up to a year) and, unless the token carries it, its Valid To as the app lists it, the date to pull from, and your input VAT account. Test Connection checks the token. The connection's form warns from 14 days before the token expires, and when no pull has succeeded for 6 hours; `ksef_bridge.status.get_status` gives the same to a workspace. Tick Make Purchase Invoices to have them made and submitted: only those that agree with KSeF are, and only on PROD (a DEMO connection's invoices are pulled and stored only, unless the site is in developer mode). One with lines whose Item isn't found, or whose unit, such as "op.", isn't one of the Item's, is made a draft of its other lines, Partly Copied: the draft's remarks, a comment on it and the KSeF Invoice list each line left out and how to make it match next time (give the Item the seller's code as its Supplier Part Number or the line's GTIN as a barcode, add the unit to the Item's Units of Measure); add those lines and submit it. The VAT is the invoice's in full, so once the lines are added the totals are KSeF's (you are warned if you submit it short). Any other (no line found at all, totals not the invoice's, a bank account not the Supplier's) is Not Copied, with the reason. It is tried again once you fix it (the Item, its units, or the Supplier's bank account), daily, and with the connection's Make Purchase Invoices; or its KSeF Invoice's Make Purchase Invoice makes it a draft for you to finish. A draft Partly Copied is its copy: nothing makes another while it stands; delete it and it is copied again. One whose unit price has more than 2 decimals, or that is due before it was issued, is Needs Review, for you to make by hand (a draft due on its issue date, for you to correct: Re-check doesn't submit it until you do). An invoice of a seller that no Supplier has as its Tax ID stays a KSeF Invoice only, No Supplier: create the Supplier (the KSeF Invoice's Create Supplier does it from the seller) and its invoices are picked up. Each line bills the Supplier's Purchase Receipt (or Purchase Order) of its Item still to bill, when one covers it. A Purchase Invoice you entered yourself, of the Supplier and with the invoice's number, keeps it from being copied, so it is never booked twice: the KSeF Invoice is Needs Review, naming it, and its Link Purchase Invoice links the two, saying what differs from KSeF and what is amiss with the bank account (or Ignore it). The Purchase Invoice is a copy: change, cancel, amend or (a draft) delete it as any, and the KSeF Invoice stays as KSeF holds it; once the copy is cancelled or deleted, Make Purchase Invoice Again on the KSeF Invoice copies it anew.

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

They call the shared workflows of [woocommerce_conduit](https://github.com/MrPondi/woocommerce_conduit/tree/version-16/.github/workflows), on the Frappe and ERPNext versions its `versions.yml` pins:

- CI: Installs this app on a fresh bench and runs its tests on every push to `version-16` and every pull request.
- Linters: Runs the pre-commit hooks and [Frappe Semgrep Rules](https://github.com/frappe/semgrep-rules) on every pull request, and [pip-audit](https://pypi.org/project/pip-audit/).
- Live tests: The tests that reach KSeF's DEMO and the VAT white list, by hand and weekly.

### License

gpl-3.0
