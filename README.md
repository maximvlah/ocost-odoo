<picture>
  <source media="(prefers-color-scheme: dark)" srcset=".github/logo/ocost-dark.svg">
  <img src=".github/logo/ocost-light.svg" alt="Ocost" width="180">
</picture>

# Ocost for Odoo

Find every document in Odoo by its words and its meaning, scans too. Files go between Odoo and [Ocost](https://ocost.io) by themselves, both ways, and a supplier's invoice that reaches Ocost becomes a draft bill.

> [!NOTE]
> The addon is ready to look at. Connecting it to Ocost opens soon.

**Needs:** Odoo 19 (branch `19.0`) or Odoo 20 (branch `20.0`), Community or Enterprise, on your own server or Odoo.sh, and an Ocost account.

**Documentation:** [installing, connecting and using it](https://ocost.io/docs/en/odoo) ([auf Deutsch](https://ocost.io/docs/de/odoo)) and [the API behind it](https://ocost.io/docs/en/odoo-api).

| Module | Does |
| --- | --- |
| `ocost` | Connecting with a code, the sync, the search page, Ctrl K, a search on each partner, "In sync" |
| `ocost_account` | An invoice from Ocost becomes a draft vendor bill with its file, never posted |
| `ocost_purchase` | A delivery note goes on its receipt, a confirmation on its order |
| `ocost_documents` | Enterprise's Documents app: its files too, and the folder "Ocost" in it |

The last three install themselves where their app is.

## A bug, or a security problem

Report a bug as an issue: the version of Odoo, what you did, what happened, and the lines of Odoo's log that hold `Ocost:`. Leave out files, names and keys.

Report a security problem to hello@ocost.io, never in an issue. We answer there.

## Working here

You need Docker, [just](https://just.systems) and [uv](https://docs.astral.sh/uv/), and for the browser tests a Chromium (Playwright's, or name its folder in `CHROME_DIR`).

- `just test 19.0 community` runs the tests beside a small Ocost of their own (`ocost/tests/fake_ocost.py`). `just demo` starts Odoo with a made-up company, `just down` stops everything. Nothing here ever calls the real Ocost.
- `just check` runs what every pull request is checked with: ruff (format and lint), ty (types, against Odoo Community's own code) and OCA's rules. `just fix` puts right what the tools can. The tools come through uv, in the versions of `uv.lock`; the addon itself needs nothing Odoo doesn't bring.
- `enterprise` in place of `community` needs your own licensed copy of Odoo Enterprise: name the folder above its `19.0` in `ODOO_ENTERPRISE`. It is read and never written. None of it may be copied in here.
- `dev/install.sh <folder> <database>` puts the addon into an Odoo that runs with Docker Compose, after saving its database.

A change goes to `19.0` first and from there to `20.0`, with a test that fails without it.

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
