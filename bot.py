import os
import re
import json
import html
import copy
import asyncio
from datetime import datetime, timezone, timedelta

# Python 3.12+ no longer auto-creates an event loop; pyrogram needs one at import time.
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

from aiohttp import web
from pyrogram import Client, filters, enums, idle
from pyrogram.errors import FloodWait, MessageNotModified, MessageIdInvalid
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMINS = [int(x) for x in os.environ.get("ADMINS", "").replace(" ", "").split(",") if x]
MONGO_URI = os.environ.get("MONGO_URI", "")
PORT = int(os.environ.get("PORT", 10000))
MAX_PARALLEL = max(1, int(os.environ.get("MAX_PARALLEL", 5)))  # kitne channels ek saath scan honge
BOT_TZ = os.environ.get("BOT_TZ", "Asia/Kolkata")                # Date stamp ka timezone
DATA_FILE = "data.json"
BACKUP_FILE = "backups.json"
EDIT_DELAY = 1.2

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(BOT_TZ)
except Exception:
    TZ = timezone(timedelta(hours=5, minutes=30))

app = Client(
    "caption_cleaner",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    in_memory=True,
    parse_mode=enums.ParseMode.HTML,
    workers=int(os.environ.get("WORKERS", 64)),   # ek saath kitne naye posts edit hon (default Pyrogram: 4)
    sleep_threshold=60,                           # FloodWait <= 60s khud wait karke retry
)

admin = filters.private & filters.user(ADMINS)

# ---------------------------------------------------------------- per-channel settings
# Telegram ke formatting menu jaisa order: Bold, Italic, Underline, Strikethrough,
# Quote, Monospace, Spoiler, (Create link), (Date), Clear formatting
FORMATS = [
    ("bold", "Bold", "b"),
    ("italic", "Italic", "i"),
    ("underline", "Underline", "u"),
    ("strike", "Strikethrough", "s"),
    ("quote", "Quote", "blockquote"),
    ("mono", "Monospace", "code"),
    ("spoiler", "Spoiler", "spoiler"),
]
TAG = {k: t for k, _, t in FORMATS}
WRAP_ORDER = ["strike", "underline", "italic", "bold", "spoiler", "quote"]  # andar -> bahar
DATE_FORMATS = ["%d %b %Y", "%d/%m/%Y", "%Y-%m-%d", "%d %B %Y, %I:%M %p"]

DEFAULT_CFG = {
    "title": "",
    "on": True,            # channel active (OFF = auto aur "Run all" dono skip)
    "auto": True,          # naye posts par automatically kaam
    # --- clean
    "clean": True,         # saved texts hatao
    "texts": [],
    "mode": "text",        # text = sirf wahi text | line = poori line
    "rm_links": False,     # links / URLs hatao
    "rm_mentions": False,  # @usernames hatao
    # --- formatting (poore caption par)
    "clear_fmt": False,    # pehle ka formatting saaf
    "bold": False, "italic": False, "underline": False, "strike": False,
    "quote": False, "mono": False, "spoiler": False,
    # --- extras
    "header_on": False, "header": "",
    "footer_on": False, "footer": "",
    "link_on": False, "link_label": "", "link_url": "",
    "date_on": False, "date_fmt": DATE_FORMATS[0],
    # --- misc
    "backup": True,
}
TOGGLES = {k for k, v in DEFAULT_CFG.items() if isinstance(v, bool)}


def new_cfg(title=""):
    c = copy.deepcopy(DEFAULT_CFG)
    c["title"] = title
    return c


# ---------------------------------------------------------------- storage
class Store:
    def __init__(self):
        self.data = {"channels": {}, "peers": {}}
        self.col = None
        self.bcol = None   # MongoDB collection for original-caption backups
        self.bk = {}       # local-file backups: "chat:msgid" -> {chat, mid, kind, html}

    async def load(self):
        if MONGO_URI:
            from motor.motor_asyncio import AsyncIOMotorClient
            db = AsyncIOMotorClient(MONGO_URI)["caption_cleaner"]
            self.col = db["settings"]
            self.bcol = db["backups"]
            doc = await self.col.find_one({"_id": "cfg"})
            if doc:
                doc.pop("_id", None)
                self.data.update(doc)
        else:
            if os.path.exists(DATA_FILE):
                with open(DATA_FILE, "r", encoding="utf-8") as f:
                    self.data.update(json.load(f))
            if os.path.exists(BACKUP_FILE):
                with open(BACKUP_FILE, "r", encoding="utf-8") as f:
                    self.bk = json.load(f)
        if self._normalize():
            await self.save()

    def _normalize(self) -> bool:
        """Purana (global settings wala) data naye per-channel format me badlo. True = badla."""
        d = self.data
        changed = False
        ch = d.get("channels", {})
        if isinstance(ch, list):  # old version: ek hi settings sab channels ke liye
            new = {}
            for cid in ch:
                c = new_cfg()
                c["texts"] = list(d.get("texts", []))
                c["mode"] = d.get("mode", "text")
                c["auto"] = d.get("autoclean", True)
                c["backup"] = d.get("backup", True)
                new[str(cid)] = c
            ch = new
            changed = True
        for k, c in list(ch.items()):
            merged = new_cfg()
            merged.update(c)
            ch[k] = merged
        d["channels"] = ch
        d.setdefault("peers", {})
        for old in ("texts", "mode", "autoclean", "backup"):
            if old in d:
                d.pop(old)
                changed = True
        return changed

    def cfg(self, cid):
        return self.data["channels"].get(str(cid))

    def channel_ids(self):
        return [int(k) for k in self.data["channels"]]

    # ---- original caption/text backups (used by restore) ----
    async def bk_add(self, chat, mid, kind, html_text) -> bool:
        """Save the ORIGINAL text of a post. Keeps the first one only. True if newly saved."""
        key = f"{chat}:{mid}"
        row = {"chat": chat, "mid": mid, "kind": kind, "html": html_text}
        if self.bcol is not None:
            r = await self.bcol.update_one({"_id": key}, {"$setOnInsert": row}, upsert=True)
            return r.upserted_id is not None
        if key in self.bk:
            return False
        self.bk[key] = row
        return True

    async def bk_del(self, chat, mid):
        key = f"{chat}:{mid}"
        if self.bcol is not None:
            await self.bcol.delete_one({"_id": key})
        else:
            self.bk.pop(key, None)

    async def bk_list(self, chat, start=1, end=None):
        if self.bcol is not None:
            q = {"chat": chat, "mid": {"$gte": start}}
            if end is not None:
                q["mid"]["$lte"] = end
            return [d async for d in self.bcol.find(q).sort("mid", 1)]
        rows = [r for r in self.bk.values()
                if r["chat"] == chat and r["mid"] >= start and (end is None or r["mid"] <= end)]
        return sorted(rows, key=lambda r: r["mid"])

    async def bk_counts(self) -> dict:
        if self.bcol is not None:
            out = {}
            async for d in self.bcol.aggregate([{"$group": {"_id": "$chat", "n": {"$sum": 1}}}]):
                out[d["_id"]] = d["n"]
            return out
        out = {}
        for r in self.bk.values():
            out[r["chat"]] = out.get(r["chat"], 0) + 1
        return out

    async def bk_clear(self, chat=None) -> int:
        if self.bcol is not None:
            r = await self.bcol.delete_many({} if chat is None else {"chat": chat})
            return r.deleted_count
        keys = [k for k, r in self.bk.items() if chat is None or r["chat"] == chat]
        for k in keys:
            del self.bk[k]
        self.bk_flush()
        return len(keys)

    def bk_flush(self):
        """Local-file mode only: write backups to disk."""
        if self.bcol is None:
            with open(BACKUP_FILE, "w", encoding="utf-8") as f:
                json.dump(self.bk, f, ensure_ascii=False)

    def bk_flush_safe(self):
        try:
            self.bk_flush()
        except Exception as e:
            print(f"⚠️ backup flush: {e}")

    def bk_flush_soon(self):
        """Bahut saare posts ek saath aaye to file bar-bar na likho: 2 sec baad ek baar."""
        if self.bcol is not None or getattr(self, "_flush_pending", False):
            return
        self._flush_pending = True

        async def later():
            await asyncio.sleep(2)
            self._flush_pending = False
            self.bk_flush_safe()
        asyncio.get_event_loop().create_task(later())

    async def save(self):
        if self.col is not None:
            await self.col.replace_one({"_id": "cfg"}, {"_id": "cfg", **self.data}, upsert=True)
        else:
            with open(DATA_FILE, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)


