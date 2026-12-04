# Telegram MCP Connector

MCP server that syncs Telegram chats (groups + DMs) and builds daily LLM summaries.

_Full README: setup, data flow, trade-offs: coming in a later step._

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
