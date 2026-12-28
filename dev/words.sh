#!/usr/bin/env bash
# Writes the i18n/<module>.pot from the last Enterprise test's
# database, which has every module (ocost_purchase says nothing) (`just test <version> enterprise` first).
set -euo pipefail
version=$1
here=$(cd "$(dirname "$0")/.." && pwd)
enterprise=${ODOO_ENTERPRISE:-$here/../odoo-enterprise}/$version
out=$(mktemp -d)
chmod 777 "$out"
printf '[options]\naddons_path = /enterprise,/addons\ndb_host = ocost-odoo-db\ndb_user = odoo\ndb_password = odoo\n' >"$out/odoo.conf"
for module in ocost ocost_account ocost_expense ocost_documents ocost_bank; do
  docker run --rm --network ocost-odoo -v "$here:/addons:ro" -v "$enterprise:/enterprise:ro" -v "$out:/out" \
    --entrypoint odoo "ocost-odoo:$version" -c /out/odoo.conf --no-http --stop-after-init \
    -d "ocost-odoo-${version%.0}-enterprise${PART:+-test-$PART}" \
    --i18n-export "/out/$module.pot" --modules "$module"
  # Its dates alone would change it each time.
  sed '/^"POT-Creation-Date\|^"PO-Revision-Date/d' "$out/$module.pot" >"$here/$module/i18n/$module.pot"
done