store = Store()
jobs = {}      # chat_id -> {"stop", "kind", "state", "scanned", "done", "end"}
waiting = {}   # admin user_id -> {"act": ..., "cid": ...}  (admin ke next message ka intezaar)
SEM = None     # main() me banta hai (MAX_PARALLEL)
_tasks = set()


# ---------------------------------------------------------------- text cleaning
INVISIBLE = "⁠​‌‍﻿"
INVIS_TABLE = dict.fromkeys(map(ord, INVISIBLE), None)
GAP = r"(?:<[^>]*>|[" + INVISIBLE + r"])*"


def norm(s: str) -> str:
    s = re.sub(r"<[^>]+>", "", s)
    return html.unescape(s).translate(INVIS_TABLE).casefold().strip()


def build_pattern(text: str):
    tokens = text.split()
    parts = []
    for tok in tokens:
        tok = html.escape(tok, quote=False)
        parts.append(GAP.join(re.escape(c) for c in tok))
    if not parts:
        return None
    return re.compile((GAP + r"\s+" + GAP).join(parts), re.IGNORECASE)


def remove_texts(h: str, texts, mode: str) -> str:
    if mode == "line":
        keys = []
        for t in texts:
            for ln in t.split("\n"):
                k = norm(ln)
                if k:
                    keys.append(k)
        return "\n".join(ln for ln in h.split("\n") if not any(k in norm(ln) for k in keys))
    res = h
    for t in texts:
        p = build_pattern(t)
        if p:
            res = p.sub("", res)
    return res


def tidy(res: str, spaces: bool) -> str:
    if spaces:  # shabd hatne se bani extra spaces saaf karo
        res = re.sub(r"(?<=\S)[ \t]{2,}(?=\S)", " ", res)
        res = re.sub(r"[ \t]+(?=\n|$)", "", res)
    return re.sub(r"\n{3,}", "\n\n", res).strip()


def strip_links(h: str) -> str:
    h = re.sub(r"<a\s[^>]*>(.*?)</a>", r"\1", h, flags=re.S)
    return re.sub(r"(?:https?://|t\.me/|www\.)[^\s<]+", "", h)


def strip_mentions(h: str) -> str:
    return re.sub(r"(?<![\w/.@])@[A-Za-z]\w{3,31}", "", h)


def plain_escape(h: str) -> str:
    """Saara formatting hata ke plain text (HTML-escaped) banao."""
    return html.escape(html.unescape(re.sub(r"<[^>]+>", "", h)), quote=False)


# ---------------------------------------------------------------- formatting helpers
WRAPPERS = ("b", "i", "u", "s", "del", "strike", "spoiler", "blockquote", "code", "pre")
ALIASES = {"s": {"s", "del", "strike"}}
CODE_RE = re.compile(r"(<pre[^>]*>.*?</pre>|<code[^>]*>.*?</code>)", re.S)


def covering(res: str) -> set:
    """Kaun-kaun se tags poore text ko dhake hue hain (e.g. {'b','i'})."""
    tags = set()
    res = res.strip()
    while True:
        m = re.match(r"<(\w+)(?:\s[^>]*)?>", res)
        if not m or m.group(1) not in WRAPPERS:
            break
        tag = m.group(1)
        depth, end = 0, None
        for t in re.finditer(rf"<(/?){tag}(?:\s[^>]*)?>", res):
            depth += -1 if t.group(1) else 1
            if depth == 0:
                end = t
                break
        if end is None or end.end() != len(res):
            break
        tags.add(tag)
        res = res[m.end():end.start()].strip()
    return tags


def wrap(body: str, tag: str) -> str:
    """Poore body ko <tag> me lapeto. code/pre ke andar nahi (Telegram allow nahi karta)."""
    if covering(body) & ALIASES.get(tag, {tag}):
        return body
    out = []
    for i, seg in enumerate(CODE_RE.split(body)):
        if i % 2 == 1 or not seg.strip():
            out.append(seg)
            continue
        lead = seg[: len(seg) - len(seg.lstrip())]
        trail = seg[len(seg.rstrip()):]
        out.append(f"{lead}<{tag}>{seg.strip()}</{tag}>{trail}")
    return "".join(out)


def to_mono(body: str) -> str:
    if covering(body) & {"code", "pre"}:
        return body

    def link(m):
        label, url = m.group(2), m.group(1)
        return label if norm(label) == norm(url) else f"{label} ({url})"

    body = re.sub(r'<a\s+href="([^"]*)"[^>]*>(.*?)</a>', link, body, flags=re.S)
    return f"<code>{re.sub(r'<[^>]+>', '', body)}</code>"


