#!/usr/bin/env bash
# The whole automatic check in one place, so it runs the same on the build machine and on any laptop:
#
#     bash ci/run_ci.sh
#
# What it proves (nothing real is touched: no exchange, no keys, no Telegram, no money, no server):
#   1. the exactly-pinned libraries (requirements.lock) install into a brand-new environment,
#   2. every automated test passes, and
#   3. the product itself starts and runs 300 simulated cycles offline and finishes cleanly.
#
# Safety by design:
#   - Everything is built in a throw-away folder that is deleted at the end (the project folder is not written to).
#   - The tests and the simulation run with an EMPTY environment, so a key or setting that happens to exist
#     on the build machine (it is shared with other projects) never reaches this code.
#   - It only reads the project. It never installs anything outside the throw-away folder.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
case "$(uname -s)" in
  Linux|Darwin) ;;
  *) echo "This check needs a Linux or macOS build machine (found: $(uname -s))."; exit 1 ;;
esac

BASE="${RUNNER_TEMP:-${TMPDIR:-/tmp}}"
mkdir -p "$BASE"
WORK="$(mktemp -d "$BASE/crypto-ci.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
mkdir -p "$WORK/home" "$WORK/tmp" "$WORK/data"

step() { printf '\n==== %s ====\n' "$1"; }

# --- 1. find a Python that is new enough -----------------------------------------------------------------------
step "1/4 Python"
PY=""
for candidate in python3.13 python3.12 python3.11 python3.10 python3; do
  if command -v "$candidate" >/dev/null 2>&1 \
     && "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
    PY="$(command -v "$candidate")"
    break
  fi
done
if [ -z "$PY" ]; then
  echo "ERROR: Python 3.10 or newer is not installed on this build machine (the desk needs 3.10+)."
  exit 1
fi
"$PY" --version

# --- 2. a brand-new environment with exactly the pinned libraries ----------------------------------------------
step "2/4 Install the pinned libraries into a fresh environment"
if ! "$PY" -m venv "$WORK/venv"; then
  echo "ERROR: could not create a virtual environment. On Debian/Ubuntu this usually means: sudo apt install python3-venv"
  exit 1
fi
"$WORK/venv/bin/python" -m pip install --disable-pip-version-check --quiet -r "$ROOT/requirements.lock"
"$WORK/venv/bin/python" -m pip list --disable-pip-version-check --format=freeze | wc -l | sed 's/^ *//; s/$/ libraries installed/'

# An empty environment: nothing from the build machine leaks in (other projects' keys, a stray TRADING_MODE, ...).
# JOURNAL_DB sends every file the run writes into the throw-away folder.
clean() {
  env -i \
    PATH="$WORK/venv/bin:$PATH" HOME="$WORK/home" TMPDIR="$WORK/tmp" \
    LANG=C.UTF-8 PYTHONUTF8=1 PYTHONDONTWRITEBYTECODE=1 \
    GIT_AUTHOR_NAME=ci GIT_AUTHOR_EMAIL=ci@example.invalid \
    GIT_COMMITTER_NAME=ci GIT_COMMITTER_EMAIL=ci@example.invalid \
    JOURNAL_DB="$WORK/data/journal.db" \
    "$@"
}

cd "$ROOT"

# --- 3. every automated test -----------------------------------------------------------------------------------
step "3/4 All automated tests"
clean python -m pytest -q -p no:cacheprovider

# --- 4. the product itself, offline ----------------------------------------------------------------------------
step "4/4 The product runs 300 simulated cycles offline"
clean python -m trader version
SMOKE_LOG="$WORK/smoke.log"
if ! clean python -m trader run --offline --cycles 300 --fast >"$SMOKE_LOG" 2>&1; then
  tail -n 40 "$SMOKE_LOG"
  echo "ERROR: the offline run stopped with an error."
  exit 1
fi
if grep -q "Traceback" "$SMOKE_LOG"; then
  grep -n -B2 -A12 "Traceback" "$SMOKE_LOG" | head -60
  echo "ERROR: the offline run printed an error trace."
  exit 1
fi
if ! grep -q "profit_factor" "$SMOKE_LOG"; then
  tail -n 40 "$SMOKE_LOG"
  echo "ERROR: the offline run did not finish with its performance summary."
  exit 1
fi
tail -n 14 "$SMOKE_LOG"

printf '\nALL GOOD: install, tests and the offline run all passed.\n'
