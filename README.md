# Telegram MCP Connector

An MCP server that connects Claude to **your own Telegram account** (groups and
direct messages). It syncs new messages into a local SQLite database, builds
**short daily summaries per chat** with Claude, and lets Claude list chats, read
messages and (with your confirmation) send messages.

- **Incremental and exact:** each run fetches only messages newer than the last
  stored one. Repeated, missed or overlapping runs give **no duplicates and no
  gaps** (see [How "no duplicates, no gaps" works](#how-no-duplicates-no-gaps-works)).
- **Cheap:** a day is summarized once. Re-running a sync costs **0 LLM calls**
  when nothing changed; noise ("ok", "+", stickers) is filtered before the LLM.
- **Two ways to sync:** automatically every day at 09:00 (macOS launchd; or
  every N hours with `SYNC_INTERVAL_HOURS`), and on demand by asking Claude
  ("sync my Telegram"), via the `sync_now` tool.
- **Readable storage:** summaries are also written as Markdown files, one per
  chat per day, with an `index.md` (refreshed after every sync); all data lives
  in one SQLite file you can open with any SQLite viewer.

Stack: Python 3.12, [Telethon](https://docs.telethon.dev) (user client),
the official [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk),
SQLite, the [Anthropic API](https://docs.anthropic.com) for summaries.

---

## Contents

1. [Data flow](#data-flow)
2. [Setup, step by step](#setup-step-by-step)
3. [Using it from Claude (MCP tools)](#using-it-from-claude-mcp-tools)
4. [Command line](#command-line)
5. [How "no duplicates, no gaps" works](#how-no-duplicates-no-gaps-works)
6. [Summaries and cost control](#summaries-and-cost-control)
7. [Example output](#example-output)
8. [Storage](#storage)
9. [Privacy and security](#privacy-and-security)
10. [Design decisions and trade-offs](#design-decisions-and-trade-offs)
11. [Demo](#demo)
12. [Tests](#tests)
13. [Limitations and possible improvements](#limitations-and-possible-improvements)

---

## Data flow

```mermaid
flowchart LR
    subgraph Triggers
        A["launchd<br/>daily 09:00<br/>or every N h"]
        B["Claude: sync_now"]
        C["CLI: tg-connector sync"]
    end

    A --> L
    B --> L
    C --> L

    L{"sync lock<br/>(one run at a time)"} --> S["select chats<br/>SYNC_CHATS / kinds<br/>minus exclusions"]
    S --> F["fetch messages<br/>id > cursor"]
    TG[("Telegram<br/>(Telethon user client)")] --> F
    F --> W["write batch + move cursor<br/>in ONE transaction"]
    W --> DB[("SQLite<br/>messages, sync_state")]
    DB --> P["days needing a summary<br/>(new messages since last summary)"]
    P --> N["noise filter<br/>(ok, +, stickers, service)"]
    N --> LLM["Claude API<br/>JSON summary"]
    LLM --> SUM[("SQLite<br/>daily_summaries")]
    SUM --> G["Claude: get_summaries"]
    SUM --> MD["Markdown export<br/>data/summaries/DAY/chat.md<br/>+ index.md"]
```

The same flow as text:

```
trigger (launchd: 09:00 or every N h | sync_now tool | CLI)
  └─ take the "sync" lock  ── busy? → "already running", nothing done
       ├─ INGEST, per chat:
       │    Telegram ──(messages with id > cursor, oldest first, batches of 100)──►
       │    one SQLite transaction: insert batch (ignore exact repeats) + cursor = max id
       └─ SUMMARIZE, per (chat, day) that has messages newer than its summary:
            stored messages ─► noise filter ─► Claude (structured JSON) ─► daily_summaries
            (today only if asked; finished days once; empty days without an LLM call)
       └─ EXPORT: daily_summaries ─► data/summaries/<day>/<chat>.md + index.md
            (rewrites only changed files, removes stale ones: same result every run)
  └─ release the lock
```

Ingest, summarize and export run under **one** lock, so a scheduled run and a
manual `sync_now` can never work on the same data at the same time.

---

## Setup, step by step

Tested on macOS (Apple Silicon). The scheduler uses launchd, so it is macOS
only; everything else works on any OS with Python 3.11+.

### 1. Install uv and the project

[uv](https://docs.astral.sh/uv/) installs Python and the dependencies:

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Open a new terminal (so `uv` is on PATH), then in the project folder:

```bash
uv python install 3.12
```

```bash
uv sync --extra dev
```

```bash
uv run pytest -q
```

All tests should pass. They use fakes: no Telegram account or API key needed.

### 2. Get the keys

| Key | Where to get it |
| --- | --- |
| `TG_API_ID`, `TG_API_HASH` | <https://my.telegram.org> → *API development tools* → create an app (any name). |
| `TG_PHONE` | Your Telegram phone number in international format, e.g. `+380...`. |
| `ANTHROPIC_API_KEY` | <https://console.anthropic.com> → *API keys*. Needs a little credit. |

### 3. Create `.env`

```bash
cp .env.example .env
```

```bash
open -e .env
```

Paste the values after the `=` signs (no quotes, no spaces). `.env` is in
`.gitignore` and is never committed. Then check it (values are never printed,
only "set" / "missing"):

```bash
uv run tg-connector check-config
```

All settings:

| Variable | Default | Meaning |
| --- | --- | --- |
| `TG_API_ID`, `TG_API_HASH`, `TG_PHONE` | — | Telegram app credentials and your phone. |
| `TG_SESSION_PATH` | `data/telegram.session` | Login session file (acts like a password, file mode 600). |
| `ANTHROPIC_API_KEY` | — | For summaries. Not needed for sync without summaries. |
| `ANTHROPIC_MODEL` | `claude-haiku-5-5` | Model for summaries. `claude-sonnet-5-5` or `claude-opus-5-5` for richer summaries at a higher price (see [trade-offs](#design-decisions-and-trade-offs)). |
| `ANTHROPIC_EFFORT` | `medium` | `low` / `medium` / `high` / `xhigh` / `max`: cost vs depth. |
| `DB_PATH` | `data/connector.db` | SQLite database. |
| `SYNC_CHATS` | empty | Comma-separated chat ids to sync. Empty = all chats of `SYNC_KINDS`. |
| `SYNC_KINDS` | `dm,group,supergroup` | Used when `SYNC_CHATS` is empty. Also: `channel`, `bot`. |
| `SYNC_DAILY_AT` | `09:00` | Time of the daily sync, in `SUMMARY_TIMEZONE`. |
| `SYNC_INTERVAL_HOURS` | empty | Empty = once a day at `SYNC_DAILY_AT`. A number 1–24 = sync every N hours instead (then `SYNC_DAILY_AT` is unused). Re-run `schedule install` after changing. |
| `INITIAL_BACKFILL_DAYS` | `3` | How far back the **first** sync of a chat goes. |
| `SUMMARY_TIMEZONE` | `UTC` | Where a "day" starts and ends (`.env.example` sets `Europe/Kyiv`). |
| `LOG_LEVEL` | `INFO` | `DEBUG` for more detail. |

Relative paths are resolved against the folder that contains `.env`.

### 4. Log in to Telegram (once)

```bash
uv run tg-connector login
```

Telegram sends a code to your Telegram app (not SMS). Type it in. If you have
two-step verification, you are asked for that password too. **The password is
not shown while you type** (no dots, no stars): this is normal, type it and
press Enter. The session is saved to `TG_SESSION_PATH`; you won't need to log in
again.

### 5. Choose the chats

```bash
uv run tg-connector list-chats --limit 50
```

Copy the ids of the chats you want into `SYNC_CHATS` in `.env` (or leave it
empty to sync all DMs and groups). Bank and Telegram service chats are never
synced even if listed (see [Privacy](#privacy-and-security)); `sync` names
the ones it skipped.

### 6. First sync

```bash
uv run tg-connector sync --include-today
```

This fetches the last `INITIAL_BACKFILL_DAYS` days, then summarizes. Run it
again: it reports **0 new messages and 0 LLM calls**. Read the result:

```bash
uv run tg-connector summaries --all
```

```bash
uv run tg-connector verify
```

### 7. Daily schedule (macOS)

```bash
uv run tg-connector schedule install
```

```bash
uv run tg-connector schedule run-now
```

```bash
uv run tg-connector schedule status
```

The job runs `tg-connector sync` every day at `SYNC_DAILY_AT` (or every
`SYNC_INTERVAL_HOURS` hours, if set); its output goes to
`data/logs/daily-sync.log`. If the Mac is asleep at that time, launchd runs it on
wake (missed runs are merged into one). Remove it with `schedule uninstall`.

> **macOS permission prompt.** If the project is inside `~/Documents`,
> `~/Desktop` or `~/Downloads`, macOS asks once whether Python may access that
> folder. Until you click **Allow**, the background job waits silently (status
> shows it running, the log stays empty). If you missed the prompt, enable it in
> *System Settings → Privacy & Security → Files and Folders*, or keep the project
> outside these folders.

### 8. Connect Claude Desktop

Open *Claude Desktop → Settings → Developer → Edit Config*, and add the server
to `claude_desktop_config.json` (template:
[examples/claude_desktop_config.json](examples/claude_desktop_config.json)):

```json
{
  "mcpServers": {
    "telegram": {
      "command": "/ABSOLUTE/PATH/TO/uv",
      "args": ["--directory", "/ABSOLUTE/PATH/TO/telegram-mcp-connector",
               "run", "tg-connector", "serve"]
    }
  }
}
```

`which uv` prints the path to `uv`. Restart Claude Desktop; the *telegram*
tools appear in the tools menu. For Claude Code:

```bash
claude mcp add telegram -- uv --directory /ABSOLUTE/PATH/TO/telegram-mcp-connector run tg-connector serve
```

---

## Using it from Claude (MCP tools)

| Tool | What it does | Cost |
| --- | --- | --- |
| `get_summaries(date_from?, date_to?, chat_id?, include_empty?)` | Stored daily summaries. The cheap way to recall context. | free |
| `sync_status()` | Per-chat cursors, message counts, days waiting for a summary, whether a sync is running. | free |
| `sync_now(include_today?, chat_ids?)` | The "sync button": fetch new messages, summarize finished days, refresh the Markdown files. `include_today=true` also drafts today's summary. | LLM only for days with new messages |
| `list_chats(kind?, limit?)` | Your dialogs (excluded chats hidden). | free |
| `get_messages(chat_id, limit?)` | Latest messages of a chat, live from Telegram (max 100). | free |
| `send_message(chat_id, text, reply_to_message_id?)` | Sends **as you**. Claude is instructed to show the exact text and recipient and wait for your confirmation. | free |

Example prompts: *"What happened in my work chats yesterday?"*, *"Sync Telegram
and include today"*, *"Any open action items for me this week?"*.

Message text returned by the tools is marked as untrusted data, so Claude does
not follow instructions written inside chat messages.

---

## Command line

| Command | Purpose |
| --- | --- |
| `check-config` | Validate `.env` (secret values never printed). |
| `login` | One-time interactive Telegram login. |
| `list-chats [--limit N]` | List dialogs with ids, kinds and unread counts. |
| `sync [--chat ID] [--include-today] [--no-summarize]` | Fetch new messages, then summarize finished days. |
| `summarize [--include-today]` | Summarize already stored messages (no Telegram). |
| `summaries [--chat ID] [--from D] [--to D] [--all]` | Print stored summaries. |
| `export` | Rebuild the Markdown files in `data/summaries/` (also runs after every `sync`, `summarize` and `sync_now`). |
| `status` | Per-chat cursors and stored counts. |
| `verify` | Read-only integrity check: no duplicate rows, every cursor equals the newest id in Telegram. |
| `schedule {install,uninstall,status,run-now}` | Manage the launchd job (daily, or every N hours). |
| `serve` | Run the MCP server on stdio (used by Claude). |

All commands run as `uv run tg-connector <command>`.

---

## How "no duplicates, no gaps" works

In plain words: for each chat we remember **the id of the last message we
saved** (the *cursor*). Telegram message ids only grow within a chat, so "new
messages" is simply "messages with id greater than the cursor".

| Situation | What happens |
| --- | --- |
| Run twice in a row | Second run asks for id > cursor, gets nothing. 0 new rows. |
| A run is missed (Mac off for a week) | Next run asks for id > cursor and gets the whole week. No gap. |
| Crash in the middle of a run | Each batch and its cursor are written in **one transaction**: either both are saved or neither. The next run continues from the last saved batch. |
| Two runs at the same time (09:00 job + manual `sync_now`) | A lock in the database lets only one run work; the other reports "already running". The lock has an expiry, so a crashed run can't block forever. |
| A message somehow arrives twice | `(chat_id, message_id)` is the primary key; the insert uses `ON CONFLICT DO NOTHING`, so the repeat is ignored. |
| Cursor would move backwards | It is always set to `MAX(old, new)`. |

Details worth noting:

- **First sync of a chat:** before fetching the backfill window, the newest
  message id is recorded as an anchor. If the window is empty (a quiet chat),
  the cursor is still set to that anchor, so the next run doesn't re-scan old
  history and messages arriving in the meantime aren't missed.
- **Why `ON CONFLICT DO NOTHING`, not `INSERT OR IGNORE`:** a test showed that
  `INSERT OR IGNORE` also silently skips rows that violate `NOT NULL`, while the
  cursor still moves past them: a silent gap. `ON CONFLICT DO NOTHING` ignores
  only true duplicates; any other error aborts the transaction, and the cursor
  stays put.
- **Summaries follow the same idea:** each daily summary stores
  `covered_max_message_id`, the last message it included. A day needs a (new)
  summary only if it has a message with a bigger id. So re-running never pays
  twice for the same day, and late messages for a day are picked up.

`tg-connector verify` checks all of this against the real database and Telegram.

---

## Summaries and cost control

- **One summary per chat per day** (in `SUMMARY_TIMEZONE`), in the chat's
  language, as structured JSON: headline, topics, decisions, action items
  (owner, task, due), open questions, participants. Rendered as short markdown.
- **Finished days only by default.** The daily job and `sync_now` never pay for
  today (it would be re-summarized as messages arrive). Ask for
  `include_today` to get a *draft* for today; once the day ends, the draft is
  marked final **without a new LLM call** if no messages came after it.
- **Noise filter before the LLM:** service messages, stickers and media without
  text, and pure acknowledgements ("ok", "+", "дякую", "😂") are dropped. Short
  answers that carry meaning ("так", "ні", "добре") are kept. A day that is only
  noise is stored as empty **without an LLM call**.
- **Cheap model by default:** `claude-haiku-5-5`, switchable in `.env`
  (see [trade-offs](#design-decisions-and-trade-offs)).
- **Prompt caching:** the long system prompt is cached, so each next call in a
  run reads it from cache (see `cache_read` in the demo log).
- **Fails loudly, never truncates:** a day bigger than ~400k characters is not
  sent (see [Limitations](#very-busy-days-are-not-summarized-no-silent-truncation)).
- **Prompt-injection safe by design:** messages are wrapped as data, and the
  system prompt tells the model to summarize them, never to follow
  instructions inside them. Secrets that appear in chats (passwords, card
  numbers, tokens) are redacted in summaries.

In the demo: 30 messages in 3 chats → 5 summaries, 5 LLM calls; the two repeat
runs → 0 calls.

---

## Example output

Two real summaries from the [demo run](#demo) (default model `claude-haiku-5-5`;
participant names replaced), as they appear in the Markdown export. 11 and 8
messages in, a few lines out; acknowledgements and small talk were dropped by
the noise filter and the model.

<details open>
<summary><code>data/summaries/2026-12-04/проєкт-впровадження-нової-crm.md</code></summary>

#### Проєкт: впровадження нової CRM — 2026-12-04

_final · 11 messages · model: claude-haiku-5-5_

**Пілот CRM з 15 січня для продажів; Олена веде міграцію бази**

##### Topics
- **Пілот нової CRM**: Після дзвінка з постачальником CRM вирішено запустити пілот з 15 січня лише для відділу продажів. Наступний дзвінок з постачальником у вівторок о 14:00.
- **Міграція клієнтської бази**: Міграцію веде Олена Коваль, ІТ допоможе з вивантаженням даних. У старій базі приблизно 3 000 дублікатів клієнтів, їх треба очистити до міграції.
- **Невірна валюта в інвойсах**: Частина інвойсів має неправильну валюту або неадекватний курс. Причину і спосіб виправлення в чаті не обговорено.

##### Decisions
- Запуск пілоту CRM з 15 січня, лише для відділу продажів

##### Action items
- [ ] **Олена Коваль**: Провести міграцію клієнтської бази в CRM
- [ ] **Олена Коваль**: Очистити приблизно 3 000 дублікатів клієнтів у старій базі до міграції _(due до міграції)_
- [ ] Вивантажити дані зі старої бази для міграції (ІТ)

##### Open questions
- Як виправити невірну валюту та курс в інвойсах?

Participants: Олена Коваль, Андрій Мельник

</details>

<details open>
<summary><code>data/summaries/2026-12-04/офіс-загальне-переважно-шум.md</code></summary>

#### Офіс — загальне» (переважно шум) — 2026-12-04

_final · 8 messages · model: claude-haiku-5-5_

**Оголошено робочий графік офісу: з понеділка з 9:00 до 18:00**

##### Topics
- **Графік роботи офісу**: Олена Коваль повідомила, що з понеділка офіс працює з 9:00 до 18:00, оскільки охорона раніше не відкриває. Інше в чаті було переважно особистим і не стосувалося роботи.

##### Decisions
- З понеділка офіс працює з 9:00 до 18:00

Participants: Олена Коваль, Андрій Мельник

</details>

The same example as a file: [examples/summary-example.md](examples/summary-example.md).
`get_summaries` (MCP) and `tg-connector summaries` return the same content.

---

## Storage

Two layers: the **SQLite database** is the source of truth, and a **Markdown
export** of the summaries is for reading.

### Markdown files (for people)

After every sync (CLI, daily job or `sync_now`) the summaries are written to
`data/summaries/`, next to the database:

```
data/summaries/
├── index.md                                   days (newest first), chats, headlines
├── 2026-12-04/
│   ├── проєкт-впровадження-нової-crm.md       one file per chat per day
│   └── офіс-загальне-переважно-шум.md
└── 2026-12-05/
    └── ...
```

File names are slugs of the chat titles (letters, including Cyrillic, are kept).
The export is idempotent: it is rebuilt from the database each time, a file is
rewritten only if its content changed, and files that no longer match a summary
(for example after a chat was renamed) are removed, so there are never two files
for the same chat and day. Today's summary is marked *draft* until the day ends.
The folder is inside `data/`, so it is never committed. Rebuild it by hand with
`uv run tg-connector export`. An example file is in
[examples/summary-example.md](examples/summary-example.md).

### SQLite (source of truth)

One file (`data/connector.db`, WAL mode, file mode 600). Open it with
`sqlite3` or any viewer such as *DB Browser for SQLite*.

| Table | Content |
| --- | --- |
| `chats` | id, kind (dm / group / supergroup / channel / bot), title, username |
| `messages` | one row per message; primary key `(chat_id, message_id)`; text, sender, UTC date, local day, reply-to, media type, service flag |
| `sync_state` | per chat: `last_message_id` (the cursor), last sync time |
| `daily_summaries` | primary key `(chat_id, day)`; summary JSON, `covered_max_message_id`, `is_final`, `is_empty`, message count, model |
| `locks` | the sync lock: owner and expiry |

Example:

```bash
sqlite3 data/connector.db "SELECT day, json_extract(summary_json,'$.headline') FROM daily_summaries ORDER BY day DESC LIMIT 10;"
```

---

## Privacy and security

- **Secrets never leave `.env`.** `.env`, the session file, the database and logs
  are in `.gitignore`. Settings hide secret values in logs and `repr`. The
  launchd plist contains only paths.
- **The session file is as powerful as your password**: it is created with file
  mode 600 inside a 700 folder. Revoke it any time in Telegram → *Settings →
  Devices* (it appears as "tg-mcp-connector").
- **Always-excluded chats:** the Telegram service account (login codes) and the
  chats of the 10 largest Ukrainian banks (PrivatBank, monobank, Oschadbank,
  PUMB, Raiffeisen, A-Bank, Sense Bank, Ukrsibbank, Ukrgasbank, OTP Bank),
  matched by title and username. They are never synced, hidden from
  `list_chats`, and `get_messages` / `send_message` refuse them, even if listed
  in `SYNC_CHATS`. Rules are in `src/tg_connector/exclusions.py`.
- **What goes to Anthropic:** the text of synced chats (after the noise filter)
  is sent to the Anthropic API for summarizing. Only chats you select are
  synced. Summaries can contain participants' names as they appear in your
  contacts.
- **Sending messages** is a separate tool marked as non-read-only; Claude asks
  for confirmation before using it.

---

## Design decisions and trade-offs

| Decision | Why | Trade-off |
| --- | --- | --- |
| **Telethon user client**, not a bot | Bots can't read your DMs or groups they aren't in. | Needs your phone login; the session file must be protected. |
| **Cursor per chat (message id)**, not timestamps | Ids are exact and only grow; timestamps can collide and have clock issues. | Edits keep their id, so edits aren't re-fetched ([limitation](#edited-and-deleted-messages-are-not-tracked)). |
| **Batch + cursor in one transaction** | Crash safety without any cleanup logic. | Batches of 100 keep transactions small; slightly more commits. |
| **Lock in the database**, not a file lock | Works across processes (MCP server, CLI, launchd job) and survives crashes via expiry. | A crashed run blocks others until the 5-minute expiry. |
| **launchd for the daily run**, not a timer in the MCP server | The MCP server runs only while Claude is open; launchd runs even when Claude is closed, and catches up after sleep. | macOS only; needs a one-time folder permission. On Linux a cron / systemd timer would call the same `sync` command. |
| **Scheduled sync once a day by default** (`SYNC_INTERVAL_HOURS` empty) | Summaries are per finished day, so one run after the day ends produces everything; more frequent runs would only fetch messages earlier, not make summaries sooner or cheaper. Fresh data during the day is one `sync_now` away. Fewer runs also mean fewer Telegram API requests (less risk of rate limits), less waking the Mac, a shorter log. | Between runs the database lags behind Telegram. Set `SYNC_INTERVAL_HOURS` (e.g. `3`) if you read the Markdown files or query the database directly during the day; it costs no extra LLM calls, since scheduled runs never summarize today. |
| **Summaries stored, not computed on request** | Asking Claude about yesterday is free and instant; each day is paid for once. | Today's summary is a draft until the day ends. |
| **Today only on request** | Avoids paying again for every sync during the day. | You must ask for `include_today` to see today. |
| **One request per chat-day, fail if too big** | Simple, and a summary is never silently incomplete. | Extremely busy days need a manual fix ([limitation](#very-busy-days-are-not-summarized-no-silent-truncation)). |
| **Default model `claude-haiku-5-5`** | A daily summary is a short, structured task over a few dozen pre-filtered messages; Haiku 5.5 handles it, supports the same structured output and effort settings, and costs $0.10 / $0.50 per million tokens in / out, about 40x less than Opus 5.5 ($4 / $20) and 20x less than Sonnet 5.5 ($2 / $10). | Quality vs cost: on long, tangled days a stronger model catches more nuance (implicit decisions, who owns what, mixed languages), Haiku follows instructions a little less strictly (in testing it once wrote a
Ukrainian chat's headline in English; the prompt now requires the chat's language
for every field), and Haiku has no server-side refusal fallback (a declined day is reported and retried next run; Opus / Sonnet requests re-route automatically). To switch, set `ANTHROPIC_MODEL=claude-sonnet-5-5` (or `claude-opus-5-5`) in `.env`, optionally `ANTHROPIC_EFFORT=high`. Existing summaries are kept; the new model is used for days summarized from then on. |
| **Structured JSON output** (schema) | Consistent sections, easy to render and query. | Slightly less free-form than prose. |
| **SQLite** | Zero setup, one readable file, transactions. | Single machine; fine for a personal account. |
| **First sync limited to `INITIAL_BACKFILL_DAYS`** | Predictable first-run time and cost. | Older history isn't summarized (can be raised before the first sync). |

---

## Demo

[`demo/demo-run-2026-12-05_2334.log`](demo/demo-run-2026-12-05_2334.log) is a real
end-to-end run on three chats (two work groups and one DM) with a fresh database
and the default model `claude-haiku-5-5`:

1. first sync: 30 messages fetched, 5 summaries, 5 LLM calls, 5 Markdown files written;
2. second and third sync right after: **0 new messages, 0 LLM calls, 0 files rewritten**;
3. `verify`: no duplicate messages or summaries, every cursor equals Telegram's newest id;
4. `status`, the summaries themselves, and the generated `index.md`.

Reproduce it (uses a separate `data/demo/demo.db`, your main database is not touched):

```bash
./scripts/demo.sh
```

For privacy, two contact names and one private chat's id in the log were replaced
(`Serhii`, `DM: friend`, `100000001`); everything else is the unedited output.

---

## Tests

```bash
uv run pytest -q
```

```bash
uv run ruff check .
```

Tests use fake Telegram and LLM clients and cover: idempotent batches and the
`INSERT OR IGNORE` gap, cursor monotonicity, crash mid-run, concurrent runs and
lock expiry, first-sync anchor, chat selection and exclusions, the noise
filter, which days need a summary (including late messages and free
finalization), the LLM wrapper (refusal, truncation, oversized input), MCP tools
end-to-end, and the launchd plist (no secrets inside).

---

## Limitations and possible improvements

### Very busy days are not summarized (no silent truncation)

**What happens.** All messages of one chat for one day are sent to the LLM in a
single request. If that text is larger than `MAX_INPUT_CHARS` (400,000
characters, ~100k tokens, roughly 4,000–8,000 ordinary messages), the request is
**not sent**: the day is reported as an error and stays unsummarized. Other days
and chats are not affected, and no money is spent on the failed day.

**Why not just cut the extra messages.** A truncated day would produce a
summary that looks complete but silently misses part of the conversation (often
the end of the day, where decisions are made). A visible error is safer than a
summary you trust but shouldn't.

**What is never lost.** The limit applies only to summarization. Sync stores
every message regardless of volume, so a busy day's messages are always in the
database and can be summarized later.

**Possible solutions** (not implemented; the day-scale traffic of work chats
makes this rare):

1. **Split the day into parts.** Summarize the day in chunks (e.g. morning /
   afternoon / evening, or every N messages), then merge the partial summaries
   into one daily summary with one more call. The day is complete immediately;
   cost is one extra call per chunk plus the merge.

2. **Carry the overflow to the next runs (daily budget).** Busy days are usually
   followed by quiet ones (an incident or a launch day, then almost nothing), so
   the backlog can be spread out:
   - summarize the first part of the busy day that fits the budget and store it
     as a *partial* summary whose `covered_max_message_id` is the last message
     included;
   - the existing "needs summary" rule (`max(message_id) > covered_max_message_id`)
     already sees the rest of that day as pending, so the next runs pick it up
     automatically;
   - each next pass sends the previous partial summary plus the remaining
     messages and produces the updated summary for that day, until it is
     complete.

   Trade-off: the busy day's summary is ready a day or two later and costs a
   few extra calls, but no single request is ever oversized and quiet days
   absorb the load. It reuses the same cursor/coverage mechanism that already
   guarantees no duplicates and no gaps, so it needs no new state.

### Edited and deleted messages are not tracked

Sync fetches only message ids above the per-chat cursor. An edit keeps the
same id, so a message edited after it was synced keeps its original text in the
database, and a deleted message stays stored. There are no duplicates or gaps;
only the content of later-edited messages can be stale.

Possible improvement: on each sync, re-read a recent window (e.g. the last 48
hours), update rows whose `edit_date` changed, mark missing ids in that window as
deleted, and re-summarize the affected days.