def apply_formats(body: str, cfg: dict) -> str:
    if not body.strip():
        return body
    if cfg["mono"]:  # Telegram me monospace ke andar koi aur formatting nahi chalti
        return to_mono(body)
    for k in WRAP_ORDER:
        if cfg[k]:
            body = wrap(body, TAG[k])
    return body


# ---------------------------------------------------------------- one post: full pipeline
class Block:
    def __init__(self, pos, html_text, probe, in_html=False):
        self.pos, self.html, self.probe, self.in_html = pos, html_text, probe, in_html


def managed_blocks(cfg: dict, when) -> list:
    out = []
    if cfg["header_on"] and cfg["header"].strip():
        h = cfg["header"].strip()
        out.append(Block("top", h, norm(h)))
    if cfg["footer_on"] and cfg["footer"].strip():
        f = cfg["footer"].strip()
        out.append(Block("bottom", f, norm(f)))
    if cfg["link_on"] and cfg["link_url"]:
        url = cfg["link_url"]
        label = html.escape(cfg["link_label"] or url)
        out.append(Block("bottom", f'<a href="{url.replace(chr(34), "%22")}">{label}</a>', url, True))
    if cfg["date_on"]:
        when = when or datetime.now(TZ)
        d = "📅 " + when.strftime(cfg["date_fmt"])
        out.append(Block("bottom", html.escape(d), norm(d)))
    return out


def transform(h: str, cfg: dict, when=None) -> str:
    """Original caption HTML -> naya caption HTML (is channel ki settings ke hisaab se).
    Dobara chalane par wahi result aata hai (header/footer/link/date duplicate nahi hote)."""
    orig = h.strip()
    res = orig
    blocks = managed_blocks(cfg, when)

    # pehle se lage header/footer/link/date nikaalo, taaki body alag se process ho aur
    # baad me fresh lagao (rescan par duplicate nahi banta)
    n_orig = norm(orig)
    keep = set()
    for b in blocks:
        i = res.find(b.html)
        if i >= 0:
            res = (res[:i] + res[i + len(b.html):]).strip()
        elif b.probe in (orig if b.in_html else n_orig):
            keep.add(id(b))  # kisi aur form me pehle se hai: chhedo mat, dubara mat lagao
    body = res

    if cfg["clear_fmt"]:
        body = plain_escape(body)
    before = body
    if cfg["clean"] and cfg["texts"]:
        body = remove_texts(body, cfg["texts"], cfg["mode"])
    if cfg["rm_links"]:
        body = strip_links(body)
    if cfg["rm_mentions"]:
        body = strip_mentions(body)
    if body != before:
        body = tidy(body, cfg["mode"] != "line")
    body = apply_formats(body, cfg)

    top = [b.html for b in blocks if b.pos == "top" and id(b) not in keep]
    bottom = [b.html for b in blocks if b.pos == "bottom" and id(b) not in keep]
    parts = ["\n".join(top), body.strip(), "\n".join(bottom)]
    return "\n\n".join(p for p in parts if p)


def msg_time(msg):
    try:
        return datetime.fromtimestamp(msg.date.timestamp(), TZ)
    except Exception:
        return datetime.now(TZ)


async def backup_original(msg, kind, orig_html, cfg) -> bool:
    """Save original text before editing so restore can bring it back."""
    if not cfg.get("backup", True):
        return False
    try:
        return await store.bk_add(msg.chat.id, msg.id, kind, orig_html)
    except Exception as e:
        print(f"⚠️ backup {msg.chat.id}/{msg.id}: {e}")
        return False


async def process(msg, cfg) -> bool:
    """Edit one message as per its channel's settings. Returns True if edited."""
    if msg.caption:
        kind, orig = "caption", msg.caption.html
    elif msg.text:
        kind, orig = "text", msg.text.html
    else:
        return False

    new = transform(orig, cfg, msg_time(msg))
    if new == orig.strip() or (kind == "text" and not new):
        return False

    saved = await backup_original(msg, kind, orig, cfg)
    try:
        if kind == "caption":
            await app.edit_message_caption(
                msg.chat.id, msg.id, new,
                parse_mode=enums.ParseMode.HTML, reply_markup=msg.reply_markup,
            )
        else:
            await app.edit_message_text(
                msg.chat.id, msg.id, new,
                parse_mode=enums.ParseMode.HTML, reply_markup=msg.reply_markup,
            )
    except Exception:
        if saved:
            await store.bk_del(msg.chat.id, msg.id)
        raise
    return True


async def safe_process(msg, cfg) -> bool:
    for _ in range(3):
        try:
            return await process(msg, cfg)
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)
        except (MessageNotModified, MessageIdInvalid):
            return False
        except Exception as e:
            print(f"⚠️ {msg.chat.id}/{msg.id}: {e}")
            return False
    return False


async def restore_one(msg, row) -> bool:
    """Put the original caption/text back. Returns True if restored (or already original)."""
    for _ in range(3):
        try:
            if row["kind"] == "caption":
                await app.edit_message_caption(
                    msg.chat.id, msg.id, row["html"],
                    parse_mode=enums.ParseMode.HTML, reply_markup=msg.reply_markup,
                )
            else:
                await app.edit_message_text(
                    msg.chat.id, msg.id, row["html"],
                    parse_mode=enums.ParseMode.HTML, reply_markup=msg.reply_markup,
                )
            return True
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)
        except MessageNotModified:
            return True
        except MessageIdInvalid:
            return False
        except Exception as e:
            print(f"⚠️ restore {msg.chat.id}/{msg.id}: {e}")
            return False
    return False


# ---------------------------------------------------------------- jobs (old posts)
def esc(s) -> str:
    return html.escape(str(s), quote=False)


def ch_name(cid) -> str:
    c = store.cfg(cid)
    return esc((c and c.get("title")) or cid)


def has_work(cfg: dict) -> bool:
    return bool(
        (cfg["clean"] and cfg["texts"]) or cfg["rm_links"] or cfg["rm_mentions"] or cfg["clear_fmt"]
        or any(cfg[k] for k, _, _ in FORMATS)
        or (cfg["header_on"] and cfg["header"].strip()) or (cfg["footer_on"] and cfg["footer"].strip())
        or (cfg["link_on"] and cfg["link_url"]) or cfg["date_on"]
    )


async def edit_quiet(msg, text):
    try:
        await msg.edit_text(text)
    except Exception:
        pass


