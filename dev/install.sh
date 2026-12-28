#!/usr/bin/env bash
# Installs the addon in an Odoo that runs with Docker Compose, or brings it up
# to date: `install.sh <its folder> <database>`. Run by hand, by whom the Odoo
# belongs to. It saves the database first, puts the six modules into the
# folder's `addons/`, installs them and starts Odoo again. Nothing goes to
# Ocost before an administrator connects in Odoo and presses Start.
set -euo pipefail
target=$(cd "${1:?the folder with the docker-compose.yml}" && pwd)
db=${2:?the database}
here=$(cd "$(dirname "$0")/.." && pwd)
modules=(ocost ocost_account ocost_purchase ocost_expense ocost_documents ocost_bank)
cd "$target"
[[ -d addons ]] || { echo "No folder addons/ in $target." >&2; exit 1; }

docker compose up -d db
until docker compose exec -T db pg_isready -q -U odoo; do sleep 1; done
version=$(docker compose exec -T db psql -U odoo -d "$db" -Atc \
  "SELECT latest_version FROM ir_module_module WHERE name = 'base'")
branch=${version%.*}
branch=${branch:0:4}
echo "Odoo $branch, database $db."

# The branch as it is committed, never what lies about in the working folder.
ref=$(git -C "$here" rev-parse --verify -q "origin/$branch" || git -C "$here" rev-parse --verify "$branch")
echo "The addon: $(git -C "$here" log -1 --format='%h %s' "$ref")"

backup="$target/before-ocost-$(date +%Y%m%d-%H%M%S).dump"
(umask 077; docker compose exec -T db pg_dump -U odoo -Fc "$db" >"$backup")
echo "Saved the database: $backup"

new=$(mktemp -d "$target/addons/.ocost-XXXXXX")
trap 'rm -rf "$new"' EXIT
git -C "$here" archive "$ref" "${modules[@]}" | tar -xf - -C "$new"
chmod -R u+rwX,go+rX,go-w "$new"
for module in "${modules[@]}"; do
  rm -rf "addons/$module"
  mv "$new/$module" "addons/$module"
done

docker compose stop odoo
# Those whose app is there install themselves beside `ocost`, but one that is
# new in an update doesn't.
new_ones=$(docker compose exec -T db psql -U odoo -d "$db" -Atc \
  "SELECT string_agg(',' || new.name, '') FROM ir_module_module app
   JOIN (VALUES ('hr_expense', 'ocost_expense'), ('account_accountant', 'ocost_bank'))
     new (app, name) ON new.app = app.name
   WHERE app.state = 'installed'")
list=$(IFS=,; echo "${modules[*]}")
if ! docker compose run --rm -T odoo odoo -d "$db" -i "ocost$new_ones" -u "$list" --no-http --stop-after-init --log-level=warn; then
  docker compose up -d odoo
  echo "The installation failed, see above; Odoo runs again. To go back:" >&2
  echo "  docker compose exec -T db pg_restore -U odoo -d $db --clean --if-exists < $backup" >&2
  exit 1
fi
docker compose up -d odoo
docker compose exec -T db psql -U odoo -d "$db" -Atc \
  "SELECT name || ': ' || state FROM ir_module_module WHERE name LIKE 'ocost%' ORDER BY name"
echo "Done. In Odoo: Ocost > Settings > Connect to Ocost."
