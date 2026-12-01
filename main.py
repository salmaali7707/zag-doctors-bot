"""
ZAG Doctors missing-content bot — hourly checker.

READER: a separate Telegram user account, READ-ONLY in this code.
  Pyrogram is used ONLY for get_chat_history. This script never
  calls send_message / edit / delete on the reader account.

SENDER: a Bot API bot (BOT_TOKEN). It sends admin messages to the admin
group and "done" replies. It never posts to channels and never edits or
deletes anyone else's messages.

SECRETS: TG_API_ID, TG_API_HASH, TG_SESSION, BOT_TOKEN come ONLY from
environment variables (GitHub Secrets in Actions). They are never printed,
never logged, and never written to any file. Any log line that could
contain a token/session is masked before printing.
TG_SESSION must be a **Pyrogram** session string (created with a
Pyrogram login) — it is NOT interchangeable with a Telethon session
string.

DRY RUN: DRY_RUN=1 (the default) writes preview.md listing exactly what
WOULD be sent, sends nothing, and does not mutate state.json.
Set DRY_RUN=0 for a live run.

STATE: state.json lives in the repo and is committed back by the workflow.
It stores per-source last_seen_id and per-item status + request message id,
so alerts and "done" replies are never repeated.
"""

import asyncio
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
import yaml

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "config.yaml"
STATE_PATH = BASE / "state.json"
PREVIEW_PATH = BASE / "preview.md"

YOUTUBE_RE = re.compile(
    r"(?:youtu\.be/|youtube\.com/(?:watch\?v=|shorts/|embed/))"
    r"([A-Za-z0-9_-]{11})"
)
FORMS_RE = re.compile(r"https?://(?:docs\.google\.com/forms|forms\.gle)/[^\s)\"'<>]+")
QUIZBOT_RE = re.compile(r"https?://t\.me/QuizBot\?start=([A-Za-z0-9_-]+)")
URL_RE = re.compile(r"https?://[^\s)\"'<>]+")

# Words that mark a post as transient / non-scientific — never counted.
TRANSIENT_WORDS = [
    "اشترك", "الاشتراك", "سعر", "الحجز", "احجز", "الدفع",
    "التطبيق", "الابلكيشن", "حمل التطبيق", "نزل التطبيق",
    "موجود على الابلكيشن", "على الابلكيشن",
    "تحفيز", "تشجيع", "بالتوفيق", "مبروك",
    "tiktok", "تيك توك",
    "نتائج الكويز", "نتيجة الكويز", "نتائج الامتحان",
    "tbl", "تحديد", "جدول",
    "خصم", "عرض خاص", "اشترك الآن",
]
TRANSIENT_RE = re.compile("|".join(re.escape(w) for w in TRANSIENT_WORDS), re.I)


def log(msg):
    """Print a log line with any secret-shaped value masked."""
    text = str(msg)
    for secret in (
        os.environ.get("BOT_TOKEN", ""),
        os.environ.get("TG_SESSION", ""),
        os.environ.get("TG_API_HASH", ""),
    ):
        if secret and len(secret) > 4:
            text = text.replace(secret, "***")
    print(text, flush=True)


def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_state():
    if STATE_PATH.exists():
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {"sources": {}, "items": {}}


def save_state(state, dry_run):
    if dry_run:
        return  # dry run must not mutate state
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def resolve_chat_id(source):
    """
    Return what Pyrogram's get_chat_history accepts for a channel:
    the @username if present, else the numeric channel id.

    config.yaml stores private-channel ids in their bare form
    (e.g. -4337871114, as seen in t.me/c/4337871114/<msg> links),
    but Pyrogram needs the full -100-prefixed form
    (-1004337871114), so bare ids are normalised here.
    """
    username = (source.get("username") or "").strip()
    if username:
        return username
    channel_id = source.get("channel_id")
    if channel_id is None:
        return None
    cid = int(channel_id)
    if cid < 0 and not str(cid).startswith("-100"):
        cid = int("-100" + str(abs(cid)))
    return cid


