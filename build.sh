#!/usr/bin/env bash
# Labyrinth web app
#   ./build.sh          set up .venv and install dependencies
#   ./build.sh --run    set up, start the server, and open it in your browser
set -euo pipefail
cd "$(dirname "$0")"

PORT="${PORT:-8000}"
MODE="${1:-}"

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31mxx\033[0m %s\n' "$*" >&2; exit 1; }

ok_python() { "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; }

# Pick a Python: $PYTHON if set, else prefer Homebrew over Apple's built-in one.
if [[ -n "${PYTHON:-}" ]]; then
  PY="$PYTHON"
else
  PY=""
  BREW="$(command -v brew >/dev/null && brew --prefix || echo /opt/homebrew)"
  for cand in "$BREW/bin/python3.13" "$BREW/bin/python3.12" "$BREW/bin/python3.11" "$BREW/bin/python3" python3; do
    if command -v "$cand" >/dev/null 2>&1 && ok_python "$cand"; then PY="$cand"; break; fi
  done
fi
[[ -n "$PY" ]] && ok_python "$PY" || die "Python 3.9+ not found. Install it: brew install python@3.12"

# Recreate .venv if it's broken (e.g. its Python was removed)
if [[ -d .venv ]] && ! ok_python .venv/bin/python; then
  warn "Existing .venv is broken — recreating it"
  rm -rf .venv
fi
if [[ ! -d .venv ]]; then
  say "Creating .venv with $("$PY" --version)"
  "$PY" -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate
say "Installing dependencies"
python -m pip install --quiet --upgrade pip
python -m pip install --quiet -r requirements.txt

# Config
if [[ ! -f .env ]]; then
  cp .env.example .env
  warn "Created .env — open it and paste your Supabase anon key after SUPABASE_KEY="
elif ! grep -qE '^SUPABASE_KEY=.+' .env; then
  warn "SUPABASE_KEY is empty in .env — add your Supabase anon key"
fi

if ! grep -qE '^ANTHROPIC_API_KEY=.+' .env; then
  warn "ANTHROPIC_API_KEY is empty in .env — Claude models will be hidden (local Ollama only)"
fi

# Local AI check (optional when using Claude)
if ! command -v ollama >/dev/null; then
  say "Ollama not installed — fine if you only use Claude"
elif ! curl -sf http://localhost:11434/api/tags >/dev/null 2>&1; then
  say "Ollama isn't running — fine if you only use Claude (start it with: ollama serve)"
fi

if [[ "$MODE" == "--run" ]]; then
  URL="http://localhost:${PORT}"
  opener="$(command -v open || command -v xdg-open || true)"
  if [[ -n "$opener" ]]; then
    ( sleep 2; "$opener" "$URL" >/dev/null 2>&1 ) &
  fi
  export PORT
  exec python app.py
else
  say "Ready. Start Labyrinth with:  ./build.sh --run"
fi
