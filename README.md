<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/logo/ocost-dark.svg">
  <img src=".github/logo/ocost-light.svg" alt="Ocost" width="180">
</picture>

# Ocost for Odoo

Find every document in Odoo by its words and its meaning, scans too. Files go between Odoo and [Ocost](https://ocost.io) by themselves, both ways, and a supplier's invoice that reaches Ocost becomes a draft bill.

> [!NOTE]
> The addon is ready to look at. Connecting it to Ocost opens soon.

**Needs:** Odoo 18, 19 or 20 (branches `18.0`, `19.0` and `20.0`), Community or Enterprise, on your own server or Odoo.sh, and an Ocost account.

**Documentation:** [installing, connecting and using it](https://ocost.io/docs/en/odoo) ([auf Deutsch](https://ocost.io/docs/de/odoo)) and [the API behind it](https://ocost.io/docs/en/odoo-api).

| Module | Does |
| --- | --- |
| `ocost` | Connecting with a code, the sync, the search page, which reads a sentence ("invoices in dollars"), has the filters and groups of Ocost's own files and says why each match is one, Ctrl K, a search on each partner, "In sync" |
| `ocost_account` | An invoice from Ocost becomes a draft vendor bill with its file, never posted. If the settings say so: older ones too, customer invoices, and suppliers and customers Odoo doesn't have |
| `ocost_purchase` | A delivery note goes on its receipt, a confirmation on its order |
| `ocost_expense` | What somebody paid with their own money becomes their draft expense with its receipt, never a bill |
| `ocost_documents` | Enterprise's Documents app: its files too, and the folder "Ocost" in it |
| `ocost_bank` | Enterprise's bank matching: beside a payment nothing is booked for, what it was for: one bill, several, or one less its discount. A dialog compares them and finds another document or payment. Draft bills in one click, never posted. Odoo 18 matches posted bills only: post the draft, then match it |

The last five install themselves where their app is. One that comes new with an update doesn't: where Expenses was there before, install "Receipts to Expenses" in Apps once, and where Accounting was, "Documents for Bank Payments".

## What goes over

Ocost and Odoo exchange the documents, where they lie and what the books say of them. Files of Odoo's people and payroll apps never go to Ocost, and nobody can switch that on.

Older invoices stay in the folder until an administrator sets a day under "Older invoices from", in Ocost's settings. Each becomes one draft, however often it runs or the day is changed. A draft somebody deletes isn't made again, and its file goes back to the folder. Customer invoices keep their own number, those written in Ocost too. A supplier or customer is added only with a VAT ID Ocost is certain of or a company number whose check digit is right (Ukraine's ЄДРПОУ, a Czech IČO), kept as the Company ID, and found again by it.

A supplier or customer without a picture gets its logo from Ocost, unless "Logos of suppliers and customers" is switched off. A picture you set or remove stays as you left it, and none goes to Ocost.

Payments go over only from bank accounts where an administrator switches on "Find bills with Ocost", in the account's journal. It is off everywhere at first.

| Goes to Ocost | Comes to Odoo | Never goes over |
| --- | --- | --- |
| The account's payments of the last 12 months and each new one: day, amount, text, the other side's name and IBAN. Salaries are among them | Which documents a payment was for, and why | Other bank accounts, balances, access to a bank |
| Whether it is matched in Odoo, and with which files | | |

- Ocost only suggests. A person matches, and Odoo's own matching stays as it is.
- Without the switch the addon compares amounts, names and numbers itself, and no payment goes over.
- Switched off again, Ocost deletes the payments that came from here.

Of people's expenses names go over too. Of what somebody paid with their own money and handed in through Ocost:

| Comes to Odoo | Goes to Ocost | Never goes over |
| --- | --- | --- |
| The person's name and work email | That their expense is posted, refused or paid back, and the day | Anyone's bank details |
| The name of who approved it | Its description, date and amount | Expenses people enter in Odoo that Ocost doesn't know |
| Supplier, number, amounts, project and cost centre | | People without an expense |

- The employee is the one with exactly that work email, never one of the same name. Without one no expense is made; "In sync" says why, and it is made once an employee has the address.
- Whoever may see the receipt in Odoo may read the name beside it.
- Expenses arrive as drafts. The addon never submits, approves, posts or pays one, and never writes over what a person changed.
- Without the Expenses app the file says whose expense it is, and no bill is made.

## A bug, or a security problem

Report a bug as an issue: the version of Odoo, what you did, what happened, and the lines of Odoo's log that hold `Ocost:`. Leave out files, names and keys.

Report a security problem to business@ocost.de, never in an issue. We answer there.

## Working here

You need Docker, [just](https://just.systems) and [uv](https://docs.astral.sh/uv/), and for the browser tests a Chromium (Playwright's, or name its folder in `CHROME_DIR`).

- `just test 18.0 community` runs the tests beside a small Ocost of their own (`ocost/tests/fake_ocost.py`). `just demo` starts Odoo with a made-up company, `just down` stops everything. Nothing here ever calls the real Ocost.
- `just check` runs what every pull request is checked with: ruff (format and lint), ty (types, against Odoo Community's own code) and OCA's rules. `just fix` puts right what the tools can. The tools come through uv, in the versions of `uv.lock`; the addon itself needs nothing Odoo doesn't bring.
- `enterprise` in place of `community` needs your own licensed copy of Odoo Enterprise: name the folder above its `18.0` in `ODOO_ENTERPRISE`. It is read and never written. None of it may be copied in here.
- `dev/install.sh <folder> <database>` puts the addon into an Odoo that runs with Docker Compose, after saving its database.

A change goes to `19.0` first and from there to `18.0` and `20.0`, with a test that fails without it.

## How the sync works

The documentation says what goes where, who sees it and what deleting does. This is what the code rests on:

- A person's transaction only adds a note to `ocost_outbox`, at its commit. No request leaves Odoo there.
- One scheduled job empties it: `ocost_file` has one line per attachment, and the job compares what Odoo has now with what Ocost was last told. Any line may be done again without harm.
- Another asks Ocost every minute what is new, a third compares both sides at night.
- What a person changed in Odoo stands: Ocost's change is taken only where Odoo's value is still the one it last told.
- The connection's key is sealed with a secret in the server's data folder, not in the database.
- Every result of the search passes Odoo's own access check on the file and on its record, as the person who asks.
- A copy of the database stops by itself: neutralized, under another name or `database.uuid`, or on another server.

## Licence

© 2026 Ocost. The code is under the [LGPL-3](LICENSE), which builds on the [GPL-3](COPYING). The Ocost name and logo are not: they are protected and all rights are reserved, see [TRADEMARKS.md](TRADEMARKS.md).
