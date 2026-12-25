#!/bin/sh
set -eu
cd "$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"

if [ ! -f tests/media/index.json ]; then
    echo "Generating local test media ..."
    .venv/bin/python tests/gen_media.py
fi

TMPDIR=$(mktemp -d "${TMPDIR:-/tmp}/ttlive-tests.XXXXXXXX")
export TMPDIR
trap 'rm -rf -- "$TMPDIR"' EXIT
export PYTHONDONTWRITEBYTECODE=1
export PYTHONUNBUFFERED=1

.venv/bin/python -B -m unittest discover -s tests -p 'test_*.py' -v
.venv/bin/python -B tests/test_all.py
