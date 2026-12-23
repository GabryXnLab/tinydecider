#!/usr/bin/env bash
# Verifica di ai-stack: compila gli script Python, valida docker-compose, lancia i test.
#   scripts/agent/verify.sh
set -uo pipefail
cd "$(dirname "$0")/../.."
rc=0
run() { echo "▶ $*"; out=$("$@" 2>&1) || { rc=1; echo "$out" | tail -40; }; }

[ -x .venv/bin/python ] || run uv venv .venv
run uv pip install -q --python .venv/bin/python -r services/system-one/requirements.txt pytest pyyaml aiohttp jinja2

mapfile -t py < <(find services scripts -name '*.py' -not -path '*/__pycache__/*' | sort)
[ ${#py[@]} -gt 0 ] && run .venv/bin/python -m py_compile "${py[@]}"
run docker compose config -q
run scripts/agent/pubblico.sh
[ -d tests ] && run .venv/bin/pytest tests -q
exit $rc
