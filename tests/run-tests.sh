#!/bin/sh
# One-button self-test. It uses a temporary data folder and pretend AI: your stories and settings are not touched.
cd "$(dirname "$0")/.." || exit 1
if [ -x .venv/bin/python ]; then PY=.venv/bin/python; else PY=python3; fi
"$PY" tests/selftest.py "$@"
code=$?
if [ -t 0 ]; then printf '\nPress Enter to close.'; read -r _; fi
exit $code
