# Roadmap

The plan of `ksef_bridge`, by phase, with what is still to build. Phases 0 to 2 (the KSeF Connection, the pull into KSeF Invoices, draft Purchase Invoices) and the hook of phase 3 are built: CLAUDE.md's Architecture describes them. Each entry here says why it matters and where to start. Remove an entry in the commit that does it, and move its design into CLAUDE.md's Architecture.

## What it is for

KSeF (Krajowy System e-Faktur, the Ministry of Finance's National e-Invoice System) is where Polish VAT invoices between businesses are issued and received since 2026 (KSeF 2.0; mandatory to receive from 1 February 2026, to issue from 1 February or 1 April 2026 by size, the smallest from 2027: check the dates that apply with the accountant). Every invoice a supplier issues to the company is in KSeF, as FA(3) XML, with a KSeF number of its own.

This app reads the company's **incoming invoices** (the company as the buyer, KSeF's `Subject2`) and brings them into ERPNext: first as records of what KSeF holds, then as draft Purchase Invoices for the accountant. **Sending** the company's own invoices to KSeF is planned only (phase 4): it needs much testing and the accountant's decisions first.

It is a separate app from `polish_payments` on purpose: purchase invoices, not the shop's payments; it needs ERPNext only, not woocommerce_conduit, so it suits any Polish ERPNext company; and invoicing with legal effect is released and tested on its own. Supplier-specific data is `prestige_garden`'s, not this app's (phase 3).

## The KSeF API, as used

From the Ministry's documentation (`https://github.com/CIRFMF/ksef-docs`, with `open-api.json`; the OpenAPI pages are at `https://api-test.ksef.mf.gov.pl/docs/v2`). Every call below the app makes was tried on KSeF's TEST environment in December 2026, before the app stopped reaching TEST; the live tests (`tests/live`) try them on DEMO. Recheck the `api-changelog.md` before relying on the rest.

