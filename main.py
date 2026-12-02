"""N.S.P. Cloud - one shared, multi-tenant Telegram service.

Every N.S.P. installation connects here with its own bot token. The service
validates the token, finds the owner's chat, sets the webhook and then keeps
answering even when the laptop is off.

Storage: SQLite by default (DB_PATH) or PostgreSQL when DATABASE_URL is set.
Set NSP_SECRET to encrypt bot tokens at rest; set PUBLIC_URL (or deploy on
Render, where RENDER_EXTERNAL_URL is provided automatically).

There is no shared secret between users: each installation gets its own
tenant id + API key, and each bot has its own webhook path.
"""
import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import sqlite3
import tempfile
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse
import urllib.request
import urllib.parse

APP_VERSION = "nsp-cloud-2.0"
PORT = int(os.environ.get("PORT", "8000"))
PUBLIC_URL = (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")

# Legacy single-user mode (kept so an old deployment and old app keep working).
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHAT_ID = str(os.environ.get("CHAT_ID", "")).strip()
SHARED_SECRET = os.environ.get("SHARED_SECRET", "")
DATA_FILE = os.environ.get("DATA_FILE", "study_data.json")
WEBHOOK_URL = PUBLIC_URL
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")

# If an old deployment mounted a disk for DATA_FILE, keep the database beside it.
_default_db_dir = os.path.dirname(os.path.abspath(DATA_FILE)) or os.getcwd()
DB_PATH = os.environ.get("DB_PATH", os.path.join(_default_db_dir, "nsp_cloud.db"))
DATABASE_URL = os.environ.get("DATABASE_URL", "")
NSP_SECRET = (os.environ.get("NSP_SECRET", "")
              or os.environ.get("SHARED_SECRET", ""))
MAX_TENANTS = int(os.environ.get("MAX_TENANTS", "250"))

_lock = threading.RLock()
_ctx = threading.local()
_register_hits = {}
_register_lock = threading.Lock()


try:                                            # optional: encrypt tokens at rest
    from cryptography.fernet import Fernet
except Exception:                               # pragma: no cover - optional dependency
    Fernet = None


def _fernet():
    if not (Fernet and NSP_SECRET):
        return None
    key = base64.urlsafe_b64encode(hashlib.sha256(("nsp:" + NSP_SECRET).encode()).digest())
    return Fernet(key)


_F = _fernet()


def _enc(text):
    return _F.encrypt(text.encode()).decode() if _F else text


def _dec(text):
    if _F:
        try:
            return _F.decrypt(text.encode()).decode()
        except Exception:
            pass
    return text


def _token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _empty_data():
    return {"courses": [], "agenda": [], "stats": {}, "updated_at": None,
            "mutations": [], "mutation_seq": 0, "settings": {}, "chat_id": "",
            "flashcards": [], "quiz": {}, "context": {},
            "study_timer": None, "study_sessions": [],
            "study_alarm": None, "alarm_acknowledged": [],
            "class_prompt": None, "class_prompted": [], "class_ended": [],
            "guardian_status": {}}


class Store:
    """Tenant registry + per-tenant JSON data. SQLite locally, PostgreSQL on a host."""

    def __init__(self):
        self.pg = False
        self.db_path = DB_PATH
        try:
            folder = os.path.dirname(os.path.abspath(self.db_path))
            os.makedirs(folder, exist_ok=True)
        except OSError:
            self.db_path = os.path.join(tempfile.gettempdir(), "nsp_cloud.db")
        if DATABASE_URL:
            try:
                import psycopg
                from psycopg.rows import dict_row
                self._psycopg, self._dict_row = psycopg, dict_row
                self.pg = True
            except Exception as ex:
                print("WARNING: DATABASE_URL set but psycopg is missing; using SQLite:", ex,
                      flush=True)
        self._init()

    def _conn(self):
        if self.pg:
            return self._psycopg.connect(DATABASE_URL, row_factory=self._dict_row,
                                         autocommit=True)
        con = sqlite3.connect(self.db_path, timeout=30)
        con.row_factory = sqlite3.Row
        return con

    def _q(self, sql):
        return sql.replace("?", "%s") if self.pg else sql

    def _run(self, sql, params=(), fetch=None):
        with _lock:
            con = self._conn()
            try:
                cur = con.cursor()
                cur.execute(self._q(sql), params)
                if fetch == "one":
                    row = cur.fetchone()
                    return dict(row) if row else None
                if fetch == "all":
                    return [dict(r) for r in cur.fetchall()]
                if not self.pg:
                    con.commit()
            finally:
                con.close()

    def _init(self):
        self._run("""CREATE TABLE IF NOT EXISTS nsp_tenants (
            id TEXT PRIMARY KEY,
            token_enc TEXT NOT NULL,
            token_hash TEXT UNIQUE NOT NULL,
            api_key TEXT NOT NULL,
            webhook_secret TEXT NOT NULL,
            chat_id TEXT DEFAULT '',
            bot_username TEXT DEFAULT '',
            data TEXT,
            active INTEGER DEFAULT 1,
            created_at TEXT)""")

    @staticmethod
    def _row(row):
        if not row:
            return None
        row = dict(row)
        row["token"] = _dec(row.get("token_enc", ""))
        return row

    def create(self, tid, token, api_key, webhook_secret, bot_username):
        self._run("""INSERT INTO nsp_tenants
            (id, token_enc, token_hash, api_key, webhook_secret, chat_id, bot_username,
             data, active, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                  (tid, _enc(token), _token_hash(token), api_key, webhook_secret, "",
                   bot_username, json.dumps(_empty_data(), ensure_ascii=False), 1,
                   datetime.now().isoformat()))

    def get(self, tid):
        return self._row(self._run("SELECT * FROM nsp_tenants WHERE id=?", (tid,), "one"))

    def by_token(self, token):
        return self._row(self._run("SELECT * FROM nsp_tenants WHERE token_hash=?",
                                   (_token_hash(token),), "one"))

    def all_active(self):
        rows = self._run("SELECT * FROM nsp_tenants WHERE active=1", (), "all") or []
        return [self._row(r) for r in rows]

    def update(self, tid, **fields):
        allowed = {"chat_id", "bot_username", "active", "data"}
        keys = [k for k in fields if k in allowed]
        if not keys:
            return
        sets = ", ".join(f"{k}=?" for k in keys)
        self._run(f"UPDATE nsp_tenants SET {sets} WHERE id=?",
                  tuple(fields[k] for k in keys) + (tid,))

    def load_data(self, tid):
        row = self._run("SELECT data FROM nsp_tenants WHERE id=?", (tid,), "one")
        if not row or not row.get("data"):
            return None
        try:
            data = json.loads(row["data"])
            return data if isinstance(data, dict) else None
        except (ValueError, TypeError):
            return None

    def save_data(self, tid, data):
        self._run("UPDATE nsp_tenants SET data=? WHERE id=?",
                  (json.dumps(data, ensure_ascii=False, default=str), tid))

    def delete(self, tid):
        self._run("DELETE FROM nsp_tenants WHERE id=?", (tid,))

    def count(self):
        row = self._run("SELECT COUNT(*) AS n FROM nsp_tenants", (), "one")
        return int(row["n"]) if row else 0


STORE = Store()


def _legacy_tenant():
    """The old single-user workspace, derived from BOT_TOKEN/SHARED_SECRET."""
    if not BOT_TOKEN:
        return None
    return STORE.by_token(BOT_TOKEN)


def _ensure_legacy_tenant():
    """Create/import the old single-user workspace once, so an existing Render
    deployment keeps its plan and old app versions keep syncing."""
    if not BOT_TOKEN:
        return
    existing = STORE.by_token(BOT_TOKEN)
    if existing:
        if CHAT_ID and not existing.get("chat_id"):
            STORE.update(existing["id"], chat_id=CHAT_ID)
        return
    key = SHARED_SECRET or secrets.token_urlsafe(24)
    STORE.create("legacy", BOT_TOKEN, key, SHARED_SECRET or key, "")
    if CHAT_ID:
        STORE.update("legacy", chat_id=CHAT_ID)
    data = None
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            data = loaded
    except (OSError, ValueError):
        pass
    if data:
        merged = _empty_data()
        merged.update(data)
        STORE.save_data("legacy", merged)
        print(f"imported legacy plan from {DATA_FILE}", flush=True)
    print("legacy single-user workspace ready", flush=True)


_ensure_legacy_tenant()


def _current_tenant():
    return getattr(_ctx, "tenant", None)


def token_from_current():
    tenant = _current_tenant()
    return (tenant.get("token") if tenant else "") or BOT_TOKEN


def _set_tenant(tenant):
    _ctx.tenant = tenant
    _ctx.data = None


def _load():
    tenant = _current_tenant()
    if tenant is None:
        return _empty_data()
    data = getattr(_ctx, "data", None)
    if data is None:
        data = STORE.load_data(tenant["id"]) or _empty_data()
        _ctx.data = data
    return data


def _save(data):
    tenant = _current_tenant()
    if tenant is None:
        return
    _ctx.data = data
    STORE.save_data(tenant["id"], data)


def _auth(headers):
    tenant = _current_tenant()
    if tenant and headers.get("X-Api-Key") == tenant["api_key"]:
        return True
    if SHARED_SECRET and headers.get("X-Shared-Secret") == SHARED_SECRET:
        return True
    return False


def _effective_chat_id():
    tenant = _current_tenant()
    if tenant:
        if tenant.get("chat_id"):
            return str(tenant["chat_id"])
        stored = str(_load().get("chat_id", "") or "")
        if stored:
            return stored
    return CHAT_ID


def _queue_mutation(mutation):
    with _lock:
        d = _load()
        d.setdefault("mutations", [])
        d["mutation_seq"] = d.get("mutation_seq", 0) + 1
        mutation["id"] = d["mutation_seq"]
        mutation["created_at"] = datetime.now().isoformat()
        mutation["applied"] = False
        d["mutations"].append(mutation)
        _save(d)
    return mutation["id"]


def _answer(text, data):
    courses = data.get("courses", [])
    agenda = data.get("agenda", [])
    stats = data.get("stats", {})
    now = datetime.now()
    q = (text or "").lower().strip()
    gs = data.get("guardian_status", {}) or {}
    if any(w in q for w in ("what am i doing", "what's happening", "whats happening",
                            "currently studying", "current session", "am i studying",
                            "status", "what are you doing")):
        if gs.get("studying"):
            course = gs.get("course") or "a course"
            end = gs.get("session_end")
            if end:
                try:
                    en = datetime.fromisoformat(end)
                    mins = int((en - datetime.now()).total_seconds() / 60)
                    if mins < 0:
                        mins = 0
                    return f"📖 You're currently studying {course}. {mins} minute(s) left (until {en:%H:%M})."
                except (ValueError, TypeError):
                    pass
            return f"📖 You're currently studying {course}."
        mode = gs.get("mode", "idle")
        if mode == "idle":
            return "You're not studying right now. Send 'what do I have today?' for your plan."
        return f"Guardian mode: {mode}."
    if not q or q in ("start", "help", "menu", "hi", "hello", "hey", "commands"):
        # Personalized briefing.
        s = stats or {}
        nxt = None
        for r in sorted(agenda, key=lambda r: r["start"]):
            st = datetime.fromisoformat(r["start"])
            if st > now:
                nxt = r
                break
        lines = [f"Hi! 👋 Here's your status:"]
        lines.append(f"Streak: {s.get('streak', 0)} day(s) (best {s.get('best_streak', 0)})")
        lines.append(f"This week: {s.get('week_hours', 0):.1f} h studied, {s.get('done_week', 0)} sessions done.")
        if nxt:
            st = datetime.fromisoformat(nxt["start"]); en = datetime.fromisoformat(nxt["end"])
            lines.append(f"Next up: {nxt.get('course', '')} {st:%a %H:%M}-{en:%H:%M}")
        exams = [c for c in (s.get("per_course") or []) if c.get("days_to_exam") is not None and c.get("days_to_exam", -1) >= 0]
        if exams:
            ne = sorted(exams, key=lambda c: c["days_to_exam"])[0]
            lines.append(f"Next exam: {ne['name']} in {ne['days_to_exam']} day(s)")
        # Burnout check.
        # (approximate: if week_hours > 40, suggest rest)
        if (s.get("week_hours", 0) or 0) > 40:
            lines.append("\n⚠️ You've studied a lot this week. Consider a lighter day or a rest.")
        # Proactive next-day focus.
        if exams and sorted(exams, key=lambda c: c["days_to_exam"])[0]["days_to_exam"] <= 7:
            lines.append(f"💡 Focus suggestion: prioritize {sorted(exams, key=lambda c: c['days_to_exam'])[0]['name']} (exam soon).")
        low = [c for c in (s.get("per_course") or []) if c.get("avg_rating") is not None]
        low.sort(key=lambda c: c["avg_rating"])
        if low and low[0]["avg_rating"] <= 2.5:
            lines.append(f"💡 {low[0]['name']} needs more attention (avg rating {low[0]['avg_rating']:.1f}).")
        skipped = s.get("skipped_week", 0)
        if skipped and skipped >= 2:
            lines.append(f"\n💡 You skipped {skipped} sessions. Reply 'reschedule skipped' to recover them.")
        lines.append("\nAsk me anything, or send 'quiz' for a flashcard.")
        return "\n".join(lines)
    if "thank" in q:
        return "You're welcome! Keep going."
    if any(w in q for w in ("streak", "progress", "how am i doing", "hours studied")):
        s = stats or {}
        return (f"Streak: {s.get('streak', 0)} day(s) (best {s.get('best_streak', 0)})\n"
                f"This week: {s.get('week_hours', 0):.1f} h studied, "
                f"{s.get('done_week', 0)} sessions done.")
    if "exam" in q:
        rows = [c for c in (stats.get("per_course") or [])
                if c.get("days_to_exam") is not None and c.get("days_to_exam", -1) >= 0]
        if not rows:
            return "No upcoming exam dates saved."
        lines = ["Exams"]
        for c in sorted(rows, key=lambda c: c["days_to_exam"]):
            d = c["days_to_exam"]
            lines.append(f"{c['name']}: " + ("TODAY" if d == 0 else f"in {d} day(s)"))
        return "\n".join(lines)
    # Countdown queries: "how many minutes until I start", "how long until next session", etc.
    if any(w in q for w in ("how many min", "how long", "how soon", "when do i start",
                            "minutes left", "time to", "countdown", "until i start",
                            "until i learn", "until study")):
        # find next upcoming session
        upcoming = sorted((r for r in agenda if datetime.fromisoformat(r["start"]) > now), key=lambda r: r["start"])
        if not upcoming:
            return "No upcoming sessions in your plan."
        r = upcoming[0]
        st = datetime.fromisoformat(r["start"]); en = datetime.fromisoformat(r["end"])
        mins = int((st - now).total_seconds() / 60)
        if mins < 1:
            mins = 1
        hours, rem = divmod(mins, 60)
        if hours:
            return (f"Next: {r.get('course', '')} ({r.get('kind', 'study')}) at {st:%H:%M}. "
                    f"That's {hours} h {rem} min ({mins} minutes) from now.")
        return (f"Next: {r.get('course', '')} ({r.get('kind', 'study')}) at {st:%H:%M}. "
                f"That's {mins} minutes from now.")
    if "tomorrow" in q:
        day = now.date() + timedelta(days=1)
    elif "today" in q or "tonight" in q:
        day = now.date()
    else:
        days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
        day = None
        for i, name in enumerate(days):
            if name in q:
                day = now.date() + timedelta(days=(i - now.weekday()) % 7)
                break
        if day is None:
            day = now.date()
    items = sorted((r for r in agenda
                    if datetime.fromisoformat(r["start"]).date() == day), key=lambda r: r["start"])
    if not items:
        base = f"{day:%A %d %b}: nothing planned."
    else:
        lines = [f"{day:%A %d %b}"]
        for r in items:
            st = datetime.fromisoformat(r["start"]); en = datetime.fromisoformat(r["end"])
            mark = "   <- now" if st <= now < en else ""
            lines.append(f"{st:%H:%M}-{en:%H:%M}  {r.get('kind', 'item').title()}: {r.get('course', '')}{mark}")
        base = "\n".join(lines)
    # Proactive suggestions.
    s = stats or {}
    skipped = s.get("skipped_week", 0)
    missed = s.get("missed_week", 0)
    if skipped and skipped >= 2:
        base += f"\n\n💡 You skipped {skipped} session(s) this week. Reply 'reschedule skipped' to move them."
    if missed and missed >= 2:
        base += f"\n\n⚠️ {missed} session(s) were missed. Reply 'reschedule skipped' to recover them."
    # Proactive next-day suggestion for today's view.
    if day == now.date():
        tomorrow = now.date() + timedelta(days=1)
        tm_items = sorted((r for r in agenda
                           if datetime.fromisoformat(r["start"]).date() == tomorrow), key=lambda r: r["start"])
        if tm_items:
            first = tm_items[0]
            fst = datetime.fromisoformat(first["start"])
            base += f"\n\n📅 Tomorrow starts with {first.get('course', '')} at {fst:%H:%M}."
    return base


def _tg(token, method, fields=None):
    """Call the Telegram API with an explicit token. Never raises."""
    if not token:
        return {"ok": False, "description": "no bot token"}
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(fields or {}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=20) as r:
            return json.loads(r.read())
    except Exception as e:
        return {"ok": False, "error": str(e), "description": str(e)}


def _telegram_call(method, fields=None, token=None):
    tenant = _current_tenant()
    return _tg(token or (tenant.get("token") if tenant else "") or BOT_TOKEN, method, fields)


def _send(chat_id, text, reply_markup=None):
    fields = {"chat_id": chat_id, "text": text[:4000]}
    if reply_markup:
        fields["reply_markup"] = json.dumps(reply_markup)
    _telegram_call("sendMessage", fields)


def _answer_cb(cb_id):
    _telegram_call("answerCallbackQuery", {"callback_query_id": cb_id})


def _queue_mutation(mutation):
    return _queue_mutation_impl(mutation)


def _queue_mutation_impl(mutation):
    with _lock:
        d = _load()
        d.setdefault("mutations", [])
        d["mutation_seq"] = d.get("mutation_seq", 0) + 1
        mutation["id"] = d["mutation_seq"]
        mutation["created_at"] = datetime.now().isoformat()
        mutation["applied"] = False
        d["mutations"].append(mutation)
        _save(d)
    return mutation["id"]


def _inline_buttons_for(text, q):
    low = (q or "").lower()
    if any(w in low for w in ("today", "tomorrow", "monday", "tuesday", "wednesday",
                              "thursday", "friday", "saturday", "sunday")) or "what do i have" in low:
        return {"inline_keyboard": [
            [{"text": "⏭ Skip next", "callback_data": "skip_next"},
             {"text": "⭐ Rate 4", "callback_data": "rate_4"},
             {"text": "⭐ Rate 5", "callback_data": "rate_5"}]]}
    return None


# ---------- flashcard quiz state ----------
def _quiz_in_progress(chat):
    d = _load()
    qz = d.get("quiz", {}) or {}
    return qz.get("chat") == chat and qz.get("card_id") is not None


def _quiz_question(chat):
    d = _load()
    cards = d.get("flashcards", []) or []
    # pick first card not reviewed today? simple: first card
    if not cards:
        return "No flashcards yet. Add some in the planner (tab 5)."
    # choose a card: prefer one not currently in quiz
    qz = d.get("quiz", {}) or {}
    card = None
    for c in cards:
        if qz.get("card_id") != c.get("id"):
            card = c
            break
    if card is None:
        card = cards[0]
    with _lock:
        dd = _load()
        dd["quiz"] = {"chat": chat, "card_id": card.get("id"),
                      "question": card.get("question"), "answer": card.get("answer")}
        _save(dd)
    return f"Flashcard:\n{card.get('question')}\n\nReply with your answer."


def _handle_quiz_answer(chat, text):
    d = _load()
    qz = d.get("quiz", {}) or {}
    if qz.get("chat") != chat:
        return
    correct_ans = (qz.get("answer") or "").strip().lower()
    user_ans = (text or "").strip().lower()
    ok = (user_ans == correct_ans) or (correct_ans in user_ans) or (user_ans in correct_ans)
    card_id = qz.get("card_id")
    # queue a review mutation for the laptop
    _queue_mutation({"type": "review_flashcard",
                     "payload": {"card_id": card_id, "correct": bool(ok)}})
    with _lock:
        dd = _load()
        dd["quiz"] = {}
        _save(dd)
    if ok:
        _send(chat, f"Correct! ✅\nAnswer: {qz.get('answer')}\n\nSend 'quiz' for next card.")
    else:
        _send(chat, f"Not quite. ❌\nCorrect answer: {qz.get('answer')}\n\nSend 'quiz' to try again.")


def _update_context(chat, text, data):
    try:
        low = (text or "").lower()
        # detect course mentioned
        courses = data.get("courses", []) or []
        last_course = None
        for c in courses:
            if c.get("name", "").lower() in low:
                last_course = c.get("name")
                break
        # detect session time mentioned
        import re as _re
        m = _re.search(r"\b(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)\b", low)
        last_session = None
        if m:
            last_session = m.group(1)
        with _lock:
            d = _load()
            ctx = d.get("context", {}) or {}
            if last_course:
                ctx["last_course"] = last_course
            if last_session:
                ctx["last_session_start"] = last_session
            ctx["updated_at"] = datetime.now().isoformat()
            d["context"] = ctx
            _save(d)
    except Exception:
        pass


def _transcribe_voice(file_id):
    # Download the voice file from Telegram.
    token = token_from_current()
    info = _telegram_call("getFile", {"file_id": file_id})
    if not info.get("ok"):
        raise RuntimeError(info.get("error", "getFile failed"))
    file_path = info["result"]["file_path"]
    url = f"https://api.telegram.org/file/bot{token}/{file_path}"
    tmp = os.path.join(tempfile.gettempdir(), f"nsp_voice_{secrets.token_hex(6)}.ogg")
    with urllib.request.urlopen(url, timeout=30) as r:
        with open(tmp, "wb") as f:
            f.write(r.read())
    # Transcribe via OpenAI Whisper.
    boundary = "----WebKitFormBoundary7MA4YWxkTrZu0gW"
    with open(tmp, "rb") as f:
        audio_data = f.read()
    body = (f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="voice.ogg"\r\n'
            f"Content-Type: audio/ogg\r\n\r\n").encode() + audio_data + (
            f"\r\n--{boundary}\r\n"
            f'Content-Disposition: form-data; name="model"\r\n\r\n'
            f"whisper-1\r\n--{boundary}--\r\n").encode()
    req = urllib.request.Request(
        "https://api.openai.com/v1/audio/transcriptions", data=body, method="POST",
        headers={"Authorization": f"Bearer {OPENAI_API_KEY}",
                 "Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        res = json.loads(r.read())
    try:
        os.remove(tmp)
    except OSError:
        pass
    return (res.get("text") or "").strip()


def _class_reply(course, text):
    """Turn the user's answer after class into a short, relevant reply."""
    t = (text or "").lower()
    positive = ("good", "great", "awesome", "interesting", "easy", "loved", "love",
                "enjoyed", "fun", "understood", "clear", "nice", "fine", "well",
                "ok", "okay", "cool", "amazing", "helpful", "productive")
    negative = ("bad", "terrible", "boring", "confusing", "hard", "difficult", "hate",
                "hated", "lost", "didn't understand", "did not understand", "tough",
                "stressful", "awful", "worst", "waste", "dumb", "messy", "rushed",
                "not good", "not great", "wasn't good", "wasn't great", "didn't like",
                "did not like", "not helpful")
    tired = ("tired", "sleepy", "exhausted", "drained", "long", "heavy", "overwhelmed")
    missed = ("missed", "absent", "didn't go", "did not go", "skipped", "not there")
    if any(w in t for w in missed):
        return (f"No worries about {course}. Ask a classmate for the notes and send me "
                f"'quiz' later so I can help you catch up.")
    if any(w in t for w in negative):
        return (f"Sorry {course} felt rough. Let's fix the tricky parts: tell me the topic "
                f"that confused you, or send 'quiz' for a review card. 💪")
    if any(w in t for w in tired):
        return (f"Phew, {course} sounds draining. Take a proper break, then we can do a "
                f"short review later if you're up for it. ☕")
    if any(w in t for w in positive):
        return (f"Glad {course} went well! 🎉 Want a quick flashcard on it now, or should "
                f"we leave it until your next study session?")
    return (f"Thanks for the update on {course}. If anything felt unclear, tell me the topic "
            f"and I'll help you review it.")


def _handle_update(upd):
    print("RECEIVED UPDATE:", json.dumps(upd)[:500], flush=True)
    cq = upd.get("callback_query")
    if cq:
        cb_id = cq.get("id")
        cb_data = cq.get("data", "")
        msg = cq.get("message") or {}
        chat = str((msg.get("chat") or {}).get("id", ""))
        _answer_cb(cb_id)
        effective = _effective_chat_id()
        if not effective:
            with _lock:
                d = _load()
                d["chat_id"] = chat
                _save(d)
            effective = chat
        if chat != effective:
            _send(chat, "Not authorized.")
            return
        if cb_data == "skip_next":
            _queue_mutation({"type": "skip", "payload": {"text": "skip tonight"}})
            _send(chat, "Queued: skip next session.")
        elif cb_data.startswith("rate_"):
            rating = cb_data.split("_", 1)[1]
            _queue_mutation({"type": "rate", "payload": {"text": f"rate my last session {rating}"}})
            _send(chat, f"Queued: rate last session {rating}/5.")
        elif cb_data == "quiz":
            _send(chat, _quiz_question(chat))
        elif cb_data == "noop":
            pass
        return

    msg = upd.get("message") or upd.get("channel_post") or {}
    chat = str((msg.get("chat") or {}).get("id", ""))
    # Voice message handling.
    if "voice" in msg and not msg.get("text"):
        if not OPENAI_API_KEY:
            _send(chat, "Voice transcription isn't configured. Set OPENAI_API_KEY in Render, "
                        "or type your question as text.")
            return
        try:
            text = _transcribe_voice(msg["voice"]["file_id"])
        except Exception as e:
            _send(chat, f"Couldn't transcribe voice: {e}")
            return
        if not text:
            _send(chat, "Couldn't understand the audio. Try again.")
            return
        _send(chat, f"You said: {text}")
    else:
        text = msg.get("text")
    print("chat=", chat, "CHAT_ID=", CHAT_ID, "text=", text, flush=True)
    # Alarm acknowledgment.
    d = _load()
    # Class check-in: reply to "are you on your way?" / "how was class?".
    cp = d.get("class_prompt")
    if cp and text and chat == str(cp.get("chat", "")):
        low = (text or "").lower().strip()
        phase = cp.get("phase")
        course = cp.get("course", "class") or "class"
        if phase == "on_way":
            words = set(re.findall(r"[a-z']+", low))
            yes = bool(words & {"yes", "yeah", "yep", "omw", "going", "heading",
                                "sure", "ok", "okay"}) or "on my way" in low \
                or "almost there" in low
            no = bool(words & {"no", "cannot", "can't", "skip", "skip", "miss",
                               "missing", "absent", "sick", "won't", "late"}) \
                or "not going" in low or "can not" in low
            if no:
                reply = (f"Okay, noted — you're missing {course} today. Ask a classmate "
                         f"for the notes and I'll help you review the topic later.")
            elif yes:
                reply = (f"Great! 🎓 Have a good {course} class. "
                         f"I'll check in when it ends.")
            else:
                reply = f"Got it. Head to {course} — I'll ask how it went when class ends."
            with _lock:
                dd = _load()
                dd["class_prompt"] = None
                _save(dd)
            _send(chat, reply)
            return
        if phase == "how_was":
            reply = _class_reply(course, text)
            with _lock:
                dd = _load()
                dd["class_prompt"] = None
                _save(dd)
            _send(chat, reply)
            return
    alarm = d.get("study_alarm")
    if alarm and alarm.get("active") and chat == str(alarm.get("chat", "")):
        low = (text or "").lower().strip()
        if any(w in low for w in ("started", "i have started", "i am learning", "learning", "i started", "studying now", "yes", "ok", "okay")):
            with _lock:
                dd = _load()
                dd["study_alarm"] = None
                dd.setdefault("alarm_acknowledged", [])
                dd["alarm_acknowledged"].append(alarm.get("session_key"))
                dd["alarm_acknowledged"] = dd["alarm_acknowledged"][-50:]
                _save(dd)
            _send(chat, "Great, study well! 📚")
            return
    if not text:
        print("ignored (no text)", flush=True)
        return
    effective = _effective_chat_id()
    if not effective:
        with _lock:
            d = _load()
            d["chat_id"] = chat
            _save(d)
        effective = chat
        print("auto-configured chat_id=", chat, flush=True)
    if chat != effective:
        _send(chat, f"This chat isn't authorized. Your chat ID is {chat}. "
                    f"Set CHAT_ID={chat} in Render.")
        print("ignored (chat mismatch)", flush=True)
        return
    # Study timer / alarm handling.
    low = text.lower().strip()
    if low.startswith(("start learn", "start study", "start timer", "learn ", "study ")):
        topic = text.split(" ", 2)[-1].strip() if " " in text else "general"
        # remove leading command words
        for prefix in ("start learn ", "start study ", "start timer ", "learn ", "study "):
            if low.startswith(prefix):
                topic = text[len(prefix):].strip() or "general"
                break
        with _lock:
            d = _load()
            d["study_timer"] = {"chat": chat, "topic": topic,
                                "start": datetime.now().isoformat(),
                                "last_checkin": datetime.now().isoformat()}
            _save(d)
        _send(chat, f"⏱ Started studying: {topic}\nI'll check in every 10 minutes. "
                    f"Reply 'done' or 'stop' when you finish.")
        return
    d = _load()
    timer = d.get("study_timer")
    if timer and timer.get("chat") == chat and low in ("done", "stop", "finished", "end", "complete"):
        try:
            start = datetime.fromisoformat(timer["start"])
            mins = int((datetime.now() - start).total_seconds() / 60)
        except (ValueError, TypeError):
            mins = 0
        topic = timer.get("topic", "general")
        with _lock:
            dd = _load()
            dd["study_timer"] = None
            dd.setdefault("study_sessions", [])
            dd["study_sessions"].append({"topic": topic, "minutes": mins,
                                         "date": datetime.now().isoformat()})
            dd["study_sessions"] = dd["study_sessions"][-100:]
            _save(dd)
        _queue_mutation({"type": "log_study_time",
                         "payload": {"topic": topic, "minutes": mins}})
        _send(chat, f"✅ Stopped. You studied {topic} for {mins} minute(s). "
                    f"Great work! Logged to your plan.")
        return
    if timer and timer.get("chat") == chat and low in ("status", "time", "how long"):
        try:
            start = datetime.fromisoformat(timer["start"])
            mins = int((datetime.now() - start).total_seconds() / 60)
        except (ValueError, TypeError):
            mins = 0
        _send(chat, f"⏱ Still studying {timer.get('topic', '')} — {mins} min so far. "
                    f"Reply 'done' when finished.")
        return

    if _quiz_in_progress(chat) and text.strip().lower() not in ("quiz", "flashcard", "card", "help"):
        _handle_quiz_answer(chat, text)
        return
    data = _load()
    data = _load()
    # Context memory: resolve "it/that/this" follow-ups.
    ctx = data.get("context", {}) or {}
    low = text.lower()
    if any(w in low for w in (" it ", " it.", " it?", "that", "this")) or low.startswith(("move it", "skip it", "rate it", "move that", "skip that")):
        # Substitute last known session time / course into the text for command parsing.
        last_session = ctx.get("last_session_start")
        last_course = ctx.get("last_course")
        if last_session and ("move it" in low or "move that" in low or "move this" in low):
            text = text.replace("it", last_session).replace("that", last_session).replace("this", last_session)
            low = text.lower()
        if last_course and ("rate it" in low or "rate that" in low):
            text = f"{text} {last_course}"
            low = text.lower()
    # Update context after answering (store any course/session mentioned).
    _update_context(chat, text, data)
    mutation = None
    if "skip" in low and ("everything" in low or "all" in low or "until" in low):
        mutation = {"type": "skip_range", "payload": {"text": text}}
    elif "move all" in low:
        mutation = {"type": "move_day", "payload": {"text": text}}
    elif "skip" in low:
        mutation = {"type": "skip", "payload": {"text": text}}
    elif "move" in low:
        mutation = {"type": "move", "payload": {"text": text}}
    elif "add exam" in low:
        mutation = {"type": "add_exam", "payload": {"text": text}}
    elif "rate" in low:
        mutation = {"type": "rate", "payload": {"text": text}}
    if mutation:
        _queue_mutation(mutation)
        _send(chat, "Queued. Your laptop will apply it when it's back online.",
              {"inline_keyboard": [[{"text": "⏭ Skip next", "callback_data": "skip_next"},
                                    {"text": "⭐ Rate 4", "callback_data": "rate_4"}]]})
        return
    if "quiz" in low or "flashcard" in low or "card" in low:
        _send(chat, _quiz_question(chat))
        return
    reply = _answer(text, data)
    _send(chat, reply, _inline_buttons_for(text, text))


def _read_body(handler):
    n = int(handler.headers.get("Content-Length", 0))
    raw = handler.rfile.read(n) if n else b""
    try:
        return json.loads(raw.decode("utf-8")) if raw else {}
    except Exception:
        return {}


def _respond(handler, code, obj):
    body = json.dumps(obj).encode()
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _build_public_url(handler):
    if PUBLIC_URL:
        return PUBLIC_URL
    proto = handler.headers.get("X-Forwarded-Proto", "https")
    host = handler.headers.get("Host", "")
    return f"{proto}://{host}".rstrip("/") if host else ""


def _rate_ok(ip):
    now = time.time()
    with _register_lock:
        hits = [t for t in _register_hits.get(ip, []) if now - t < 3600]
        if len(hits) >= 12:
            _register_hits[ip] = hits
            return False
        hits.append(now)
        _register_hits[ip] = hits
    return True


def _set_webhook(tenant, base):
    if not base:
        return {"ok": False, "description": "PUBLIC_URL is not configured on the server"}
    url = f"{base}/tg/{tenant['id']}/{tenant['webhook_secret']}"
    return _tg(tenant["token"], "setWebhook", {
        "url": url,
        "secret_token": tenant["webhook_secret"],
        "allowed_updates": json.dumps(["message", "callback_query"]),
        "drop_pending_updates": "false",
    })


_webhook_checked = {}


def _ensure_webhook(tenant, base, force=False):
    """Put the bot back on the cloud webhook if something cleared it.

    A stale or empty webhook is the classic 'bot only answers while the laptop
    is on' symptom, so every authenticated sync re-checks it at most every
    10 minutes and repairs it silently."""
    if not base or not tenant.get("chat_id"):
        return
    now = time.time()
    if not force and now - _webhook_checked.get(tenant["id"], 0) < 600:
        return
    _webhook_checked[tenant["id"]] = now
    try:
        res = _set_webhook(tenant, base)
        if not res.get("ok"):
            print(f"webhook repair failed for {tenant['id']}: "
                  f"{res.get('description', '?')}", flush=True)
    except Exception as ex:
        print(f"webhook repair failed for {tenant['id']}: {ex}", flush=True)


def _welcome(tenant):
    name = tenant.get("bot_username") or "your bot"
    return (f"N.S.P. 24/7 is connected to @{name}.\n\n"
            "This bot now answers even when your laptop is off. Ask me:\n"
            "  \u2022 What do I have today?\n"
            "  \u2022 Next class / next study\n"
            "  \u2022 Progress / exams\n\n"
            "You can also say 'start studying biology' to begin a timer, or reply to class "
            "check-ins. Everything is private to your chat.\n\n"
            "N.S.P. \u2014 Nathan's Study Planner")


def _register_tenant(token, base):
    token = (token or "").strip()
    if not re.fullmatch(r"\d{5,}:[A-Za-z0-9_-]{20,}", token):
        return 400, {"error": "That does not look like a Telegram bot token. Copy it again "
                              "from BotFather."}
    existing = STORE.by_token(token)
    if existing:
        username = existing.get("bot_username") or ""
        if not username:                       # old workspaces may not know their own @name
            info = _tg(token, "getMe")
            if info.get("ok"):
                username = (info.get("result") or {}).get("username", "") or ""
                if username:
                    STORE.update(existing["id"], bot_username=username)
                    existing["bot_username"] = username
        if existing.get("chat_id"):
            hook = _set_webhook(existing, base)
            return 200, {"status": "ready", "tenant_id": existing["id"],
                         "api_key": existing["api_key"], "bot_username": username,
                         "chat_id": existing["chat_id"], "service_url": base,
                         "webhook_ok": bool(hook.get("ok")),
                         "webhook_detail": "" if hook.get("ok") else hook.get("description", "")}
        _tg(token, "deleteWebhook")
        return 200, {"status": "need_chat", "tenant_id": existing["id"],
                     "api_key": existing["api_key"], "bot_username": username,
                     "service_url": base}
    if STORE.count() >= MAX_TENANTS:
        return 503, {"error": "N.S.P. Cloud is full right now. Try again later."}
    info = _tg(token, "getMe")
    if not info.get("ok"):
        desc = info.get("description") or info.get("error") or "Telegram rejected the token"
        return 400, {"error": f"Telegram says: {desc}"}
    username = (info.get("result") or {}).get("username", "")

    _tg(token, "deleteWebhook")                 # getUpdates will not work with a webhook set
    tid = secrets.token_urlsafe(12)
    api_key = secrets.token_urlsafe(32)
    webhook_secret = secrets.token_urlsafe(32)
    STORE.create(tid, token, api_key, webhook_secret, username)
    print(f"registered tenant {tid} (@{username})", flush=True)
    return 200, {"status": "need_chat", "tenant_id": tid, "api_key": api_key,
                 "bot_username": username, "service_url": base}


def _claim_tenant(tenant, base):
    if tenant.get("chat_id"):
        hook = _set_webhook(tenant, base)
        return 200, {"status": "ready", "chat_id": tenant["chat_id"],
                     "bot_username": tenant.get("bot_username", ""),
                     "webhook_ok": bool(hook.get("ok")),
                     "webhook_detail": "" if hook.get("ok") else hook.get("description", "")}
    _tg(tenant["token"], "deleteWebhook")
    info = _tg(tenant["token"], "getUpdates", {
        "timeout": 0, "limit": 30,
        "allowed_updates": json.dumps(["message", "callback_query"])})
    if not info.get("ok"):
        return 400, {"error": info.get("description") or "Telegram did not answer"}
    chat = None
    for upd in reversed(info.get("result") or []):
        msg = upd.get("message") or upd.get("channel_post") or {}
        got = str((msg.get("chat") or {}).get("id", "") or "")
        if got:
            chat = got
            break
    if not chat:
        return 200, {"status": "need_chat", "bot_username": tenant.get("bot_username", "")}

    STORE.update(tenant["id"], chat_id=chat)
    tenant["chat_id"] = chat
    hook = _set_webhook(tenant, base)
    _tg(tenant["token"], "sendMessage", {"chat_id": chat, "text": _welcome(tenant)[:4000],
                                          "disable_web_page_preview": "true"})
    print(f"tenant {tenant['id']} claimed chat {chat} webhook={hook.get('ok')}", flush=True)
    return 200, {"status": "ready", "chat_id": chat,
                 "bot_username": tenant.get("bot_username", ""),
                 "webhook_ok": bool(hook.get("ok")),
                 "webhook_detail": "" if hook.get("ok") else hook.get("description", "")}


def _tenant_from_auth(headers):
    tid = (headers.get("X-Tenant") or headers.get("X-Tenant-Id") or "").strip()
    key = (headers.get("X-Api-Key") or "").strip()
    if tid and key:
        tenant = STORE.get(tid)
        if tenant and hmac.compare_digest(key, tenant["api_key"]):
            return tenant
    # Old app versions authenticate with X-Shared-Secret. Map them to the
    # legacy single-user workspace so existing installs never break.
    secret = (headers.get("X-Shared-Secret") or "").strip()
    if SHARED_SECRET and secret and hmac.compare_digest(secret, SHARED_SECRET):
        return _legacy_tenant()
    return None


def _webhook_worker(tenant, body):
    try:
        _set_tenant(tenant)
        _handle_update(body)
    except Exception:
        print("webhook error:", flush=True)
        import traceback
        traceback.print_exc()


def _landing_html():
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>N.S.P. Cloud</title>
<style>
  html,body{{height:100%;margin:0;background:#070b14;color:#f8fafc;
    font-family:'Segoe UI',system-ui,sans-serif;display:grid;place-items:center}}
  .card{{width:min(560px,90vw);padding:46px 44px;border-radius:26px;
    background:linear-gradient(140deg,#0d1428,#171a3a 60%,#0b1020);
    border:1px solid #26325a;box-shadow:0 30px 80px rgba(0,0,0,.55)}}
  .top{{display:flex;align-items:center;gap:14px}}
  .mark{{width:46px;height:46px;border-radius:13px;display:grid;place-items:center;
    background:linear-gradient(145deg,#2dd4bf,#6366f1);font-weight:700;font-size:19px;color:#07101e}}
  h1{{font-size:26px;margin:0;letter-spacing:.5px}}
  .sub{{color:#5eead4;font-size:11px;letter-spacing:2px;margin-top:3px}}
  .pill{{display:inline-block;margin-top:26px;padding:7px 13px;border-radius:999px;
    background:#0f2b26;color:#5eead4;font-size:12px;border:1px solid #1c4d43}}
  p{{color:#94a3b8;line-height:1.6;font-size:14px}}
  .row{{display:flex;gap:26px;margin-top:22px;color:#64748b;font-size:11px}}
  .copy{{margin-top:30px;color:#475569;font-size:10px}}
</style></head><body><div class="card">
  <div class="top"><div class="mark">N</div><div><h1>N.S.P. Cloud</h1>
  <div class="sub">NATHAN'S STUDY PLANNER</div></div></div>
  <div class="pill">&#9679; Service online</div>
  <p>This is the private 24/7 sync service for N.S.P. installations. Each planner has
  its own encrypted workspace and its own Telegram bot. No account or extra setup is
  needed inside the app.</p>
  <div class="row"><span>Version {APP_VERSION}</span><span>{STORE.count()} workspaces</span></div>
  <div class="copy">&#169; 2026 Nathan. All rights reserved.</div>
</div></body></html>"""


def _respond_html(handler, code, text):
    body = text.encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class Handler(BaseHTTPRequestHandler):
    server_version = "NSPCloud/" + APP_VERSION

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/health"):
            if parsed.path == "/" and "text/html" in (self.headers.get("Accept") or ""):
                _respond_html(self, 200, _landing_html())
            else:
                _respond(self, 200, {"status": "ok", "version": APP_VERSION,
                                     "workspaces": STORE.count(),
                                     "storage": "postgres" if STORE.pg else "sqlite"})
        elif parsed.path.startswith("/tg/"):
            _respond(self, 405, {"error": "webhook is POST only"})
        elif parsed.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
        elif parsed.path == "/set_webhook":
            tenant = _legacy_tenant()
            if not tenant:
                _respond(self, 400, {"error": "legacy BOT_TOKEN is not set"})
            else:
                _respond(self, 200, _set_webhook(tenant, PUBLIC_URL))
        elif parsed.path == "/delete_webhook":
            tenant = _legacy_tenant()
            if not tenant:
                _respond(self, 400, {"error": "legacy BOT_TOKEN is not set"})
            else:
                _respond(self, 200, _tg(tenant["token"], "deleteWebhook"))
        else:
            _respond(self, 404, {"error": "not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path

        # Old app versions still speak /sync, /ack and /guardian_status.
        if path in ("/sync", "/ack", "/guardian_status"):
            path = "/api" + path

        if path == "/api/register":
            ip = (self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
                  or self.client_address[0])
            if not _rate_ok(ip):
                _respond(self, 429, {"error": "Too many attempts. Try again in a little while."})
                return
            body = _read_body(self)
            code, obj = _register_tenant(body.get("bot_token", ""), _build_public_url(self))
            _respond(self, code, obj)
            return

        if path == "/api/claim":
            tenant = _tenant_from_auth(self.headers)
            if not tenant:
                _respond(self, 401, {"error": "unknown workspace"})
                return
            code, obj = _claim_tenant(tenant, _build_public_url(self))
            _respond(self, code, obj)
            return

        if path in ("/api/sync", "/api/ack", "/api/guardian_status", "/api/unregister",
                    "/api/status"):
            tenant = _tenant_from_auth(self.headers)
            if not tenant:
                _respond(self, 401, {"error": "unknown workspace"})
                return
            _set_tenant(tenant)
            if path != "/api/unregister":
                _ensure_webhook(tenant, _build_public_url(self))
            if path == "/api/status":
                _respond(self, 200, {"ok": True, "tenant_id": tenant["id"],
                                     "bot_username": tenant.get("bot_username", ""),
                                     "chat_id": tenant.get("chat_id", "")})
                return
            if path == "/api/unregister":
                _tg(tenant["token"], "deleteWebhook")
                STORE.delete(tenant["id"])
                _respond(self, 200, {"ok": True})
                return
            body = _read_body(self)
            if path == "/api/sync":
                with _lock:
                    d = _load()
                    d["courses"] = body.get("courses", d.get("courses", []))
                    d["agenda"] = body.get("agenda", d.get("agenda", []))
                    d["stats"] = body.get("stats", d.get("stats", {}))
                    d["settings"] = body.get("settings", d.get("settings", {}))
                    d["flashcards"] = body.get("flashcards", d.get("flashcards", []))
                    d["updated_at"] = datetime.now().isoformat()
                    pending = [m for m in d.get("mutations", []) if not m.get("applied")]
                    _save(d)
                _respond(self, 200, {"ok": True, "pending_mutations": pending})
            elif path == "/api/ack":
                ids = set(body.get("ids", []))
                with _lock:
                    d = _load()
                    for m in d.get("mutations", []):
                        if m.get("id") in ids:
                            m["applied"] = True
                    _save(d)
                _respond(self, 200, {"ok": True})
            else:                                     # guardian status
                with _lock:
                    d = _load()
                    d["guardian_status"] = body.get("status", {})
                    _save(d)
                _respond(self, 200, {"ok": True})
            return

        if path.startswith("/tg/"):
            parts = path.split("/")
            if len(parts) != 4:
                _respond(self, 404, {"error": "not found"})
                return
            _, _, tid, secret = parts
            tenant = STORE.get(tid)
            if not tenant or not hmac.compare_digest(secret, tenant["webhook_secret"]):
                _respond(self, 403, {"error": "forbidden"})
                return
            supplied = self.headers.get("X-Telegram-Bot-Api-Secret-Token")
            if supplied and not hmac.compare_digest(supplied, tenant["webhook_secret"]):
                _respond(self, 403, {"error": "forbidden"})
                return
            body = _read_body(self)
            threading.Thread(target=_webhook_worker, args=(tenant, body), daemon=True).start()
            _respond(self, 200, {"ok": True})
            return

        if path.startswith("/telegram/"):             # legacy single-user deployment
            secret = path.split("/telegram/", 1)[1]
            if not SHARED_SECRET or not hmac.compare_digest(secret, SHARED_SECRET):
                _respond(self, 403, {"error": "forbidden"})
                return
            tenant = _legacy_tenant()
            if not tenant:
                _respond(self, 503, {"error": "legacy workspace is not ready"})
                return
            body = _read_body(self)
            threading.Thread(target=_webhook_worker, args=(tenant, body), daemon=True).start()
            _respond(self, 200, {"ok": True})
            return

        _respond(self, 404, {"error": "not found"})

    def log_message(self, *args):
        if args and str(args[0]).startswith("GET /health"):
            return
        print("HTTP:", *args, flush=True)


def _send_daily_plan(data, now):
    agenda = data.get("agenda", []) or []
    stats = data.get("stats", {}) or {}
    today = now.date()
    items = sorted((r for r in agenda if datetime.fromisoformat(r["start"]).date() == today), key=lambda r: r["start"])
    lines = [f"Good morning! ☀️ Here's your plan for {today:%A %d %b}:"]
    if not items:
        lines.append("Nothing scheduled today. Enjoy your rest!")
    else:
        for r in items:
            st = datetime.fromisoformat(r["start"]); en = datetime.fromisoformat(r["end"])
            lines.append(f"  {st:%H:%M}-{en:%H:%M}  {r.get('kind', 'study').title()}: {r.get('course', '')}")
    # Exams
    exams = [c for c in (stats.get("per_course") or []) if c.get("days_to_exam") is not None and 0 <= c.get("days_to_exam", -1) <= 14]
    if exams:
        lines.append("\nExams coming up:")
        for c in sorted(exams, key=lambda c: c["days_to_exam"]):
            lines.append(f"  {c['name']}: in {c['days_to_exam']} day(s)")
    # Streak
    lines.append(f"\nStreak: {stats.get('streak', 0)} day(s) | This week: {stats.get('week_hours', 0):.1f} h studied")
    # Suggestion
    low = [c for c in (stats.get("per_course") or []) if c.get("avg_rating") is not None]
    low.sort(key=lambda c: c["avg_rating"])
    if low and low[0]["avg_rating"] <= 2.5:
        lines.append(f"💡 Focus today: {low[0]['name']} (needs more attention)")
    elif exams:
        lines.append(f"💡 Focus today: {sorted(exams, key=lambda c: c['days_to_exam'])[0]['name']} (exam soon)")
    effective = _effective_chat_id()
    if effective:
        _send(effective, "\n".join(lines))


def _check_classes(data, now):
    """Class check-in flow. Classes never lock the PC.

    At class start: ask "are you on your way?".
    At class end: ask "how was class?".
    """
    class_prompted = set(data.get("class_prompted", []) or [])
    class_ended = set(data.get("class_ended", []) or [])
    chat = _effective_chat_id() or CHAT_ID
    if not chat:
        return
    for s in (data.get("agenda", []) or []):
        if s.get("kind") != "class":
            continue
        try:
            st = datetime.fromisoformat(s["start"])
            en = datetime.fromisoformat(s["end"])
        except (ValueError, TypeError, KeyError):
            continue
        course = s.get("course", "") or "class"
        ckey = s.get("start", "") + "|" + course
        if 0 <= (now - st).total_seconds() <= 90 and ckey not in class_prompted:
            with _lock:
                dd = _load()
                dd.setdefault("class_prompted", [])
                if ckey not in dd["class_prompted"]:
                    dd["class_prompted"].append(ckey)
                    dd["class_prompted"] = dd["class_prompted"][-200:]
                    dd["class_prompt"] = {
                        "phase": "on_way", "course": course, "key": ckey,
                        "chat": chat, "start": s["start"], "end": s["end"],
                    }
                    _save(dd)
                    _send(chat, f"🎓 You have {course} starting now "
                                f"({st:%H:%M}-{en:%H:%M}). Are you on your way to class?")
            class_prompted.add(ckey)
        if 0 <= (now - en).total_seconds() <= 120 and ckey not in class_ended:
            with _lock:
                dd = _load()
                dd.setdefault("class_ended", [])
                if ckey not in dd["class_ended"]:
                    dd["class_ended"].append(ckey)
                    dd["class_ended"] = dd["class_ended"][-200:]
                    dd["class_prompt"] = {
                        "phase": "how_was", "course": course, "key": ckey,
                        "chat": chat, "start": s["start"], "end": s["end"],
                    }
                    _save(dd)
                    _send(chat, f"📚 Your {course} class just ended. How was it?")
            class_ended.add(ckey)


def _tenant_tick():
    """One reminder pass for the current tenant (laptop-off behaviour)."""
    d = _load()
    now = datetime.now()
    chat = _effective_chat_id()
    if not chat:
        return

    # Smart daily plan: send a full personalized day plan each morning.
    plan_hour = int((d.get("settings") or {}).get("daily_plan_hour", 7))
    today_str = now.date().isoformat()
    if now.hour == plan_hour and d.get("last_daily_plan") != today_str:
        with _lock:
            dd = _load()
            dd["last_daily_plan"] = today_str
            _save(dd)
            _send_daily_plan(dd, now)

    # Class check-in: classes do NOT lock the PC. At start ask if they're on
    # their way; when the class ends ask how it went.
    _check_classes(d, now)

    # Study alarm: when a scheduled session starts, keep pinging until acknowledged.
    agenda = d.get("agenda", []) or []
    alarm = d.get("study_alarm")
    acked = set(d.get("alarm_acknowledged", []) or [])
    if alarm and alarm.get("active"):
        try:
            last_ping = datetime.fromisoformat(alarm.get("last_ping", alarm["start"]))
        except (ValueError, TypeError):
            last_ping = now
        if (now - last_ping).total_seconds() >= 60:
            _send(alarm["chat"], f"\u23f0 Time to study! Start learning {alarm.get('course', '')}. "
                                 f"Reply 'I have started' or 'I am learning' to stop.")
            with _lock:
                dd = _load()
                if dd.get("study_alarm"):
                    dd["study_alarm"]["last_ping"] = now.isoformat()
                    _save(dd)
    else:
        for s in agenda:
            if s.get("kind") == "class":
                continue
            try:
                st = datetime.fromisoformat(s["start"])
            except (ValueError, TypeError):
                continue
            if 0 <= (now - st).total_seconds() <= 90:
                key = s.get("start", "") + "|" + s.get("course", "")
                if key in acked:
                    continue
                with _lock:
                    dd = _load()
                    dd["study_alarm"] = {
                        "active": True, "chat": chat,
                        "course": s.get("course", ""), "session_key": key,
                        "start": now.isoformat(),
                        "last_ping": (now - timedelta(seconds=61)).isoformat(),
                    }
                    _save(dd)
                _send(chat, f"\u23f0 Time to study! Start learning {s.get('course', '')}. "
                            f"Reply 'I have started' or 'I am learning' to stop.")
                break

    # Study timer check-ins.
    timer = d.get("study_timer")
    if timer and timer.get("chat"):
        try:
            last = datetime.fromisoformat(timer.get("last_checkin", timer["start"]))
        except (ValueError, TypeError):
            last = now
        if (now - last).total_seconds() >= 600:
            try:
                mins = int((now - datetime.fromisoformat(timer["start"])).total_seconds() / 60)
            except (ValueError, TypeError):
                mins = 0
            _send(timer["chat"], f"\u23f1 Still studying {timer.get('topic', '')}? "
                                 f"({mins} min so far). Reply 'done' when finished.")
            with _lock:
                dd = _load()
                if dd.get("study_timer"):
                    dd["study_timer"]["last_checkin"] = now.isoformat()
                    _save(dd)

    # Reminders 15/5/1 minutes before study sessions and classes.
    leads = [15, 5, 1]
    for s in agenda:
        try:
            st = datetime.fromisoformat(s["start"])
        except (ValueError, TypeError):
            continue
        mins = (st - now).total_seconds() / 60.0
        if mins <= 0 or mins > 16:
            continue
        lead = min((l for l in leads if mins <= l), default=None)
        if lead is None:
            continue
        ident = s.get("start", "") + "|" + s.get("course", "")
        key = (ident, lead)
        persisted = set(tuple(x) for x in (d.get("sent_reminders") or []))
        if key in persisted:
            continue
        with _lock:
            dd = _load()
            dd.setdefault("sent_reminders", [])
            dd["sent_reminders"].append([ident, lead])
            dd["sent_reminders"] = dd["sent_reminders"][-200:]
            _save(dd)
        course = s.get("course", "")
        kind = s.get("kind", "study")
        tail = (" Head to class - your PC stays unlocked." if kind == "class"
                else " Save your work - study time.")
        _send(chat, f"{kind.title()}: {course} starts in about {lead} minute(s) "
                    f"({st:%H:%M}).{tail}")


def _reminder_loop():
    """Background thread: one ticking workspace at a time, even when laptops are off."""
    while True:
        try:
            for tenant in STORE.all_active():
                if not tenant.get("chat_id"):
                    continue
                _set_tenant(tenant)
                try:
                    _tenant_tick()
                except Exception as e:
                    print(f"reminder error for {tenant['id']}: {e}", flush=True)
        except Exception as e:
            print("reminder loop error:", e, flush=True)
        time.sleep(30)


def main():
    port = int(os.environ.get("PORT", "8000"))
    try:
        legacy = _legacy_tenant()
        if legacy:
            _ensure_webhook(legacy, PUBLIC_URL, force=True)
    except Exception as ex:
        print("startup webhook check failed:", ex, flush=True)
    threading.Thread(target=_reminder_loop, daemon=True).start()
    httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"N.S.P. Cloud {APP_VERSION} listening on port {port} "
          f"({STORE.count()} workspaces, storage={'postgres' if STORE.pg else 'sqlite'})",
          flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