async def last_message_id(chat_id: int) -> int:
    tmp = await app.send_message(chat_id, ".")
    last = tmp.id - 1
    await tmp.delete()
    return last


async def scan(chat_id: int, start: int, end, notify: int, last=None):
    job = jobs[chat_id]
    prog = None
    try:
        async with SEM:  # MAX_PARALLEL se zyada channels line me lagte hain
            if job["stop"]:
                return await app.send_message(notify, f"🛑 <b>{ch_name(chat_id)}</b>: queue se hata diya.")
            job["state"] = "running"
            if end is None:
                end = await last_message_id(chat_id)
            if last:
                start = max(start, end - last + 1)
            job["end"] = end
            name = ch_name(chat_id)
            prog = await app.send_message(notify, f"🚀 <b>{name}</b>: kaam shuru\nRange: {start} → {end}")

            a, batches = start, 0
            while a <= end:
                if job["stop"]:
                    return await app.send_message(
                        notify, f"🛑 <b>{name}</b> ruka at ID {a}\nEdited: {job['done']}")
                if store.cfg(chat_id) is None:
                    return await app.send_message(notify, f"ℹ️ <b>{name}</b>: channel hata diya gaya, ruk gaya.")
                ids = list(range(a, min(a + 100, end + 1)))
                try:
                    msgs = await app.get_messages(chat_id, ids)
                except FloodWait as e:
                    await asyncio.sleep(e.value + 1)
                    continue
                except Exception as e:
                    print(f"⚠️ get_messages {a}: {e}")
                    a += 100
                    continue

                for msg in msgs:
                    if not msg or msg.empty:
                        continue
                    job["scanned"] += 1
                    cfg = store.cfg(chat_id)  # live settings: beech me toggle karo to turant lagu
                    if cfg and await safe_process(msg, cfg):
                        job["done"] += 1
                        print(f"✅ Edited {chat_id}/{msg.id}")
                        await asyncio.sleep(EDIT_DELAY)
                a += 100
                batches += 1
                if batches % 5 == 0:
                    await edit_quiet(
                        prog, f"⏳ <b>{name}</b>: {min(a, end)}/{end} scanned · edited {job['done']}")

            await app.send_message(
                notify,
                f"🏁 <b>{name}</b> done\nScanned: {job['scanned']}\nEdited: {job['done']}",
            )
    except Exception as e:
        await app.send_message(notify, f"❌ <b>{ch_name(chat_id)}</b> error: {esc(e)}")
    finally:
        jobs.pop(chat_id, None)
        store.bk_flush_safe()


async def restore_scan(chat_id: int, notify: int, start=1, end=None):
    """Bring back original captions/texts for posts that were edited earlier."""
    job = jobs[chat_id]
    done = failed = gone = 0
    name = ch_name(chat_id)
    try:
        async with SEM:
            job["state"] = "running"
            rows = await store.bk_list(chat_id, start, end)
            if not rows:
                return await app.send_message(
                    notify, f"ℹ️ <b>{name}</b>: koi backup nahi mila (restore karne layak kuch nahi).")
            job["end"] = len(rows)
            await app.send_message(notify, f"♻️ <b>{name}</b>: restore shuru ({len(rows)} posts)")
            for i in range(0, len(rows), 100):
                if job["stop"]:
                    return await app.send_message(notify, f"🛑 <b>{name}</b> restore ruka. Restored: {done}")
                chunk = rows[i:i + 100]
                ids = [r["mid"] for r in chunk]
                msgs = None
                for _ in range(3):
                    try:
                        msgs = await app.get_messages(chat_id, ids)
                        break
                    except FloodWait as e:
                        await asyncio.sleep(e.value + 1)
                    except Exception as e:
                        print(f"⚠️ restore get_messages {ids[0]}: {e}")
                        break
                if msgs is None:
                    failed += len(chunk)
                    continue
                by_id = {m.id: m for m in msgs if m and not m.empty}
                for r in chunk:
                    msg = by_id.get(r["mid"])
                    if msg is None:  # post delete ho chuka hai
                        await store.bk_del(chat_id, r["mid"])
                        gone += 1
                        continue
                    if await restore_one(msg, r):
                        await store.bk_del(chat_id, r["mid"])
                        done += 1
                        job["done"] = done
                        print(f"♻️ Restored {chat_id}/{r['mid']}")
                        await asyncio.sleep(EDIT_DELAY)
                    else:
                        failed += 1
            await app.send_message(
                notify,
                f"🏁 <b>{name}</b> restore done\nRestored: {done}\nDeleted posts (skip): {gone}\nFailed: {failed}",
            )
    except Exception as e:
        await app.send_message(notify, f"❌ <b>{name}</b> restore error: {esc(e)}")
    finally:
        jobs.pop(chat_id, None)
        store.bk_flush_safe()


def spawn(coro):
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


def start_clean(cid, notify, start=1, end=None, last=None) -> bool:
    if cid in jobs:
        return False
    jobs[cid] = {"stop": False, "kind": "clean", "state": "queued", "scanned": 0, "done": 0, "end": 0}
    spawn(scan(cid, start, end, notify, last))
    return True


def start_restore(cid, notify, start=1, end=None) -> bool:
    if cid in jobs:
        return False
    jobs[cid] = {"stop": False, "kind": "restore", "state": "queued", "scanned": 0, "done": 0, "end": 0}
    spawn(restore_scan(cid, notify, start, end))
    return True


# ---------------------------------------------------------------- button UI
def ico(b) -> str:
    return "✅" if b else "❌"


def B(text, data):
    return InlineKeyboardButton(text, callback_data=data)


def kb(rows):
    return InlineKeyboardMarkup(rows)


def short(s, n=40) -> str:
    s = " ".join(str(s).split())
    return esc(s if len(s) <= n else s[: n - 1] + "…")


def job_line(cid) -> str:
    j = jobs.get(cid)
    if not j:
        return ""
    prog = f" {j['scanned']}/{j['end']}" if j["end"] and j["kind"] == "clean" else (
        f" {j['done']}/{j['end']}" if j["end"] else "")
    return f"\n⏳ Job: {j['kind']} ({j['state']}{prog}) · edited {j['done']}"