- **Environments:** TEST `https://api-test.ksef.mf.gov.pl/v2` (release candidates; self-signed certificates allowed, data shared with other integrators; not supported by the app), DEMO `https://api-demo.ksef.mf.gov.pl/v2` (pre-production), PROD `https://api.ksef.mf.gov.pl/v2` (legal effect).
- **Authentication with a KSeF token** (`client.py`): `POST /auth/challenge` → `POST /auth/ksef-token` with the `challenge`, `contextIdentifier` `{type: "Nip", value}`, `encryptedToken` (`{token}|{timestamp in ms}`, RSA-OAEP SHA-256 with the Ministry's `KsefTokenEncryption` key, Base64) and that key's `publicKeyId` (recommended; error 21470 means an unknown key: read the keys again and retry) → poll `GET /auth/rev2/{referenceNumber}` (status 100 in progress, 200 done; `GET /auth/{referenceNumber}` goes on 15 June 2027, and the client falls back to it only while rev2 is missing) → `POST /auth/token/redeem` (once only) → an access token and a refresh token, each with `validUntil` → `POST /auth/token/refresh`.
- **KSeF tokens** look like `{referenceNumber}|nip-{NIP}|…|{64 hex}`, sometimes with `exp-{YYYYMMDD}`; the app reads the reference and the NIP from it, and `validTo` from `GET /tokens/rev2/{referenceNumber}` (on PROD only from 1 January 2027; the Test Connection button reads it), else from the token's own `exp-YYYYMMDD` part when it has one. `validTo` is 90 days after `validFrom` by default, at most 365; a token past it fails with status 450. A token made in a session a token authenticated is `AwaitingApproval` until approved with a signature, so the app cannot renew its own token. The old `/tokens` endpoints go on 30 September 2027. At most 100 live tokens per context.
- **Listing invoices:** `POST /invoices/query/metadata` (`pageOffset`, `pageSize` at most 250, `sortOrder`), filters `subjectType` (`Subject1` seller, `Subject2` buyer, `Subject3` third party, `SubjectAuthorized`) and `dateRange` (`from`, `to`, `dateType` `PermanentStorage`, at most 3 months), with `restrictToPermanentStorageHwmDate`. The answer gives `hasMore`, `isTruncated` (past 10,000 records: carry on from the last record's date) and `permanentStorageHwmDate`. The high-water mark lags the newest invoices by minutes, so an invoice stored just now comes in the next run.
- **One invoice:** `GET /invoices/ksef/{ksefNumber}` gives its XML, and the headers `x-ms-meta-hash` (SHA-256, Base64), `-acquisition-date` and `-permanent-storage-date`.
- **Errors** come as `{"exception": {"exceptionDetailList": [...]}}`, or `{"status": ...}` on 429; `X-Error-Format: problem-details` asks for RFC 7807. 429 gives `Retry-After`.
- **Limits** (`limity/limity-api.md`, the same on PROD and DEMO): metadata queries 20 an hour and 16 a minute, invoice downloads 64 an hour and 16 a minute. `pull.py` keeps under them with an hourly budget in Redis.
- **Exports** (`POST /invoices/exports`, an AES-256 encrypted ZIP of XMLs and `_metadata.json`; at most 20 an hour) are not used: queries and downloads suffice for a few dozen invoices a day. See Later.

## Follow-ups of phases 0 to 2

- **A DEMO token for the live tests.** `tests/live/test_ksef_demo.py` is skipped until there is one: someone with the company's signature signs in to DEMO (the Ministry's taxpayer app, DEMO environment), makes a KSeF token with `InvoiceRead`, and puts it, with the NIP, in `development/live-tests.env` and the GitHub Environment `live` (`KSEF_DEMO_NIP`, `KSEF_DEMO_TOKEN`). It expires: renew it with PROD's.
- **Corrections, advance invoices and their settlements** (`KOR`, `ZAL`, `ROZ`, `KOR_ZAL`, `KOR_ROZ`) are stored and parsed, but not drafted: they are Needs Review, for a person. A correction would be a debit note (`is_return`, `return_against`) against the Purchase Invoice of the invoice it corrects (`corrected_ksef_number`), from the lines after the correction minus those before (`before_correction`); the accountant decides how advances are booked. Start in `purchase_invoice.py`'s `DRAFTABLE_TYPES`.
- **Rounding of a line's rate.** A line's rate is its net amount divided by its quantity, so a quantity like 3 can make the draft's net differ from the invoice's by a grosz; `check_totals` then comments on it. Worth fixing, if it happens with real suppliers, with a line discount or a rounding row.
- **Remembering an Item for a line without a code.** A picked Item is remembered on the Item (Item Supplier's part number) only when the line gives the seller's code; a seller without codes is picked again on every invoice. A match by description, per supplier, is a guess: only with the accountant's say.
- **Tests of a cancelled or amended Purchase Invoice.** Cancelling or deleting a drafted Purchase Invoice makes its KSeF Invoice New again (`release_ksef_invoice`); an amendment carries the `ksef_number` (Frappe copies no_copy fields when amending) and links it back on save (`link_ksef_invoice`). Neither has a test yet.
- **The supplier's payment terms.** The draft sets `due_date` from the invoice. A Supplier with a Payment Terms Template may give the draft a schedule of its own instead: try it, and ask the accountant whether the template or the invoice wins.
- **A workspace.** KSeF Connections and KSeF Invoices are reached from the search bar and the Purchase Invoice's link only. A workspace (Accounting's, or one of its own) with the invoices Needs Review and the token's expiry would help the accountant.
- **Subject3** (third-party invoices, the company as payer) and **SubjectAuthorized**: not pulled. Rare; once a day is enough, as the docs suggest.

## Phase 3: one supplier's extra data (in prestige_garden)

A supplier puts data of its own into its invoices, which `prestige_garden` keeps. `ksef_bridge` knows no supplier: it keeps every invoice's `DodatkowyOpis` pairs (the KSeF Invoice's Extra Data) and the XML, and calls the hook `ksef_invoice_stored` once a KSeF Invoice is stored (built: `store.py`'s `run_stored_hooks`).

- prestige_garden, still to build: for the supplier's NIP, reads its fields from the Extra Data rows (or from the XML, if they are elsewhere: `Zalacznik`, a line's description), and keeps them in a doctype or custom fields of its own, from the KSeF Invoice, and later the Purchase Invoice and its Items. Which supplier, which data, and where it goes: Open questions. Decided to build once real invoices of that supplier's are pulled from PROD, to see what they hold.

## Phase 4: sending the company's invoices to KSeF (plan only)

Not built until tested at length and agreed with the accountant.

The company's invoices are sent to KSeF today by the finance program that has kept its books for a while. The company has been moving off it one feature at a time, and invoicing from ERPNext is the last: once ERPNext sends its own invoices to KSeF, that program is retired. So this phase is where the app is headed, not an extra; it is planned only because a mistake in it has legal weight. Until it is done, the old program keeps sending, and nothing here may send the same invoice a second time.

### Which invoices are sent

