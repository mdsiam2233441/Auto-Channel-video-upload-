#!/usr/bin/env python3
"""Telegram Multi-Channel Video Upload Bot (single file, admin only).

Only publish videos you own or have permission to republish.
"""
import asyncio
import base64
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

from PIL import Image, ImageOps
from telegram import (BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity,
                      ReplyKeyboardRemove, Update)
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError
from telegram.ext import (Application, ApplicationBuilder, ApplicationHandlerStop,
                          CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, TypeHandler, filters)

try:
    import psutil                      # optional: CPU and RAM display
except ImportError:
    psutil = None

log = logging.getLogger("uploadbot")

# --------------------------------------------------------------------------- config

def load_env(path=Path(__file__).with_name(".env")):
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


load_env()
BOT_TOKEN = os.getenv("BOT_TOKEN", "5848608501:AAH0mSUzkBL850Vx452D9s17J5oRowd4gM4")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_ID", "1686274364").split(",") if x.strip().isdigit()}
BOT_API_URL = os.getenv("BOT_API_URL", "").rstrip("/")   # optional Local Bot API server
BACKUP_CHANNEL_ID = os.getenv("BACKUP_CHANNEL_ID", "-1004427032466").strip()   # optional backup channel
DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
RAM_TOTAL_GB = float(os.getenv("RAM_TOTAL_GB") or 3)    # your plan or phone RAM
DOWNLOAD_LIMIT = (2000 if BOT_API_URL else 20) * 1024 * 1024

# --------------------------------------------------------------------------- live statistics

STATS: dict = {}       # per batch: start time, posts already done, end time
TRANSFER = {}          # last measured download / upload speed in MB/s


def system_usage():
    """Usage of the machine that runs the bot. N/A when the system blocks the reading."""
    cpu, ram = "N/A", "N/A"
    if psutil:
        try:
            cpu = f"{psutil.cpu_percent(interval=None):.0f}%"
        except (OSError, RuntimeError):     # some Android versions block /proc/stat
            pass
        try:       # memory used by this bot, out of the configured total
            used = psutil.Process().memory_info().rss / 1024**3
            ram = f"{used:.2f} GB/{RAM_TOTAL_GB:05.2f} GB"
        except (OSError, RuntimeError, psutil.Error):
            pass
    return f"🖥️ CPU Usage: {cpu}\n🧠 RAM Usage: {ram}"


def clock(seconds):
    minutes, sec = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{sec:02}" if hours else f"{minutes:02}:{sec:02}"


def progress_bar(done, total, width=20):
    percent = done * 100 // total if total else 0      # rounds down: 100% only when all are done
    filled = percent * width // 100
    return f"📈 Upload complete: {percent}%\n0% {'=' * filled}{'-' * (width - filled)} 100%"


def speed_lines(batch, done, left, active):
    now = time.monotonic()
    st = STATS.setdefault(batch, {"start": now, "base": done, "end": None})
    if not active:
        st["end"] = st["end"] or now
    elapsed = (st["end"] or now) - st["start"]
    sent = done - st["base"]
    rate = sent / elapsed if elapsed > 0 else 0
    lines = [f"⚡ Speed: {rate:.2f} posts/sec ({rate * 60:.0f}/min)" if sent else "⚡ Speed: measuring...",
             f"⏱ Time taken: {clock(elapsed)}"]
    if active:
        lines.append(f"⏳ Time left: about {clock(left / rate)}" if rate else "⏳ Time left: calculating...")
    lines += [f"{name}: {value:.1f} MB/s" for name, value in TRANSFER.items()]
    return "\n".join(lines)


def measure(name, size, started):
    TRANSFER[name] = size / 1048576 / max(time.monotonic() - started, 0.001)


async def ticker(bot):
    """Refresh the progress message of running batches every 5 seconds."""
    while True:
        await asyncio.sleep(5)
        try:
            for row in q("SELECT DISTINCT batch FROM jobs WHERE batch IS NOT NULL "
                         "AND status IN ('queued','processing')"):
                await batch_progress(bot, row["batch"])
        except Exception:
            log.exception("Status refresh failed")


def status_view():
    active = q1("SELECT COUNT(*) AS n FROM jobs WHERE status IN ('queued','processing')")["n"]
    text = f"📊 Videos in queue: {active}\n{system_usage()}\n🕒 Updated: {time.strftime('%H:%M:%S')}"
    return text, kb([[btn("🔄 Refresh", "a:refresh")], [btn("🏠 Admin Panel", "a:home")]])


async def cmd_status(update, context):
    text, markup = status_view()
    await update.effective_message.reply_text(text, reply_markup=markup)


