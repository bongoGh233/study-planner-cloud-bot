"""Cloud Study Bot - runs on a host (Render/Fly/etc.) so your Telegram bot keeps
answering even when your laptop is off. Pure standard library: no pip install needed."""
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse
import urllib.request
import urllib.parse

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
CHAT_ID = str(os.environ.get("CHAT_ID", "")).strip()
SHARED_SECRET = os.environ.get("SHARED_SECRET", "")
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").rstrip("/")
DATA_FILE = os.environ.get("DATA_FILE", "study_data.json")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")

_lock = threading.Lock()


def _load():
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"courses": [], "agenda": [], "stats": {}, "updated_at": None,
                "mutations": [], "mutation_seq": 0, "settings": {}, "chat_id": "",
                "flashcards": [], "quiz": {}, "context": {},
                "study_timer": None, "study_sessions": [],
                "study_alarm": None, "alarm_acknowledged": [],
                "class_prompt": None, "class_prompted": [], "class_ended": [],
                "guardian_status": {}}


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


def _effective_chat_id():
    if CHAT_ID:
        return CHAT_ID
    d = _load()
    return str(d.get("chat_id", "") or "")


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


def _telegram_call(method, fields=None):
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    data = urllib.parse.urlencode(fields or {}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=15) as r:
            return json.loads(r.read())
    except Exception as e:
        return {"ok": False, "error": str(e)}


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
    info = _telegram_call("getFile", {"file_id": file_id})
    if not info.get("ok"):
        raise RuntimeError(info.get("error", "getFile failed"))
    file_path = info["result"]["file_path"]
    url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
    tmp = os.path.join(os.path.dirname(DATA_FILE) or ".", "voice.ogg")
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


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/":
            d = _load()
            _respond(self, 200, {"status": "ok", "version": "class-checkin-1",
                                 "updated_at": d.get("updated_at")})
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
                d["flashcards"] = body.get("flashcards", d.get("flashcards", []))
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
        elif parsed.path == "/guardian_status":
            if not _auth(self.headers):
                _respond(self, 401, {"error": "bad secret"})
                return
            body = _read_body(self)
            with _lock:
                d = _load()
                d["guardian_status"] = body.get("status", {})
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


def _reminder_loop():
    """Background thread: send Telegram reminders even when laptop is off."""
    sent = set()
    last_daily_plan = None
    while True:
        try:
            d = _load()
            now = datetime.now()
            # Smart daily plan: send a full personalized day plan each morning.
            plan_hour = int((d.get("settings") or {}).get("daily_plan_hour", 7))
            today_str = now.date().isoformat()
            if now.hour == plan_hour and last_daily_plan != today_str:
                last_daily_plan = today_str
                # also persist
                with _lock:
                    dd = _load()
                    dd.setdefault("last_daily_plan", None)
                    if dd.get("last_daily_plan") != today_str:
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
            # If an alarm is active, keep pinging every minute.
            if alarm and alarm.get("active"):
                try:
                    last_ping = datetime.fromisoformat(alarm.get("last_ping", alarm["start"]))
                except (ValueError, TypeError):
                    last_ping = now
                if (now - last_ping).total_seconds() >= 60:
                    _send(alarm["chat"], f"⏰ Time to study! Start learning {alarm.get('course', '')}. "
                                         f"Reply 'I have started' or 'I am learning' to stop.")
                    with _lock:
                        dd = _load()
                        if dd.get("study_alarm"):
                            dd["study_alarm"]["last_ping"] = now.isoformat()
                            _save(dd)
            else:
                # Check if any session is starting now (within 1 min) and not acknowledged.
                for s in agenda:
                    # Actual classes never lock the PC and use the class check-in flow below.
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
                        # activate alarm
                        with _lock:
                            dd = _load()
                            dd["study_alarm"] = {
                                "active": True,
                                "chat": _effective_chat_id() or CHAT_ID,
                                "course": s.get("course", ""),
                                "session_key": key,
                                "start": now.isoformat(),
                                "last_ping": (now - timedelta(seconds=61)).isoformat(),
                            }
                            _save(dd)
                        _send(_effective_chat_id() or CHAT_ID,
                              f"⏰ Time to study! Start learning {s.get('course', '')}. "
                              f"Reply 'I have started' or 'I am learning' to stop.")
                        break
            # Study timer check-ins.
            timer = d.get("study_timer")
            if timer and timer.get("chat"):
                try:
                    last = datetime.fromisoformat(timer.get("last_checkin", timer["start"]))
                except (ValueError, TypeError):
                    last = datetime.now()
                if (datetime.now() - last).total_seconds() >= 600:
                    mins = int((datetime.now() - datetime.fromisoformat(timer["start"])).total_seconds() / 60)
                    _send(timer["chat"], f"⏱ Still studying {timer.get('topic', '')}? "
                                         f"({mins} min so far). Reply 'done' when finished.")
                    with _lock:
                        dd = _load()
                        if dd.get("study_timer"):
                            dd["study_timer"]["last_checkin"] = datetime.now().isoformat()
                            _save(dd)
            agenda = d.get("agenda", []) or []
            now = datetime.now()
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
                if key in sent:
                    continue
                # also check persisted sent set
                persisted = set(tuple(x) for x in (d.get("sent_reminders") or []))
                if key in persisted:
                    continue
                sent.add(key)
                with _lock:
                    dd = _load()
                    dd.setdefault("sent_reminders", [])
                    dd["sent_reminders"].append([ident, lead])
                    # keep last 200
                    dd["sent_reminders"] = dd["sent_reminders"][-200:]
                    _save(dd)
                course = s.get("course", "")
                kind = s.get("kind", "study")
                tail = (" Head to class - your PC stays unlocked." if kind == "class"
                        else " Save your work - study time.")
                msg = f"{kind.title()}: {course} starts in about {lead} minute(s) ({st:%H:%M}).{tail}"
                effective = _effective_chat_id()
                if effective:
                    _send(effective, msg)
        except Exception as e:
            print("reminder loop error:", e, flush=True)
        time.sleep(60)


def main():
    port = int(os.environ.get("PORT", "8000"))
    threading.Thread(target=_reminder_loop, daemon=True).start()
    httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"Cloud bot listening on port {port}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
