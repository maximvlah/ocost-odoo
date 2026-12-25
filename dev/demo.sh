#!/usr/bin/env bash
# `demo.sh <version> <edition>`: Odoo with a made-up company and a small Ocost.
set -euo pipefail
version=$1 edition=$2
here=$(cd "$(dirname "$0")/.." && pwd)
rm -rf "$here/out/demo"
mkdir -p "$here/out/demo"
export OCOST_SERVER=http://ocost-odoo-fake:8090
"$here/dev/odoo.sh" "$version" "$edition" up
docker run --rm --user "$(id -u):$(id -g)" -v "$here/dev:/dev-files:ro" -v "$here/out/demo:/out" --entrypoint python3 \
  "ocost-odoo:$version" /dev-files/demo_files.py /out
order=$("$here/dev/odoo.sh" "$version" "$edition" shell <"$here/dev/demo.py" | sed -n 's/.*ORDER //p')
sed -i "s/@keller/$order/" "$here/out/demo/texts.json"
docker rm -f ocost-odoo-fake >/dev/null 2>&1 || true
docker run -d --rm --name ocost-odoo-fake --network ocost-odoo -p 127.0.0.1:8290:8090 \
  -v "$here/ocost/tests:/fake:ro" -v "$here/out/demo:/demo:ro" --entrypoint python3 "ocost-odoo:$version" \
  /fake/fake_ocost.py --host 0.0.0.0 --port 8090 --base http://localhost:8290 --texts /demo/texts.json \
  --arrives /demo >/dev/null
echo "Its small Ocost: http://localhost:8290 (POST /arrive?name=R-20884.pdf lets a file arrive there)"
