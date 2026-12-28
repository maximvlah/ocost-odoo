#!/usr/bin/env bash
# One Odoo for this repository: `odoo.sh <version> <edition> <up|test|demo|shell|down> …`.
# Its containers, ports (on 127.0.0.1 alone) and volumes are its own.
set -euo pipefail
version=$1 edition=$2 what=$3
shift 3
here=$(cd "$(dirname "$0")/.." && pwd)
enterprise=${ODOO_ENTERPRISE:-$here/../odoo-enterprise}/$version
image=ocost-odoo:$version
name=ocost-odoo-${version%.0}-$edition
port=87${version%.0}
[[ $edition == enterprise ]] && port=88${version%.0}
modules=ocost,ocost_account,ocost_purchase,ocost_expense
apps=account,purchase_stock,sale_management,project,hr_expense
paths=/addons
mounts=(-v "$here:/addons:ro")
if [[ $edition == enterprise ]]; then
  # Odoo's own code, read where it lies and never copied here.
  [[ -d $enterprise ]] || { echo "No Enterprise in $enterprise: name it in ODOO_ENTERPRISE." >&2; exit 1; }
  mounts+=(-v "$enterprise:/enterprise:ro")
  paths=/enterprise,/addons
  modules+=,ocost_documents,ocost_bank
  apps+=,documents,account_accountant,web_enterprise
fi
chrome=${CHROME_DIR:-$(ls -d "$HOME"/.cache/ms-playwright/chromium-*/chrome-linux* 2>/dev/null | tail -1)}
[[ -n $chrome ]] && mounts+=(-v "$chrome:/chrome:ro")

docker image inspect "$image" >/dev/null 2>&1 ||
  docker build -q -t "$image" --build-arg VERSION="$version" "$here/dev" >/dev/null
docker network inspect ocost-odoo >/dev/null 2>&1 || docker network create ocost-odoo >/dev/null
if ! docker container inspect ocost-odoo-db >/dev/null 2>&1; then
  docker run -d --name ocost-odoo-db --network ocost-odoo -v ocost-odoo-db:/var/lib/postgresql/data \
    -e POSTGRES_USER=odoo -e POSTGRES_PASSWORD=odoo -e POSTGRES_DB=postgres postgres:17.10 >/dev/null
fi
docker start ocost-odoo-db >/dev/null
until docker exec ocost-odoo-db pg_isready -qU odoo -h 127.0.0.1; do sleep 0.3; done

run=(docker run --rm --network ocost-odoo --cpus 4 --memory 6g "${mounts[@]}"
  -e HOST=ocost-odoo-db -e USER=odoo -e PASSWORD=odoo --shm-size 1g
  # Never the real Ocost: the small one of dev/demo.sh, else nobody.
  -e OCOST_SERVER="${OCOST_SERVER:-http://127.0.0.1:9}")
[[ ${OCOST_SERVER:-} == *ocost.io* ]] && { echo "Not the real Ocost." >&2; exit 1; }
# `--dev` makes the addon take that address.
odoo=(odoo --addons-path "$paths" -d "$name" --dev=xml)

case $what in
up)
  docker rm -f "$name" >/dev/null 2>&1 || true
  "${run[@]}" -v "$name:/var/lib/odoo" "$image" "${odoo[@]}" -i "$apps,$modules" -u ocost --without-demo=all --stop-after-init --log-level=warn
  "${run[@]}" -d --name "$name" -v "$name:/var/lib/odoo" -p "127.0.0.1:$port:8069" \
    "$image" "${odoo[@]}" ${WORKERS:+--workers "$WORKERS"} --proxy-mode >/dev/null
  echo "http://localhost:$port (admin / admin)"
  ;;
test)
  # A database made with the apps once, copied for every run.
  if ! docker exec ocost-odoo-db psql -U odoo -d postgres -Atc "select 1 from pg_database where datname='$name-apps'" | grep -q 1; then
    "${run[@]}" "$image" odoo --addons-path "$paths" -d "$name-apps" -i "$apps" --stop-after-init --log-level=warn
  fi
  docker exec ocost-odoo-db dropdb -U odoo --if-exists "$name-test"
  docker exec ocost-odoo-db createdb -U odoo -T "$name-apps" "$name-test"
  tags=${TAGS:-/ocost,/ocost_account,/ocost_purchase,/ocost_expense,/ocost_documents,/ocost_bank}
  "${run[@]}" "$image" odoo --addons-path "$paths" -d "$name-test" -i "$modules" \
    --test-tags "$tags" --stop-after-init --log-level=warn --log-handler odoo.tests:INFO --log-handler odoo.addons.ocost:INFO "$@"
  ;;
shell)
  "${run[@]}" -i -v "$name:/var/lib/odoo" "$image" odoo shell --addons-path "$paths" -d "$name" --dev=xml --log-level=warn "$@"
  ;;
down)
  docker rm -f $(docker ps -aq --filter name=ocost-odoo) 2>/dev/null || true
  ;;
esac