def home():
    chs = store.data["channels"]
    active = sum(1 for c in chs.values() if c["on"])
    text = (
        "<b>🧹 Caption Bot — Control Panel</b>\n\n"
        f"Channels: {len(chs)} (active: {active}) · Running jobs: {len(jobs)}\n\n"
        + ("Channel chuno aur uski settings badlo 👇" if chs else
           "Abhi koi channel nahi hai. ➕ Add channel dabao ya channel ka koi post yahan forward karo.")
    )
    rows = []
    for k, c in chs.items():
        name = (c.get("title") or k)[:30]
        rows.append([B(f"{'🟢' if c['on'] else '🔴'} {name}", f"c:{k}")])
    rows.append([B("➕ Add channel", "addch")])
    rows.append([B("▶️ Run all active", "runall"), B("⏹ Stop all", "stopall")])
    rows.append([B("📊 Status", "status"), B("🔄 Refresh", "home")])
    return text, kb(rows)


def status_text() -> str:
    chs = store.data["channels"]
    lines = ["<b>📊 Status</b>"]
    for k, c in chs.items():
        fm = [lbl for key, lbl, _ in FORMATS if c[key]]
        if c["clear_fmt"]:
            fm.insert(0, "Clear")
        ex = [n for n, key in (("Header", "header_on"), ("Footer", "footer_on"),
                               ("Link", "link_on"), ("Date", "date_on")) if c[key]]
        lines.append(
            f"\n{'🟢' if c['on'] else '🔴'} <b>{esc(c.get('title') or k)}</b> <code>{k}</code>\n"
            f"  Auto: {ico(c['auto'])} · Clean: {ico(c['clean'])} ({len(c['texts'])} texts, {c['mode']})\n"
            f"  Format: {', '.join(fm) or '—'}\n  Extras: {', '.join(ex) or '—'}"
            + job_line(int(k)).replace("\n", "\n  ")
        )
    lines.append(
        f"\nStorage: {'MongoDB' if store.col is not None else 'local file (restart par reset ho sakta hai)'}"
        f" · Parallel: {MAX_PARALLEL} · TZ: {BOT_TZ}")
    return "\n".join(lines)


async def render(cid: int, page: str):
    cfg = store.cfg(cid)
    name = esc(cfg["title"] or cid)
    t = lambda key, label, pg: B(f"{ico(cfg[key])} {label}", f"t:{cid}:{key}:{pg}")
    back = [B("⬅️ Back", f"c:{cid}")]

    if page == "c":
        fm = [lbl for key, lbl, _ in FORMATS if cfg[key]]
        if cfg["clear_fmt"]:
            fm.insert(0, "Clear")
        ex = [n for n, key in (("Header", "header_on"), ("Footer", "footer_on"),
                               ("Link", "link_on"), ("Date", "date_on")) if cfg[key]]
        clean_flags = [x for x, on in (("links", cfg["rm_links"]), ("@usernames", cfg["rm_mentions"])) if on]
        text = (
            f"📢 <b>{name}</b>\n<code>{cid}</code>\n\n"
            f"Channel: {'🟢 ON' if cfg['on'] else '🔴 OFF'} · Auto new posts: {ico(cfg['auto'])}\n"
            f"🧹 Clean: {ico(cfg['clean'])} {len(cfg['texts'])} text(s), mode {cfg['mode']}"
            + (f", remove {', '.join(clean_flags)}" if clean_flags else "") + "\n"
            f"🎨 Format: {', '.join(fm) or '—'}\n"
            f"📝 Extras: {', '.join(ex) or '—'}\n"
            f"♻️ Backup: {ico(cfg['backup'])}" + job_line(cid)
        )
        rows = [
            [B(f"{'🟢' if cfg['on'] else '🔴'} Channel {'ON' if cfg['on'] else 'OFF'}", f"t:{cid}:on:c"),
             t("auto", "Auto new posts", "c")],
            [B("🧹 Clean", f"p:{cid}:clean"), B("🎨 Format & Link", f"p:{cid}:fmt")],
            [B("📝 Header / Footer", f"p:{cid}:hf"), B("⚙️ More", f"p:{cid}:more")],
            [B("▶️ Run on old posts", f"p:{cid}:run"), B("♻️ Restore", f"p:{cid}:restore")],
            [B("⏹ Stop", f"a:{cid}:stop"), B("⬅️ Channels", "home")],
        ]
        return text, kb(rows)

    if page == "clean":
        lst = "\n".join(f"<b>{i}.</b> <code>{short(x)}</code>" for i, x in enumerate(cfg["texts"][:20], 1))
        more = f"\n… +{len(cfg['texts']) - 20} aur" if len(cfg["texts"]) > 20 else ""
        text = (
            f"🧹 <b>Clean — {name}</b>\n\n"
            "• <b>text</b> mode: sirf wahi text hatega\n• <b>line</b> mode: jis line me text mile poori line hategi\n\n"
            f"Saved texts ({len(cfg['texts'])}):\n{lst or '— koi nahi —'}{more}"
        )
        rows = [
            [t("clean", "Remove saved texts", "clean")],
            [B(f"Mode: {'sirf text' if cfg['mode'] == 'text' else 'poori line'} 🔁", f"a:{cid}:mode")],
            [t("rm_links", "Remove links", "clean"), t("rm_mentions", "Remove @usernames", "clean")],
        ]
        nums = [B(f"🗑 {i}", f"a:{cid}:deltext:{i - 1}") for i in range(1, min(len(cfg["texts"]), 20) + 1)]
        for i in range(0, len(nums), 5):
            rows.append(nums[i:i + 5])
        rows.append([B("➕ Add text", f"a:{cid}:addtext"), B("🗑 Clear all", f"a:{cid}:cleartexts")])
        rows.append(back)
        return text, kb(rows)

    if page == "fmt":
        link = (f"<code>{short(cfg['link_label'] or cfg['link_url'], 30)}</code> → <code>{short(cfg['link_url'], 40)}</code>"
                if cfg["link_url"] else "— set nahi —")
        text = (
            f"🎨 <b>Format & Link — {name}</b>\n\n"
            "Ye options channel ke <b>poore caption</b> par lagte hain (Telegram ke formatting menu jaise). "
            "Header / Footer / Link / Date par ye format nahi lagta — unka apna format rehta hai.\n"
            "ℹ️ Monospace ke saath koi aur formatting nahi chalti — Monospace ON karoge to baaki OFF ho jayenge.\n\n"
            f"🔗 Link: {link}\n"
            f"📅 Date: {datetime.now(TZ).strftime(cfg['date_fmt'])}"
        )
        rows = [
            [t("bold", "Bold", "fmt"), t("italic", "Italic", "fmt")],
            [t("underline", "Underline", "fmt"), t("strike", "Strikethrough", "fmt")],
            [t("quote", "Quote", "fmt"), t("mono", "Monospace", "fmt")],
            [t("spoiler", "Spoiler", "fmt"), t("link_on", "Create link", "fmt")],
            [t("date_on", "Date", "fmt"), t("clear_fmt", "Clear formatting", "fmt")],
            [B("✏️ Set link", f"a:{cid}:setlink"), B("🗓 Date format 🔁", f"a:{cid}:datefmt")],
            [B("🔍 Preview", f"a:{cid}:preview")],
            back,
        ]
        return text, kb(rows)

    if page == "hf":
        text = (
            f"📝 <b>Header / Footer — {name}</b>\n\n"
            "Header caption ke upar, Footer neeche lagta hai. Bhejte waqt Telegram ke formatting menu "
            "(Bold, Italic, Link, Quote, Spoiler…) se jaisa chahiye waisa format kar do — wahi format lagega.\n\n"
            f"<b>Header</b> ({'ON' if cfg['header_on'] else 'OFF'}):\n{cfg['header'] or '— set nahi —'}\n\n"
            f"<b>Footer</b> ({'ON' if cfg['footer_on'] else 'OFF'}):\n{cfg['footer'] or '— set nahi —'}"
        )
        rows = [
            [t("header_on", "Header", "hf"), B("✏️ Set", f"a:{cid}:sethead"), B("🗑", f"a:{cid}:clrhead")],
            [t("footer_on", "Footer", "hf"), B("✏️ Set", f"a:{cid}:setfoot"), B("🗑", f"a:{cid}:clrfoot")],
            [B("🔍 Preview", f"a:{cid}:preview")],
            back,
        ]
        return text, kb(rows)

    if page == "more":
        text = f"⚙️ <b>More — {name}</b>\n\nBackup ON ho to edit se pehle original caption save hota hai (Restore ke liye)."
        rows = [
            [t("backup", "Backup originals", "more")],
            [B("📋 Ye settings saare channels par lagao", f"p:{cid}:copyall")],
            [B("🗑 Channel hatao", f"p:{cid}:del")],
            back,
        ]
        return text, kb(rows)

    if page == "run":
        text = (
            f"▶️ <b>Run — {name}</b>\n\nPurane posts par is channel ki settings lagao.\n"
            "Kitne posts? (latest se ginti)"
        )
        rows = [
            [B("Last 100", f"a:{cid}:run:100"), B("Last 500", f"a:{cid}:run:500")],
            [B("Last 1000", f"a:{cid}:run:1000"), B("All posts", f"a:{cid}:run:all")],
            back,
        ]
        return text, kb(rows)

    if page == "restore":
        n = len(await store.bk_list(cid))
        text = (
            f"♻️ <b>Restore — {name}</b>\n\nRestore ho sakne wale posts: <b>{n}</b>\n\n"
            "⚠️ Restore ke baad Auto/Run dubara edit kar dega — pehle Auto OFF kar lo."
        )
        rows = [[B("✅ Haan, restore karo", f"a:{cid}:restore")] if n else [], [B("🗑 Backups delete", f"a:{cid}:clearbk")], back]
        return text, kb([r for r in rows if r])

    if page == "copyall":
        text = f"📋 <b>{name}</b> ki saari settings baaki <b>sab channels</b> par copy hongi (unki purani settings badal jayengi). Pakka?"
        return text, kb([[B("✅ Haan, copy karo", f"a:{cid}:copyall")], back])

    if page == "del":
        return f"🗑 <b>{name}</b> ko list se hataun? (Channel me posts par koi asar nahi)", kb(
            [[B("✅ Haan, hatao", f"a:{cid}:del")], back])

    raise KeyError(page)


