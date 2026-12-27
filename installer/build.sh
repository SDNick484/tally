#!/bin/sh
# Writes dist/setup-tally.sh: setup-head.sh, the app as a base64 tarball, and a call to
# main. The same sources always give the same bytes: Python writes the tar with every
# header field fixed, and it is not compressed, because compressors differ by version.

set -eu
cd "$(dirname "$0")/.."

# One file per line.
PAYLOAD_FILES="
LICENSE
deploy/tally.initd
tally/__init__.py
tally/__main__.py
tally/admin_api.py
tally/alerts.py
tally/app.py
tally/auth.py
tally/cycle.py
tally/db.py
tally/history.py
tally/mcp.py
tally/notify.py
tally/page.py
tally/settings.py
tally/static/app.css
tally/summary.py
tally/sync.py
tally/templates/history.html
tally/templates/index.html
"

mkdir -p dist
out=dist/setup-tally.sh
tmp=$out.tmp
trap 'rm -f "$tmp"' EXIT

{
	cat installer/setup-head.sh
	printf '\npayload() {\n\tbase64 -d <<'\''PAYLOAD'\''\n'
	# shellcheck disable=SC2086 # split the list into arguments
	"${PYTHON:-python3}" - $PAYLOAD_FILES <<'PY'
import base64
import io
import sys
import tarfile

files = sorted(sys.argv[1:])
# Every folder above a file, not only its parent; sorting puts a folder before what is in it.
folders = set()
for name in files:
    parts = name.split("/")[:-1]
    folders.update("/".join(parts[: depth + 1]) for depth in range(len(parts)))
folders = sorted(folders)


def entry(name, kind, mode, size=0):
    info = tarfile.TarInfo(name)
    info.type, info.mode, info.size = kind, mode, size
    info.mtime = info.uid = info.gid = 0
    info.uname = info.gname = "root"
    return info


buffer = io.BytesIO()
with tarfile.open(fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT) as tar:
    for name in folders:
        tar.addfile(entry(name, tarfile.DIRTYPE, 0o755))
    for name in files:
        with open(name, "rb") as source:
            data = source.read()
        tar.addfile(entry(name, tarfile.REGTYPE, 0o644, len(data)), io.BytesIO(data))
sys.stdout.write(base64.encodebytes(buffer.getvalue()).decode("ascii"))
PY
	printf 'PAYLOAD\n}\n\nmain "$@"\n'
} >"$tmp"

chmod 0755 "$tmp"
mv "$tmp" "$out"
echo "wrote $out"
