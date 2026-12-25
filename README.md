# Ocost for Odoo

Find every document in Odoo, scans too, by words and by meaning; files go between Odoo and Ocost by themselves.

One branch per Odoo version (`19.0`, `20.0`), Community and Enterprise, on an own server or Odoo.sh. Needs an Ocost account.

| Module | Does |
| --- | --- |
| `ocost` | Connecting with a code, the sync, the search page, Ctrl K, a search on each partner, "In sync" |
| `ocost_account` | An invoice from Ocost becomes a draft vendor bill with its file, never posted |
| `ocost_purchase` | A delivery note goes on its receipt, a confirmation on its order |
| `ocost_documents` | Enterprise's Documents app: its files too, and a folder "From Ocost" |

The last three install themselves where their app is.

## Working here

`just test 19.0 community|enterprise` runs the tests beside a small Ocost of their own (`ocost/tests/fake_ocost.py`), `just demo` starts a made-up company, `just lint` checks OCA's rules, `just down` stops everything. Docker and a Chromium for the tours (`CHROME_DIR`, else Playwright's) are needed. Nothing here ever calls the real Ocost.

Enterprise's code is read from `../odoo-enterprise/<version>` (`ODOO_ENTERPRISE`), mounted read-only. It is Odoo's: never copy any of it in here.

## How the sync works

- A person's transaction only adds a note to `ocost_outbox`, at its commit. No request leaves Odoo there.
- One scheduled job empties it: `ocost_file` has one line per attachment, and the job compares what Odoo has now with what Ocost was last told. Any line may be done again without harm.
- Another asks Ocost every minute what is new, a third compares both sides at night.
- Every result of the search passes Odoo's own access check on the file and on its record, as the person who asks.
- A copy of the database stops by itself: neutralized, under another name or `database.uuid`, or on another server.