async def show(cq, text, markup):
    try:
        await cq.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except MessageNotModified:
        pass


SAMPLE = "Ye ek sample caption hai.\nDusri line: @username aur https://t.me/example"


async def send_preview(uid: int, cid: int):
    cfg = store.cfg(cid)
    out = transform(SAMPLE, cfg, datetime.now(TZ))
    await app.send_message(uid, f"🔍 <b>Preview — {esc(cfg['title'] or cid)}</b>\n(sample caption par settings lagake)")
    try:
        await app.send_message(uid, out or "(empty)", disable_web_page_preview=True)
    except Exception as e:
        await app.send_message(uid, f"❌ Preview error: {esc(e)}")


PROMPTS = {
    "addtext": "✍️ Jo text <b>hatana</b> hai wo bhejo (multi-line bhi chalega).",
    "sethead": "✍️ <b>Header</b> bhejo. Telegram ke formatting menu se format kar sakte ho.",
    "setfoot": "✍️ <b>Footer</b> bhejo. Telegram ke formatting menu se format kar sakte ho.",
    "setlink": "✍️ Link bhejo: <code>Label | https://example.com</code>\n(sirf URL bhejoge to wahi label banega)",
    "addch": "✍️ Channel ka <code>-100…</code> id ya <code>@username</code> bhejo, ya channel ka koi post yahan forward karo.",
}