- **Every submitted Sales Invoice, with or without the buyer's NIP** (decided), with no check of this app's. A consumer's invoice (no NIP) is submitted only once its fiscal receipt is printed, which is polish_payments' (below), so whatever is submitted may be sent. A consumer's goes with the buyer as `BrakID` (no identifier) in FA(3)'s `Podmiot2`.
- **Fiscal receipts are polish_payments'** (decided): it makes the shop's Sales Invoices once an order is paid in full, keeps a consumer's as a draft, and prints its receipt when staff submit it, through posnet_connector, the printer's app (which depends on polish_payments). This app knows no printer and keeps no fiscal state. The plan, first written here, is in polish_payments' ROADMAP.md ("Invoices once an order is paid in full, and their fiscal receipts").
- **The switch, per Company** (decided): "Send to KSeF", on the KSeF Connection. Until the old finance program is retired it is off: ERPNext's Sales Invoices are for the books, and customers still get the old program's.
  - **Off:** nothing is sent to KSeF and nothing is emailed. Invoices are submitted as usual.
  - **Off is off.** No cut-over date: the switch applies to the invoices submitted while it is on. An invoice submitted while it was off is never sent or emailed later.
  - **It goes on after polish_payments' switch** ("consumer invoices as drafts, printed on submit") **and off before it**, so that while this app sends, no consumer invoice is submitted without its receipt. It refuses to be turned on while polish_payments' (one for the whole site) is off (a soft check, when polish_payments is installed: this app doesn't depend on it), and polish_payments' refuses to be turned off while this one is on for any company. polish_payments' ROADMAP.md has the four states.
- **conduit's Order Import** makes and submits an invoice at payment today (`make_invoice`), a consumer's with no receipt. It must not invoice while polish_payments' switch is on (polish_payments' ROADMAP.md, Changes asked of woocommerce_conduit).

### Sending

- A submitted Sales Invoice made into FA(3) XML (seller, buyer, lines, VAT by rate, payment, the advance invoices it settles), checked against the Ministry's XSD before it is sent.
- Sent in an online session (`POST /sessions/online`: the invoice AES-256 encrypted, the key encrypted with the Ministry's `SymmetricKeyEncryption` key), its KSeF number and the UPO (official receipt) kept on the Sales Invoice; refused ones kept with KSeF's reasons.
- The printed invoice carries its KSeF number and the QR code ("KOD I") that verifies it; an invoice issued offline (offline24, a KSeF outage, an emergency) carries the second code ("KOD II", signed with a KSeF certificate) and is sent later.
- Corrections, advance invoices (faktura zaliczkowa, polish_payments' "Advance invoice when paid") and their final invoice. Invoices to consumers (B2C) are sent too (decided), each once its receipt is printed and it is submitted.
- **Emailing the invoice to the customer** is this app's (decided), as only it has the KSeF number and the QR code: once KSeF has accepted it, and only while the switch is on.

## Later

- **The company's own invoices, sent by the old finance program** (`Subject1`): until phase 4, pulling them would keep a KSeF Invoice of each sale too, and give an ERPNext Sales Invoice its KSeF number where one matches (by the invoice's number). Worth it if Sales Invoices are kept in ERPNext before phase 4; it is also the handover: the last invoice the old program sent is where ERPNext's numbering takes over. Read-only: it never sends.
- **Exports instead of queries**, when the volume asks for it: one export a run instead of a query and a download per invoice, under the same limits.
- **Certificate authentication** (KSeF certificates, XAdES): set aside, as the app would need a private key of its own (see the KSeF token in CLAUDE.md's Architecture). Reconsider it if the yearly token becomes a burden, or for phase 4's `Offline` certificate (QR code II). A KSeF certificate of type `Authentication` (EC P-256 recommended, or RSA 2048) is requested by someone signed in with XAdES (`/certificates/enrollments`, never in a token session). From 1 January 2027 on PROD it can be limited to one context (`OU=nip-…` in the CSR). The app would then sign the `AuthTokenRequest` (enveloped XAdES, `/auth/xades-signature`) with that key. KSeF checks its own certificates at once, without the OCSP/CRL wait that qualified ones have.

## Open questions

- **A library for phase 4?** Phases 1 and 2 use the app's own client (decided). PyPI has community KSeF 2.0 clients (`ksef2`; `ksef-client`), which would save the sessions' encryption and the UPO: look at them again for sending. PyPI has a package named `ksef`: hence the app's name.
- **Leaving the old finance program** (it sends the company's invoices to KSeF today; ERPNext's invoicing retires it, phase 4): which invoice types it issues (corrections, advances, B2C), its numbering series (ERPNext's must carry on without a gap or a clash), whether it also keeps the incoming invoices (so the pull runs beside it for a while and the two are compared), and what of its history is to be brought into ERPNext. Ask the accountant, with a cut-over date.
- **Phase 2, for the accountant** (the user decided: a person picks each seller's Supplier and ticks it for import; a line without an Item is Needs Review; the posting date is when KSeF received the invoice): is that posting date right for the books? Should a line without an Item fall back to a default expense item per supplier? Draft only, or submitted for some suppliers? Corrections and advances: how are they booked?
- **Phase 3:** which supplier (its NIP), which of its data, where in its invoices (`DodatkowyOpis`?), and what prestige_garden does with it. A real invoice of that supplier's from KSeF answers most of it.
