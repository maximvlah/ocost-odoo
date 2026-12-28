# version: 19.0 | 20.0 (the branch's own), edition: community | enterprise

# Odoo with the addon, at http://localhost:8719 (enterprise 8819)
up version="19.0" edition="community":
    dev/odoo.sh {{version}} {{edition}} up

# The tests, on a database of their own; no network but 127.0.0.1
test version="19.0" edition="community":
    dev/odoo.sh {{version}} {{edition}} test

# A made-up company with files in German and English, and a small Ocost
demo version="19.0" edition="community":
    dev/demo.sh {{version}} {{edition}}

# Format, lint, types and OCA's rules, but a README in each module (there is one
# for all six) and `search([])` on a handful of rows
check:
    uv run ruff format --check .
    uv run ruff check .
    dev/odoo_source.sh
    uv run ty check
    uv run pylint --disable=C8112,W8163 ocost ocost_account ocost_purchase ocost_expense ocost_documents ocost_bank

# Puts the code in order as far as the tools can
fix:
    uv run ruff format .
    uv run ruff check --fix .

# Stops every container of this repository
down:
    dev/odoo.sh 19.0 community down

# The words to translate, from a running `just up` of Enterprise
words version="19.0":
    dev/words.sh {{version}}
