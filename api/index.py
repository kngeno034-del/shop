import os
import json
import uuid
import html
import requests
from flask import Flask, request, jsonify

FRONTEND_ORIGIN = os.environ.get("FRONTEND_ORIGIN", "*")
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
SETUP_KEY = os.environ.get("SETUP_KEY", "")
REDIS_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "")
REDIS_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
BOTS = json.loads(os.environ.get("TELEGRAM_BOTS", "[]"))
BOTS_BY_NAME = {b["name"]: b for b in BOTS}

PHONES = {
    1: {"model": "iPhone 15", "storage": "128 GB", "condition": "New", "price": 139000, "stock": 4},
    2: {"model": "Galaxy S24", "storage": "256 GB", "condition": "New", "price": 124500, "stock": 1},
    3: {"model": "Pixel 8a", "storage": "128 GB", "condition": "Refurbished", "price": 58900, "stock": 0},
    4: {"model": "Redmi Note 13", "storage": "128 GB", "condition": "New", "price": 22800, "stock": 9},
    5: {"model": "iPhone 12", "storage": "64 GB", "condition": "Used", "price": 42000, "stock": 2},
}

NEXT_ON_APPROVE = {"code1": "code2_entry", "code2": "phone_entry", "phone": "approved"}
BACK_ON_REJECT = {"code1": "code1_entry", "code2": "code2_entry", "phone": "phone_entry"}

app = Flask(__name__)


@app.after_request
def add_cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = FRONTEND_ORIGIN
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp


# ---------- Storage (Upstash Redis, REST) ----------

def redis(*cmd):
    res = requests.post(REDIS_URL, headers={"Authorization": f"Bearer {REDIS_TOKEN}"},
                        json=list(cmd), timeout=10)
    res.raise_for_status()
    return res.json().get("result")


def load(sid):
    raw = redis("GET", f"sess:{sid}")
    return json.loads(raw) if raw else None


def save(sid, s):
    redis("SET", f"sess:{sid}", json.dumps(s), "EX", 3600)  # sessions expire after 1 hour


# ---------- Telegram ----------

def tg(token, method, **payload):
    try:
        return requests.post(f"https://api.telegram.org/bot{token}/{method}",
                             json=payload, timeout=15).json()
    except requests.RequestException as e:
        print("Telegram error:", e)
        return {}


def details_text(d, extra):
    return (
        "<b>New request</b>\n"
        f"Name: {html.escape(d['name'])}\n"
        f"Phone: {html.escape(d['phone'])}\n"
        f"Email: {html.escape(d['email'] or 'Not provided')}\n"
        f"Occupation: {html.escape(d['occupation'])}\n\n"
        f"{extra}"
    )


def notify_admins(sid, step, attempt, text):
    keyboard = {"inline_keyboard": [[
        {"text": "✅ Approve", "callback_data": f"approve|{sid}|{step}|{attempt}"},
        {"text": "❌ Incorrect", "callback_data": f"incorrect|{sid}|{step}|{attempt}"},
    ]]}
    for b in BOTS:
        tg(b["token"], "sendMessage", chat_id=b["admin_chat_id"], text=text,
           parse_mode="HTML", reply_markup=keyboard)


def decide(bot_name, sid, step, attempt, approve):
    # SET NX means only the first tap counts, even if two admins tap at once
    if redis("SET", f"lock:{sid}:{step}:{attempt}", bot_name, "NX", "EX", 86400) != "OK":
        return False
    s = load(sid)
    if not s or s["attempt"] != attempt or s["stage"] != f"{step}_pending":
        return False
    s["rejected"] = not approve
    s["stage"] = NEXT_ON_APPROVE[step] if approve else BACK_ON_REJECT[step]
    save(sid, s)
    return True


def handle_update(bot, upd):
    if "message" in upd:
        msg = upd["message"]
        if msg.get("text", "").startswith("/start"):
            tg(bot["token"], "sendMessage", chat_id=msg["chat"]["id"],
               text=f"Your chat ID is {msg['chat']['id']}. Put this in admin_chat_id.")
        return

    q = upd.get("callback_query")
    if not q:
        return
    if q["from"]["id"] != bot["admin_chat_id"]:
        tg(bot["token"], "answerCallbackQuery", callback_query_id=q["id"],
           text="Not authorised.", show_alert=True)
        return
    try:
        action, sid, step, attempt = q["data"].split("|")
        attempt = int(attempt)
    except ValueError:
        return
    if step not in NEXT_ON_APPROVE or action not in ("approve", "incorrect"):
        return

    approve = action == "approve"
    done = decide(bot["name"], sid, step, attempt, approve)
    tg(bot["token"], "answerCallbackQuery", callback_query_id=q["id"],
       text="Recorded." if done else "Already handled.")
    if done:
        m = q["message"]
        tg(bot["token"], "editMessageReplyMarkup", chat_id=m["chat"]["id"],
           message_id=m["message_id"], reply_markup={"inline_keyboard": []})
        label = "✅ Approved" if approve else "❌ Marked incorrect"
        for b in BOTS:
            tg(b["token"], "sendMessage", chat_id=b["admin_chat_id"],
               text=f"{label}: {step} (ref {sid[:8]}), decided by {bot['name']}")