async def route(cq, p):
    uid = cq.from_user.id
    act = p[0]

    if act == "home":
        return await show(cq, *home())
    if act == "status":
        return await show(cq, status_text(), kb([[B("⬅️ Back", "home"), B("🔄 Refresh", "status")]]))
    if act == "addch":
        waiting[uid] = {"act": "addch", "cid": 0}
        await cq.message.reply(PROMPTS["addch"] + "\nCancel: /cancel")
        return await cq.answer()
    if act == "runall":
        started = skipped = 0
        for cid in store.channel_ids():
            c = store.cfg(cid)
            if c["on"] and has_work(c) and start_clean(cid, uid):
                started += 1
            else:
                skipped += 1
        return await cq.answer(f"▶️ {started} channel(s) shuru · {skipped} skip (OFF / kuch set nahi / chal raha)",
                               show_alert=True)
    if act == "stopall":
        for j in jobs.values():
            j["stop"] = True
        return await cq.answer("🛑 Sab jobs ko stop bola" if jobs else "Koi job nahi chal raha", show_alert=True)

    cid = int(p[1])
    cfg = store.cfg(cid)
    if cfg is None:
        await cq.answer("Channel nahi mila", show_alert=True)
        return await show(cq, *home())

    if act == "c":
        return await show(cq, *await render(cid, "c"))
    if act == "p":
        return await show(cq, *await render(cid, p[2]))

    if act == "t":  # toggle
        key, page = p[2], p[3]
        if key not in TOGGLES:
            return await cq.answer("?")
        new = not cfg[key]
        needs = {"header_on": ("header", "Pehle ✏️ Set se header likho"),
                 "footer_on": ("footer", "Pehle ✏️ Set se footer likho"),
                 "link_on": ("link_url", "Pehle ✏️ Set link se link set karo")}
        if new and key in needs and not cfg[needs[key][0]].strip():
            return await cq.answer(needs[key][1], show_alert=True)
        cfg[key] = new
        if new and key == "mono":
            for k in WRAP_ORDER:
                cfg[k] = False
        elif new and key in WRAP_ORDER:
            cfg["mono"] = False
        await store.save()
        await cq.answer(f"{key}: {'ON' if new else 'OFF'}")
        return await show(cq, *await render(cid, page))

    if act == "a":
        what = p[2]
        if what == "mode":
            cfg["mode"] = "line" if cfg["mode"] == "text" else "text"
            await store.save()
            return await show(cq, *await render(cid, "clean"))
        if what == "datefmt":
            i = DATE_FORMATS.index(cfg["date_fmt"]) if cfg["date_fmt"] in DATE_FORMATS else -1
            cfg["date_fmt"] = DATE_FORMATS[(i + 1) % len(DATE_FORMATS)]
            await store.save()
            return await show(cq, *await render(cid, "fmt"))
        if what == "deltext":
            i = int(p[3])
            if 0 <= i < len(cfg["texts"]):
                cfg["texts"].pop(i)
                await store.save()
            return await show(cq, *await render(cid, "clean"))
        if what == "cleartexts":
            cfg["texts"] = []
            await store.save()
            return await show(cq, *await render(cid, "clean"))
        if what in ("clrhead", "clrfoot"):
            k = "header" if what == "clrhead" else "footer"
            cfg[k], cfg[k + "_on"] = "", False
            await store.save()
            return await show(cq, *await render(cid, "hf"))
        if what in ("addtext", "sethead", "setfoot", "setlink"):
            waiting[uid] = {"act": what, "cid": cid}
            await cq.message.reply(PROMPTS[what] + "\nCancel: /cancel")
            return await cq.answer()
        if what == "preview":
            await cq.answer()
            return await send_preview(uid, cid)
        if what == "run":
            if not cfg["on"]:
                return await cq.answer("Channel OFF hai — pehle ON karo", show_alert=True)
            if not has_work(cfg):
                return await cq.answer("Is channel me abhi koi kaam set nahi (text/format/header…)", show_alert=True)
            n = p[3]
            if not start_clean(cid, uid, last=None if n == "all" else int(n)):
                return await cq.answer("Is channel par job pehle se chal raha hai", show_alert=True)
            await cq.answer("▶️ Shuru! Progress yahin chat me aayega")
            return await show(cq, *await render(cid, "c"))
        if what == "restore":
            if not start_restore(cid, uid):
                return await cq.answer("Is channel par job pehle se chal raha hai", show_alert=True)
            await cq.answer("♻️ Restore shuru!")
            return await show(cq, *await render(cid, "c"))
        if what == "clearbk":
            n = await store.bk_clear(cid)
            await cq.answer(f"🗑 {n} backup delete hue", show_alert=True)
            return await show(cq, *await render(cid, "restore"))
        if what == "stop":
            j = jobs.get(cid)
            if not j:
                return await cq.answer("Is channel par koi job nahi chal raha", show_alert=True)
            j["stop"] = True
            return await cq.answer("🛑 Stop kar raha hoon…")
        if what == "copyall":
            for k in list(store.data["channels"]):
                if k != str(cid):
                    c = copy.deepcopy(cfg)
                    c["title"] = store.data["channels"][k].get("title", "")
                    store.data["channels"][k] = c
            await store.save()
            await cq.answer("📋 Saare channels par copy ho gaya", show_alert=True)
            return await show(cq, *await render(cid, "c"))
        if what == "del":
            store.data["channels"].pop(str(cid), None)
            await store.save()
            await cq.answer("🗑 Channel hata diya")
            return await show(cq, *home())

    await cq.answer("?")


@app.on_callback_query(filters.user(ADMINS))
async def on_cb(_, cq):
    try:
        await route(cq, cq.data.split(":"))
    except MessageNotModified:
        await cq.answer()
    except Exception as e:
        print(f"⚠️ callback {cq.data}: {e}")
        try:
            await cq.answer(f"Error: {str(e)[:150]}", show_alert=True)
        except Exception:
            pass


# ---------------------------------------------------------------- admin messages
def arg(m) -> str:
    parts = m.text.split(None, 1)
    return parts[1] if len(parts) > 1 else ""


@app.on_message(admin & filters.command(["start", "menu", "help"]))
async def cmd_start(_, m):
    waiting.pop(m.from_user.id, None)
    text, markup = home()
    await m.reply(text, reply_markup=markup)


@app.on_message(filters.private & ~filters.user(ADMINS) & filters.command("start"))
async def cmd_start_noadmin(_, m):
    await m.reply("🔒 Ye private bot hai.")


@app.on_message(admin & filters.command("cancel"))
async def cmd_cancel(_, m):
    waiting.pop(m.from_user.id, None)
    await m.reply("❌ Cancel ho gaya.\n/menu")


@app.on_message(admin & filters.command("status"))
async def cmd_status(_, m):
    await m.reply(status_text())


@app.on_message(admin & filters.command("stop"))
async def cmd_stop(_, m):
    if not jobs:
        return await m.reply("Koi job nahi chal raha.")
    for j in jobs.values():
        j["stop"] = True
    await m.reply("🛑 Stop kar raha hoon...")


def parse_targets(m):
    """/cmd [channel_id] [start] [end] -> (targets, start, end)"""
    args = m.command[1:]
    if args and args[0].lstrip("-").isdigit() and len(args[0]) > 6:
        targets, args = [int(args[0])], args[1:]
    else:
        targets = [c for c in store.channel_ids() if store.cfg(c)["on"]]
    start = int(args[0]) if len(args) > 0 and args[0].isdigit() else 1
    end = int(args[1]) if len(args) > 1 and args[1].isdigit() else None
    return targets, start, end


@app.on_message(admin & filters.command("clean"))
async def cmd_clean(_, m):
    """/clean [channel_id] [start_id] [end_id] — range ke saath (buttons me range nahi hai)"""
    targets, start, end = parse_targets(m)
    started = 0
    for t in targets:
        if store.cfg(t) is None:
            await m.reply(f"❌ <code>{t}</code> added nahi hai.")
        elif not has_work(store.cfg(t)):
            await m.reply(f"ℹ️ <b>{ch_name(t)}</b>: koi kaam set nahi, skip.")
        elif start_clean(t, m.chat.id, start, end):
            started += 1
        else:
            await m.reply(f"⚠️ <code>{t}</code> par job pehle se chal raha hai.")
    if started:
        await m.reply(f"▶️ {started} channel(s) par ek saath shuru. Progress yahin aayega. Rokne ke liye /stop")


