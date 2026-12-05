#!/usr/bin/env bash
# End-to-end demo for reviewers.
#
# Starts from an EMPTY, separate database (your real data/connector.db is not
# touched), syncs the chats from SYNC_CHATS twice in a row and proves that the
# second run fetches nothing new and makes zero LLM calls. Everything is saved
# to demo/demo-run-<timestamp>.log.
#
# Cost: one LLM call per chat with messages today (first run only).
# The log contains chat titles and summaries: review it before committing.
set -uo pipefail
cd "$(dirname "$0")/.."
UV="${UV:-uv}"
STAMP="$(date +%Y-%m-%d_%H%M)"
LOG="demo/demo-run-$STAMP.log"
mkdir -p demo

export DB_PATH="data/demo/demo.db"
rm -f "$DB_PATH" "$DB_PATH-wal" "$DB_PATH-shm"

step() {
  echo
  echo "================================================================"
  echo "$1"
  echo "\$ tg-connector ${*:2}"
  echo "----------------------------------------------------------------"
  "$UV" run tg-connector "${@:2}"
}

{
  echo "Telegram MCP connector - end-to-end demo"
  echo "Run at: $(date '+%Y-%m-%d %H:%M %Z')   database: $DB_PATH (fresh)"
  step "0. Configuration (secret values are never printed)" check-config
  step "1. FIRST sync from an empty database (+ draft summaries for today)" \
       sync --include-today
  step "2. SECOND sync immediately: expect 0 new messages and 0 LLM calls" \
       sync --include-today
  step "3. THIRD sync, to be sure: still 0 / 0" sync --include-today
  step "4. Integrity check: duplicates, and cursors vs newest message on Telegram" verify
  step "5. Stored state per chat" status
  step "6. The daily summaries" summaries --all
  echo
  echo "================================================================"
  echo "7. Readable copy: Markdown files written after every sync"
  echo "\$ find data/demo/summaries -name '*.md' && cat data/demo/summaries/index.md"
  echo "----------------------------------------------------------------"
  find data/demo/summaries -name '*.md' | sort
  echo
  cat data/demo/summaries/index.md
} 2>&1 | tee "$LOG"

echo
echo "Saved: $LOG"
