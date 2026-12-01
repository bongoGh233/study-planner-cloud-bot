"""Cloud Study Bot - runs on a host (Render/Fly/etc.) so your Telegram bot keeps
answering even when your laptop is off. Pure standard library: no pip install needed.

Deploy this folder, set the environment variables below, and point Telegram at it.

Env vars:
  BOT_TOKEN        - your Telegram bot token
  CHAT_ID          - your Telegram chat id
  SHARED_SECRET    - a password the laptop uses to authenticate sync requests
  WEBHOOK_URL      - public https URL of this service (e.g. https://yourapp.onrender.com)
  DATA_FILE        - where to store data (default /data/study.json; use a persistent disk)
  PORT             - port to listen on (default 8000; Render sets this)
"""
import json
import os
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
import urllib.request
import urllib.parse

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHAT_ID = str(os.environ.get("CHAT_ID", "")).strip()
SHARED_SECRET = os.environ.get("SHARED_SECRET", "")
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").rstrip("/")
DATA_FILE = os.environ.get("DATA_FILE", "study_data.json")

_lock = threading.Lock()


def _load():
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"courses": [], "agenda": [], "stats": {}, "updated_at": None,
                "mutations": [], "mutation_seq": 0, "settings": {}}


def _save(data):
    os.makedirs(os.path.dirname(DATA_FILE) or ".", exist_ok=True)
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, DATA_FILE)


def _auth(headers):
    if SHARED_SECRET and headers.get("X-Shared-Secret") != SHARED_SECRET:
        return False
    return True


def _answer(text, data):
    courses = data.get("courses", [])
    agenda = data.get("agenda", [])
    stats = data.get("stats", {})
    now = datetime.now()
    q = (text or "").lower().strip()
    if not q or q in ("start", "help", "menu", "hi", "hello", "hey", "commands"):
        return ("I can answer: today/tomorrow/Wednesday schedule, next class/study, "
                "how many minutes left, this week, exams, progress. Add a course name to narrow down.")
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
        return f"{day:%A %d %b}: nothing planned."
    lines = [f"{day:%A %d %b}"]
    for r in items:
        st = datetime.fromisoformat(r["start"]); en = datetime.fromisoformat(r["end"])
        mark = "   <- now" if st <= now < en else ""
        lines.append(f"{st:%H:%M}-{en:%H:%M}  {r.get('kind', 'item').title()}: {r.get('course', '')}{mark}")
    return "\n".join(lines)


def _telegram_call(method, fields=None):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    data = urllib.parse.urlencode(fields or {}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=15) as r:
            return json.loads(r.read())
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _send(chat_id, text):
    _telegram_call("sendMessage", {"chat_id": chat_id, "text": text[:4000]})


def _effective_chat_id():
    # Prefer env var; fall back to persisted value from data file.
    if CHAT_ID:
        return CHAT_ID
    d = _load()
    return str(d.get("chat_id", "") or "")


def _handle_update(upd):
    print("RECEIVED UPDATE:", json.dumps(upd)[:500], flush=True)
    msg = upd.get("message") or upd.get("channel_post") or {}
    text = msg.get("text")
    chat = str((msg.get("chat") or {}).get("id", ""))
    print("chat=", chat, "CHAT_ID=", CHAT_ID, "text=", text, flush=True)
    if not text:
        print("ignored (no text)", flush=True)
        return
    effective = _effective_chat_id()
    if not effective:
        # Auto-configure on first message and persist it.
        with _lock:
            d = _load()
            d["chat_id"] = chat
            _save(d)
        effective = chat
        print("auto-configured chat_id=", chat, flush=True)
    if chat != effective:
        _send(chat, f"This chat isn't authorized. Your chat ID is {chat}. "
                    f"Set CHAT_ID={chat} in Render, or send a message from the authorized chat.")
        print("ignored (chat mismatch)", flush=True)
        return
    data = _load()
    low = text.lower()
    mutation = None
    if "skip" in low:
        mutation = {"type": "skip", "payload": {"text": text}}
    elif "move" in low:
        mutation = {"type": "move", "payload": {"text": text}}
    elif "add exam" in low:
        mutation = {"type": "add_exam", "payload": {"text": text}}
    elif "rate" in low:
        mutation = {"type": "rate", "payload": {"text": text}}
    if mutation:
        with _lock:
            d = _load()
            d.setdefault("mutations", [])
            d["mutation_seq"] = d.get("mutation_seq", 0) + 1
            mutation["id"] = d["mutation_seq"]
            mutation["created_at"] = datetime.now().isoformat()
            mutation["applied"] = False
            d["mutations"].append(mutation)
            _save(d)
        _send(chat, "Queued. Your laptop will apply it when it's back online.")
        return
    reply = _answer(text, data)
    _send(chat, reply)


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


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/":
            d = _load()
            _respond(self, 200, {"status": "ok", "updated_at": d.get("updated_at")})
        elif parsed.path == "/set_webhook":
            if not WEBHOOK_URL or not SHARED_SECRET:
                _respond(self, 400, {"error": "WEBHOOK_URL and SHARED_SECRET must be set"})
                return
            url = f"{WEBHOOK_URL}/telegram/{SHARED_SECRET}"
            res = _telegram_call("setWebhook", {"url": url})
            _respond(self, 200, res)
        elif parsed.path == "/delete_webhook":
            _respond(self, 200, _telegram_call("deleteWebhook"))
        else:
            _respond(self, 404, {"error": "not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/sync":
            if not _auth(self.headers):
                _respond(self, 401, {"error": "bad secret"})
                return
            body = _read_body(self)
            with _lock:
                d = _load()
                d["courses"] = body.get("courses", d.get("courses", []))
                d["agenda"] = body.get("agenda", d.get("agenda", []))
                d["stats"] = body.get("stats", d.get("stats", {}))
                d["settings"] = body.get("settings", d.get("settings", {}))
                d["updated_at"] = datetime.now().isoformat()
                pending = [m for m in d.get("mutations", []) if not m.get("applied")]
                _save(d)
            _respond(self, 200, {"ok": True, "pending_mutations": pending})
        elif parsed.path == "/ack":
            if not _auth(self.headers):
                _respond(self, 401, {"error": "bad secret"})
                return
            body = _read_body(self)
            ids = set(body.get("ids", []))
            with _lock:
                d = _load()
                for m in d.get("mutations", []):
                    if m.get("id") in ids:
                        m["applied"] = True
                _save(d)
            _respond(self, 200, {"ok": True})
        elif parsed.path.startswith("/telegram/"):
            secret = parsed.path.split("/telegram/", 1)[1]
            if secret != SHARED_SECRET:
                _respond(self, 403, {"error": "forbidden"})
                return
            body = _read_body(self)
            threading.Thread(target=_handle_update, args=(body,), daemon=True).start()
            _respond(self, 200, {"ok": True})
        else:
            _respond(self, 404, {"error": "not found"})

    def log_message(self, *args):
        print("HTTP:", *args, flush=True)


def main():
    port = int(os.environ.get("PORT", "8000"))
    httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"Cloud bot listening on port {port}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
PY