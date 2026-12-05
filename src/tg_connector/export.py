"""Export stored daily summaries as Markdown files a person can read.

Layout (default root: data/summaries, next to the database):

    index.md                      list of days and chats, newest day first
    <YYYY-MM-DD>/<chat-slug>.md   one file per chat per day

The export is a pure function of the database: running it again rewrites the
same files with the same content (unchanged files are not touched), and files
that no longer correspond to a summary (e.g. a chat was renamed, so its slug
changed) are removed. So the folder never holds duplicates. The folder belongs
to the exporter: do not keep other files in it.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .db import Database
from .models import DailySummary

INDEX = "index.md"
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_SLUG = 60


@dataclass
class ExportResult:
    root: Path
    files: int = 0  # summary files that exist after the export
    written: int = 0  # created or changed in this run
    removed: int = 0  # stale files deleted
    days: list[str] = field(default_factory=list)


def slugify(title: str, chat_id: int) -> str:
    """File-name-safe slug that keeps Cyrillic and other letters readable."""
    slug = re.sub(r"[^\w]+", "-", title.lower(), flags=re.UNICODE).strip("-_")
    slug = slug[:MAX_SLUG].rstrip("-_")
    return slug or f"chat-{chat_id}"


def render_markdown(title: str, s: DailySummary) -> str:
    state = "final" if s.is_final else "draft (day not over yet)"
    lines = [
        f"# {title} — {s.day}",
        "",
        f"_{state} · {s.message_count} messages · model: {s.model}_",
        "",
    ]
    if s.is_empty:
        lines.append("Nothing work-related this day.")
        return "\n".join(lines) + "\n"

    d = json.loads(s.summary_json)
    lines += [f"**{d.get('headline') or '(no headline)'}**", ""]
    if d.get("topics"):
        lines.append("## Topics")
        lines += [f"- **{t['title']}**: {t['summary']}" for t in d["topics"]]
        lines.append("")
    if d.get("decisions"):
        lines.append("## Decisions")
        lines += [f"- {x}" for x in d["decisions"]]
        lines.append("")
    if d.get("action_items"):
        lines.append("## Action items")
        for a in d["action_items"]:
            who = f"**{a['owner']}**: " if a.get("owner") else ""
            due = f" _(due {a['due']})_" if a.get("due") else ""
            lines.append(f"- [ ] {who}{a['task']}{due}")
        lines.append("")
    if d.get("open_questions"):
        lines.append("## Open questions")
        lines += [f"- {x}" for x in d["open_questions"]]
        lines.append("")
    if d.get("participants"):
        lines += [f"Participants: {', '.join(d['participants'])}", ""]
    return "\n".join(lines).rstrip() + "\n"


def _write_if_changed(path: Path, text: str) -> bool:
    """Atomic write (temp file + rename); skip if the content is identical."""
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return True


def _plan(db: Database) -> dict[Path, str]:
    """Relative path -> file content for every stored summary, plus the index."""
    titles = {r["chat_id"]: r["title"] for r in db.sync_overview()}
    files: dict[Path, str] = {}
    by_day: dict[str, list[tuple[str, Path, DailySummary]]] = {}
    for s in db.get_summaries(include_empty=True):
        title = titles.get(s.chat_id) or f"chat {s.chat_id}"
        slug = slugify(title, s.chat_id)
        rel = Path(s.day) / f"{slug}.md"
        if rel in files:  # two chats with the same title on the same day
            rel = Path(s.day) / f"{slug}-{abs(s.chat_id)}.md"
        files[rel] = render_markdown(title, s)
        by_day.setdefault(s.day, []).append((title, rel, s))

    index = ["# Telegram daily summaries", ""]
    if not by_day:
        index.append("No summaries yet. Run `tg-connector sync`.")
    for day in sorted(by_day, reverse=True):
        index.append(f"## {day}")
        for title, rel, s in sorted(by_day[day], key=lambda x: x[0].lower()):
            if s.is_empty:
                note = "nothing work-related"
            else:
                note = json.loads(s.summary_json).get("headline") or ""
            draft = " (draft)" if not s.is_final else ""
            index.append(f"- [{title}]({rel.as_posix()}){draft}: {note}")
        index.append("")
    files[Path(INDEX)] = "\n".join(index).rstrip() + "\n"
    return files


def export_summaries(db: Database, root: Path) -> ExportResult:
    root.mkdir(parents=True, exist_ok=True)
    root.chmod(0o700)  # summaries contain chat content
    plan = _plan(db)
    result = ExportResult(root=root, files=len(plan) - 1)
    result.days = sorted({p.parts[0] for p in plan if len(p.parts) == 2})

    for rel, text in plan.items():
        if _write_if_changed(root / rel, text):
            result.written += 1

    # Remove files we produced earlier that no longer match a summary.
    for day_dir in root.iterdir():
        if not (day_dir.is_dir() and _DAY_RE.match(day_dir.name)):
            continue
        for f in day_dir.glob("*.md"):
            if f.relative_to(root) not in plan:
                f.unlink()
                result.removed += 1
        if not any(day_dir.iterdir()):
            day_dir.rmdir()
    return result