@app.on_message(admin & filters.command("restore"))
async def cmd_restore(_, m):
    targets, start, end = parse_targets(m)
    started = sum(1 for t in targets if start_restore(t, m.chat.id, start, end))
    await m.reply(f"♻️ {started} channel(s) par restore shuru. Rokne ke liye /stop" if started
                  else "Koi channel nahi / job pehle se chal raha hai.")


async def resolve_and_add(m, ref):
    try:
        chat = await app.get_chat(int(ref) if ref.lstrip("-").isdigit() else ref)
        member = await app.get_chat_member(chat.id, "me")
        if member.status != enums.ChatMemberStatus.ADMINISTRATOR:
            return await m.reply("❌ Bot is channel me admin nahi hai. Pehle admin banao.")
    except Exception as e:
        return await m.reply(
            f"❌ Channel nahi mila / bot admin nahi: {esc(e)}\n\n"
            "Fix: bot ko channel me admin banao, phir us channel ka <b>koi post yahan forward kar do</b> "
            "(bot ko channel ki pehchaan wahin se milti hai)."
        )
    await add_channel(m, chat)


async def remember_peer(chat_id):
    """Persist channel access_hash so it survives restarts (session is in-memory)."""
    try:
        peer = await app.resolve_peer(chat_id)
        h = getattr(peer, "access_hash", None)
        if h is not None and store.data["peers"].get(str(chat_id)) != h:
            store.data["peers"][str(chat_id)] = h
            await store.save()
    except Exception as e:
        print(f"⚠️ remember_peer {chat_id}: {e}")


async def restore_peers():
    rows = [(int(cid), h, "channel", None, None) for cid, h in store.data.get("peers", {}).items()]
    if rows:
        await app.storage.update_peers(rows)


async def add_channel(m, chat):
    k = str(chat.id)
    if k in store.data["channels"]:
        return await m.reply("⚠️ Channel pehle se added hai.", reply_markup=kb([[B("⚙️ Settings", f"c:{k}")]]))
    store.data["channels"][k] = new_cfg(chat.title or k)
    await store.save()
    await remember_peer(chat.id)
    await m.reply(
        f"✅ Added: <b>{esc(chat.title or '')}</b> (<code>{chat.id}</code>)\nAb iski settings kholo 👇",
        reply_markup=kb([[B("⚙️ Settings", f"c:{k}")], [B("⬅️ Channels", "home")]]),
    )


@app.on_message(admin & filters.command("addchannel"))
async def cmd_addchannel(_, m):
    a = arg(m).strip()
    if not a:
        waiting[m.from_user.id] = {"act": "addch", "cid": 0}
        return await m.reply(PROMPTS["addch"] + "\nCancel: /cancel")
    await resolve_and_add(m, a)


@app.on_message(admin & filters.forwarded)
async def fwd_addchannel(_, m):
    chat = m.forward_from_chat
    if not chat or chat.type != enums.ChatType.CHANNEL:
        return
    waiting.pop(m.from_user.id, None)
    try:
        member = await app.get_chat_member(chat.id, "me")
        if member.status != enums.ChatMemberStatus.ADMINISTRATOR:
            return await m.reply("❌ Bot is channel me admin nahi hai. Pehle admin banao.")
    except Exception as e:
        return await m.reply(f"❌ Bot admin nahi / channel access nahi: {esc(e)}")
    await add_channel(m, chat)


def _is_input(_, __, m):
    return bool(m.from_user and m.from_user.id in waiting and m.text and not m.text.startswith("/"))


@app.on_message(admin & filters.create(_is_input) & ~filters.forwarded)
async def on_input(_, m):
    """Button dabane ke baad admin ka agla message (text / header / footer / link / channel)."""
    st = waiting.pop(m.from_user.id)
    act, cid = st["act"], st["cid"]
    if act == "addch":
        return await resolve_and_add(m, m.text.strip())

    cfg = store.cfg(cid)
    if cfg is None:
        return await m.reply("❌ Channel nahi mila. /menu")

    page, note = "c", ""
    if act == "addtext":
        t = m.text.strip()
        page = "clean"
        if t in cfg["texts"]:
            note = "⚠️ Ye text pehle se added hai."
        else:
            cfg["texts"].append(t)
            note = f"✅ Text add hua (#{len(cfg['texts'])})"
    elif act in ("sethead", "setfoot"):
        k = "header" if act == "sethead" else "footer"
        cfg[k], cfg[k + "_on"] = m.text.html.strip(), True
        page, note = "hf", f"✅ {k.title()} set ho gaya aur ON hai"
    elif act == "setlink":
        label, _, url = m.text.partition("|") if "|" in m.text else ("", "", m.text)
        url = url.strip()
        if not re.match(r"^(https?://|tg://|t\.me/)", url):
            waiting[m.from_user.id] = st
            return await m.reply("❌ URL <code>https://</code> se shuru hona chahiye. Dobara bhejo ya /cancel")
        if url.startswith("t.me/"):
            url = "https://" + url
        cfg["link_url"], cfg["link_label"], cfg["link_on"] = url, label.strip(), True
        page, note = "fmt", "✅ Link set ho gaya aur ON hai"
    await store.save()
    text, markup = await render(cid, page)
    await m.reply(f"{note}\n\n{text}", reply_markup=markup, disable_web_page_preview=True)


# ---------------------------------------------------------------- new posts auto
@app.on_message(filters.channel, group=5)
async def on_new_post(_, msg):
    cfg = store.cfg(msg.chat.id)
    if not cfg or not cfg["on"] or not cfg["auto"]:
        return
    await safe_process(msg, cfg)
    store.bk_flush_soon()


# ---------------------------------------------------------------- web server (Render)
async def health(_):
    return web.Response(text="Caption Bot is running ✅")


async def main():
    global SEM
    SEM = asyncio.Semaphore(MAX_PARALLEL)
    await store.load()
    await app.start()
    await restore_peers()
    web_app = web.Application()
    web_app.add_routes([web.get("/", health)])
    runner = web.AppRunner(web_app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    print("Bot started ✅")
    await idle()
    await app.stop()


if __name__ == "__main__":
    app.run(main())