# ---------------------------------------------------------------------------
# Message analysis — pure functions, unit-testable without Telegram.
# They use Pyrogram Message attributes:
#   .text / .caption, .entities / .caption_entities,
#   .video / .audio / .voice / .document / .photo / .media,
#   .forward_from_chat / .forward_from_message_id, .date, .id
# ---------------------------------------------------------------------------

def get_text(msg):
    """Best text for a message: text first, then caption, then file name."""
    text = getattr(msg, "text", None) or getattr(msg, "caption", None) or ""
    if not text:
        for media in (
            getattr(msg, "document", None),
            getattr(msg, "video", None),
            getattr(msg, "audio", None),
        ):
            if media is not None and getattr(media, "file_name", None):
                text = media.file_name
                break
    return text or ""


def get_links(msg):
    """All URLs found in the message text/caption (entities included)."""
    text = get_text(msg)
    links = list(dict.fromkeys(URL_RE.findall(text)))
    # Pyrogram entities can carry URLs not visible in plain text
    # (text links in the message body or in the caption).
    for ent in (getattr(msg, "entities", None) or []) + \
               (getattr(msg, "caption_entities", None) or []):
        url = getattr(ent, "url", None)
        if url:
            links.append(url)
    return links


def extract_content_key(msg):
    """
    Stable identity for a piece of content, independent of caption.
    Links hidden behind text (entity URLs) are included in the search,
    so a QuizBot/Forms link attached to words like "اضغط هنا" still
    matches. Returns (key, kind) or (None, None).
    """
    text = get_text(msg)
    # Search text plus every link (including entity URLs) so hidden
    # text-links are matched too.
    searchable = text + " " + " ".join(get_links(msg))
    m = YOUTUBE_RE.search(searchable)
    if m:
        return f"youtube:{m.group(1)}", "youtube"
    m = FORMS_RE.search(searchable)
    if m:
        return f"forms:{m.group(0).rstrip('/')}", "forms"
    m = QUIZBOT_RE.search(searchable)
    if m:
        return f"quizbot:{m.group(1)}", "quizbot"

    fwd_chat = getattr(msg, "forward_from_chat", None)
    fwd_id = getattr(msg, "forward_from_message_id", None)
    if fwd_chat is not None and fwd_id:
        ch_id = getattr(fwd_chat, "id", None)
        if ch_id:
            return f"fwd:{ch_id}:{fwd_id}", "forward"

    doc = getattr(msg, "document", None)
    if doc is not None:
        name = getattr(doc, "file_name", "") or ""
        size = getattr(doc, "file_size", None)
        if name:
            return f"doc:{name.lower()}:{size}", "document"

    links = get_links(msg)
    if links:
        return f"link:{links[0]}", "link"
    return None, None


def classify(msg):
    """
    Category for a message, or None if it is not countable content.
    Categories: 'lecture', 'book', 'quiz', 'other'.
    """
    text = get_text(msg)
    links = get_links(msg)
    searchable = text + " " + " ".join(links)

    # Quizzes first: a Forms / QuizBot link is a quiz even in a video post.
    if FORMS_RE.search(searchable) or QUIZBOT_RE.search(searchable):
        return "quiz"

    doc = getattr(msg, "document", None)
    if doc is not None:
        mime = getattr(doc, "mime_type", "") or ""
        name = getattr(doc, "file_name", "") or ""
        if mime == "application/pdf" or name.lower().endswith(".pdf"):
            return "book"
        if mime.startswith("audio/") or name.lower().endswith((".mp3", ".m4a", ".ogg")):
            return "lecture"
        return "book" if name else "other"

    # Video / voice / audio messages are lectures or recordings.
    if getattr(msg, "video", None) is not None:
        return "lecture"
    if getattr(msg, "voice", None) is not None:
        return "lecture"
    if getattr(msg, "audio", None) is not None:
        return "lecture"
    if getattr(msg, "photo", None) is not None:
        return "other"

    if YOUTUBE_RE.search(searchable):
        return "lecture"
    if links:
        return "other"
    if text.strip():
        return "other"
    return None