# ---------- Customer API ----------

@app.post("/api/details")
def create_session():
    d = request.get_json(force=True, silent=True) or {}
    details = {
        "name": (d.get("name") or "").strip(),
        "email": (d.get("email") or "").strip(),
        "phone": (d.get("phone") or "").strip(),
        "occupation": (d.get("occupation") or "").strip(),
    }
    digits = "".join(c for c in details["phone"] if c.isdigit())
    if len(details["name"]) < 2 or len(digits) < 9 or not details["occupation"]:
        return jsonify(error="Please check your details."), 400
    sid = uuid.uuid4().hex
    save(sid, {"stage": "code1_entry", "rejected": False, "attempt": 0,
               "details": details, "phone_id": None})
    return jsonify(session_id=sid)


@app.post("/api/code")
def submit_code():
    d = request.get_json(force=True, silent=True) or {}
    sid, code = d.get("session_id", ""), str(d.get("code", ""))
    try:
        n = int(d.get("stage"))
    except (TypeError, ValueError):
        n = 0
    if n not in (1, 2) or len(code) != 4 or not code.isdigit():
        return jsonify(error="Enter the 4-digit code."), 400
    s = load(sid)
    if not s:
        return jsonify(error="Your session has expired. Please start again."), 404
    if s["stage"] != f"code{n}_entry":
        return jsonify(error="This step isn't open right now."), 409
    s["stage"], s["rejected"], s["attempt"] = f"code{n}_pending", False, s["attempt"] + 1
    save(sid, s)
    notify_admins(sid, f"code{n}", s["attempt"],
                  details_text(s["details"], f"Code {n} entered: <b>{html.escape(code)}</b>"))
    return jsonify(ok=True)


@app.post("/api/phone")
def choose_phone():
    d = request.get_json(force=True, silent=True) or {}
    sid = d.get("session_id", "")
    try:
        pid = int(d.get("phone_id"))
    except (TypeError, ValueError):
        pid = 0
    s = load(sid)
    if not s:
        return jsonify(error="Your session has expired. Please start again."), 404
    if s["stage"] != "phone_entry":
        return jsonify(error="This step isn't open right now."), 409
    phone = PHONES.get(pid)
    if not phone or phone["stock"] == 0:
        return jsonify(error="That phone is not available."), 400
    s["stage"], s["rejected"], s["attempt"], s["phone_id"] = "phone_pending", False, s["attempt"] + 1, pid
    save(sid, s)
    notify_admins(sid, "phone", s["attempt"], details_text(
        s["details"],
        f"Phone chosen: <b>{html.escape(phone['model'])}</b> · {phone['storage']} · "
        f"{phone['condition']} · KSh {phone['price']:,}",
    ))
    return jsonify(ok=True)


@app.get("/api/status/<sid>")
def status(sid):
    s = load(sid)
    if not s:
        return jsonify(error="Session not found"), 404
    return jsonify(stage=s["stage"], rejected=s["rejected"])


# ---------- Telegram webhook (one URL per bot) ----------

@app.post("/api/telegram/<name>")
def telegram_webhook(name):
    bot = BOTS_BY_NAME.get(name)
    if not bot:
        return jsonify(error="unknown bot"), 404
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != bot.get("secret"):
        return jsonify(error="forbidden"), 403
    handle_update(bot, request.get_json(force=True, silent=True) or {})
    return jsonify(ok=True)


# ---------- One-time setup: registers every bot's webhook ----------

@app.get("/api/setup-webhooks")
def setup_webhooks():
    if not SETUP_KEY or request.args.get("key") != SETUP_KEY:
        return jsonify(error="forbidden"), 403
    results = {}
    for b in BOTS:
        results[b["name"]] = tg(
            b["token"], "setWebhook",
            url=f"{PUBLIC_BASE_URL}/api/telegram/{b['name']}",
            secret_token=b["secret"],
            allowed_updates=["message", "callback_query"],
        )
    return jsonify(results)