"""
bot.py
──────
Telegram bot — pipeline handler for the Reel Builder.

Commands:
  /start   — greeting + usage
  /status  — show running and scheduled jobs
  /cancel  — cancel a pending/running job (usage: /cancel <job_id>)
  /help    — command list

Workflow:
  1. Admin sends a reel_data.json file to the bot.
  2. Bot validates the JSON and queues the job.
  3. Only ONE job runs at a time (1 OCPU / 1 GB RAM constraint).
     Additional jobs wait in the queue and start automatically.
  4. The bot streams live status updates back to the admin throughout.

Setup:
  Copy .env.example to .env, fill in BOT_TOKEN and ADMIN_ID, then run:
      python bot.py

Requirements:
  pip install python-telegram-bot==20.* apscheduler python-dotenv
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import tempfile
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from telegram import Update, Document
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

from job_runner import JobRunner, load_job_data, new_job_id, COOKIES_DIR

load_dotenv()

# ── config ────────────────────────────────────────────────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID  = int(os.getenv("ADMIN_ID", "0"))

if not BOT_TOKEN or not ADMIN_ID:
    raise RuntimeError(
        "BOT_TOKEN and ADMIN_ID must be set in .env or environment variables."
    )

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("bot")

# ── job state ─────────────────────────────────────────────────────────────────
@dataclass
class JobEntry:
    job_id:    str
    name:      str          # original filename sent by user
    runner:    Optional[JobRunner] = None
    status:    str          = "queued"   # queued | running | done | failed | cancelled
    messages:  list         = field(default_factory=list)  # status text history


_queue:        deque[JobEntry]  = deque()   # waiting jobs
_active_job:   Optional[JobEntry] = None    # currently running job
_jobs_by_id:   dict[str, JobEntry] = {}     # all jobs (for /status, /cancel)
_queue_lock    = threading.Lock()           # protects _queue / _active_job

# A reference to the running Application and its event loop, set in main().
_app:       Optional[Application] = None
_event_loop: Optional[asyncio.AbstractEventLoop] = None

# When True, the next document the admin sends is saved as a cookies file.
_awaiting_cookies: bool = False


# ── helpers ───────────────────────────────────────────────────────────────────
def _is_admin(update: Update) -> bool:
    return update.effective_user and update.effective_user.id == ADMIN_ID


def _send_to_admin(text: str):
    """Thread-safe fire-and-forget message to the admin (called from worker threads)."""
    if _app is None or _event_loop is None:
        return
    asyncio.run_coroutine_threadsafe(
        _app.bot.send_message(
            chat_id    = ADMIN_ID,
            text       = text,
            parse_mode = ParseMode.MARKDOWN,
        ),
        _event_loop,
    )


def _start_next_job():
    """
    If the queue is non-empty and no job is running, pop and start the next one.
    Must be called from any thread (uses _queue_lock).
    """
    global _active_job

    with _queue_lock:
        if _active_job is not None and _active_job.status == "running":
            return  # something is already running
        if not _queue:
            return
        entry = _queue.popleft()

    entry.status = "running"

    with _queue_lock:
        _active_job = entry

    _send_to_admin(
        f"🚀 *Starting job* `{entry.job_id}`\n"
        f"📄 File: `{entry.name}`\n"
        f"Queue remaining: {len(_queue)}"
    )

    def _on_status(text: str):
        entry.messages.append(text)
        _send_to_admin(text)

    def _on_done():
        with _queue_lock:
            global _active_job
            _active_job = None
        _start_next_job()

    # Wrap the runner's _run so we can hook the completion.
    original_run = entry.runner._run

    def _wrapped_run():
        try:
            original_run()
            entry.status = "done"
        except Exception:
            entry.status = "failed"
        finally:
            _on_done()

    entry.runner._run = _wrapped_run
    entry.runner.start()


# ── command handlers ──────────────────────────────────────────────────────────
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    await update.message.reply_text(
        "👋 *Reel Builder Bot*\n\n"
        "Send me a `reel_data.json` file to queue a new job.\n\n"
        "*Commands:*\n"
        "  /status — show job queue & running job\n"
        "  /cancel `<job_id>` — cancel a queued job\n"
        "  /cookies — upload a fresh YouTube cookies.txt file\n"
        "  /help — this message",
        parse_mode=ParseMode.MARKDOWN,
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await cmd_start(update, context)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return

    lines = ["📊 *Job Status*\n"]

    with _queue_lock:
        active = _active_job
        queued = list(_queue)

    if active:
        last = active.messages[-1] if active.messages else "—"
        lines.append(
            f"▶️ *Running:* `{active.job_id}` — `{active.name}`\n"
            f"   Last update: {last}"
        )
    else:
        lines.append("▶️ *Running:* none")

    if queued:
        lines.append(f"\n⏳ *Queued ({len(queued)}):*")
        for e in queued:
            lines.append(f"  • `{e.job_id}` — `{e.name}`")
    else:
        lines.append("\n⏳ *Queued:* none")

    # Show recently completed/failed jobs (last 5)
    done = [
        e for e in _jobs_by_id.values()
        if e.status in ("done", "failed", "cancelled")
    ][-5:]
    if done:
        lines.append("\n✔️ *Recent:*")
        for e in done:
            icon = {"done": "✅", "failed": "❌", "cancelled": "🚫"}.get(e.status, "?")
            lines.append(f"  {icon} `{e.job_id}` — `{e.name}`")

    await update.message.reply_text(
        "\n".join(lines),
        parse_mode=ParseMode.MARKDOWN,
    )


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return

    args = context.args
    if not args:
        await update.message.reply_text(
            "Usage: /cancel `<job_id>`", parse_mode=ParseMode.MARKDOWN
        )
        return

    job_id = args[0].strip()
    entry  = _jobs_by_id.get(job_id)

    if not entry:
        await update.message.reply_text(f"❓ Unknown job ID: `{job_id}`",
                                        parse_mode=ParseMode.MARKDOWN)
        return

    if entry.status == "queued":
        with _queue_lock:
            try:
                _queue.remove(entry)
            except ValueError:
                pass
        entry.status = "cancelled"
        await update.message.reply_text(
            f"🚫 Job `{job_id}` cancelled.", parse_mode=ParseMode.MARKDOWN
        )
    elif entry.status == "running":
        await update.message.reply_text(
            f"⚠️ Job `{job_id}` is already running and cannot be cancelled.\n"
            "It will finish and the next queued job will start.",
            parse_mode=ParseMode.MARKDOWN,
        )
    else:
        await update.message.reply_text(
            f"ℹ️ Job `{job_id}` is already `{entry.status}`.",
            parse_mode=ParseMode.MARKDOWN,
        )


# ── cookies command ───────────────────────────────────────────────────────────
async def cmd_cookies(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return
    global _awaiting_cookies
    _awaiting_cookies = True
    await update.message.reply_text(
        "🍪 *Cookies upload mode*\n\n"
        "Send me your `cookies.txt` file now.\n"
        "Export it from Chrome or Firefox using a cookies extension:\n"
        "  • Chrome: _Get cookies\\.txt LOCALLY_\n"
        "  • Firefox: _cookies\\.txt_ by Lennon Hill\n\n"
        "The file will be saved as `cookies/cookies.txt` on the server.",
        parse_mode=ParseMode.MARKDOWN,
    )


# ── document handler (the main intake) ───────────────────────────────────────
async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_admin(update):
        return

    global _awaiting_cookies
    doc: Document = update.message.document

    # ── cookies upload mode ───────────────────────────────────────────────────
    if _awaiting_cookies:
        _awaiting_cookies = False

        if not doc.file_name or not doc.file_name.endswith(".txt"):
            await update.message.reply_text(
                "⚠️ Expected a `.txt` file. Cookies upload cancelled.\n"
                "Run /cookies again and send your `cookies.txt`."
            )
            return

        await update.message.reply_text("📥 Saving cookies file…")

        try:
            cookies_dir = Path(COOKIES_DIR)
            cookies_dir.mkdir(parents=True, exist_ok=True)
            dest = cookies_dir / "cookies.txt"

            tg_file = await context.bot.get_file(doc.file_id)
            await tg_file.download_to_drive(str(dest))

            size_kb = dest.stat().st_size / 1024
            await update.message.reply_text(
                f"✅ `cookies.txt` saved! ({size_kb:.1f} KB)\n"
                f"Path: `{dest}`\n\n"
                "Use `\"cookies\": \"cookies.txt\"` in your `reel_data.json`.",
                parse_mode=ParseMode.MARKDOWN,
            )
        except Exception as exc:
            await update.message.reply_text(f"❌ Failed to save cookies: {exc}")
        return

    # ── normal job JSON intake ────────────────────────────────────────────────
    if not doc.file_name or not doc.file_name.endswith(".json"):
        await update.message.reply_text(
            "⚠️ Send a `.json` file to queue a job, or /cookies to upload cookies."
        )
        return

    await update.message.reply_text("📥 Received. Validating…")

    # Download the file from Telegram to a temp location.
    tg_file  = await context.bot.get_file(doc.file_id)
    tmp_path = Path(tempfile.mktemp(suffix=".json", prefix="reel_job_"))

    try:
        await tg_file.download_to_drive(str(tmp_path))
        job_data = load_job_data(str(tmp_path))
    except json.JSONDecodeError as exc:
        await update.message.reply_text(f"❌ Invalid JSON: {exc}")
        return
    except Exception as exc:
        await update.message.reply_text(f"❌ Could not read file: {exc}")
        return
    finally:
        tmp_path.unlink(missing_ok=True)

    # Quick structural validation before queuing.
    try:
        _quick_validate(job_data)
    except ValueError as exc:
        await update.message.reply_text(f"❌ Validation error:\n{exc}")
        return

    job_id = new_job_id()
    entry  = JobEntry(
        job_id  = job_id,
        name    = doc.file_name,
        runner  = JobRunner(job_data, job_id, _send_to_admin),
        status  = "queued",
    )
    _jobs_by_id[job_id] = entry

    with _queue_lock:
        _queue.append(entry)

    queue_pos = len(_queue)

    await update.message.reply_text(
        f"✅ Job queued!\n"
        f"🆔 Job ID: `{job_id}`\n"
        f"📄 File: `{doc.file_name}`\n"
        f"📌 Position in queue: *{queue_pos}*\n\n"
        f"Use /status to track progress.",
        parse_mode=ParseMode.MARKDOWN,
    )

    # Kick off the next job if nothing is running.
    _start_next_job()


def _quick_validate(d: dict):
    """Light validation before queuing — full validation happens in JobRunner."""
    required = ("url", "token", "starts", "ends", "template", "Title", "schedule")
    missing = [k for k in required if k not in d]
    if missing:
        raise ValueError(f"Missing fields: {', '.join(missing)}")

    n = len(d["starts"])
    for field_name in ("ends", "template", "Title", "schedule"):
        if len(d[field_name]) != n:
            raise ValueError(
                f"'{field_name}' must have the same length as 'starts' ({n} items)."
            )

    creds_path = Path("credentials") / d["token"]
    if not creds_path.is_file():
        raise ValueError(
            f"Token file not found: credentials/{d['token']}\n"
            "Upload the OAuth token before submitting this job."
        )


# ── entry point ───────────────────────────────────────────────────────────────
async def _post_init(app):
    """
    PTB calls this coroutine inside the running event loop, before polling
    starts. We capture that loop here so worker threads can post messages back
    via asyncio.run_coroutine_threadsafe.
    Python 3.14 removed the implicit default event loop, so we can no longer
    call asyncio.get_event_loop() outside of a running loop.
    """
    global _event_loop
    _event_loop = asyncio.get_event_loop()


def main():
    global _app

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(_post_init)
        .build()
    )

    _app = app

    app.add_handler(CommandHandler("start",   cmd_start))
    app.add_handler(CommandHandler("help",    cmd_help))
    app.add_handler(CommandHandler("status",  cmd_status))
    app.add_handler(CommandHandler("cancel",  cmd_cancel))
    app.add_handler(CommandHandler("cookies", cmd_cookies))
    app.add_handler(
        MessageHandler(filters.Document.ALL, handle_document)
    )

    log.info("Bot started. Polling for updates…")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