def is_transient(msg):
    """True for posts that must never be counted: promos, app, booking,
    motivational, TikTok, quiz results, TBL, etc."""
    text = get_text(msg)
    if not text.strip() and getattr(msg, "media", None) is None:
        return True
    if TRANSIENT_RE.search(text):
        return True
    if "tiktok.com" in text.lower():
        return True
    return False


def source_link(msg, source):
    """Public link to the source post, for the admin message."""
    handle = (source.get("username") or "").lstrip("@")
    channel_id = source.get("channel_id")
    msg_id = getattr(msg, "id", None)
    if handle:
        return f"https://t.me/{handle}/{msg_id}"
    if channel_id:
        # Private channels use t.me/c/<id without -100 prefix>/<msg>
        cid = str(channel_id).replace("-100", "").lstrip("-")
        return f"https://t.me/c/{cid}/{msg_id}"
    links = get_links(msg)
    return links[0] if links else ""


def item_name(msg, category):
    """Short display name: first meaningful line of text, else file name."""
    text = get_text(msg).strip()
    if text:
        first = text.splitlines()[0].strip()
        return first[:120]
    doc = getattr(msg, "document", None)
    if doc is not None and getattr(doc, "file_name", None):
        return doc.file_name
    return {"lecture": "Lecture", "book": "Book", "quiz": "Quiz"}.get(category, "Item")


# ---------------------------------------------------------------------------
# Admin message formatting (same style as the manual messages).
# ---------------------------------------------------------------------------

CATEGORY_LABELS = {
    "lecture": "🎥 Lectures",
    "book": "📚 Books",
    "quiz": "📝 Quizzes",
    "other": "🖼️ Other",
}
CATEGORY_ICONS = {"lecture": "🎥", "book": "📕", "quiz": "📝", "other": "🖼️"}


