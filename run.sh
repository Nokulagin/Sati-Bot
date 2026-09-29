#!/usr/bin/env zsh
# Start the bot. Usage:
#   ./run.sh            # uses the token saved in .env, or asks for one
#   ./run.sh <token>    # uses (and saves) this token
#   ./run.sh --new      # asks for a new token even if one is saved
set -euo pipefail
cd "${0:A:h}"

token=""
if [[ "${1:-}" == "--new" ]]; then
  :
elif [[ -n "${1:-}" ]]; then
  token="$1"
elif [[ -f .env ]]; then
  token="$(sed -n 's/^BOT_TOKEN=//p' .env | tail -1)"
  [[ "$token" == "123456:ABC-your-token" ]] && token=""
fi

if [[ -z "$token" ]]; then
  read -rs "token?Paste your bot token: "
  echo
fi
token="${token//[[:space:]]/}"

if [[ ! "$token" =~ '^[0-9]+:[A-Za-z0-9_-]{30,}$' ]]; then
  echo "That doesn't look like a bot token (expected 123456789:AA...)." >&2
  exit 1
fi

# Save the token so next time ./run.sh just starts.
[[ -f .env ]] || cp .env.example .env 2>/dev/null || touch .env
if grep -q '^BOT_TOKEN=' .env; then
  sed -i '' "s|^BOT_TOKEN=.*|BOT_TOKEN=$token|" .env
else
  echo "BOT_TOKEN=$token" >> .env
fi
chmod 600 .env

command -v ffmpeg >/dev/null || { echo "ffmpeg is missing: brew install ffmpeg" >&2; exit 1; }

if [[ ! -x .venv/bin/python ]]; then
  echo "Creating virtualenv…"
  python3 -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
fi

exec .venv/bin/python bot.py
