#!/usr/bin/env bash
# `odoo_source.sh`: Odoo Community's own Python, out of its public image, for
# the type check to read (`out/odoo/`, never committed). Enterprise's is never
# read here. The version is this branch's own, from the manifest.
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
version=$(sed -n 's/.*"version": "\([0-9]*\.[0-9]*\)\..*/\1/p' "$here/ocost/__manifest__.py")
to=$here/out/odoo
[[ -f $to/$version ]] && exit
rm -rf "$to"
mkdir -p "$to"
docker run --rm --entrypoint sh "odoo:$version" -c \
  'cd /usr/lib/python3/dist-packages && find odoo -name "*.py" | tar cf - -T -' | tar xf - -C "$to"
# `create` takes one dict too (`api.model_create_multi`); 18 doesn't say so.
sed -i 's/vals_list: list\[ValuesType\]/vals_list: ValuesType | list[ValuesType]/' "$to/odoo/models.py"
# Where Odoo itself finds the modules: under its own addons.
for module in "$here"/ocost*/; do ln -s "$module" "$to/odoo/addons/$(basename "$module")"; done
touch "$to/$version"