def escape_html(s):
    return (
        str(s)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def build_admin_message(folder_name, doctor, missing, found):
    """HTML text for one doctor's admin message. Category headings are
    Telegram blockquotes (<blockquote>), each item name on its own line
    and its link on the next line. No per-item dates."""
    lines = [
        "📢 Musculo — Missing in ZAG Doctors 59",
        f"👨‍⚕️ {escape_html(doctor['name'])} | {escape_html(doctor['subject'])}",
        f"⚠️ {len(missing)} missing",
        "",
    ]
    for category in ("lecture", "book", "quiz", "other"):
        items = [m for m in missing if m["category"] == category]
        if not items:
            continue
        lines.append(f"<blockquote>{CATEGORY_LABELS[category]}</blockquote>")
        lines.append("")
        for it in items:
            lines.append(f"{CATEGORY_ICONS[category]} {escape_html(it['name'])}")
            lines.append(f"🔗 {escape_html(it['link'])}")
            if it.get("extra_link"):
                lines.append(f"🔗 {escape_html(it['extra_link'])}")
            lines.append("")
    if found:
        lines.append("<blockquote>✅ Already in ZAG Doctors</blockquote>")
        lines.append("")
        for category in ("lecture", "book", "quiz", "other"):
            names = [f["name"] for f in found if f["category"] == category]
            if names:
                lines.append(
                    f"{CATEGORY_ICONS[category]} {escape_html(', '.join(names))}"
                )
        lines.append(
            f"(all in {escape_html(folder_name)} channels)"
        )
    return "\n".join(lines).strip()


# ---------------------------------------------------------------------------
# Bot API sender (plain HTTPS, no framework).
# ---------------------------------------------------------------------------

class BotSender:
    def __init__(self, token, dry_run):
        self.token = token
        self.dry_run = dry_run
        self.base = f"https://api.telegram.org/bot{token}" if token else ""

    def send_message(self, chat_id, text, reply_to=None):
        if self.dry_run or not self.token:
            return None
        payload = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_to:
            payload["reply_to_message_id"] = reply_to
        r = requests.post(f"{self.base}/sendMessage", json=payload, timeout=30)
        r.raise_for_status()
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram send failed: {data}")
        return data["result"]["message_id"]


# ---------------------------------------------------------------------------
# Main run (async — Pyrogram's client is async).
# ---------------------------------------------------------------------------

async def _read_history(client, entity, limit):
    """Read a channel's history, newest first. Retries once after a
    FloodWait (Pyrogram's FloodWait carries the wait in .value seconds);
    on a second failure the caller gets the exception."""
    from pyrogram.errors import FloodWait

    try:
        return [msg async for msg in client.get_chat_history(entity, limit=limit)]
    except FloodWait as e:
        wait = getattr(e, "value", 0) or 0
        log(f"FloodWait on {entity}, sleeping {wait}s")
        await asyncio.sleep(wait + 5)
        return [msg async for msg in client.get_chat_history(entity, limit=limit)]


async def run_async():
    dry_run = os.environ.get("DRY_RUN", "1") == "1"
    config = load_config()
    state = load_state()
    sender = BotSender(os.environ.get("BOT_TOKEN", ""), dry_run)
    if not dry_run and not sender.token:
        log("ERROR: BOT_TOKEN is not set.")
        return 1

    # Pyrogram import is deferred so the pure functions stay importable
    # without Telegram installed (for unit tests).
    from pyrogram import Client

    api_id = int(os.environ["TG_API_ID"])
    api_hash = os.environ["TG_API_HASH"]
    session = os.environ["TG_SESSION"]

    preview_lines = ["# Preview — what the bot WOULD send (dry run)", ""]
    preview_lines.append(
        f"Run at {datetime.now(timezone.utc).isoformat()} UTC. "
        "Nothing was sent and state.json was not changed."
    )
    preview_lines.append("")

    # session_string = a Pyrogram session string for the separate reader
    # account. The client is used read-only: only get_chat_history.
    async with Client(
        "zag-doctors-reader",
        api_id=api_id,
        api_hash=api_hash,
        session_string=session,
    ) as client:
        for folder in config.get("folders", []):
            folder_name = folder["name"]
            destinations = folder.get("destinations", {})
            admin_group = folder.get("admin_group_chat_id")

            # Build the set of content keys already present in each
            # destination channel, once per run.
            dest_keys = {}
            for subject, dest in destinations.items():
                keys = set()
                entity = resolve_chat_id(dest)
                if not entity:
                    log(f"WARNING: destination {subject} has no username/channel_id")
                    continue
                try:
                    for msg in await _read_history(client, entity, limit=500):
                        if is_transient(msg):
                            continue
                        key, _ = extract_content_key(msg)
                        if key:
                            keys.add(key)
                except Exception as e:
                    log(f"WARNING: could not read destination {subject}: {e}")
                dest_keys[subject] = keys

            since = folder.get("since", "2026-11-09")
            since_dt = datetime.fromisoformat(since).replace(tzinfo=timezone.utc)

            for doctor in folder.get("sources", []):
                subject = doctor["subject"]
                # Quizzes always compare against the exams channel; the
                # destination set used for matching is per item category.
                dest_for = {
                    "lecture": dest_keys.get(subject, set()),
                    "book": dest_keys.get(subject, set()),
                    "quiz": dest_keys.get("exams", set()),
                    "other": dest_keys.get(subject, set()),
                }
                entity = resolve_chat_id(doctor)
                if not entity:
                    log(f"SKIP source {doctor['name']}: no username/channel_id")
                    continue

                source_key = f"{folder_name}:{doctor['name']}"
                last_seen = state["sources"].get(source_key, 0)
                new_last_seen = last_seen
                missing, found = [], []

                try:
                    messages = await _read_history(client, entity, limit=300)
                except Exception as e:
                    log(f"ERROR reading {doctor['name']}: {e}")
                    continue

                for msg in messages:
                    if msg.id <= last_seen:
                        continue
                    if msg.date and msg.date.replace(tzinfo=timezone.utc) < since_dt:
                        continue
                    new_last_seen = max(new_last_seen, msg.id)
                    if is_transient(msg):
                        continue
                    category = classify(msg)
                    if category is None:
                        continue
                    key, _ = extract_content_key(msg)
                    if key is None:
                        continue
                    name = item_name(msg, category)
                    link = source_link(msg, doctor)
                    item = {
                        "key": key,
                        "name": name,
                        "link": link,
                        "category": category,
                        "doctor": doctor["name"],
                        "subject": subject,
                        "folder": folder_name,
                    }
                    # Extra link (e.g. Forms link on a quiz post) goes on
                    # its own line in the admin message.
                    for l in get_links(msg):
                        if l != link and ("forms.gle" in l or "QuizBot" in l
                                          or "docs.google.com/forms" in l):
                            item["extra_link"] = l
                    if key in dest_for.get(category, set()):
                        found.append(item)
                    else:
                        # New missing item, or one already pending.
                        existing = state["items"].get(key)
                        if existing and existing.get("status") == "pending":
                            continue  # alert already sent; never repeat
                        if existing and existing.get("status") == "done":
                            continue
                        missing.append(item)

                # Completion check: pending items that have now appeared
                # in the destination channel.
                for key, rec in list(state["items"].items()):
                    if rec.get("status") != "pending":
                        continue
                    if rec.get("doctor") != doctor["name"]:
                        continue
                    cat = rec.get("category", "other")
                    if key in dest_for.get(cat, set()):
                        req_id = rec.get("request_message_id")
                        if dry_run:
                            preview_lines.append(
                                f"- COMPLETE (would reply «تم ✅» to "
                                f"message {req_id}): {rec.get('name')}"
                            )
                        elif req_id:
                            try:
                                sender.send_message(
                                    admin_group, "تم ✅", reply_to=req_id
                                )
                            except Exception as e:
                                log(f"WARNING: done-reply failed for {key}: {e}")
                                continue
                        rec["status"] = "done"

                if missing:
                    # Group one admin message per doctor.
                    text = build_admin_message(folder_name, doctor, missing, found)
                    responsible = doctor.get("responsible_admin") or ""
                    if responsible:
                        text += f"\n\n👤 @{responsible.lstrip('@')}"
                    if dry_run:
                        preview_lines.append(f"## {doctor['name']} ({subject})")
                        preview_lines.append("")
                        preview_lines.append("```")
                        preview_lines.append(text)
                        preview_lines.append("```")
                        preview_lines.append("")
                        for it in missing:
                            state_item = {
                                "status": "pending",
                                "request_message_id": None,
                                "doctor": doctor["name"],
                                "category": it["category"],
                                "name": it["name"],
                            }
                            # Do NOT write these into the real state in dry
                            # run; they are listed in the preview only.
                            _ = state_item
                    else:
                        try:
                            msg_id = sender.send_message(admin_group, text)
                        except Exception as e:
                            log(f"ERROR sending admin message for {doctor['name']}: {e}")
                            continue
                        for it in missing:
                            state["items"][it["key"]] = {
                                "status": "pending",
                                "request_message_id": msg_id,
                                "doctor": doctor["name"],
                                "category": it["category"],
                                "name": it["name"],
                            }
                if not dry_run:
                    state["sources"][source_key] = new_last_seen

    if dry_run:
        PREVIEW_PATH.write_text("\n".join(preview_lines), encoding="utf-8")
        log(f"Dry run complete. Preview written to {PREVIEW_PATH}.")
    save_state(state, dry_run)
    log("Run complete.")
    return 0


def run():
    return asyncio.run(run_async())


if __name__ == "__main__":
    sys.exit(run())