# --------------------------------------------------------------------------- database

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS channels(chat_id INTEGER PRIMARY KEY, title TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS thumbnails(name TEXT PRIMARY KEY, thumb BLOB NOT NULL, cover BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id INTEGER, chat_id INTEGER, message_id INTEGER,
  file_id TEXT, unique_id TEXT, file_name TEXT, size INTEGER,
  width INTEGER, height INTEGER, duration INTEGER, spoiler INTEGER, above INTEGER,
  caption TEXT, entities TEXT, orig_caption TEXT, orig_entities TEXT,
  selected TEXT DEFAULT '[]', mode TEXT, thumb BLOB, cover BLOB,
  status TEXT DEFAULT 'draft', dup_ok INTEGER DEFAULT 0, status_msg INTEGER,
  created TEXT DEFAULT CURRENT_TIMESTAMP, UNIQUE(chat_id, message_id));
CREATE TABLE IF NOT EXISTS job_targets(
  job_id INTEGER, chat_id INTEGER, title TEXT, status TEXT DEFAULT 'pending',
  note TEXT DEFAULT '', message_id INTEGER, PRIMARY KEY(job_id, chat_id));
"""
db: sqlite3.Connection


def init_db(path):
    global db
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    if "batch" not in [r["name"] for r in db.execute("PRAGMA table_info(jobs)")]:
        db.execute("ALTER TABLE jobs ADD COLUMN batch INTEGER")   # keeps existing data


def q(sql, *args):
    return db.execute(sql, args).fetchall()


def q1(sql, *args):
    return db.execute(sql, args).fetchone()


def run(sql, *args):
    with db:
        return db.execute(sql, args)


def setting(key, default=""):
    row = q1("SELECT value FROM settings WHERE key=?", key)
    return row["value"] if row else default


def set_setting(key, value):
    run("INSERT OR REPLACE INTO settings VALUES(?,?)", key, value)


def get_job(job_id):
    return q1("SELECT * FROM jobs WHERE id=?", job_id)


def set_job(job_id, **fields):
    cols = ",".join(f"{k}=?" for k in fields)
    run(f"UPDATE jobs SET {cols} WHERE id=?", *fields.values(), job_id)


def channels():
    return q("SELECT * FROM channels ORDER BY title")


def selected_ids(job):
    existing = {c["chat_id"] for c in channels()}
    return [i for i in json.loads(job["selected"]) if i in existing]


def thumb_for(job):
    """Return (thumb, cover) bytes, or None for no custom thumbnail."""
    if job["mode"] == "custom" and job["thumb"]:
        return job["thumb"], job["cover"]
    if job["mode"] == "default" and setting("default_enabled", "1") == "1":
        row = q1("SELECT thumb, cover FROM thumbnails WHERE name='default'")
        if row:
            return row["thumb"], row["cover"]
    return None


def make_thumbnail(raw: bytes):
    """Validate a JPEG and build a Telegram thumbnail (<=320px, <200 kB) plus a cover."""
    try:
        img = Image.open(io.BytesIO(raw))
        if img.format != "JPEG":
            raise ValueError("Please send a JPEG image.")
        img = ImageOps.exif_transpose(img).convert("RGB")
    except ValueError:
        raise
    except Exception:
        raise ValueError("Invalid image file.")

    def encode(size, limit):
        copy = img.copy()
        copy.thumbnail((size, size))
        for quality in range(92, 20, -8):
            out = io.BytesIO()
            copy.save(out, "JPEG", quality=quality)
            if out.tell() < limit:
                return out.getvalue()
        raise ValueError("Thumbnail could not be compressed enough.")

    return encode(320, 200_000), encode(1280, 5_000_000)

# --------------------------------------------------------------------------- UI helpers

def color(text):
    """Telegram offers three button colours: red, green and blue."""
    if text.startswith(("❌", "⏹", "🗑", "⬜", "⛔", "4.")) or "Remove" in text or "Disable" in text:
        return "danger"
    if text.startswith(("✅", "☑", "🚀", "➕", "🔁")) or "Enable" in text:
        return "success"
    return "primary"


def btn(text, data):
    return InlineKeyboardButton(text, callback_data=data, style=color(text))


def kb(rows):
    return InlineKeyboardMarkup(rows)


MODE_NAMES = {"custom": "Custom", "default": "Default", "none": "No thumbnail"}


def job_menu(job):
    j = job["id"]
    chosen = set(selected_ids(job))
    text = (f"🎬 Video received — Job #{j}\n"
            f"📄 {job['file_name']} ({job['size'] / 1048576:.1f} MB)\n"
            f"🖼 Thumbnail: {MODE_NAMES[job['mode']]}\n"
            f"📝 Caption: {(job['caption'] or '(none)')[:200]}\n\n"
            "Select channels:")
    if thumb_for(job) and job["size"] > DOWNLOAD_LIMIT:
        text += (f"\n\n⚠️ {DOWNLOAD_LIMIT // 1048576} MB limit: the thumbnail cannot be changed. "
                 "Too large to re-upload: your picture will only be tried as a video *cover*.")
    elif job["mode"] != "none" and not thumb_for(job):
        text += "\n\n⚠️ No thumbnail image is set for this mode."
    rows = [[btn(f"{'☑' if c['chat_id'] in chosen else '☐'} {c['title']}", f"j:{j}:t:{c['chat_id']}")]
            for c in channels()]
    if not rows:
        text += "\n\nNo channels yet. Press ➕ Add Channel, then Refresh."
    rows += [[btn("✅ All", f"j:{j}:all"), btn("⬜ None", f"j:{j}:none"), btn("🔄 Refresh", f"j:{j}:back")],
             [btn("🖼 Thumbnail", f"j:{j}:thumb"), btn("📝 Caption", f"j:{j}:cap")],
             [btn("🚀 Upload Selected Channels", f"j:{j}:go")],
             [btn("❌ Cancel Upload", f"j:{j}:cancel")]]
    return text, kb(rows)


def report(job_id, final=False):
    job = get_job(job_id)
    rows = q("SELECT * FROM job_targets WHERE job_id=?", job_id)
    icons = {"pending": "⏳ Waiting", "sending": "📤 Uploading...", "success": "✅ Success",
             "failed": "❌ Failed", "unknown": "❓ Unknown (check the channel)"}
    lines = [f"Job #{job_id} — {job['file_name']}",
             progress_bar(sum(r["status"] == "success" for r in rows), len(rows))]
    for r in rows:
        lines.append(f"{r['title']}: {icons[r['status']]}" + (f" — {r['note']}" if r["note"] else ""))
    if final:
        count = lambda s: sum(r["status"] == s for r in rows)
        lines.append(f"\n📊 Total Channels: {len(rows)}\nSuccessful: {count('success')}\n"
                     f"Failed: {count('failed')}\nUnknown: {count('unknown')}\nNot sent: {count('pending')}")
    lines.append("\n" + system_usage())
    return "\n".join(lines)[-4000:]


def retry_markup(job_id):
    states = {r["status"] for r in q("SELECT status FROM job_targets WHERE job_id=?", job_id)}
    rows = []
    if states & {"failed", "pending"}:
        rows.append([btn("🔁 Retry unsent", f"j:{job_id}:retry")])
    if "unknown" in states:
        rows.append([btn("⚠️ Resend unknown (may duplicate)", f"j:{job_id}:resend")])
    return kb(rows) if rows else None


async def safe_edit(bot, job, text, markup=None):
    """Progress display must never break an upload."""
    if not job["status_msg"]:          # batch jobs share one progress message
        return
    try:
        await bot.edit_message_text(text, chat_id=job["chat_id"], message_id=job["status_msg"],
                                    reply_markup=markup)
    except TelegramError as e:
        if "not modified" not in str(e).lower():
            log.warning("Could not update status: %s", e)

# --------------------------------------------------------------------------- one-click batch

NOISE = re.compile(
    r"https?://\S+|@\w+|\b\d{3,4}[pi]\b|\b[48]k\b|\b[xh]\.?26[45]\b|\b(?:19|20)\d\d\b|"
    r"\b\d{1,2}[-./]\d{1,2}[-./]\d{2,4}\b|\b\d+(?:\.\d+)?\s*[kmg]b\b|\b(?:mp4|mkv|aac\s*\d\.\d|10bit)\b|"
    r"\b\d{1,2}(?:st|nd|rd|th)?\s*(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b", re.I)


def serial_of(job):
    """(season, episode) read from the caption, then the file name. None if unclear."""
    name = job["file_name"]
    if name.startswith(job["unique_id"]):       # our own placeholder name, not a real one
        name = ""
    texts = [t for t in (job["caption"] or job["orig_caption"], Path(name).stem) if t]
    texts = [NOISE.sub(" ", t.replace("_", " ")) for t in texts]
    for t in texts:                             # explicit markers first
        m = re.search(r"(?<![a-z])s(\d{1,2})\s*[-.]?\s*e(?:p)?\s*[-.]?\s*(\d{1,4})", t, re.I)
        if m:
            return int(m[1]), int(m[2])
        m = re.search(r"(?:(?<![a-z])(?:episode|epi|ep|e|part)(?![a-z])|এপিসোড|পর্ব)\s*[-:#.নংম্বর]*\s*(\d{1,4})",
                      t, re.I)
        if m:
            season = re.search(r"(?:season|সিজন)\s*[-:#.]*\s*(\d{1,2})", t, re.I)
            return int(season[1]) if season else 1, int(m[1])
    for t in texts:                             # otherwise only an unambiguous number
        numbers = re.findall(r"\d+", t)
        lead = re.match(r"\s*[#\[(]?(\d{1,4})\s*[\])._:|-]", t)
        if lead:
            return 1, int(lead[1])
        if len(numbers) == 1 and re.search(r"(?<![A-Za-z\d])\d{1,4}(?![A-Za-z\d])", t):
            return 1, int(numbers[0])
    return None


def order_key(job):
    serial = serial_of(job)
    return (0, *serial, job["message_id"]) if serial else (1, 0, 0, job["message_id"])


def serial_list(jobs):
    """The order videos will be posted in, plus warnings."""
    lines, seen, repeated = [], {}, set()
    for n, j in enumerate(jobs, 1):
        serial = serial_of(j)
        if serial:
            label = (f"S{serial[0]} " if serial[0] != 1 else "") + f"Ep {serial[1]}"
            if serial[1] in seen.setdefault(serial[0], set()):
                repeated.add(label)
            seen[serial[0]].add(serial[1])
        else:
            label = "⚠️ No number"
        title = (j["caption"] or j["file_name"]).split("\n")[0][:35]
        lines.append(f"{n}) {label} — {title}")
    if len(lines) > 40:
        lines = lines[:30] + [f"… {len(lines) - 40} more …"] + lines[-10:]
    for season, episodes in seen.items():
        missing = sorted(set(range(min(episodes), max(episodes) + 1)) - episodes)
        if missing:
            lines.append(f"⚠️ Season {season} is missing: {', '.join(map(str, missing[:20]))}")
    if repeated:
        lines.append("⚠️ Same number twice: " + ", ".join(sorted(repeated)[:10]))
    return "\n".join(lines)


def drafts(admin_id):
    return sorted(q("SELECT * FROM jobs WHERE status='draft' AND admin_id=?", admin_id), key=order_key)


def blocked(job, chat_id):
    """True if an earlier serial of this batch did not reach the channel."""
    if not job["batch"]:
        return False
    earlier = q("SELECT j.* FROM jobs j JOIN job_targets t ON t.job_id=j.id WHERE j.batch=? AND "
                "t.chat_id=? AND t.status IN ('failed','unknown')", job["batch"], chat_id)
    return any(order_key(e) < order_key(job) for e in earlier)


def batch_selected():
    existing = {c["chat_id"] for c in channels()}
    return [i for i in json.loads(setting("batch_selected", "[]")) if i in existing]


def panel(admin_id):
    jobs, chosen = drafts(admin_id), set(batch_selected())
    big = sum(j["size"] > DOWNLOAD_LIMIT and bool(thumb_for(j)) for j in jobs)
    modes = {j["mode"] for j in jobs}
    mode = MODE_NAMES[modes.pop()] if len(modes) == 1 else "Mixed"
    text = (f"📦 {len(jobs)} video(s) ready\n🖼 Thumbnail: {mode}\n"
            "Tick channels, then press Upload All. Captions stay unchanged.")
    if big:
        text += f"\n⚠️ {big} video(s) are too large: thumbnail will not change (cover only)."
    text += "\n\n📋 Upload order:\n" + serial_list(jobs)
    text = text[:3800]
    if not channels():
        text += "\nNo channels: press ➕ Add Channel, then 🔄"
    rows = [[btn(f"{'☑' if c['chat_id'] in chosen else '☐'} {c['title']}", f"b:t:{c['chat_id']}")]
            for c in channels()]
    rows += [[btn("✅ All", "b:all"), btn("⬜ None", "b:none"), btn("🔄", "b:ref")],
             [btn("🖼 Change Thumbnail", "b:thumb"), btn("⚙️ One by One", "b:each")],
             [btn(f"🚀 Upload All ({len(jobs)})", "b:go")],
             [btn("❌ Cancel All", "b:cancel")]]
    return text, kb(rows)


async def show_panel(bot, admin_id, delay=2):
    """Wait until forwarding pauses, then keep a single panel at the bottom of the chat."""
    await asyncio.sleep(delay)
    if not drafts(admin_id):
        return
    old = setting(f"panel:{admin_id}")
    if old:
        try:
            await bot.delete_message(admin_id, int(old))
        except TelegramError:
            pass
    text, markup = panel(admin_id)
    sent = await bot.send_message(admin_id, text, reply_markup=markup)
    set_setting(f"panel:{admin_id}", sent.message_id)


def schedule_panel(context, admin_id):
    old = context.bot_data.get("panel_task")
    if old and not old.done() and not context.bot_data.get("panel_sending"):
        old.cancel()

    async def later():
        await asyncio.sleep(2)
        context.bot_data["panel_sending"] = True      # never cancel half way through sending
        try:
            await show_panel(context.bot, admin_id, delay=0)
        finally:
            context.bot_data["panel_sending"] = False

    context.bot_data["panel_task"] = asyncio.create_task(later())


async def batch_progress(bot, batch):
    jobs = q("SELECT * FROM jobs WHERE batch=? ORDER BY message_id", batch)
    message_id = setting(f"batchmsg:{batch}")
    if not jobs or not message_id:
        return
    rows = q("SELECT t.*, j.file_name FROM job_targets t JOIN jobs j ON j.id=t.job_id WHERE j.batch=?", batch)
    count = lambda s: sum(r["status"] == s for r in rows)
    active = sum(j["status"] in ("queued", "processing") for j in jobs)
    now = time.monotonic()
    if active and now - _slots.get(("edit", batch), 0) < 3:
        return
    _slots[("edit", batch)] = now
    text = (f"📤 Batch #{batch}: {len(jobs) - active}/{len(jobs)} videos done\n"
            f"Total posts: {len(rows)}\n✅ Success: {count('success')}\n❌ Failed: {count('failed')}\n"
            f"❓ Unknown: {count('unknown')}\n⏳ Not sent: {count('pending') + count('sending')}")
    problems = [f"• #{r['job_id']} {r['file_name'][:30]} → {r['title']}: {r['status']} {r['note'][:80]}"
                for r in rows if r["status"] in ("failed", "unknown")]
    done = count("success") + count("failed") + count("unknown")
    text += "\n\n" + progress_bar(count("success"), len(rows))
    text += "\n" + speed_lines(batch, done, count("pending") + count("sending"), active)
    text += "\n" + system_usage()
    if problems:
        text += "\n\n" + "\n".join(problems[:15])
    buttons = []
    buttons.append([btn("🔄 Refresh", f"b:refresh:{batch}")])
    if active:
        buttons.append([btn("⏹ Stop", f"b:stop:{batch}")])
    else:
        text += "\n\n🏁 Finished"
        if count("unknown"):
            buttons.append([btn("✅ It is in the channel, send the rest", f"b:retry:{batch}")])
            buttons.append([btn("⚠️ Not in the channel, resend", f"b:resend:{batch}")])
        elif count("failed") or count("pending"):
            buttons.append([btn("🔁 Retry (in order)", f"b:retry:{batch}")])
    try:
        await bot.edit_message_text(text[:4000], chat_id=jobs[0]["chat_id"], message_id=int(message_id),
                                    reply_markup=kb(buttons) if buttons else None)
    except TelegramError as e:
        if "not modified" not in str(e).lower():
            log.warning("Could not update batch status: %s", e)


async def on_batch(update, context):
    query = update.callback_query
    admin = query.from_user.id
    parts = query.data.split(":")
    action = parts[1]

    if action == "refresh":
        batch = int(parts[2])
        restore_turbo()
        _slots.pop(("edit", batch), None)
        set_setting(f"batchmsg:{batch}", query.message.message_id)
        await query.answer("Refreshed")
        await batch_progress(context.bot, batch)
        return

    if action in ("stop", "retry", "resend"):
        batch = int(parts[2])
        if action == "stop":
            run("UPDATE jobs SET status='cancelled' WHERE batch=? AND status IN ('queued','processing')", batch)
            await query.answer("Stopping")
        else:
            if q1("SELECT 1 FROM jobs WHERE batch=? AND status IN ('queued','processing')", batch):
                await query.answer("Already in progress")
                return
            if action == "retry":      # admin checked the channel: unknown posts are there
                run("UPDATE job_targets SET status='success', note='assumed sent' WHERE status='unknown' "
                    "AND job_id IN (SELECT id FROM jobs WHERE batch=?)", batch)
            states = "('unknown','failed','pending')"
            STATS.pop(batch, None)
            ids = [j["id"] for j in sorted(q(
                f"SELECT * FROM jobs WHERE batch=? AND id IN (SELECT job_id FROM job_targets "
                f"WHERE status IN {states})", batch), key=order_key)]
            for job_id in ids:
                run(f"UPDATE job_targets SET status='pending', note='' WHERE job_id=? AND status IN {states}",
                    job_id)
                set_job(job_id, status="queued", status_msg=None)
                await queue.put(job_id)
            await query.answer("Queued" if ids else "Nothing to send")
        set_setting(f"batchmsg:{batch}", query.message.message_id)
        await batch_progress(context.bot, batch)
        return

    jobs, chosen = drafts(admin), batch_selected()
    if not jobs:
        await query.answer("No videos waiting.", show_alert=True)
        return

    if action == "go":
        if not chosen:
            await query.answer("Select at least one channel.", show_alert=True)
            return
        marks = ",".join("?" * len(chosen))
        dups = [j for j in jobs if q1(
            f"SELECT 1 FROM job_targets t JOIN jobs x ON x.id=t.job_id WHERE x.unique_id=? "
            f"AND t.chat_id IN ({marks}) AND (t.status IN ('success','unknown','sending') OR "
            f"(t.status='pending' AND x.status IN ('queued','processing')))", j["unique_id"], *chosen)]
        if dups and not all(j["dup_ok"] for j in dups):
            for j in dups:
                set_job(j["id"], dup_ok=1)
            await query.answer(f"⚠️ {len(dups)} video(s) may already be posted. Press again to send anyway.",
                               show_alert=True)
            return
        await query.answer("Queued 🚀")
        batch = q1("SELECT COALESCE(MAX(batch),0)+1 AS n FROM jobs")["n"]
        targets = [c for c in channels() if c["chat_id"] in chosen]
        seen, queued = set(), []
        for j in jobs:
            if j["unique_id"] in seen:          # same video forwarded twice
                set_job(j["id"], status="cancelled")
                continue
            seen.add(j["unique_id"])
            for c in targets:
                run("INSERT OR IGNORE INTO job_targets(job_id,chat_id,title) VALUES(?,?,?)",
                    j["id"], c["chat_id"], c["title"])
            set_job(j["id"], status="queued", batch=batch, status_msg=None)
            queued.append(j["id"])
        STATS.pop(batch, None)
        set_setting(f"batchmsg:{batch}", query.message.message_id)
        set_setting(f"panel:{admin}", "")       # this message now shows progress
        await batch_progress(context.bot, batch)
        for job_id in queued:
            await queue.put(job_id)
        return

    await query.answer()
    set_setting(f"panel:{admin}", query.message.message_id)
    if action == "t":
        cid = int(parts[2])
        chosen = [i for i in chosen if i != cid] if cid in chosen else chosen + [cid]
        set_setting("batch_selected", json.dumps(chosen))
    elif action == "all":
        set_setting("batch_selected", json.dumps([c["chat_id"] for c in channels()]))
    elif action == "none":
        set_setting("batch_selected", "[]")
    elif action == "thumb":               # cycle: none -> default -> custom
        available = ["none"]
        if q1("SELECT 1 FROM thumbnails WHERE name='default'") and setting("default_enabled", "1") == "1":
            available.append("default")
        custom = q1("SELECT * FROM thumbnails WHERE name='custom'")
        if custom:
            available.append("custom")
        current = jobs[0]["mode"]
        new = available[(available.index(current) + 1) % len(available)] if current in available else "none"
        for j in jobs:
            set_job(j["id"], mode=new, thumb=custom["thumb"] if new == "custom" else None,
                    cover=custom["cover"] if new == "custom" else None)
    elif action == "cancel":
        for j in jobs:
            set_job(j["id"], status="cancelled")
        set_setting(f"panel:{admin}", "")
        await edit(query, f"❌ {len(jobs)} video(s) cancelled.")
        return
    elif action == "each":
        for j in jobs:
            set_job(j["id"], selected=json.dumps(chosen))
            text, markup = job_menu(get_job(j["id"]))
            sent = await query.message.reply_text(text, reply_markup=markup)
            set_job(j["id"], status_msg=sent.message_id)
            await asyncio.sleep(1)
        return
    await edit(query, *panel(admin))


# --------------------------------------------------------------------------- upload worker

queue: asyncio.Queue = asyncio.Queue()


def mark(job_id, chat_id, status, note="", message_id=None):
    run("UPDATE job_targets SET status=?, note=?, message_id=? WHERE job_id=? AND chat_id=?",
        status, note[:200], message_id, job_id, chat_id)


SEND_RATE = 25          # per second, all channels together (Telegram allows about 30)
CHAT_GAP = 1.0          # seconds between sends to one channel (Telegram's guideline)
TURBO_GAP = 0.3         # Turbo: faster until Telegram objects
_slots: dict = {}


async def pace(chat_id):
    """Go as fast as allowed: reserve the next free slot, then wait for it."""
    now = time.monotonic()
    at = max(now, _slots.get("all", 0), _slots.get(chat_id, 0))
    _slots["all"] = at + 1 / SEND_RATE
    turbo = setting("turbo", "0") == "1" and ("slow", chat_id) not in _slots
    _slots[chat_id] = at + (TURBO_GAP if turbo else CHAT_GAP)
    await asyncio.sleep(at - now)


def restore_turbo():
    """Let slowed channels use Turbo spacing again. A wait Telegram already ordered still applies."""
    for key in [k for k in _slots if isinstance(k, tuple) and k[0] == "slow"]:
        del _slots[key]


async def send_one(bot, job, chat_id, source, extra):
    entities = [MessageEntity.de_json(e, bot) for e in json.loads(job["entities"])]
    for attempt in range(30):         # large batches will be told to wait many times
        await pace(chat_id)
        if get_job(job["id"])["status"] == "cancelled":
            return None
        try:
            return await bot.send_video(
                chat_id=chat_id, video=source, caption=job["caption"] or None,
                caption_entities=entities or None, parse_mode=None,
                width=job["width"], height=job["height"], duration=job["duration"],
                supports_streaming=True, has_spoiler=bool(job["spoiler"]),
                show_caption_above_media=bool(job["above"]),
                read_timeout=1800, write_timeout=1800, **extra)
        except RetryAfter as e:           # Telegram rejected it, so retrying cannot duplicate
            if attempt == 29:
                raise
            wait = e.retry_after
            wait = getattr(wait, "total_seconds", lambda: wait)() + 1
            log.info("Telegram asked to wait %ss for %s", wait, chat_id)
            _slots[chat_id] = time.monotonic() + wait
            _slots["slow", chat_id] = True          # back to the normal gap for this channel


async def process_job(bot, job_id):
    job = get_job(job_id)
    if not job or job["status"] != "queued":
        return
    set_job(job_id, status="processing")
    picture = thumb_for(job)
    (DATA_DIR / "tmp").mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=DATA_DIR / "tmp") as tmp:
        path = None
        if picture and job["size"] <= DOWNLOAD_LIMIT:
            await safe_edit(bot, job, f"Job #{job_id}: ⬇️ Downloading...")
            try:
                tg_file = await bot.get_file(job["file_id"], read_timeout=600)
                path = Path(tmp).resolve() / (Path(job["file_name"]).name or "video.mp4")
                started = time.monotonic()
                await tg_file.download_to_drive(path, read_timeout=1800)
                measure("⬇️ Download", job["size"], started)
            except (TelegramError, OSError) as e:
                log.warning("Download failed for job %s: %s", job_id, e)
                run("UPDATE job_targets SET status='failed', note=? WHERE job_id=? AND status='pending'",
                    f"Download failed: {e}"[:200], job_id)

        uploaded_id = cover_id = None
        async def deliver(t):
            nonlocal uploaded_id, cover_id
            if get_job(job_id)["status"] == "cancelled":
                return
            chat_id = t["chat_id"]
            if not q1("SELECT 1 FROM channels WHERE chat_id=?", chat_id):
                mark(job_id, chat_id, "failed", "Channel was removed")
                return
            if blocked(job, chat_id):
                mark(job_id, chat_id, "pending", "Waiting for an earlier episode")
                return
            extra, source = {}, uploaded_id or job["file_id"]
            if picture:
                extra["cover"] = cover_id or picture[1]
                if path and not uploaded_id:          # first real upload carries the thumbnail
                    source, extra["thumbnail"] = path, picture[0]
            mark(job_id, chat_id, "sending")
            try:
                started = time.monotonic()
                sent = await send_one(bot, job, chat_id, source, extra)
                if sent is not None and source is path:
                    measure("⬆️ Upload", job["size"], started)
            except (BadRequest, Forbidden) as e:      # BadRequest must precede NetworkError
                mark(job_id, chat_id, "failed", str(e))
            except NetworkError as e:                 # includes TimedOut: may have been delivered
                mark(job_id, chat_id, "unknown", str(e))
            except (TelegramError, OSError) as e:
                mark(job_id, chat_id, "failed", str(e))
            except Exception as e:
                log.exception("Unexpected upload error")
                mark(job_id, chat_id, "unknown", type(e).__name__)
            else:
                if sent is None:                       # stopped while waiting
                    mark(job_id, chat_id, "pending")
                    return
                note = ""
                cover = getattr(sent.video, "cover", None)
                if picture:
                    if cover:
                        cover_id = cover[-1].file_id
                        note = "cover confirmed"
                    else:
                        note = "cover NOT confirmed by Telegram"
                    if path:
                        uploaded_id = sent.video.file_id
                    else:
                        note += "; thumbnail unchanged (file too large)"
                mark(job_id, chat_id, "success", note, sent.message_id)

        await safe_edit(bot, job, report(job_id))
        todo = list(q("SELECT * FROM job_targets WHERE job_id=? AND status='pending'", job_id))
        while todo and path and not uploaded_id:     # upload the file once, then reuse its file_id
            await deliver(todo.pop(0))
        await asyncio.gather(*(deliver(t) for t in todo))

    if get_job(job_id)["status"] != "cancelled":
        set_job(job_id, status="done")
    await safe_edit(bot, job, report(job_id, final=True), retry_markup(job_id))


async def worker(bot):
    while True:
        job_id = await queue.get()
        try:
            await process_job(bot, job_id)
        except Exception:
            log.exception("Job %s crashed", job_id)
            interrupt(job_id)
        try:
            job = get_job(job_id)
            if job and job["batch"]:
                await batch_progress(bot, job["batch"])
        except Exception:
            log.exception("Batch progress failed")
        finally:
            queue.task_done()


def interrupt(job_id):
    run("UPDATE job_targets SET status='unknown' WHERE job_id=? AND status='sending'", job_id)
    set_job(job_id, status="interrupted")

# --------------------------------------------------------------------------- backup / restore

BACKUP_PREFIX = "bot_backup"
BACKUP_KEYS = ("default_enabled", "turbo", "batch_selected", "backup_channel")


def build_backup():
    """Channels, settings and thumbnails as JSON bytes. The bot token is never included."""
    data = {
        "app": BACKUP_PREFIX,
        "created": time.time(),
        "channels": [[c["chat_id"], c["title"]] for c in channels()],
        "settings": {r["key"]: r["value"] for r in q("SELECT * FROM settings")
                     if r["key"] in BACKUP_KEYS},
        "thumbnails": [[r["name"], base64.b64encode(r["thumb"]).decode(),
                        base64.b64encode(r["cover"]).decode()]
                       for r in q("SELECT * FROM thumbnails")],
    }
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


def parse_backup(raw: bytes):
    """Check the whole file before anything is written."""
    try:
        data = json.loads(raw.decode("utf-8-sig"))
        if data["app"] != BACKUP_PREFIX:
            raise ValueError
        return {
            "created": float(data["created"]),
            "channels": [(int(i), str(t)) for i, t in data["channels"]],
            "settings": {k: str(v) for k, v in data["settings"].items() if k in BACKUP_KEYS},
            "thumbnails": [(str(n), base64.b64decode(a, validate=True), base64.b64decode(b, validate=True))
                           for n, a, b in data["thumbnails"]],
        }
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ValueError("এটি সঠিক ব্যাকআপ ফাইল নয়।") from None


def apply_backup(data):
    """Merge: adds or updates, never deletes a channel that is already saved."""
    with db:          # all or nothing
        db.executemany("INSERT OR REPLACE INTO channels VALUES(?,?)", data["channels"])
        db.executemany("INSERT OR REPLACE INTO settings VALUES(?,?)", list(data["settings"].items()))
        db.executemany("INSERT OR REPLACE INTO thumbnails VALUES(?,?,?)", data["thumbnails"])


def backup_channel():
    """The backup channel ID (set in the bot, or in BACKUP_CHANNEL_ID), or None."""
    value = setting("backup_channel") or BACKUP_CHANNEL_ID
    return int(value) if value.lstrip("-").isdigit() else None


def bot_summary(bot):
    """Short bot information for the backup file caption (no token)."""
    total = q1("SELECT COUNT(*) AS n FROM jobs")["n"]
    sent = q1("SELECT COUNT(*) AS n FROM job_targets WHERE status='success'")["n"]
    failed = q1("SELECT COUNT(*) AS n FROM job_targets WHERE status='failed'")["n"]
    has = bool(q1("SELECT 1 FROM thumbnails WHERE name='default'"))
    return (f"💾 Backup — {time.strftime('%Y-%m-%d %H:%M:%S %Z')}\n\n"
            f"🤖 Bot: {bot.first_name}\n"
            f"👤 Username: @{bot.username}\n"
            f"🔗 Link: https://t.me/{bot.username}\n"
            f"🆔 Bot ID: {bot.id}\n\n"
            f"📢 Channels: {len(channels())}\n"
            f"🎬 Total videos: {total}\n"
            f"✅ Sent posts: {sent}\n"
            f"❌ Failed posts: {failed}\n"
            f"🖼 Default thumbnail: {'saved' if has else 'not set'}\n"
            f"⚡ Turbo: {'ON' if setting('turbo', '0') == '1' else 'OFF'}\n\n"
            "এই ফাইলটি মুছবেন না।")[:1024]


async def channel_details(bot):
    """One block per upload channel, with its link when the channel is public."""
    blocks = []
    for number, c in enumerate(channels(), 1):
        try:
            chat = await bot.get_chat(c["chat_id"])
            link = f"https://t.me/{chat.username}" if chat.username else "প্রাইভেট চ্যানেল"
        except TelegramError:
            link = "লিংক পাওয়া যায়নি"
        blocks.append(f"{number}. {c['title']}\n🆔 {c['chat_id']}\n🔗 {link}")
    return blocks


async def send_channel_list(bot, dest, reply_to):
    text = "📋 চ্যানেল তালিকা"
    for block in await channel_details(bot):
        if len(text) + len(block) > 3500:      # Telegram message limit
            await bot.send_message(dest, text, disable_notification=True,
                                   disable_web_page_preview=True)
            text = "📋 চ্যানেল তালিকা (বাকি অংশ)"
        text += "\n\n" + block
    await bot.send_message(dest, text, reply_to_message_id=reply_to, disable_notification=True,
                           disable_web_page_preview=True)


async def send_backup(bot, dest):
    """Send the backup file to a chat and pin it, so a restarted bot can find it again."""
    name = f"{BACKUP_PREFIX}_{time.strftime('%Y%m%d_%H%M%S')}.json"
    sent = await bot.send_document(
        dest, document=build_backup(), filename=name, disable_notification=True,
        caption=bot_summary(bot))
    try:
        await bot.pin_chat_message(dest, sent.message_id, disable_notification=True)
        old = setting(f"backupmsg:{dest}")
        if old:
            await bot.unpin_chat_message(dest, int(old))
    except TelegramError as e:
        log.warning("Could not pin backup: %s", e)
    set_setting(f"backupmsg:{dest}", sent.message_id)
    if channels():
        try:
            await send_channel_list(bot, dest, sent.message_id)
        except TelegramError as e:
            log.warning("Could not send channel list: %s", e)


async def deliver_backup(bot):
    """Backup channel first; the admins get the file if there is none or it fails."""
    dest = backup_channel()
    if dest:
        try:
            await send_backup(bot, dest)
            return "✅ ব্যাকআপ চ্যানেলে পাঠানো হয়েছে।"
        except TelegramError as e:
            log.warning("Backup channel failed: %s", e)
    for admin_id in ADMIN_IDS:
        try:
            if dest:
                await bot.send_message(admin_id, "⚠️ ব্যাকআপ চ্যানেলে পাঠানো যায়নি, তাই এখানে পাঠাচ্ছি।")
            await send_backup(bot, admin_id)
        except TelegramError as e:
            log.warning("Backup failed: %s", e)
    return "💾 ব্যাকআপ ফাইল অ্যাডমিন চ্যাটে পাঠানোর চেষ্টা করা হয়েছে।"


async def auto_backup(bot):
    """Called after every change."""
    await deliver_backup(bot)


async def set_backup_channel(update, context, ref):
    try:
        chat = await context.bot.get_chat(ref)
    except TelegramError as e:
        await update.effective_message.reply_text(f"❌ Invalid channel: {e}\nবটকে আগে অ্যাডমিন করুন।")
        return
    if chat.type != "channel":
        await update.effective_message.reply_text("❌ এটি চ্যানেল নয়।")
        return
    ok, reason = await check_permission(context.bot, chat.id)
    if not ok:
        await update.effective_message.reply_text(f"❌ {chat.title}: {reason}")
        return
    if q1("SELECT 1 FROM channels WHERE chat_id=?", chat.id):
        await update.effective_message.reply_text(
            "❌ এটি আপলোড চ্যানেল। ব্যাকআপের জন্য আলাদা প্রাইভেট চ্যানেল দিন।")
        return
    set_setting("backup_channel", chat.id)
    context.user_data.pop("await", None)
    await update.effective_message.reply_text(
        f"✅ Backup channel: {chat.title}\nID: {chat.id}\n\n"
        f"রিস্টার্টের পর অটো রিস্টোরের জন্য হোস্টিংয়ে দিন:\nBACKUP_CHANNEL_ID={chat.id}",
        reply_markup=home_button())
    await auto_backup(context.bot)


async def cmd_backupchannel(update, context):
    context.user_data["await"] = ("backupch",)
    current = backup_channel()
    await update.effective_message.reply_text(
        f"বর্তমান ব্যাকআপ চ্যানেল: {current or 'সেট করা নেই'}\n\n"
        "প্রাইভেট চ্যানেলের ID (-100...) পাঠান, বা সেখান থেকে একটি পোস্ট ফরওয়ার্ড করুন।",
        reply_markup=cancel_button())


async def read_document(bot, file_id):
    tg_file = await bot.get_file(file_id)
    if BOT_API_URL:
        with tempfile.TemporaryDirectory() as tmp:
            path = await tg_file.download_to_drive(Path(tmp) / "backup.json")
            return Path(path).read_bytes()
    return bytes(await tg_file.download_as_bytearray())


async def restore_on_start(bot):
    """Only for a brand new database: load the newest pinned backup."""
    found = []
    for source in [backup_channel(), *ADMIN_IDS]:
        if not source:
            continue
        try:
            chat = await bot.get_chat(source)
            doc = getattr(chat.pinned_message, "document", None)
            if doc and (doc.file_name or "").startswith(BACKUP_PREFIX):
                found.append(parse_backup(await read_document(bot, doc.file_id)))
        except (TelegramError, ValueError, OSError) as e:
            log.warning("Auto restore failed for %s: %s", source, e)
    if not found:
        return
    data = max(found, key=lambda d: d["created"])
    apply_backup(data)
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, f"♻️ Auto restore সম্পন্ন: {len(data['channels'])} channel(s)")
        except TelegramError as e:
            log.warning("Could not notify: %s", e)


async def cmd_backup(update, context):
    await update.effective_message.reply_text(await deliver_backup(context.bot), reply_markup=home_button())


async def cmd_restore(update, context):
    context.user_data["await"] = ("restore",)
    await update.effective_message.reply_text(
        "♻️ ব্যাকআপ ফাইলটি (.json) পাঠান বা ফরওয়ার্ড করুন।", reply_markup=cancel_button())


async def on_backup_file(update, context):
    msg = update.message
    state = context.user_data.get("await")
    if not state or state[0] != "restore":
        await msg.reply_text("রিস্টোর করতে আগে ♻️ Restore চাপুন, তারপর ফাইলটি পাঠান।",
                             reply_markup=admin_panel())
        return
    if (msg.document.file_size or 0) > 10 * 1024 * 1024:
        await msg.reply_text("❌ File too large.")
        return
    try:
        data = parse_backup(await read_document(context.bot, msg.document.file_id))
        apply_backup(data)
    except (ValueError, TelegramError, OSError, sqlite3.Error) as e:
        await msg.reply_text(f"❌ {e}")
        return
    context.user_data.pop("await", None)
    restore_turbo()
    await msg.reply_text(f"✅ Restore সম্পন্ন। মোট চ্যানেল: {len(channels())}", reply_markup=home_button())
    await auto_backup(context.bot)


# --------------------------------------------------------------------------- handlers

async def guard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user, chat = update.effective_user, update.effective_chat
    if user and user.id in ADMIN_IDS and chat and chat.type == "private":
        return
    if update.callback_query:
        await update.callback_query.answer("⛔ Unauthorized", show_alert=True)
    elif update.message and chat.type == "private":
        await update.message.reply_text(f"⛔ Unauthorized. Your ID: {user.id}")
    raise ApplicationHandlerStop


PANEL = [[("📦 Upload Panel", "upload")],
         [("📢 Channels", "channels"), ("➕ Add Channel", "add")],
         [("🗑 Remove Channel", "remove"), ("🖼 Set Thumbnail", "thumb")],
         [("⚙️ Settings", "settings"), ("📊 Status", "status")],
         [("📜 History", "history"), ("❓ Help", "help")],
         [("💾 Backup", "backup"), ("♻️ Restore", "restore")],
         [("🗄 Backup Channel", "bchannel")],
         [("⛔ Stop All", "stop")]]

HELP = """🤖 Multi-Channel Video Upload Bot

1. Send /admin and press ➕ Add Channel
2. Forward as many videos as you like
3. Tick channels and press 🚀 Upload All

Only publish videos you own or have permission to republish."""


def cancel_button():
    return kb([[btn("❌ Cancel", "x:input")]])


def admin_panel():
    return kb([[btn(text, f"a:{action}") for text, action in row] for row in PANEL])


def home_button():
    return kb([[btn("🏠 Admin Panel", "a:home")]])


async def cmd_admin(update, context):
    context.user_data.pop("await", None)
    await update.effective_message.reply_text("🛠 Admin Panel", reply_markup=admin_panel())


async def cmd_help(update, context):
    await update.effective_message.reply_text(HELP, reply_markup=home_button())


async def on_panel(update, context):
    query = update.callback_query
    action = query.data.split(":")[1]
    await query.answer()
    context.user_data.pop("await", None)
    context.args = []
    if action == "refresh":
        restore_turbo()
        await edit(query, *status_view())
        return
    if action == "home":
        await query.message.reply_text("🛠 Admin Panel", reply_markup=admin_panel())
        return
    actions = {"upload": show_upload_panel, "channels": cmd_channels, "add": cmd_addchannel,
               "remove": cmd_removechannel, "thumb": cmd_setthumbnail, "settings": cmd_settings,
               "status": cmd_status, "history": cmd_history, "help": cmd_help, "stop": ask_stop,
               "backup": cmd_backup, "restore": cmd_restore,
               "bchannel": cmd_backupchannel}
    await actions[action](update, context)


async def show_upload_panel(update, context):
    admin = update.effective_user.id
    if drafts(admin):
        await show_panel(context.bot, admin, delay=0)
    else:
        await update.effective_message.reply_text("No videos waiting. Forward videos to me first.",
                                                  reply_markup=home_button())


async def ask_stop(update, context):
    await update.effective_message.reply_text("Stop all uploads and cancel waiting videos?",
                                    reply_markup=kb([[btn("⛔ Yes, stop all", "x:stop")],
                                                     [btn("⬅️ No, keep going", "x:keep")]]))


async def check_permission(bot, chat_id):
    try:
        m = await bot.get_chat_member(chat_id, bot.id)
    except TelegramError as e:
        return False, str(e)
    if m.status == "creator":
        return True, "OK"
    if m.status != "administrator":
        return False, "Bot is not an administrator"
    if getattr(m, "can_post_messages", None) is False:
        return False, "'Post Messages' permission is off"
    return True, "OK"


async def add_channel(update, context, ref):
    try:
        chat = await context.bot.get_chat(ref)
    except TelegramError as e:
        await update.effective_message.reply_text(f"❌ Invalid channel: {e}\nMake the bot an admin first.")
        return
    if chat.type not in ("channel", "supergroup", "group"):
        await update.effective_message.reply_text("❌ That is not a channel or group.")
        return
    ok, reason = await check_permission(context.bot, chat.id)
    if not ok:
        await update.effective_message.reply_text(f"❌ {chat.title}: {reason}")
        return
    if chat.id == backup_channel():
        await update.effective_message.reply_text("❌ এটি ব্যাকআপ চ্যানেল, আপলোড চ্যানেল হিসেবে যোগ করা যাবে না।")
        return
    run("INSERT OR REPLACE INTO channels VALUES(?,?)", chat.id, chat.title)
    context.user_data.pop("await", None)
    await update.effective_message.reply_text(f"✅ Added: {chat.title}\nID: {chat.id}",
                                              reply_markup=home_button())
    await auto_backup(context.bot)


def parse_ref(text):
    text = text.strip().replace("https://t.me/", "@")
    return int(text) if text.lstrip("-").isdigit() else text


async def cmd_addchannel(update, context):
    if context.args:
        await add_channel(update, context, parse_ref(context.args[0]))
    else:
        context.user_data["await"] = ("channel",)
        await update.effective_message.reply_text(
            "Send the channel @username or ID (-100...), or forward a post from the channel.",
            reply_markup=cancel_button())

async def cmd_channels(update, context):
    lines = []
    for c in channels():
        ok, reason = await check_permission(context.bot, c["chat_id"])
        lines.append(f"{'✅' if ok else '❌'} {c['title']}\n    {c['chat_id']} — {reason}")
    await update.effective_message.reply_text("\n".join(lines)[:4000] or "No channels yet. Press ➕ Add Channel.",
                                              reply_markup=home_button())


async def cmd_removechannel(update, context):
    rows = [[btn(f"🗑 {c['title']}", f"rm:{c['chat_id']}")] for c in channels()]
    await update.effective_message.reply_text("Remove which channel?" if rows else "No channels.",
                                    reply_markup=kb(rows) if rows else None)


async def cmd_setthumbnail(update, context):
    context.user_data["await"] = ("default",)
    await update.effective_message.reply_text("🖼 Send a JPEG image to use as the default thumbnail.",
                                    reply_markup=cancel_button())


def settings_menu():
    has = bool(q1("SELECT 1 FROM thumbnails WHERE name='default'"))
    on = setting("default_enabled", "1") == "1"
    text = (f"⚙️ Settings\nChannels: {len(channels())}\n"
            f"Default thumbnail: {'saved' if has else 'not set'} ({'ON' if on else 'OFF'})\n"
            f"Max size for thumbnail change: {DOWNLOAD_LIMIT // 1048576} MB")
    return text, kb([[btn("Disable default" if on else "Enable default", "s:toggle")],
                     [btn("Set / replace", "s:set"), btn("Preview", "s:preview")],
                     [btn("Remove default", "s:remove")],
                     [btn("⚡ Turbo speed: ON" if setting("turbo", "0") == "1" else "⚡ Turbo speed: OFF",
                          "s:turbo")],
                     [btn("🏠 Admin Panel", "a:home")]])


async def cmd_settings(update, context):
    text, markup = settings_menu()
    await update.effective_message.reply_text(text, reply_markup=markup)


async def cmd_history(update, context):
    lines = []
    for j in q("SELECT * FROM jobs ORDER BY id DESC LIMIT 10"):
        targets = q("SELECT * FROM job_targets WHERE job_id=?", j["id"])
        names = ", ".join(f"{t['title']}({t['status']})" for t in targets)
        lines.append(f"#{j['id']} {j['created']} UTC [{j['status']}]\n{j['file_name']}\n{names}")
    await update.effective_message.reply_text("\n\n".join(lines)[:4000] or "No history.",
                                              reply_markup=home_button())


async def on_video(update, context):
    msg = update.message
    v = msg.video
    if msg.has_protected_content:
        await msg.reply_text("⛔ Protected content cannot be republished.")
        return
    context.user_data.pop("await", None)
    entities = json.dumps([e.to_dict() for e in msg.caption_entities])
    has_default = q1("SELECT 1 FROM thumbnails WHERE name='default'")
    mode = "default" if has_default and setting("default_enabled", "1") == "1" else "none"
    cur = run(
        "INSERT OR IGNORE INTO jobs(admin_id,chat_id,message_id,file_id,unique_id,file_name,size,width,"
        "height,duration,spoiler,above,caption,entities,orig_caption,orig_entities,mode) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        update.effective_user.id, msg.chat_id, msg.message_id, v.file_id, v.file_unique_id,
        v.file_name or f"{v.file_unique_id}.mp4", v.file_size or 0, v.width, v.height,
        int(getattr(v.duration, "total_seconds", lambda: v.duration)()),
        int(bool(msg.has_media_spoiler)), int(bool(msg.show_caption_above_media)),
        msg.caption or "", entities, msg.caption or "", entities, mode)
    if not cur.rowcount:
        return  # same Telegram update delivered twice
    schedule_panel(context, update.effective_user.id)


async def on_image(update, context):
    msg = update.message
    item = msg.photo[-1] if msg.photo else msg.document
    if (item.file_size or 0) > 10 * 1024 * 1024:
        await msg.reply_text("❌ Image too large (max 10 MB).")
        return
    state = context.user_data.get("await")
    try:
        tg_file = await context.bot.get_file(item.file_id)
        if BOT_API_URL:
            with tempfile.TemporaryDirectory() as tmp:
                path = await tg_file.download_to_drive(Path(tmp) / "img.jpg")
                raw = Path(path).read_bytes()
        else:
            raw = bytes(await tg_file.download_as_bytearray())
        thumb, cover = make_thumbnail(raw)
    except (ValueError, TelegramError, OSError) as e:
        await msg.reply_text(f"❌ {e}")
        return
    name = "default" if state and state[0] == "default" else "custom"
    run("INSERT OR REPLACE INTO thumbnails VALUES(?,?,?)", name, thumb, cover)
    context.user_data.pop("await", None)
    if name == "default":
        set_setting("default_enabled", "1")
    await msg.reply_photo(thumb, caption=f"✅ {name.title()} thumbnail saved (preview).")
    if name == "default":
        await auto_backup(context.bot)
    if state and state[0] == "job":
        job = get_job(state[1])
        if job and job["status"] == "draft":
            set_job(job["id"], mode="custom", thumb=thumb, cover=cover)
            text, markup = job_menu(get_job(job["id"]))
            sent = await msg.reply_text(text, reply_markup=markup)
            set_job(job["id"], status_msg=sent.message_id)


async def on_text(update, context):
    msg = update.message
    state = context.user_data.get("await")
    if not state:
        await cmd_admin(update, context)
        return
    if state[0] == "backupch":
        origin = getattr(msg.forward_origin, "chat", None)
        await set_backup_channel(update, context, origin.id if origin else parse_ref(msg.text))
    elif state[0] == "channel":
        origin = getattr(msg.forward_origin, "chat", None)
        await add_channel(update, context, origin.id if origin else parse_ref(msg.text))
    elif state[0] == "caption":
        job = get_job(state[1])
        context.user_data.pop("await")
        if not job or job["status"] != "draft":
            await msg.reply_text("That job is no longer editable.")
            return
        if len(msg.text) > 1024:
            context.user_data["await"] = state
            await msg.reply_text("Caption is longer than 1024 characters. Send a shorter one.")
            return
        set_job(job["id"], caption=msg.text, entities=json.dumps([e.to_dict() for e in msg.entities]))
        text, markup = job_menu(get_job(job["id"]))
        sent = await msg.reply_text(text, reply_markup=markup)
        set_job(job["id"], status_msg=sent.message_id)
    else:
        await msg.reply_text("Please send a JPEG image.", reply_markup=cancel_button())


async def on_other(update, context):
    await update.message.reply_text(
        "❌ Unsupported media. Send it as a 'Video', not as a 'File'.")


async def edit(query, text, markup=None):
    try:
        await query.edit_message_text(text, reply_markup=markup)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


async def on_callback(update, context):
    query = update.callback_query
    parts = query.data.split(":")

    if parts[0] == "a":
        await on_panel(update, context)
        return

    if parts[0] == "x":
        await query.answer()
        if parts[1] == "input":
            context.user_data.pop("await", None)
            await edit(query, "Cancelled.")
        elif parts[1] == "keep":
            await edit(query, "OK, nothing was stopped.")
        else:
            cur = run("UPDATE jobs SET status='cancelled' WHERE status IN ('processing','queued','draft')")
            await edit(query, f"⛔ {cur.rowcount} video(s) stopped. A message already being sent cannot be stopped.")
        return

    if parts[0] == "b":
        await on_batch(update, context)
        return

    if parts[0] == "rm":            # ask first
        row = q1("SELECT * FROM channels WHERE chat_id=?", int(parts[1]))
        await query.answer()
        if not row:
            await edit(query, "এই চ্যানেলটি আগেই রিমুভ হয়েছে।", home_button())
            return
        await edit(query, f"শুধু এই চ্যানেলটি রিমুভ করবেন?\n\n📢 {row['title']}", kb([
            [btn("🗑 হ্যাঁ, রিমুভ করুন", f"rmy:{row['chat_id']}")],
            [btn("⬅️ না", "a:remove")]]))
        return

    if parts[0] == "rmy":           # delete exactly this one channel
        row = q1("SELECT * FROM channels WHERE chat_id=?", int(parts[1]))
        cur = run("DELETE FROM channels WHERE chat_id=?", int(parts[1]))
        await query.answer("Removed" if cur.rowcount else "Already removed")
        name = row["title"] if row else "Channel"
        left = "\n".join(f"• {c['title']}" for c in channels()) or "(নেই)"
        await edit(query, f"✅ রিমুভ হয়েছে: {name}\n\nবাকি চ্যানেল:\n{left}"[:4000], home_button())
        if cur.rowcount:
            await auto_backup(context.bot)
        return

    if parts[0] == "s":
        action = parts[1]
        row = q1("SELECT thumb FROM thumbnails WHERE name='default'")
        if action == "preview":
            await query.answer(None if row else "No default thumbnail")
            if row:
                await query.message.reply_photo(row["thumb"])
            return
        await query.answer()
        if action == "toggle":
            set_setting("default_enabled", "0" if setting("default_enabled", "1") == "1" else "1")
        elif action == "turbo":
            set_setting("turbo", "0" if setting("turbo", "0") == "1" else "1")
            restore_turbo()
        elif action == "remove":
            run("DELETE FROM thumbnails WHERE name='default'")
        elif action == "set":
            context.user_data["await"] = ("default",)
            await query.message.reply_text("🖼 Send a JPEG image.")
            return
        await edit(query, *settings_menu())
        await auto_backup(context.bot)
        return

    job_id, action = int(parts[1]), parts[2]
    job = get_job(job_id)
    if not job or job["admin_id"] != query.from_user.id:
        await query.answer("Job not found", show_alert=True)
        return

    if action in ("retry", "resend"):
        if job["status"] not in ("done", "interrupted", "cancelled"):
            await query.answer("Already in progress")
            return
        states = "('unknown')" if action == "resend" else "('failed','pending')"
        cur = run(f"UPDATE job_targets SET status='pending', note='' WHERE job_id=? AND status IN {states}",
                  job_id)
        if not cur.rowcount:
            await query.answer("Nothing to send")
            return
        set_job(job_id, status="queued", status_msg=query.message.message_id)
        await query.answer("Queued")
        await queue.put(job_id)
        return

    if job["status"] != "draft":
        await query.answer("This job has already started or closed.",
                           show_alert=True)
        return
    set_job(job_id, status_msg=query.message.message_id)
    chosen = selected_ids(job)

    if action == "go":
        if not chosen:
            await query.answer("Select at least one channel.", show_alert=True)
            return
        dups = q(f"SELECT DISTINCT c.title FROM job_targets t JOIN jobs j ON j.id=t.job_id "
                 f"JOIN channels c ON c.chat_id=t.chat_id WHERE j.unique_id=? AND "
                 f"(t.status IN ('success','unknown','sending') OR "
                 f"(t.status='pending' AND j.status IN ('queued','processing'))) "
                 f"AND t.chat_id IN ({','.join('?' * len(chosen))})", job["unique_id"], *chosen)
        if dups and not job["dup_ok"]:
            set_job(job_id, dup_ok=1)
            names = ", ".join(d["title"] for d in dups)
            await query.answer(f"⚠️ Possibly already sent to: {names[:120]}. Press Upload again to "
                               "send anyway.", show_alert=True)
            return
        for c in channels():
            if c["chat_id"] in chosen:
                run("INSERT OR IGNORE INTO job_targets(job_id,chat_id,title) VALUES(?,?,?)",
                    job_id, c["chat_id"], c["title"])
        set_job(job_id, status="queued")
        await query.answer("Queued 🚀")
        await edit(query, report(job_id))
        await queue.put(job_id)
        return

    await query.answer()
    j = job_id
    if action == "t":
        cid = int(parts[3])
        chosen = [i for i in chosen if i != cid] if cid in chosen else chosen + [cid]
        set_job(j, selected=json.dumps(chosen), dup_ok=0)
    elif action == "all":
        set_job(j, selected=json.dumps([c["chat_id"] for c in channels()]), dup_ok=0)
    elif action == "none":
        set_job(j, selected="[]")
    elif action == "cancel":
        set_job(j, status="cancelled")
        context.user_data.pop("await", None)
        await edit(query, f"❌ Job #{j} cancelled.")
        return
    elif action == "thumb":
        await edit(query, "🖼 Choose a thumbnail:", kb([
            [btn("1. Use Custom Thumbnail", f"j:{j}:custom")],
            [btn("2. Use Default Thumbnail", f"j:{j}:default")],
            [btn("3. Upload New Thumbnail", f"j:{j}:new")],
            [btn("4. No Custom Thumbnail", f"j:{j}:nothumb")],
            [btn("👁 Preview", f"j:{j}:preview"), btn("⬅️ Back", f"j:{j}:back")]]))
        return
    elif action == "custom":
        row = q1("SELECT * FROM thumbnails WHERE name='custom'")
        if not row:
            action = "new"
        else:
            set_job(j, mode="custom", thumb=row["thumb"], cover=row["cover"])
    elif action == "default":
        set_job(j, mode="default")
        if not thumb_for(get_job(j)):
            set_job(j, mode="none")
            await query.message.reply_text("Default is not set or is disabled. See ⚙️ Settings.")
    elif action == "nothumb":
        set_job(j, mode="none")
    elif action == "preview":
        picture = thumb_for(job)
        if picture:
            await query.message.reply_photo(picture[0], caption=f"Preview for job #{j}")
        else:
            await query.message.reply_text("No custom thumbnail selected.")
        return
    elif action == "cap":
        await edit(query, f"📝 Caption:\n{job['caption'] or '(none)'}"[:4000], kb([
            [btn("✏️ Edit", f"j:{j}:capedit"), btn("🗑 Remove", f"j:{j}:capdel")],
            [btn("↩️ Original", f"j:{j}:caporig"), btn("⬅️ Back", f"j:{j}:back")]]))
        return
    elif action == "capedit":
        context.user_data["await"] = ("caption", j)
        await query.message.reply_text(f"Job #{j}: send the new caption.")
        return
    elif action == "capdel":
        set_job(j, caption="", entities="[]")
    elif action == "caporig":
        set_job(j, caption=job["orig_caption"], entities=job["orig_entities"])

    if action == "new":
        context.user_data["await"] = ("job", j)
        await query.message.reply_text(f"Job #{j}: send a JPEG thumbnail.")
        return
    await edit(query, *job_menu(get_job(j)))


async def on_error(update, context):
    log.error("Handler error", exc_info=context.error)
    if isinstance(update, Update) and update.effective_user and update.effective_user.id in ADMIN_IDS:
        try:
            await context.bot.send_message(update.effective_user.id,
                                           f"⚠️ Error: {type(context.error).__name__}. See logs.")
        except TelegramError:
            pass

# --------------------------------------------------------------------------- startup

async def post_init(app: Application):
    if app.bot_data.pop("fresh_db", False):
        await restore_on_start(app.bot)
    stuck = q("SELECT * FROM jobs WHERE status IN ('queued','processing')")
    for job in stuck:
        interrupt(job["id"])
    for batch in {j["batch"] for j in stuck if j["batch"]}:
        try:
            sent = await app.bot.send_message(stuck[0]["chat_id"], f"♻️ Bot restarted. Batch #{batch}")
            set_setting(f"batchmsg:{batch}", sent.message_id)
            await batch_progress(app.bot, batch)
        except TelegramError as e:
            log.warning("Could not notify: %s", e)
    for job in (j for j in stuck if not j["batch"]):
        try:
            await app.bot.send_message(job["chat_id"], "♻️ Bot restarted.\n" + report(job["id"], True),
                                       reply_markup=retry_markup(job["id"]))
        except TelegramError as e:
            log.warning("Could not notify: %s", e)
    try:
        await app.bot.set_my_commands([BotCommand("admin", "Open Admin Panel")])
    except TelegramError as e:
        log.warning("Could not set commands: %s", e)
    if setting("keyboard_removed") != "1":        # clear the old bottom buttons once
        for admin_id in ADMIN_IDS:
            try:
                await app.bot.send_message(admin_id, "Bottom buttons removed. Send /admin.",
                                           reply_markup=ReplyKeyboardRemove())
                set_setting("keyboard_removed", "1")
            except TelegramError as e:
                log.warning("Could not remove keyboard: %s", e)
    system_usage()                      # first CPU reading is always 0, so prime it
    app.bot_data["worker"] = asyncio.create_task(worker(app.bot))
    app.bot_data["ticker"] = asyncio.create_task(ticker(app.bot))


async def post_shutdown(app: Application):
    tasks = [app.bot_data[n] for n in ("worker", "ticker") if n in app.bot_data]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def main():
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)   # keeps the token out of logs
    if not BOT_TOKEN or not ADMIN_IDS:
        raise SystemExit("Set BOT_TOKEN and ADMIN_ID in .env or environment variables.")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(DATA_DIR / "tmp", ignore_errors=True)
    fresh = not (DATA_DIR / "bot.db").exists()
    init_db(DATA_DIR / "bot.db")

    builder = (ApplicationBuilder().token(BOT_TOKEN).post_init(post_init).post_shutdown(post_shutdown)
               .connect_timeout(30).read_timeout(60).write_timeout(60).media_write_timeout(1800))
    if BOT_API_URL:
        builder = (builder.base_url(f"{BOT_API_URL}/bot")
                   .base_file_url(f"{BOT_API_URL}/file/bot").local_mode(True))
    app = builder.build()
    app.bot_data["fresh_db"] = fresh

    app.add_handler(TypeHandler(Update, guard), group=-1)
    app.add_handler(CommandHandler(["start", "admin"], cmd_admin, filters=filters.UpdateType.MESSAGE))
    new = filters.UpdateType.MESSAGE
    # A forwarded post while adding a channel may contain media, so this check comes first.
    app.add_handler(MessageHandler(new & filters.Document.FileExtension("json"), on_backup_file))
    app.add_handler(MessageHandler(new & filters.FORWARDED, on_forward))
    app.add_handler(MessageHandler(new & filters.VIDEO, on_video))
    app.add_handler(MessageHandler(new & (filters.PHOTO | filters.Document.IMAGE), on_image))
    app.add_handler(MessageHandler(new & filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(new & ~filters.COMMAND, on_other))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_error_handler(on_error)
    log.info("Bot started (%s Bot API)", "local" if BOT_API_URL else "cloud")
    app.run_polling(allowed_updates=["message", "callback_query"])


async def on_forward(update, context):
    msg = update.message
    state = context.user_data.get("await")
    origin = getattr(msg.forward_origin, "chat", None)
    if state and state[0] == "backupch" and origin:
        await set_backup_channel(update, context, origin.id)
    elif state and state[0] == "channel" and origin:
        await add_channel(update, context, origin.id)
    elif msg.video:
        await on_video(update, context)
    elif msg.photo or (msg.document and (msg.document.mime_type or "").startswith("image/")):
        await on_image(update, context)
    elif msg.text:
        await on_text(update, context)
    else:
        await on_other(update, context)


if __name__ == "__main__":
    main()
  
