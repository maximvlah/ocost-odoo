# version: 19.0 | 20.0 (the branch's own), edition: community | enterprise

# Odoo with the addon, at http://localhost:8190 (enterprise 8195)
up version="19.0" edition="community":
    dev/odoo.sh {{version}} {{edition}} up

# The tests, on a database of their own; no network but 127.0.0.1
test version="19.0" edition="community":
    dev/odoo.sh {{version}} {{edition}} test

# A made-up company with files in German and English, and a small Ocost
demo version="19.0" edition="community":
    dev/demo.sh {{version}} {{edition}}

# OCA's rules
lint:
    uvx --from ruff==0.14.8 ruff check .
    uvx --from ruff==0.14.8 ruff format --check .
    uvx --with setuptools --from pylint-odoo==9.3.20 pylint --rcfile .pylintrc ocost ocost_account ocost_purchase ocost_documents

# Stops every container of this repository
down:
    dev/odoo.sh 19.0 community down
