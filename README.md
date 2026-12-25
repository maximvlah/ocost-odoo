<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/logo/ocost-dark.svg">
  <img src=".github/logo/ocost-light.svg" alt="Ocost" width="180">
</picture>

# Ocost for Odoo

Find every document in Odoo, scans too, by words and by meaning; files go between Odoo and Ocost by themselves.

One branch per Odoo version (`19.0`, `20.0`), Community and Enterprise, on an own server or Odoo.sh. Needs an Ocost account.

**Documentation:** [ocost.io/docs/en/odoo](https://ocost.io/docs/en/odoo) · [Deutsch](https://ocost.io/docs/de/odoo) · [Ocost](https://ocost.io)

| Module | Does |
| --- | --- |
| `ocost` | Connecting with a code, the sync, the search page, Ctrl K, a search on each partner, "In sync" |
| `ocost_account` | An invoice from Ocost becomes a draft vendor bill with its file, never posted |
| `ocost_purchase` | A delivery note goes on its receipt, a confirmation on its order |
| `ocost_documents` | Enterprise's Documents app: its files too, and the folder "Ocost" in it |

The last three install themselves where their app is.

## Working here

`just test 19.0 community|enterprise` runs the tests beside a small Ocost of their own (`ocost/tests/fake_ocost.py`), `just demo` starts a made-up company, `just lint` checks OCA's rules, `just down` stops everything. Docker and a Chromium for the tours (`CHROME_DIR`, else Playwright's) are needed. Nothing here ever calls the real Ocost.

`dev/install.sh <folder> <database>` puts the addon into an Odoo that runs with Docker Compose, after saving its database.

Enterprise's code is read from `../odoo-enterprise/<version>` (`ODOO_ENTERPRISE`), mounted read-only. It is Odoo's: never copy any of it in here.

## How the sync works

- A person's transaction only adds a note to `ocost_outbox`, at its commit. No request leaves Odoo there.
- One scheduled job empties it: `ocost_file` has one line per attachment, and the job compares what Odoo has now with what Ocost was last told. Any line may be done again without harm.
- Another asks Ocost every minute what is new, a third compares both sides at night.
- A file from Ocost lies in the folder "Ocost" (in Documents on Enterprise, in the addon's own list on Community), with Ocost's folders below it; a supplier's invoice also becomes a draft bill. Odoo's administrators see them first and share them. Folders with people's papers, private contracts, bank statements and files Ocost could not read stay closed when the one above them is shared.
- An administrator of Odoo can read whatever Odoo stores, these files as well as Odoo's own pay slips.
- Deleted on one side means the trash on the other, never destroyed. Past 50 files in an hour and a tenth of all, the rest waits for an administrator ("In sync"); Ocost has the same brake for what Odoo deletes.
- What a person changed in Odoo stands: Ocost's change is taken only where Odoo's value is still the one it last told.
- The connection's key is sealed with a secret in the server's data folder, not in the database.
- Every result of the search passes Odoo's own access check on the file and on its record, as the person who asks.
- A copy of the database stops by itself: neutralized, under another name or `database.uuid`, or on another server.

## Licence

© 2026 Ocost. The code is under the [LGPL-3](LICENSE), which builds on the [GPL-3](COPYING). The Ocost name and logo are not: they are protected and all rights are reserved, see [TRADEMARKS.md](TRADEMARKS.md).
