import asyncio
import base64
import hashlib
import hmac
import html
import io
import json
import logging
import os
import re
import struct
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

from telegram import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import (
    ApplicationBuilder,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

# ============ কনফিগ ============
# টোকেন কখনো কোডে লিখবেন না (GitHub এ গেলে অন্যরা চুরি করতে পারে)।
# Render এর Environment Variables এ BOT_TOKEN নামে বসাতে হবে।
TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not TOKEN:
    sys.exit("❌ BOT_TOKEN সেট করা নেই! Render > Environment এ BOT_TOKEN বসান।")
MONGODB_URI = os.getenv("MONGODB_URI", "").strip()

ADMIN_ID = int(os.getenv("ADMIN_ID") or 8274424703)

USERS_FILE = "users.json"
GMAIL_FILE = "gmail_tasks.json"
ACTIVITY_FILE = "activity_log.json"
USER_STATS_FILE = "user_stats.json"
BLOCKED_FILE = "blocked_users.json"
SETTINGS_FILE = "settings.json"
WITHDRAW_FILE = "withdraw_log.json"
PROFIT_FILE = "profit_ledger.json"   # হাতে যোগ করা আয়/খরচ + অটো বোনাস খরচ

(
    PROOF_SUBMIT,
    WITHDRAW_NUM,
    WITHDRAW_AMT,
    SELL_USD_AMT,
    SELL_USD_PROOF,
    SELL_USD_ACC,
    PRICE_INPUT,
) = range(7)


logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)


# ============ ডাটা সেভ/লোড ============
# MONGODB_URI দেওয়া থাকলে সব ডাটা MongoDB তে থাকে, তাই Render রিস্টার্ট হলেও
# ইউজার, ব্যালেন্স, কাজ, সেটিং কিছুই হারায় না।
# MONGODB_URI না দিলে (যেমন Termux এ) আগের মতো .json ফাইলে সেভ হয়।
_mongo_col = None
_cache = {}
_db_lock = threading.Lock()

if MONGODB_URI:
    from pymongo import MongoClient

    _mongo_col = MongoClient(MONGODB_URI, serverSelectionTimeoutMS=8000)[os.getenv("MONGODB_DB", "").strip() or "gmail_bot"]["kv"]
    _mongo_col.database.client.admin.command("ping")
    print("✅ MongoDB সংযুক্ত হয়েছে")
else:
    print("⚠️ MONGODB_URI নেই: ডাটা শুধু ফাইলে সেভ হবে (Render এ রিস্টার্টে মুছে যাবে)")


def _read_local(filename, default_val):
    if os.path.exists(filename):
        try:
            with open(filename, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default_val
    return default_val


def load_json_file(filename, default_val):
    if _mongo_col is None:
        return _read_local(filename, default_val)
    if filename in _cache:
        return _cache[filename]
    # পড়তে এরর হলে ইচ্ছা করে বট থামিয়ে দিই; নইলে খালি ডাটা দিয়ে আসল ডাটা মুছে যেত।
    doc = _mongo_col.find_one({"_id": filename})
    if doc is not None:
        data = json.loads(doc["json"])
    elif os.path.exists(filename):
        # প্রথমবার: পুরনো .json ফাইলের ডাটা অটো MongoDB তে তুলে দেয়
        data = _read_local(filename, default_val)
        _mongo_col.replace_one(
            {"_id": filename}, {"_id": filename, "json": json.dumps(data, ensure_ascii=False)}, upsert=True
        )
    else:
        data = default_val
    _cache[filename] = data
    return data


def save_json_file(filename, data):
    if _mongo_col is None:
        try:
            with open(filename, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logging.error("Save failed for %s: %s", filename, e)
        return
    try:
        with _db_lock:
            _cache[filename] = data
            _mongo_col.replace_one(
                {"_id": filename},
                {"_id": filename, "json": json.dumps(data, ensure_ascii=False)},
                upsert=True,
            )
    except Exception as e:
        logging.error("MongoDB save failed for %s: %s", filename, e)


# ============ Render এর জন্য ওয়েব সার্ভার + অটো-পিং ============
class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Bot is running")

    do_HEAD = do_GET

    def log_message(self, *args):
        pass


def start_keepalive():
    """Render Web Service এ পোর্ট খোলা লাগে। আর নিজেকে নিজে পিং করে ঘুমিয়ে পড়া ঠেকায়।"""
    port = int(os.getenv("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), _HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    logging.info("Health server port %s এ চালু", port)

    url = os.getenv("RENDER_EXTERNAL_URL", "").strip()
    if url:
        import time

        def _ping():
            while True:
                time.sleep(600)
                try:
                    urllib.request.urlopen(url, timeout=20).read()
                except Exception as e:
                    logging.warning("Self ping failed: %s", e)

        threading.Thread(target=_ping, daemon=True).start()


gmail_tasks = load_json_file(GMAIL_FILE, [])
# কে কখন কোন অ্যাকাউন্ট জমা দিয়েছে (স্থায়ী, নিজে মুছলে তবেই মোছে)। শুধু জিমেইলের রেকর্ড রাখা হয়।
activity_log = [e for e in load_json_file(ACTIVITY_FILE, []) if e.get("k") == "gmail"]
user_data_db = load_json_file(USER_STATS_FILE, {})
withdraw_log = load_json_file(WITHDRAW_FILE, [])   # সব উইথড্র রিকোয়েস্ট (অপেক্ষায়/পেমেন্ট হয়েছে/বাতিল)
blocked_users = set(int(uid) for uid in load_json_file(BLOCKED_FILE, []))
profit_ledger = load_json_file(PROFIT_FILE, [])   # লাভ-ক্ষতির খাতা


def save_blocked_users():
    save_json_file(BLOCKED_FILE, list(blocked_users))


SETTINGS_DEFAULTS = {
    "gmail_price": 14,
    "usd_rate": 115,
    "old_gmail_price": 10,
    "sell_gmail_price": 0,          # একটা জিমেইল আপনি যত টাকায় বিক্রি করেন (লাভ-ক্ষতির হিসাবের জন্য)
    # উইথড্র: সর্বনিম্ন পরিমাণ ও চার্জ (বিকাশ/নগদ/রিচার্জ টাকায়, Binance USDT তে)
    "wd_binance_min": 0.25,
    "wd_binance_fee": 0.05,
    "wd_binance_rate": 115,         # ১ USDT = কত টাকা (Binance উইথড্রের হিসাবের জন্য)
    "wd_recharge_min": 25,
    "wd_recharge_fee": 5,
    "wd_bkash_min": 35,
    "wd_bkash_fee": 5,
    "wd_nagad_min": 35,
    "wd_nagad_fee": 5,
    "new_user_bonus": 0,            # নতুন ইউজার ভাষা বাছাই করলে একবার এই টাকা পায় (০ = বন্ধ)
    "support_username": "mominboss006",
    "support_message": "",
    "referral_extra": "",
    "referral_bonus": 5,
    "referral_gmail_required": 4,   # রেফার করা ইউজার এতগুলো জিমেইল জমা দিলে রেফারকারী বোনাস পায়
    "cut_notify": True,             # False হলে /cut করলে ইউজারকে কোনো মেসেজ যায় না
    "daily_report": True,           # প্রতিদিন রাতে অ্যাডমিনকে নিজে থেকে রিপোর্ট
    "daily_report_time": "23:55",   # বাংলাদেশ সময় (/reporttime দিয়ে বদলানো যায়)
    "daily_report_last": "",        # সর্বশেষ কোন তারিখে রিপোর্ট গেছে (দুবার ঠেকাতে)
    "active_days": 7,               # গত এতদিনে কাজ জমা দিলে ইউজার "সক্রিয়" (অ্যাডমিন প্যানেল থেকে বদলানো যায়)
}
settings = load_json_file(SETTINGS_FILE, {})
for _k, _v in SETTINGS_DEFAULTS.items():
    settings.setdefault(_k, _v)
# বাতিল হওয়া সিস্টেমের পুরনো সেটিং মুছে ফেলা (লক বোনাস, পুরনো উইথড্র লিমিট)
for _k in ("welcome_bonus", "welcome_unlock_gmail", "welcome_unlock_refer", "welcome_unlock_fb",
           "old_user_bonus", "withdraw_min", "withdraw_min_binance"):
    settings.pop(_k, None)


def sget(key):
    """সেটিং পড়ে; ব্যাকআপ থেকে ফেরত আনা পুরনো সেটিংয়ে না থাকলে ডিফল্ট দেয়।"""
    return settings.get(key, SETTINGS_DEFAULTS.get(key))


def save_settings():
    save_json_file(SETTINGS_FILE, settings)


def get_support_message(lang="bn"):
    """অ্যাডমিন /setsupportmsg দিয়ে পুরো বার্তা কাস্টম করলে সেটাই দেখাবে,
    নইলে /setsupportuser দিয়ে বসানো ইউজারনেম দিয়ে স্বয়ংক্রিয়ভাবে বার্তা তৈরি হবে।"""
    custom = settings.get("support_message", "").strip()
    if custom:
        return custom
    return tr(lang, "support", user=settings["support_username"])


def load_registered_users():
    data = load_json_file(USERS_FILE, [])
    return set(int(uid) for uid in data)


def save_user_id(user_id):
    users = load_registered_users()
    if int(user_id) not in users:
        users.add(int(user_id))
        save_json_file(USERS_FILE, list(users))


def get_user_stats(user_id):
    key = str(user_id)
    brand_new = key not in user_data_db
    if brand_new:
        user_data_db[key] = {"joined": datetime.now(timezone(timedelta(hours=6))).strftime("%Y-%m-%d")}
    defaults = {
        "join_bonus_given": not brand_new,   # নতুন ইউজারের ভাষা বাছাই (ও বোনাস) সম্পন্ন কি না
        "total_income": None,        # এ পর্যন্ত মোট আয় (কাজ + বোনাস)
        "wd_pending": 0.0,           # উইথড্র রিকোয়েস্ট করা, কিন্তু এখনও পেমেন্ট হয়নি
        "name": "",
        "username": "",
        "completed": 0,
        "pending": 0,
        "balance": 0.0,
        "ref_count": 0,
        "ref_earnings": 0.0,
        "referred_by": None,
        "has_completed_first_task": False,
        "gmail_submitted": 0,
        "gmail_completed": 0,   # অ্যাডমিন "সম্পূর্ণ" বাটন চাপা জিমেইল সংখ্যা (রেফার বোনাসের হিসাব)
        "gmail_credit": 0,      # সম্পূর্ণ করা কিন্তু এখনও /add দেওয়া হয়নি এমন কাজ — জিমেইল (দ্বিগুণ গণনা ঠেকাতে)
        "ref_bonus_paid": False,
        "lang": "bn",
    }
    is_new_field = "ref_bonus_paid" not in user_data_db[key]
    for k, v in defaults.items():
        if k not in user_data_db[key]:
            user_data_db[key][k] = v
    # পুরনো সিস্টেমে যাদের রেফার বোনাস আগেই দেওয়া হয়ে গেছে, তাদের জন্য দ্বিতীয়বার দেওয়া হবে না
    if is_new_field and user_data_db[key].get("has_completed_first_task"):
        user_data_db[key]["ref_bonus_paid"] = True
    if user_data_db[key].get("total_income") is None:
        # পুরনো ইউজার: আগের আয়ের হিসাব নেই, তাই এখনকার ব্যালেন্স থেকে শুরু
        user_data_db[key]["total_income"] = float(user_data_db[key].get("balance", 0) or 0)
    if "total_withdrawn" not in user_data_db[key]:
        # আগের পেমেন্টের হিসাব: মোট আয় - ব্যালেন্স - পেন্ডিং উইথড্র
        st = user_data_db[key]
        past = float(st["total_income"]) - float(st.get("balance", 0) or 0) - float(st.get("wd_pending", 0) or 0)
        st["total_withdrawn"] = max(0.0, round(past, 2))
    return user_data_db[key]


def save_user_stats():
    save_json_file(USER_STATS_FILE, user_data_db)


def get_lang(user_id):
    return get_user_stats(user_id).get("lang", "bn")


# ============ বাটনের লেখা (নম্বর ছাড়া) ============
# প্রতিটি বাটনের (বাংলা, ইংরেজি) লেখা এক জায়গায় রাখা হয়েছে।
# লেখা বদলাতে চাইলে শুধু এখানে বদলালেই সব জায়গায় ঠিক হয়ে যাবে।
BTN = {
    "tasks": ("📝 কাজ ▸", "📝 Tasks ▸", "📝 المهام ▸", "📝 काम ▸"),
    "balance": ("💵 ব্যালেন্স", "💵 Balance", "💵 الرصيد", "💵 बैलेंस"),
    "withdraw": ("💰 টাকা উত্তোলন", "💰 Withdraw", "💰 سحب الأموال", "💰 पैसे निकालें"),
    "referral": ("🎁 My Referrals", "🎁 My Referrals", "🎁 إحالاتي", "🎁 मेरे रेफरल"),
    "profile": ("👤 আমার প্রোফাইল", "👤 My Profile", "👤 ملفي الشخصي", "👤 मेरी प्रोफाइल"),
    "support": ("👮 এডমিন সাপোর্ট", "👮 Admin Support", "👮 دعم الإدارة", "👮 एडमिन सपोर्ट"),
    "language": (
        "🌐 Language / ভাষা",
        "🌐 Language / ভাষা",
        "🌐 Language / ভাষা",
        "🌐 Language / ভাষা",
    ),
    "gmail": ("📧 জিমেইল কাজ", "📧 Gmail Task", "📧 مهمة Gmail", "📧 Gmail काम"),
    "sell_usd": ("🪙 ডলার বিক্রি করুন", "🪙 Sell Dollar", "🪙 بيع الدولار", "🪙 डॉलर बेचें"),
    "old_gmail": ("📮 পুরাতন জিমেইল বিক্রি", "📮 Sell Old Gmail", "📮 بيع Gmail قديم", "📮 पुराना Gmail बेचें"),
    "cancel": ("❌ বাতিল করুন", "❌ Cancel", "❌ إلغاء", "❌ रद्द करें"),
    "submit": ("📥 জমা দিন", "📥 Submit", "📥 إرسال", "📥 जमा करें"),
    "wd_binance": ("🔶 Binance", "🔶 Binance", "🔶 Binance", "🔶 Binance"),
    "wd_recharge_b": ("📲 মোবাইল রিচার্জ", "📲 Mobile Recharge", "📲 شحن الجوال", "📲 मोबाइल रिचार्ज"),
    "wd_bkash_b": ("🩷 বিকাশ", "🩷 bKash", "🩷 بكاش", "🩷 बिकैश"),
    "wd_nagad_b": ("🧡 নগদ", "🧡 Nagad", "🧡 نقد", "🧡 नगद"),
    "back": ("🔙 ফিরে যান", "🔙 Back", "🔙 رجوع", "🔙 वापस जाएं"),
    "task_back": ("❌ বাতিল", "✖️ Cancel", "✖️ إلغاء", "✖️ रद्द"),
    "cancel_task": ("❌ কাজটি বাতিল করুন", "❌ Cancel Task", "❌ إلغاء المهمة", "❌ काम रद्द करें"),
}

# টেলিগ্রামের রঙিন বাটন: primary = নীল, success = সবুজ, danger = লাল
BLUE, GREEN, RED = "primary", "success", "danger"


def L(key, lang="bn"):
    """বাটনের লেখা ভাষা অনুযায়ী দেয়।"""
    return BTN[key][LANG_INDEX.get(lang, 0)]


def is_btn(text, key):
    return text in BTN[key]


def kb_btn(text, style=None):
    """রঙিন রিপ্লাই-কিবোর্ড বাটন।"""
    if style:
        return KeyboardButton(text, api_kwargs={"style": style})
    return KeyboardButton(text)


def ibtn(text, callback_data=None, style=None, url=None):
    """রঙিন ইনলাইন বাটন।"""
    kwargs = {"api_kwargs": {"style": style}} if style else {}
    return InlineKeyboardButton(text, callback_data=callback_data, url=url, **kwargs)


# ============ ভাষা (বাংলা, English, العربية, हिन्दी) ============
LANGS = ("bn", "en", "ar", "hi")
LANG_INDEX = {"bn": 0, "en": 1, "ar": 2, "hi": 3}

# ডলার সেল: ইউজার এই Binance UID ও USDT (BEP20) অ্যাড্রেসে ডলার পাঠাবে
BINANCE_UID = "1150427115"
USDT_BEP20_ADDRESS = "0xfd771797f51a9850c0210e04d79d679766905337"

# ইউজারকে দেখানো সব বার্তা এখানে। নতুন ভাষা যোগ করতে প্রতিটির সাথে একটা লাইন বাড়ালেই হবে।
TR = {
    "lang_set": {
        "bn": "ভাষা সেট করা হয়েছে।",
        "en": "Language set.",
        "ar": "تم تعيين اللغة.",
        "hi": "भाषा सेट कर दी गई है।",
    },
    "referral": {
        "bn": "🎁 রেফারেল প্রোগ্রাম 🚀\n\nবন্ধুদের ইনভাইট করে ইনকাম করুন!\n\n👥 লিংক:\n{link}\n\n💰 ১ জনকে রেফার করলে পাবেন: {bonus} টাকা\n\n• মোট রেফার: {count} জন\n• মোট আয়: {earn} টাকা",
        "en": "🎁 Referral & Earn Program 🚀\n\nInvite friends & earn!\n\n👥 Link:\n{link}\n\n💰 Per referral: {bonus} Taka\n\n• Referrals: {count}\n• Earnings: {earn} Taka",
        "ar": "🎁 برنامج الإحالة 🚀\n\nادعُ أصدقاءك واكسب!\n\n👥 الرابط:\n{link}\n\n💰 مكافأة كل إحالة: {bonus} تاكا\n\n• إجمالي الإحالات: {count}\n• إجمالي الأرباح: {earn} تاكا",
        "hi": "🎁 रेफरल प्रोग्राम 🚀\n\nदोस्तों को आमंत्रित करें और कमाएँ!\n\n👥 लिंक:\n{link}\n\n💰 एक रेफर पर मिलेगा: {bonus} टका\n\n• कुल रेफर: {count}\n• कुल कमाई: {earn} टका",
    },
    "tasks_cat": {
        "bn": "🛠️ কাজের ক্যাটাগরি:",
        "en": "🛠️ Task Categories:",
        "ar": "🛠️ فئات المهام:",
        "hi": "🛠️ काम की श्रेणियाँ:",
    },
    "main_menu": {
        "bn": "প্রধান মেনু:",
        "en": "Main Menu:",
        "ar": "القائمة الرئيسية:",
        "hi": "मुख्य मेनू:",
    },
    "gmail_label": {
        "bn": "একটি জিমেইল একাউন্টের দাম {price} টাকা 💸",
        "en": "One Gmail account price is {price} Taka 💸",
        "ar": "سعر حساب Gmail واحد {price} تاكا 💸",
        "hi": "एक Gmail अकाउंट की कीमत {price} टका 💸",
    },
    "gmail_info": {
        "bn": "📧 জিমেইল কাজ তথ্য:",
        "en": "📧 Gmail Task Info:",
        "ar": "📧 معلومات مهمة Gmail:",
        "hi": "📧 Gmail काम की जानकारी:",
    },
    "old_label": {
        "bn": "পুরাতন জিমেইলের দাম {price} টাকা 💸",
        "en": "Old Gmail price is {price} Taka 💸",
        "ar": "سعر Gmail القديم {price} تاكا 💸",
        "hi": "पुराने Gmail की कीमत {price} टका 💸",
    },
    "old_info": {
        "bn": "📮 পুরাতন জিমেইল বিক্রি:",
        "en": "📮 Sell Old Gmail:",
        "ar": "📮 بيع Gmail قديم:",
        "hi": "📮 पुराना Gmail बेचें:",
    },
    "old_gmail_contact": {
        "bn": "✅ জিমেইল বিক্রি করতে @{user}\nএই আইডিতে মেসেজ দিয়েন",
        "en": "✅ To sell Gmail, message this ID:\n@{user}",
        "ar": "✅ لبيع Gmail راسل هذا المعرف:\n@{user}",
        "hi": "✅ Gmail बेचने के लिए इस आईडी पर मैसेज करें:\n@{user}",
    },
    "usd_rate": {
        "bn": "১ ডলার = {rate} টাকা 💸",
        "en": "1 Dollar = {rate} Taka 💸",
        "ar": "1 دولار = {rate} تاكا 💸",
        "hi": "1 डॉलर = {rate} टका 💸",
    },
    "usd_service": {
        "bn": "🪙 ডলার বিক্রি সার্ভিস:",
        "en": "🪙 Dollar Sell Service:",
        "ar": "🪙 خدمة بيع الدولار:",
        "hi": "🪙 डॉलर बिक्री सेवा:",
    },
    "usd_start_btn": {
        "bn": "ডলার বিক্রি শুরু 💵",
        "en": "Start Selling Dollar 💵",
        "ar": "ابدأ بيع الدولار 💵",
        "hi": "डॉलर बेचना शुरू करें 💵",
    },
    "usd_ask_amt": {
        "bn": "কত ডলার বিক্রি করবেন লিখুন:",
        "en": "Enter how many dollars you want to sell:",
        "ar": "اكتب كم دولارًا تريد بيعه:",
        "hi": "लिखें कि आप कितने डॉलर बेचेंगे:",
    },
    "usd_bad_num": {
        "bn": "সঠিক সংখ্যায় লিখুন:",
        "en": "Enter a valid number:",
        "ar": "اكتب رقمًا صحيحًا:",
        "hi": "सही संख्या लिखें:",
    },
    "usd_send": {
        "bn": "ডলার পাঠান:\n\n🆔 Binance UID: <code>{uid}</code>\n\n📥 USDT (BEP20) অ্যাড্রেস:\n<code>{addr}</code>\n\n💰 টাকা পাবেন: {amt} BDT",
        "en": "Send dollars to:\n\n🆔 Binance UID: <code>{uid}</code>\n\n📥 USDT (BEP20) Address:\n<code>{addr}</code>\n\n💰 You will get: {amt} BDT",
        "ar": "أرسل الدولارات إلى:\n\n🆔 Binance UID: <code>{uid}</code>\n\n📥 عنوان USDT (BEP20):\n<code>{addr}</code>\n\n💰 ستحصل على: {amt} BDT",
        "hi": "डॉलर यहाँ भेजें:\n\n🆔 Binance UID: <code>{uid}</code>\n\n📥 USDT (BEP20) एड्रेस:\n<code>{addr}</code>\n\n💰 आपको मिलेगा: {amt} BDT",
    },
    "usd_ask_proof": {
        "bn": "পেমেন্টের স্ক্রিনশট দিন:",
        "en": "Send the payment screenshot:",
        "ar": "أرسل لقطة شاشة الدفع:",
        "hi": "पेमेंट का स्क्रीनशॉट भेजें:",
    },
    "usd_need_photo": {
        "bn": "স্ক্রিনশট পাঠান:",
        "en": "Send a screenshot:",
        "ar": "أرسل لقطة شاشة:",
        "hi": "स्क्रीनशॉट भेजें:",
    },
    "usd_ask_acc": {
        "bn": "আপনার বিকাশ/নগদ নাম্বার দিন:",
        "en": "Enter your bKash/Nagad number:",
        "ar": "أدخل رقم بكاش/نقد الخاص بك:",
        "hi": "अपना बिकैश/नगद नंबर दें:",
    },
    "usd_req_ok": {
        "bn": "✅ রিকোয়েস্ট জমা হয়েছে!",
        "en": "✅ Request submitted!",
        "ar": "✅ تم إرسال الطلب!",
        "hi": "✅ अनुरोध जमा हो गया!",
    },
    "wd_bkash": {"bn": "বিকাশ", "en": "bKash", "ar": "بكاش", "hi": "बिकैश"},
    "wd_nagad": {"bn": "নগদ", "en": "Nagad", "ar": "نقد", "hi": "नगद"},
    "wd_recharge": {
        "bn": "মোবাইল রিচার্জ",
        "en": "Mobile Recharge",
        "ar": "شحن الجوال",
        "hi": "मोबाइल रिचार्ज",
    },
    "wd_min_err": {
        "bn": "❌ সর্বনিম্ন {min}৳ হওয়া লাগবে।",
        "en": "❌ Minimum {min} Taka is required.",
        "ar": "❌ الحد الأدنى المطلوب {min} تاكا.",
        "hi": "❌ कम से कम {min} टका होना ज़रूरी है।",
    },
    "wd_ask_number": {
        "bn": "আপনার {method} নাম্বার দিন:",
        "en": "Enter your {method} number:",
        "ar": "أدخل رقم {method} الخاص بك:",
        "hi": "अपना {method} नंबर दें:",
    },
    "wd_ask_binance": {
        "bn": "USDT (BEP-20) অ্যাড্রেস দিন:",
        "en": "Enter your USDT (BEP-20) address:",
        "ar": "أدخل عنوان USDT (BEP-20) الخاص بك:",
        "hi": "अपना USDT (BEP-20) एड्रेस दें:",
    },
    "wd_ask_amt": {
        "bn": "কত টাকা উইথড্র করবেন লিখুন:",
        "en": "Enter how much you want to withdraw:",
        "ar": "اكتب المبلغ الذي تريد سحبه:",
        "hi": "लिखें कि आप कितना निकालना चाहते हैं:",
    },
    "wd_bad_num": {
        "bn": "সঠিক সংখ্যা লিখুন:",
        "en": "Enter a valid number:",
        "ar": "اكتب رقمًا صحيحًا:",
        "hi": "सही संख्या लिखें:",
    },
    "wd_min_again": {
        "bn": "❌ সর্বনিম্ন {min}৳ উইথড্র করতে হবে। আবার লিখুন:",
        "en": "❌ Minimum withdrawal is {min} Taka. Enter again:",
        "ar": "❌ الحد الأدنى للسحب {min} تاكا. اكتب مرة أخرى:",
        "hi": "❌ न्यूनतम निकासी {min} टका है। फिर से लिखें:",
    },
    "wd_no_balance": {
        "bn": "❌ পর্যাপ্ত ব্যালেন্স নেই।",
        "en": "❌ Insufficient balance.",
        "ar": "❌ الرصيد غير كافٍ.",
        "hi": "❌ पर्याप्त बैलेंस नहीं है।",
    },
    "wd_ok": {
        "bn": "✅ {amt} টাকার উইথড্র রিকোয়েস্ট জমা হয়েছে!",
        "en": "✅ Withdrawal request for {amt} Taka submitted!",
        "ar": "✅ تم إرسال طلب سحب {amt} تاكا!",
        "hi": "✅ {amt} टका की निकासी का अनुरोध जमा हो गया!",
    },
    "support": {
        "bn": "সাপোর্ট: @{user}",
        "en": "Support: @{user}",
        "ar": "الدعم: @{user}",
        "hi": "सपोर्ट: @{user}",
    },
    "no_gmail": {
        "bn": "⚠️ জিমেইল কাজ নেই!",
        "en": "⚠️ No Gmail tasks!",
        "ar": "⚠️ لا توجد مهام Gmail!",
        "hi": "⚠️ कोई Gmail काम नहीं है!",
    },
    "gmail_task": {
        "bn": "📌 জিমেইল কাজ:\n\n{task}",
        "en": "📌 Gmail Task:\n\n{task}",
        "ar": "📌 مهمة Gmail:\n\n{task}",
        "hi": "📌 Gmail काम:\n\n{task}",
    },
    "no_active_task": {
        "bn": "⚠️ আপনার কোনো সক্রিয় কাজ নেই। আগে কাজ নিন।",
        "en": "⚠️ You have no active task. Take a task first.",
        "ar": "⚠️ ليس لديك مهمة نشطة. ابدأ مهمة أولًا.",
        "hi": "⚠️ आपका कोई सक्रिय काम नहीं है। पहले काम लें।",
    },
    "ask_screenshot": {
        "bn": "📸 স্ক্রিনশট জমা দিন:",
        "en": "📸 Submit your screenshot:",
        "ar": "📸 أرسل لقطة الشاشة:",
        "hi": "📸 अपना स्क्रीनशॉट जमा करें:",
    },
    "need_photo": {
        "bn": "দয়া করে স্ক্রিনশট (ছবি) পাঠান:",
        "en": "Please send a screenshot (photo):",
        "ar": "من فضلك أرسل لقطة شاشة (صورة):",
        "hi": "कृपया स्क्रीनशॉट (फ़ोटो) भेजें:",
    },
    "shot_ok": {
        "bn": "🎉 জমা সফল হয়েছে!\n\nআপনার জিমেইল ও স্ক্রিনশট পেন্ডিংয়ে আছে। সর্বোচ্চ ১২ থেকে ৭২ ঘণ্টার ভেতরেই পেমেন্ট পেয়ে যাবেন। ধন্যবাদ! ✨",
        "en": "🎉 Submitted successfully!\n\nYour Gmail and screenshot are pending. You will receive payment within 12 to 72 hours at most. Thank you! ✨",
        "ar": "🎉 تم الإرسال بنجاح!\n\nحساب Gmail ولقطة الشاشة قيد الانتظار. ستصلك الدفعة خلال 12 إلى 72 ساعة كحد أقصى. شكرًا! ✨",
        "hi": "🎉 जमा सफल हुआ!\n\nआपका Gmail और स्क्रीनशॉट पेंडिंग में है। अधिकतम 12 से 72 घंटे में पेमेंट मिल जाएगा। धन्यवाद! ✨",
    },
    "cancelled": {
        "bn": "বাতিল করা হয়েছে।",
        "en": "Cancelled.",
        "ar": "تم الإلغاء.",
        "hi": "रद्द कर दिया गया।",
    },
    "ref_joined": {
        "bn": "👥 আপনার লিংকে নতুন একজন ইউজার জয়েন করেছে! ({name})",
        "en": "👥 A new user joined using your link! ({name})",
        "ar": "👥 انضم مستخدم جديد عبر رابطك! ({name})",
        "hi": "👥 आपके लिंक से एक नया यूज़र जुड़ा है! ({name})",
    },
    "ref_bonus": {
        "bn": "🎉 আপনার সফল রেফারেলের জন্য {amt} টাকা বোনাস যোগ হয়েছে! 💸",
        "en": "🎉 {amt} Taka bonus added for your successful referral! 💸",
        "ar": "🎉 تمت إضافة مكافأة {amt} تاكا مقابل إحالتك الناجحة! 💸",
        "hi": "🎉 आपके सफल रेफरल के लिए {amt} टका बोनस जोड़ा गया! 💸",
    },
    "approved": {
        "bn": "🎉 আপনার কাজটি অনুমোদিত হয়েছে এবং অ্যাকাউন্টে {amt} টাকা যোগ করা হয়েছে!",
        "en": "🎉 Your task was approved and {amt} Taka was added to your account!",
        "ar": "🎉 تمت الموافقة على مهمتك وإضافة {amt} تاكا إلى حسابك!",
        "hi": "🎉 आपका काम मंज़ूर हो गया और आपके अकाउंट में {amt} टका जोड़े गए!",
    },
    "gmail_bad": {
        "bn": "❌😔 দুঃখিত! আপনার জিমেইল অ্যাকাউন্টটি নষ্ট হয়ে গেছে (ব্যবহারের অযোগ্য)। 🚫📧\n\n🔄 নতুন করে সঠিকভাবে কাজ করে আবার জমা দিন। 💪✨",
        "en": "❌😔 Sorry! Your Gmail account is dead (not usable). 🚫📧\n\n🔄 Please do the task again correctly and resubmit. 💪✨",
        "ar": "❌😔 عذرًا! حساب Gmail الخاص بك تالف (غير صالح للاستخدام). 🚫📧\n\n🔄 يرجى تنفيذ المهمة مرة أخرى بشكل صحيح وإعادة الإرسال. 💪✨",
        "hi": "❌😔 क्षमा करें! आपका Gmail अकाउंट खराब हो गया है (इस्तेमाल के लायक नहीं)। 🚫📧\n\n🔄 कृपया काम सही तरीके से दोबारा करके फिर से जमा करें। 💪✨",
    },
    "gmail_ok": {
        "bn": "✅🎉 অভিনন্দন! আপনার জিমেইল অ্যাকাউন্টটি সঠিক এবং এডমিনের কাছে পৌঁছে গেছে। 📧👍\n\n👨‍💼 এডমিন চেক করে আপনার ব্যালেন্সে টাকা এড করে দেবে। 💰⏳\n\nধৈর্য ধরে অপেক্ষা করুন। 😊🙏",
        "en": "✅🎉 Congratulations! Your Gmail account is correct and has reached the admin. 📧👍\n\n👨‍💼 The admin will check it and add the money to your balance. 💰⏳\n\nPlease wait patiently. 😊🙏",
        "ar": "✅🎉 تهانينا! حساب Gmail الخاص بك صحيح ووصل إلى المشرف. 📧👍\n\n👨‍💼 سيقوم المشرف بالتحقق وإضافة المبلغ إلى رصيدك. 💰⏳\n\nيرجى الانتظار بصبر. 😊🙏",
        "hi": "✅🎉 बधाई हो! आपका Gmail अकाउंट सही है और एडमिन के पास पहुँच गया है। 📧👍\n\n👨‍💼 एडमिन जाँच करके आपके बैलेंस में पैसे जोड़ देगा। 💰⏳\n\nकृपया धैर्य रखें। 😊🙏",
    },
    "task_approved": {
        "bn": "💎 {x} এপ্রুভ হয়েছে: +{amt} BDT😄",
        "en": "💎 {x} approved: +{amt} BDT😄",
        "ar": "💎 {x} تمت الموافقة: +{amt} BDT😄",
        "hi": "💎 {x} अप्रूव हुआ: +{amt} BDT😄",
    },
    "tasks_busy": {
        "bn": "⏳ এই মুহূর্তে সব কাজ অন্য ইউজাররা করছে। কিছুক্ষণ পর আবার চেষ্টা করুন।",
        "en": "⏳ All tasks are being worked on by other users right now. Please try again shortly.",
        "ar": "⏳ جميع المهام يعمل عليها مستخدمون آخرون حاليًا. حاول مرة أخرى بعد قليل.",
        "hi": "⏳ अभी सभी काम दूसरे यूज़र कर रहे हैं। थोड़ी देर बाद फिर कोशिश करें।",
    },
    "refund": {
        "bn": "💸✅ আপনার {amt} টাকা ফেরত দেওয়া হয়েছে! 🎉 ব্যালেন্সে যোগ হয়ে গেছে, চেক করে নিন। 😊💰",
        "en": "💸✅ Your {amt} Taka has been refunded! 🎉 It has been added to your balance, please check. 😊💰",
        "ar": "💸✅ تمت إعادة {amt} تاكا إليك! 🎉 تمت إضافتها إلى رصيدك، يرجى التحقق. 😊💰",
        "hi": "💸✅ आपके {amt} टका वापस कर दिए गए हैं! 🎉 बैलेंस में जोड़ दिए गए हैं, कृपया चेक करें। 😊💰",
    },
    "cut": {
        "bn": "⚠️ আপনার অ্যাকাউন্ট থেকে {amt} টাকা কেটে নেওয়া হয়েছে।",
        "en": "⚠️ {amt} Taka was deducted from your account.",
        "ar": "⚠️ تم خصم {amt} تاكا من حسابك.",
        "hi": "⚠️ आपके अकाउंट से {amt} टका काटे गए हैं।",
    },
    "late_bad_gmail": {
        "bn": "⚠️😔 দুঃখিত! আপনার আগে সম্পূর্ণ হওয়া জিমেইল অ্যাকাউন্টটি পরে নষ্ট হয়ে গেছে (ব্যবহারের অযোগ্য)। 🚫\n\n📉 সেই কাজটি আপনার হিসাব থেকে বাদ দেওয়া হয়েছে।",
        "en": "⚠️😔 Sorry! The Gmail account you completed earlier has since become dead (not usable). 🚫\n\n📉 That task has been removed from your count.",
        "ar": "⚠️😔 عذرًا! حساب Gmail الذي أكملته سابقًا أصبح تالفًا (غير صالح للاستخدام). 🚫\n\n📉 تمت إزالة تلك المهمة من حسابك.",
        "hi": "⚠️😔 क्षमा करें! आपका पहले पूरा हुआ Gmail अकाउंट बाद में खराब हो गया है (इस्तेमाल के लायक नहीं)। 🚫\n\n📉 वह काम आपके हिसाब से हटा दिया गया है।",
    },
    "late_bad_cut": {
        "bn": "💸 কাটা হয়েছে: {amt} টাকা",
        "en": "💸 Deducted: {amt} Taka",
        "ar": "💸 تم الخصم: {amt} تاكا",
        "hi": "💸 काटे गए: {amt} टका",
    },
    "bad_acc_gmail": {
        "bn": "📧 নষ্ট জিমেইল: {x}",
        "en": "📧 Dead Gmail: {x}",
        "ar": "📧 حساب Gmail التالف: {x}",
        "hi": "📧 खराब Gmail: {x}",
    },
    "balance": {
        "bn": "💵 আপনার ব্যালেন্স\n━━━━━━━━━━━━━━━━━━━━━━\n💵 ব্যালেন্স: {balance} BDT\n💸 পেন্ডিং (উইথড্র): {wd_pending} BDT\n💰 Total Income: {income} BDT\n━━━━━━━━━━━━━━━━━━━━━━\n✅ সম্পন্ন কাজ: {completed} টি\n⏳ রিভিউতে আছে: {pending} টি",
        "en": "💵 Your Balance\n━━━━━━━━━━━━━━━━━━━━━━\n💵 Balance: {balance} BDT\n💸 Pending (Withdraw): {wd_pending} BDT\n💰 Total Income: {income} BDT\n━━━━━━━━━━━━━━━━━━━━━━\n✅ Completed tasks: {completed}\n⏳ Under review: {pending}",
        "ar": "💵 رصيدك\n━━━━━━━━━━━━━━━━━━━━━━\n💵 الرصيد: {balance} BDT\n💸 قيد السحب: {wd_pending} BDT\n💰 إجمالي الدخل: {income} BDT\n━━━━━━━━━━━━━━━━━━━━━━\n✅ المهام المكتملة: {completed}\n⏳ قيد المراجعة: {pending}",
        "hi": "💵 आपका बैलेंस\n━━━━━━━━━━━━━━━━━━━━━━\n💵 बैलेंस: {balance} BDT\n💸 पेंडिंग (निकासी): {wd_pending} BDT\n💰 कुल आय: {income} BDT\n━━━━━━━━━━━━━━━━━━━━━━\n✅ पूरे किए गए काम: {completed}\n⏳ रिव्यू में: {pending}",
    },
    "profile": {
        "bn": "👤 আমার প্রোফাইল ও ইতিহাস\n━━━━━━━━━━━━━━━━━━━━━━\n🆔 আইডি: {uid}\n📅 জয়েন: {joined}\n━━━━━━━━━━━━━━━━━━━━━━\n📋 কাজের হিসাব\n• মোট কাজ: {total} টি\n• ✅ অনুমোদিত: {ok} টি\n• ❌ রিজেক্টেড: {bad} টি\n• ⏳ পেন্ডিং: {pend} টি\n━━━━━━━━━━━━━━━━━━━━━━\n💰 টাকার হিসাব\n• মোট আয়: {income} BDT\n• 💵 বর্তমান ব্যালেন্স: {balance} BDT\n• ✅ উইথড্র পেয়েছেন: {withdrawn} BDT\n• 💸 উইথড্র পেন্ডিং: {wd_pending} BDT\n━━━━━━━━━━━━━━━━━━━━━━\n{history}",
        "en": "👤 My Profile & History\n━━━━━━━━━━━━━━━━━━━━━━\n🆔 ID: {uid}\n📅 Joined: {joined}\n━━━━━━━━━━━━━━━━━━━━━━\n📋 Tasks\n• Total tasks: {total}\n• ✅ Approved: {ok}\n• ❌ Rejected: {bad}\n• ⏳ Pending: {pend}\n━━━━━━━━━━━━━━━━━━━━━━\n💰 Money\n• Total income: {income} BDT\n• 💵 Current balance: {balance} BDT\n• ✅ Withdrawn (paid): {withdrawn} BDT\n• 💸 Withdraw pending: {wd_pending} BDT\n━━━━━━━━━━━━━━━━━━━━━━\n{history}",
        "ar": "👤 ملفي الشخصي وسجلي\n━━━━━━━━━━━━━━━━━━━━━━\n🆔 المعرّف: {uid}\n📅 تاريخ الانضمام: {joined}\n━━━━━━━━━━━━━━━━━━━━━━\n📋 المهام\n• إجمالي المهام: {total}\n• ✅ المقبولة: {ok}\n• ❌ المرفوضة: {bad}\n• ⏳ قيد المراجعة: {pend}\n━━━━━━━━━━━━━━━━━━━━━━\n💰 الأموال\n• إجمالي الدخل: {income} BDT\n• 💵 الرصيد الحالي: {balance} BDT\n• ✅ تم سحبه: {withdrawn} BDT\n• 💸 سحب قيد الانتظار: {wd_pending} BDT\n━━━━━━━━━━━━━━━━━━━━━━\n{history}",
        "hi": "👤 मेरी प्रोफाइल और इतिहास\n━━━━━━━━━━━━━━━━━━━━━━\n🆔 आईडी: {uid}\n📅 जुड़े: {joined}\n━━━━━━━━━━━━━━━━━━━━━━\n📋 काम का हिसाब\n• कुल काम: {total}\n• ✅ मंज़ूर: {ok}\n• ❌ रिजेक्ट: {bad}\n• ⏳ पेंडिंग: {pend}\n━━━━━━━━━━━━━━━━━━━━━━\n💰 पैसे का हिसाब\n• कुल आय: {income} BDT\n• 💵 मौजूदा बैलेंस: {balance} BDT\n• ✅ निकासी मिली: {withdrawn} BDT\n• 💸 निकासी पेंडिंग: {wd_pending} BDT\n━━━━━━━━━━━━━━━━━━━━━━\n{history}",
    },
    "profile_h_tasks": {
        "bn": "🕘 সাম্প্রতিক কাজ (শেষ {n}টি)",
        "en": "🕘 Recent tasks (last {n})",
        "ar": "🕘 آخر المهام (آخر {n})",
        "hi": "🕘 हाल के काम (आखिरी {n})",
    },
    "profile_h_wd": {
        "bn": "💸 সাম্প্রতিক উইথড্র (শেষ {n}টি)",
        "en": "💸 Recent withdrawals (last {n})",
        "ar": "💸 آخر عمليات السحب (آخر {n})",
        "hi": "💸 हाल की निकासी (आखिरी {n})",
    },
    "profile_none": {
        "bn": "এখনো কিছু নেই",
        "en": "Nothing yet",
        "ar": "لا شيء بعد",
        "hi": "अभी कुछ नहीं",
    },
    "profile_legend": {
        "bn": "⏳ পেন্ডিং  ✅ অনুমোদিত/পেমেন্ট হয়েছে  ❌ রিজেক্টেড/বাতিল",
        "en": "⏳ Pending  ✅ Approved/Paid  ❌ Rejected/Cancelled",
        "ar": "⏳ قيد الانتظار  ✅ مقبول/مدفوع  ❌ مرفوض/ملغى",
        "hi": "⏳ पेंडिंग  ✅ मंज़ूर/पेमेंट हुआ  ❌ रिजेक्ट/रद्द",
    },
    "nudge_active": {
        "bn": "🌟 {name}, আপনি আমাদের একজন সক্রিয় সদস্য!\n\nআপনার পরিশ্রমের জন্য ধন্যবাদ 💚\n\nআজও আরও কাজ জমা দিন — যত বেশি কাজ, তত বেশি ইনকাম! প্রতিটি জিমেইলে এখন পাচ্ছেন {price} টাকা 💸\n\n📝 মেনু থেকে \"কাজ\" চেপে এখনই শুরু করুন। আর বন্ধুদের রেফার করে বাড়তি আয় করুন 🎁",
        "en": "🌟 {name}, you're one of our most active members!\n\nThank you for your hard work 💚\n\nSubmit even more tasks today — the more you work, the more you earn! You now get {price} Taka for every Gmail 💸\n\n📝 Tap \"Tasks\" in the menu to start right now, and refer friends for extra income 🎁",
        "ar": "🌟 {name}، أنت من أعضائنا النشطين!\n\nشكراً لجهودك 💚\n\nقدّم المزيد من المهام اليوم — كلما عملت أكثر ربحت أكثر! تحصل الآن على {price} تاكا مقابل كل Gmail 💸\n\n📝 اضغط \"المهام\" من القائمة وابدأ الآن، وادعُ أصدقاءك لتربح أكثر 🎁",
        "hi": "🌟 {name}, आप हमारे सक्रिय सदस्य हैं!\n\nआपकी मेहनत के लिए धन्यवाद 💚\n\nआज और काम जमा करें — जितना ज़्यादा काम, उतनी ज़्यादा कमाई! अब हर Gmail पर {price} टका मिल रहे हैं 💸\n\n📝 मेनू से \"काम\" दबाकर अभी शुरू करें, और दोस्तों को रेफर करके अतिरिक्त कमाएँ 🎁",
    },
    "nudge_inactive": {
        "bn": "👋 {name}, আপনাকে মিস করছি!\n\nআপনার জন্য নতুন কাজ প্রস্তুত আছে 😊\n\n💸 প্রতিটি জিমেইলের জন্য পাবেন {price} টাকা — কাজ করুন, তারপর সহজেই উইথড্র নিন।\n\n📝 মেনু থেকে \"কাজ\" চেপে আজই ফিরে আসুন!",
        "en": "👋 {name}, we miss you!\n\nNew tasks are ready for you 😊\n\n💸 Earn {price} Taka for every Gmail — do the tasks, then withdraw easily.\n\n📝 Tap \"Tasks\" in the menu and come back today!",
        "ar": "👋 {name}، اشتقنا إليك!\n\nهناك مهام جديدة بانتظارك 😊\n\n💸 اربح {price} تاكا عن كل Gmail — أنجز المهام ثم اسحب أرباحك بسهولة.\n\n📝 اضغط \"المهام\" من القائمة وعُد اليوم!",
        "hi": "👋 {name}, हमें आपकी याद आ रही है!\n\nआपके लिए नए काम तैयार हैं 😊\n\n💸 हर Gmail पर {price} टका पाएँ — काम करें, फिर आसानी से निकासी लें।\n\n📝 मेनू से \"काम\" दबाकर आज ही लौट आएँ!",
    },
    "nudge_balance": {
        "bn": "💰 আপনার ব্যালেন্সে এখন {balance} টাকা আছে।",
        "en": "💰 You currently have {balance} Taka in your balance.",
        "ar": "💰 رصيدك الحالي {balance} تاكا.",
        "hi": "💰 आपके बैलेंस में अभी {balance} टका है।",
    },
    "nudge_friend": {"bn": "বন্ধু", "en": "Friend", "ar": "صديقي", "hi": "दोस्त"},
    "wd_title": {
        "bn": "💸 টাকা উত্তোলন",
        "en": "💸 Withdraw",
        "ar": "💸 سحب الأموال",
        "hi": "💸 पैसे निकालें",
    },
    "wd_min_word": {
        "bn": "সর্বনিম্ন",
        "en": "Minimum",
        "ar": "الحد الأدنى",
        "hi": "न्यूनतम",
    },
    "wd_menu_hint": {
        "bn": "👇 নিচের বাটন থেকে মাধ্যম বেছে নিন\n(বন্ধনীর সংখ্যা = চার্জ, উত্তোলনের টাকা থেকে কাটা হবে)",
        "en": "👇 Choose a method from the buttons below\n(number in brackets = fee, deducted from the withdrawn amount)",
        "ar": "👇 اختر الطريقة من الأزرار أدناه\n(الرقم بين القوسين = الرسوم، تُخصم من المبلغ المسحوب)",
        "hi": "👇 नीचे के बटन से तरीका चुनें\n(ब्रैकेट की संख्या = चार्ज, निकासी की रकम से कटेगा)",
    },
    "wd_min_err2": {
        "bn": "❌ এই মাধ্যমে সর্বনিম্ন {min} উত্তোলন করা যায়।\n💵 আপনার ব্যালেন্স: {bal} BDT — পর্যাপ্ত নয়।",
        "en": "❌ Minimum withdrawal for this method is {min}.\n💵 Your balance: {bal} BDT — not enough.",
        "ar": "❌ الحد الأدنى للسحب بهذه الطريقة {min}.\n💵 رصيدك: {bal} BDT — غير كافٍ.",
        "hi": "❌ इस तरीके से न्यूनतम निकासी {min} है।\n💵 आपका बैलेंस: {bal} BDT — पर्याप्त नहीं।",
    },
    "wd_min_again2": {
        "bn": "❌ সর্বনিম্ন {min} উত্তোলন করতে হবে। আবার লিখুন:",
        "en": "❌ Minimum withdrawal is {min}. Enter again:",
        "ar": "❌ الحد الأدنى للسحب {min}. اكتب مرة أخرى:",
        "hi": "❌ न्यूनतम निकासी {min} है। फिर से लिखें:",
    },
    "wd_ok2": {
        "bn": "✅ উইথড্র রিকোয়েস্ট জমা হয়েছে!\n\n💸 পরিমাণ: {amt} BDT\n➖ চার্জ: {fee}\n✅ আপনি পাবেন: {net}\n\n⏳ রিভিউয়ের পর পেমেন্ট করা হবে।",
        "en": "✅ Withdrawal request submitted!\n\n💸 Amount: {amt} BDT\n➖ Fee: {fee}\n✅ You will receive: {net}\n\n⏳ Payment will be sent after review.",
        "ar": "✅ تم إرسال طلب السحب!\n\n💸 المبلغ: {amt} BDT\n➖ الرسوم: {fee}\n✅ ستستلم: {net}\n\n⏳ سيتم الدفع بعد المراجعة.",
        "hi": "✅ निकासी का अनुरोध जमा हो गया!\n\n💸 रकम: {amt} BDT\n➖ चार्ज: {fee}\n✅ आपको मिलेगा: {net}\n\n⏳ रिव्यू के बाद पेमेंट किया जाएगा।",
    },
    "wd_paid": {
        "bn": "✅ আপনার {amt} BDT উইথড্র পেমেন্ট সম্পন্ন হয়েছে! 🎉",
        "en": "✅ Your {amt} BDT withdrawal has been paid! 🎉",
        "ar": "✅ تم دفع سحبك بقيمة {amt} BDT! 🎉",
        "hi": "✅ आपकी {amt} BDT की निकासी का पेमेंट हो गया है! 🎉",
    },
    "wd_rejected": {
        "bn": "❌ আপনার {amt} BDT উইথড্র রিকোয়েস্ট বাতিল হয়েছে। টাকা আপনার ব্যালেন্সে ফেরত দেওয়া হয়েছে। 💵",
        "en": "❌ Your {amt} BDT withdrawal request was cancelled. The amount has been returned to your balance. 💵",
        "ar": "❌ تم إلغاء طلب سحبك بقيمة {amt} BDT. أُعيد المبلغ إلى رصيدك. 💵",
        "hi": "❌ आपकी {amt} BDT की निकासी का अनुरोध रद्द हो गया। रकम आपके बैलेंस में वापस कर दी गई है। 💵",
    },
    "new_user_bonus": {
        "bn": "🎉 জয়েনিং বোনাস: +{amt} BDT যুক্ত হয়েছে!",
        "en": "🎉 New user bonus: +{amt} BDT added!",
        "ar": "🎉 مكافأة الانضمام: +{amt} BDT تمت إضافتها!",
        "hi": "🎉 जॉइनिंग बोनस: +{amt} BDT जुड़ गया!",
    },
    "share_btn": {
        "bn": "📤 শেয়ার করুন",
        "en": "📤 Share",
        "ar": "📤 مشاركة",
        "hi": "📤 शेयर करें",
    },
    "share_text": {
        "bn": "🎁 এই বটে কাজ করে ঘরে বসে ইনকাম করুন! আমার লিংক দিয়ে জয়েন করুন 👇",
        "en": "🎁 Earn money from home with this bot! Join using my link 👇",
        "ar": "🎁 اربح المال من المنزل مع هذا البوت! انضم عبر رابطي 👇",
        "hi": "🎁 इस बॉट से घर बैठे कमाएँ! मेरे लिंक से जुड़ें 👇",
    },
    "rejected_gmail": {
        "bn": "❌ আপনার জিমেইল কাজটি বাতিল করা হয়েছে।",
        "en": "❌ Your Gmail task was rejected.",
        "ar": "❌ تم رفض مهمة Gmail الخاصة بك.",
        "hi": "❌ आपका Gmail काम रद्द कर दिया गया है।",
    },
    "blocked": {
        "bn": "🚫 আপনাকে এই বট ব্যবহার থেকে ব্লক করা হয়েছে।",
        "en": "🚫 You have been blocked from using this bot.",
        "ar": "🚫 تم حظرك من استخدام هذا البوت.",
        "hi": "🚫 आपको इस बॉट का उपयोग करने से ब्लॉक कर दिया गया है।",
    },
    "unblocked": {
        "bn": "✅ আপনাকে আনব্লক করা হয়েছে, আপনি আবার বট ব্যবহার করতে পারবেন।",
        "en": "✅ You have been unblocked. You can use the bot again.",
        "ar": "✅ تم رفع الحظر عنك. يمكنك استخدام البوت مرة أخرى.",
        "hi": "✅ आपको अनब्लॉक कर दिया गया है। आप फिर से बॉट इस्तेमाल कर सकते हैं।",
    },
    "online": {
        "bn": "🔔 বট অনলাইনে আছে! কাজ শুরু করুন।",
        "en": "🔔 The bot is online! Start working.",
        "ar": "🔔 البوت متصل الآن! ابدأ العمل.",
        "hi": "🔔 बॉट ऑनलाइन है! काम शुरू करें।",
    },
    "notice": {
        "bn": "📢 নোটিশ:\n\n{text}",
        "en": "📢 Notice:\n\n{text}",
        "ar": "📢 إشعار:\n\n{text}",
        "hi": "📢 सूचना:\n\n{text}",
    },
    "admin_msg": {
        "bn": "📩 এডমিনের মেসেজ:\n\n{text}",
        "en": "📩 Message from admin:\n\n{text}",
        "ar": "📩 رسالة من الإدارة:\n\n{text}",
        "hi": "📩 एडमिन का संदेश:\n\n{text}",
    },
    "ai_msg": {
        "bn": "Ai মেসেজ ⚡\n\n{text}",
        "en": "Ai Message ⚡\n\n{text}",
        "ar": "رسالة Ai ⚡\n\n{text}",
        "hi": "Ai संदेश ⚡\n\n{text}",
    },
    "choose_lang": {
        "bn": "ভাষা নির্বাচন করুন / Select language:",
        "en": "ভাষা নির্বাচন করুন / Select language:",
        "ar": "ভাষা নির্বাচন করুন / Select language:",
        "hi": "ভাষা নির্বাচন করুন / Select language:",
    },
}


def tr(lang, key, **kw):
    """ইউজারের ভাষা অনুযায়ী বার্তা দেয়; ভাষা না থাকলে বাংলা।"""
    entry = TR[key]
    text = entry.get(lang) or entry["bn"]
    return text.format(**kw) if kw else text


def lang_keyboard():
    return InlineKeyboardMarkup(
        [
            [ibtn("🇧🇩 বাংলা", "lang_bn", BLUE), ibtn("🇬🇧 English", "lang_en", GREEN)],
            [ibtn("🇸🇦 العربية", "lang_ar", GREEN), ibtn("🇮🇳 हिन्दी", "lang_hi", BLUE)],
        ]
    )


# ============ কিবোর্ড ============
def get_main_keyboard(lang="bn"):
    rows = [
        [kb_btn(L("tasks", lang), BLUE), kb_btn(L("balance", lang), GREEN)],
        [kb_btn(L("withdraw", lang), GREEN), kb_btn(L("referral", lang), BLUE)],
        [kb_btn(L("profile", lang), GREEN), kb_btn(L("support", lang), BLUE)],
        [kb_btn(L("language", lang), BLUE)],
    ]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def get_task_sub_keyboard(lang="bn"):
    rows = [
        [kb_btn(L("gmail", lang), BLUE), kb_btn(L("sell_usd", lang), GREEN)],
        [kb_btn(L("old_gmail", lang), GREEN)],
        [kb_btn(L("cancel", lang), RED)],
    ]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def get_task_keyboard(lang="bn"):
    rows = [[kb_btn(L("submit", lang), GREEN), kb_btn(L("cancel_task", lang), RED)]]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


WD_CODES = ("binance", "recharge", "bkash", "nagad")
WD_BTN_KEY = {"binance": "wd_binance", "recharge": "wd_recharge_b", "bkash": "wd_bkash_b", "nagad": "wd_nagad_b"}
WD_TR_NAME = {"recharge": "wd_recharge", "bkash": "wd_bkash", "nagad": "wd_nagad"}
WD_ADMIN_NAME = {"binance": "Binance", "recharge": "মোবাইল রিচার্জ", "bkash": "বিকাশ", "nagad": "নগদ"}


# বাটনের লেখা: "আইকন নাম -> সর্বনিম্ন: ২৫৳(-৫)"
WD_ICON = {"binance": "🔶", "recharge": "📲", "bkash": "🩷", "nagad": "🧡"}


def wd_label(code, lang="bn"):
    if code == "binance":
        return "USDT (BEP-20)"
    return TR[WD_TR_NAME[code]][lang]


def wd_button_text(code, lang="bn", with_icon=True):
    mn = format(float(sget(f"wd_{code}_min")), "g")
    fee = format(float(sget(f"wd_{code}_fee")), "g")
    if code == "binance":
        value = f"{mn}(-{fee})"
    else:
        value = f"{mn}৳(-{fee})"
        if lang == "bn":
            value = value.translate(str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯"))
    text = f"{wd_label(code, lang)} -> {TR['wd_min_word'][lang]}: {value}"
    return f"{WD_ICON[code]} {text}" if with_icon else text


def _wd_pattern(code):
    """দাম বদলালেও, আইকন থাকুক বা না থাকুক, বাটন চেনার রেজেক্স। পুরনো ছোট বাটনও চেনে।"""
    icon = re.escape(WD_ICON[code])
    labels = "|".join(re.escape(wd_label(code, lg)) for lg in LANGS)
    old = "|".join(re.escape(t) for t in BTN[WD_BTN_KEY[code]])
    return rf"(?:(?:{icon} )?(?:{labels}) -> [^\n]+|{old})"


WD_BTN_PATTERNS = {code: re.compile(f"^{_wd_pattern(code)}$") for code in WD_CODES}
WD_BTN_REGEX = "^(?:" + "|".join(_wd_pattern(code) for code in WD_CODES) + ")$"


def get_withdraw_keyboard(lang="bn", use_custom_icons=True):
    """টাকা উত্তোলনের মাধ্যম: সব বাটন নীল, শুধু "ফিরে যান" লাল।
    /wdicon দিয়ে লোগো (কাস্টম ইমোজি) বসানো থাকলে সাধারণ ইমোজির বদলে লোগো দেখাবে।"""
    icons = settings.get("wd_icons", {}) if use_custom_icons else {}
    rows = []
    for code in WD_CODES:
        extra = {"style": BLUE}
        if icons.get(code):
            extra["icon_custom_emoji_id"] = icons[code]
        text = wd_button_text(code, lang, with_icon=not icons.get(code))
        rows.append([KeyboardButton(text, api_kwargs=extra)])
    rows.append([kb_btn(L("back", lang), RED)])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


async def send_wd_keyboard(message, text, lang):
    """লোগো টেলিগ্রাম গ্রহণ না করলে সাধারণ ইমোজি দিয়ে পাঠায়, যাতে মেনু বন্ধ না হয়।"""
    try:
        await message.reply_text(text, reply_markup=get_withdraw_keyboard(lang))
    except BadRequest as e:
        logging.warning("Withdraw button icons rejected: %s", e)
        await message.reply_text(text, reply_markup=get_withdraw_keyboard(lang, use_custom_icons=False))


# "নতুন জিমেইল (১৫.০০৳)" ধরনের বাটন; দাম সেটিং থেকে আসে
NEW_TASK_LABEL = {
    "gmail": {"bn": "নতুন জিমেইল", "en": "New Gmail", "ar": "Gmail جديد", "hi": "नया Gmail"},
}


def new_task_text(kind, lang="bn"):
    price = f"{float(sget(kind + '_price')):.2f}"
    if lang == "bn":
        price = price.translate(str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯"))
    return f"{NEW_TASK_LABEL[kind][lang]} ({price}৳)"


def _new_task_pattern(kind):
    labels = "|".join(re.escape(t) for t in NEW_TASK_LABEL[kind].values())
    return rf"(?:{labels}) \([0-9০-৯.]+৳\)"


NEW_TASK_PATTERNS = {k: re.compile(f"^{_new_task_pattern(k)}$") for k in NEW_TASK_LABEL}
NEW_TASK_REGEX = "^(?:" + "|".join(_new_task_pattern(k) for k in NEW_TASK_LABEL) + ")$"


def get_new_task_keyboard(kind, lang="bn"):
    rows = [
        [kb_btn(new_task_text(kind, lang), GREEN)],
        [kb_btn(L("task_back", lang), RED)],
    ]
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def _collect_menu_texts():
    texts = set()
    for lang in LANGS:
        for kb in (
            get_main_keyboard(lang),
            get_task_sub_keyboard(lang),
            get_task_keyboard(lang),
        ):
            for row in kb.keyboard:
                for btn in row:
                    texts.add(btn.text if hasattr(btn, "text") else str(btn))
    texts.update(BTN["back"])
    texts.update(BTN["task_back"])
    return texts


MENU_TEXTS = _collect_menu_texts()
MENU_REGEX = "^(" + "|".join(re.escape(t) for t in MENU_TEXTS) + ")$"
MENU_FILTER = filters.Regex(MENU_REGEX) | filters.Regex(WD_BTN_REGEX) | filters.Regex(NEW_TASK_REGEX)
SUBMIT_TEXTS = BTN["submit"]
TEXT_INPUT = filters.TEXT & ~filters.COMMAND & ~MENU_FILTER


# ============ হেল্পার ============
def esc(value):
    return html.escape(str(value))


# ---- কাজ বরাদ্দ: একই কাজ একসাথে একাধিক ইউজারকে দেওয়া হবে না ----
# জিমেইলের কাজ ইউজার নিলে সেই ইউজারের নামে "বরাদ্দ" থাকে, জমা বা বাতিল না হওয়া পর্যন্ত
# অন্য কেউ সেটা পায় না। কেউ কাজ নিয়ে ফেলে রাখলে নির্দিষ্ট সময় পর কাজটি আবার সবার জন্য খুলে যায়।
TASK_CLAIM_SECONDS = int(os.getenv("TASK_CLAIM_SECONDS") or 1800)
_task_claims = {"gmail": {}}   # কাজের লেখা -> (ইউজার আইডি, সময়)


def claim_task(kind, tasks, uid):
    """uid ইউজারের জন্য একটা কাজ বেছে দেয়: তার আগের বরাদ্দ কাজ থাকলে সেটাই, নইলে অন্য কারও বরাদ্দ নয় এমন প্রথমটা।
    সব কাজ ব্যস্ত বা লিস্ট ফাঁকা হলে None।"""
    claims = _task_claims[kind]
    now = time.time()
    for text in [t for t, (_u, ts) in claims.items() if t not in tasks or now - ts > TASK_CLAIM_SECONDS]:
        claims.pop(text, None)
    for text, (u, _ts) in claims.items():
        if u == uid:
            claims[text] = (uid, now)
            return text
    for text in tasks:
        if text not in claims:
            claims[text] = (uid, now)
            return text
    return None


def release_task_claim(kind, text):
    _task_claims.get(kind, {}).pop(text, None)


def rotate_current_task(context):
    """ইউজার কাজ বাতিল করলে সেই কাজ লিস্টের শেষে চলে যায়, তাই পরেরবার অন্য কাজ আসে।"""
    text = context.user_data.get("current_task_text")
    kind = context.user_data.get("current_task_type")
    release_task_claim(kind, text)
    if kind == "gmail" and text in gmail_tasks:
        gmail_tasks.remove(text)
        gmail_tasks.append(text)
        save_json_file(GMAIL_FILE, gmail_tasks)


def clear_task_state(context):
    for k in (
        "current_task_text",
        "last_task_msg_id",
        "current_assigned_task_idx",
        "current_task_type",
    ):
        context.user_data.pop(k, None)


async def notify_admin(context, text, photo=None, reply_markup=None):
    try:
        if photo:
            return await context.bot.send_photo(
                chat_id=ADMIN_ID, photo=photo, caption=text[:1000], parse_mode="HTML",
                reply_markup=reply_markup,
            )
        return await context.bot.send_message(
            chat_id=ADMIN_ID, text=text, parse_mode="HTML", reply_markup=reply_markup
        )
    except Exception as e:
        logging.error("Admin notify failed: %s", e)
        return None


async def safe_send(context, chat_id, text, **kwargs):
    try:
        await context.bot.send_message(chat_id=chat_id, text=text, **kwargs)
        return True
    except Exception:
        return False


# ============ ব্যাকআপ / রিস্টোর ============
# এক ফাইলে সব ইউজারের ডাটা (ব্যালেন্স সহ)। আসল স্থায়ী ডাটা থাকে MongoDB তে,
# এই ফাইল হলো তার ডাউনলোডযোগ্য কপি।
BACKUP_FILES = [
    USERS_FILE,
    USER_STATS_FILE,
    BLOCKED_FILE,
    SETTINGS_FILE,
    GMAIL_FILE,
    ACTIVITY_FILE,
    PROFIT_FILE,
]


def build_backup_dict():
    return {
        "users.json": list(load_registered_users()),
        "user_stats.json": user_data_db,
        "blocked_users.json": list(blocked_users),
        "settings.json": settings,
        "gmail_tasks.json": gmail_tasks,
        "activity_log.json": activity_log,
        "withdraw_log.json": withdraw_log,
        "profit_ledger.json": profit_ledger,
    }


def build_backup_bytes():
    data = build_backup_dict()
    data["_created"] = datetime.now().isoformat(timespec="seconds")
    return json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")


def apply_backup(data):
    """ব্যাকআপের ডাটা বটের মেমরি ও স্টোরেজে বসায়।"""
    user_data_db.clear()
    user_data_db.update(data.get("user_stats.json", {}))
    save_user_stats()

    blocked_users.clear()
    blocked_users.update(int(x) for x in data.get("blocked_users.json", []))
    save_blocked_users()

    settings.update(data.get("settings.json", {}))
    save_settings()

    for name, lst, fname in (
        ("gmail_tasks.json", gmail_tasks, GMAIL_FILE),
    ):
        lst[:] = data.get(name, [])
        save_json_file(fname, lst)

    if "activity_log.json" in data:  # পুরনো ব্যাকআপে এটা নেই; তখন আছে যা সেটাই থাকবে
        activity_log[:] = [e for e in data["activity_log.json"] if e.get("k") == "gmail"]
        save_json_file(ACTIVITY_FILE, activity_log)

    if "withdraw_log.json" in data:
        withdraw_log[:] = data["withdraw_log.json"]
        save_json_file(WITHDRAW_FILE, withdraw_log)

    if "profit_ledger.json" in data:
        profit_ledger[:] = data["profit_ledger.json"]
        save_json_file(PROFIT_FILE, profit_ledger)

    save_json_file(USERS_FILE, [int(x) for x in data.get("users.json", [])])


def backup_filename():
    return "bot_backup_" + datetime.now().strftime("%Y%m%d_%H%M") + ".json"


async def backup_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/backup : সব ইউজারের ডাটা এক ফাইলে অ্যাডমিনকে পাঠায়।"""
    if update.effective_user.id != ADMIN_ID:
        return
    raw = build_backup_bytes()
    await update.message.reply_document(
        document=io.BytesIO(raw),
        filename=backup_filename(),
        caption=(
            f"💾 ব্যাকআপ ফাইল\n👥 ইউজার: {len(user_data_db)} জন\n"
            "ফিরিয়ে আনতে: এই ফাইলটা বটে পাঠিয়ে ক্যাপশনে /restore লিখুন।"
        ),
    )


async def restore_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ব্যাকআপ ফাইল পাঠিয়ে ক্যাপশনে /restore লিখলে সব ডাটা ফিরে আসে।"""
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        tg_file = await update.message.document.get_file()
        raw = bytes(await tg_file.download_as_bytearray())
        data = json.loads(raw.decode("utf-8"))
        assert isinstance(data, dict) and "user_stats.json" in data
    except Exception:
        await update.message.reply_text("⚠️ ফাইলটা ঠিক নেই। /backup থেকে পাওয়া ফাইলই পাঠান।")
        return

    apply_backup(data)
    await update.message.reply_text(
        f"✅ রিস্টোর সম্পন্ন!\n👥 ইউজার: {len(user_data_db)} জন\n"
        f"🕒 ব্যাকআপের সময়: {data.get('_created', 'অজানা')}"
    )


_last_backup = {"hash": None, "msg_id": None}


def _data_hash():
    return json.dumps(build_backup_dict(), sort_keys=True, ensure_ascii=False)


async def push_backup(application, force=False):
    """ডাটা বদলালে ব্যাকআপ ফাইল অ্যাডমিনের চ্যাটে পাঠিয়ে পিন করে রাখে।
    রিস্টার্টের পর বট এই পিন করা ফাইল থেকে নিজেই সব ডাটা ফিরিয়ে আনে।"""
    if not user_data_db and not force:
        return  # ফাঁকা ডাটা দিয়ে ভালো ব্যাকআপ ওভাররাইট হতে দেব না
    current = _data_hash()
    if not force and current == _last_backup["hash"]:
        return
    bot = application.bot
    sent = await bot.send_document(
        chat_id=ADMIN_ID,
        document=io.BytesIO(build_backup_bytes()),
        filename=backup_filename(),
        caption=f"💾 অটো ব্যাকআপ | 👥 {len(user_data_db)} জন",
        disable_notification=True,
    )
    try:
        await bot.pin_chat_message(ADMIN_ID, sent.message_id, disable_notification=True)
    except Exception as e:
        logging.warning("Pin failed: %s", e)
    old = _last_backup["msg_id"]
    if old:
        try:
            await bot.delete_message(ADMIN_ID, old)
        except Exception:
            pass
    _last_backup["hash"] = current
    _last_backup["msg_id"] = sent.message_id


async def auto_restore_from_pin(application):
    """বট ফাঁকা ডাটা নিয়ে শুরু হলে (যেমন Render রিস্টার্টের পর) পিন করা ব্যাকআপ থেকে ফেরত আনে।"""
    if _mongo_col is not None or user_data_db:
        return
    try:
        chat = await application.bot.get_chat(ADMIN_ID)
        pinned = chat.pinned_message
        if not pinned or not pinned.document or not pinned.document.file_name.startswith("bot_backup_"):
            return
        tg_file = await application.bot.get_file(pinned.document.file_id)
        data = json.loads(bytes(await tg_file.download_as_bytearray()).decode("utf-8"))
        assert "user_stats.json" in data
        apply_backup(data)
        _last_backup["msg_id"] = pinned.message_id
        _last_backup["hash"] = _data_hash()
        await application.bot.send_message(
            ADMIN_ID,
            f"✅ বট রিস্টার্ট হয়েছিল। ব্যাকআপ থেকে অটো ডাটা ফিরে এসেছে!\n"
            f"👥 ইউজার: {len(user_data_db)} জন\n🕒 ব্যাকআপের সময়: {data.get('_created', 'অজানা')}",
        )
    except Exception as e:
        logging.warning("Auto restore failed: %s", e)


async def auto_backup_loop(application):
    """ডাটা বদলালে প্রতি ৩ মিনিটে ব্যাকআপ পাঠায়; কিছু না বদলালে কিছু পাঠায় না।"""
    await auto_restore_from_pin(application)
    while True:
        try:
            await push_backup(application)
        except Exception as e:
            logging.warning("Auto backup failed: %s", e)
        await asyncio.sleep(180)


# ============ /start ============
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    stats = get_user_stats(user.id)
    is_new = not stats.get("join_bonus_given")  # ভাষা বাছাই করেনি = নতুন ইউজার
    save_user_id(user.id)
    stats["name"] = user.full_name or user.first_name or ""
    stats["username"] = user.username or ""

    if context.args and not stats["referred_by"]:
        try:
            ref_id = int(context.args[0])
            if ref_id != user.id and str(ref_id) in user_data_db:
                ref_stats = get_user_stats(ref_id)
                stats["referred_by"] = ref_id
                ref_stats["ref_count"] += 1
                save_user_stats()
                await safe_send(
                    context,
                    ref_id,
                    tr(get_lang(ref_id), "ref_joined", name=user.first_name),
                )
        except Exception:
            pass

    welcome_text = (
        f"🎉 স্বাগতম, {user.first_name}!\n"
        "💰 জিমেইলের কাজ করে ঘরে বসে ইনকাম করুন। 📲\n"
        "🌍 Welcome / مرحبًا / स्वागत है 🙏"
    )
    if not is_new:
        # পুরনো ইউজার: শুধু ওয়েলকাম, ভাষা বাছাই নয়
        await update.message.reply_text(
            welcome_text, reply_markup=get_main_keyboard(stats.get("lang", "bn"))
        )
        return
    await update.message.reply_text(welcome_text)
    await update.message.reply_text(
        "ভাষা নির্বাচন করুন / Select your language\n"
        "اختر لغتك / अपनी भाषा चुनें",
        reply_markup=lang_keyboard(),
    )


# ============ দৈনিক রিপোর্ট: কে কয়টি অ্যাকাউন্ট জমা দিয়েছে ============
BD_TZ = timezone(timedelta(hours=6))   # বাংলাদেশ সময়; রাত ১২টায় নতুন দিন শুরু
KIND_ICON = {"gmail": "📧"}
KIND_NAME = {"gmail": "জিমেইল"}
STATUS_ICON = {"pending": "⏳", "ok": "✅", "bad": "❌", "late": "⚠️"}


def bd_now():
    return datetime.now(BD_TZ)


def log_submission(user, kind, ident, dup=False):
    """ইউজার একটি অ্যাকাউন্ট জমা দিলে রেকর্ডে তোলে। dup=True হলে ডুপ্লিকেট সন্দেহের চিহ্ন বসে।"""
    n = bd_now()
    activity_log.append({
        "t": n.isoformat(timespec="seconds"),
        "d": n.strftime("%Y-%m-%d"),
        "u": user.id,
        "n": getattr(user, "full_name", None) or getattr(user, "first_name", None) or "",
        "un": getattr(user, "username", None) or "",
        "k": kind,
        "i": ident or "",
        "s": "pending",
        **({"x": 1} if dup else {}),
    })
    save_json_file(ACTIVITY_FILE, activity_log)
    # অ্যাডমিন লগ থেকে এন্ট্রি মুছলেও সক্রিয়তার হিসাব ঠিক থাকতে ইউজারের নিজের রেকর্ডে তারিখ রাখি
    get_user_stats(user.id)["last_work"] = n.strftime("%Y-%m-%d")
    save_user_stats()


def update_log_status(uid, kind, ident, status):
    """এডমিন সম্পূর্ণ/রিজেক্ট/পরে-নষ্ট করলে রেকর্ডের চিহ্ন বদলায়।"""
    want = ("ok",) if status == "late" else ("pending",)
    for e in reversed(activity_log):
        if e["u"] == uid and e["k"] == kind and e["s"] in want and (not ident or not e["i"] or e["i"] == ident):
            e["s"] = status
            if status in ("ok", "bad"):
                e["rd"] = bd_now().strftime("%Y-%m-%d")   # কোন দিন নিষ্পত্তি হয়েছে (ডেইলি রিপোর্টের জন্য)
            if status == "ok":
                e["pr"] = float(sget(TASK_PRICE_KEY.get(kind, "gmail_price")))
                e["sp"] = float(sget(SELL_PRICE_KEY.get(kind, "sell_gmail_price")) or 0)   # বিক্রির দাম (আয়)
            if status == "late":
                e["ld"] = bd_now().strftime("%Y-%m-%d")   # কোন দিন নষ্ট ধরা হলো (লাভ-ক্ষতির হিসাবের জন্য)
            save_json_file(ACTIVITY_FILE, activity_log)
            return


def parse_report_date(text):
    text = (text or "").strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d-%m", "%d/%m"):
        try:
            d = datetime.strptime(text, fmt)
            if "%Y" not in fmt:
                d = d.replace(year=bd_now().year)
            return d.date()
        except ValueError:
            continue
    return None


def report_range(spec):
    """spec: today | yest | 7 | all | YYYY-MM-DD  →  (শুরুর তারিখ, শেষ তারিখ, শিরোনাম)"""
    today = bd_now().date()
    if spec == "today":
        return today, today, f"আজ ({today:%d-%m-%Y})"
    if spec == "yest":
        y = today - timedelta(days=1)
        return y, y, f"গতকাল ({y:%d-%m-%Y})"
    if spec == "7":
        a = today - timedelta(days=6)
        return a, today, f"শেষ ৭ দিন ({a:%d-%m} থেকে {today:%d-%m-%Y})"
    if spec == "all":
        return datetime(2000, 1, 1).date(), today, "সব সময়"
    d = parse_report_date(spec)
    if d is None:
        return None
    return d, d, f"{d:%d-%m-%Y}"


def report_entries(a, b):
    sa, sb = a.strftime("%Y-%m-%d"), b.strftime("%Y-%m-%d")
    return [e for e in activity_log if sa <= e["d"] <= sb]


def _user_title(e):
    t = esc(e["n"] or "অজানা")
    if e.get("un"):
        t += f" (@{esc(e['un'])})"
    return t


def report_summary_text(spec):
    r = report_range(spec)
    if r is None:
        return None
    a, b, label = r
    entries = report_entries(a, b)
    users = {}
    for e in entries:
        u = users.setdefault(e["u"], {"e": e, "gmail": 0})
        u[e["k"]] += 1
        u["e"] = e
    tot = {k: sum(1 for e in entries if e["k"] == k) for k in KIND_ICON}
    out = (
        f"📊 <b>রিপোর্ট: {label}</b>\n━━━━━━━━━━━━━━━━━━\n"
        f"👥 ইউজার: <b>{len(users)}</b> জন\n"
        f"📧 জিমেইল: <b>{tot['gmail']}</b> টি\n"
        f"🧮 মোট: <b>{len(entries)}</b> টি\n━━━━━━━━━━━━━━━━━━"
    )
    if not entries:
        return out + "\n\n📭 এই সময়ে কেউ কোনো অ্যাকাউন্ট জমা দেয়নি।"
    ranked = sorted(users.items(), key=lambda kv: -kv[1]["gmail"])
    lines = []
    for i, (uid, u) in enumerate(ranked[:40], 1):
        parts = " ".join(f"{KIND_ICON[k]}{u[k]}" for k in KIND_ICON if u[k])
        lines.append(f"{i}. {_user_title(u['e'])} <code>{uid}</code> — {parts}")
    more = f"\n... আরও {len(ranked) - 40} জন (বিস্তারিতে দেখুন)" if len(ranked) > 40 else ""
    return out + "\n\n" + "\n".join(lines) + more + "\n\n⏳ অপেক্ষায়  ✅ সম্পূর্ণ  ❌ রিজেক্ট  ⚠️ পরে নষ্ট"


def report_detail_chunks(spec):
    """ইউজার ধরে ধরে প্রতিটি অ্যাকাউন্টের জিমেইল সহ তালিকা।"""
    r = report_range(spec)
    a, b, label = r
    entries = report_entries(a, b)
    multi = a != b
    by_user = {}
    for e in entries:
        by_user.setdefault(e["u"], []).append(e)
    blocks = []
    for uid, es in sorted(by_user.items(), key=lambda kv: -len(kv[1])):
        lines = [f"👤 <b>{_user_title(es[-1])}</b> <code>{uid}</code> — মোট {len(es)} টি"]
        for e in es:
            when = (e["d"][5:] + " " if multi else "") + e["t"][11:16]
            lines.append(f"  {KIND_ICON[e['k']]} <code>{esc(e['i'] or 'অজানা')}</code> {STATUS_ICON.get(e['s'], '')}{'🚩' if e.get('x') else ''} {when}")
        blocks.append("\n".join(lines))
    chunks, cur = [], f"📋 <b>বিস্তারিত: {label}</b>\n"
    for blk in blocks:
        if len(cur) + len(blk) > 3600:
            chunks.append(cur)
            cur = ""
        cur += "\n" + blk + "\n"
    chunks.append(cur)
    return chunks


def report_markup(spec):
    return InlineKeyboardMarkup([
        [
            ibtn("📅 আজ", callback_data="rep:today", style=BLUE if spec == "today" else None),
            ibtn("গতকাল", callback_data="rep:yest", style=BLUE if spec == "yest" else None),
            ibtn("৭ দিন", callback_data="rep:7", style=BLUE if spec == "7" else None),
            ibtn("সব", callback_data="rep:all", style=BLUE if spec == "all" else None),
        ],
        [ibtn("📋 ইউজারনেমসহ বিস্তারিত", callback_data=f"repdet:{spec}", style=GREEN)],
        [ibtn("🗑️ এই তালিকা মুছুন", callback_data=f"repdel:{spec}", style=RED)],
    ])


async def report_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/report — আজকের রিপোর্ট। /report 2026-12-02 বা /report 02-12 — নির্দিষ্ট তারিখ।
    /report yest, /report 7, /report all"""
    if update.effective_user.id != ADMIN_ID:
        return
    spec = (context.args[0].strip() if context.args else "today")
    spec = {"gotokal": "yest", "yesterday": "yest", "week": "7"}.get(spec.lower(), spec.lower())
    if spec not in ("today", "yest", "7", "all"):
        d = parse_report_date(spec)
        if d is None:
            await update.message.reply_text(
                "ব্যবহার: /report — আজ\n/report yest — গতকাল\n/report 7 — শেষ ৭ দিন\n"
                "/report 02-12 বা /report 2026-12-02 — নির্দিষ্ট তারিখ\n/report all — সব"
            )
            return
        spec = d.strftime("%Y-%m-%d")
    await update.message.reply_text(
        report_summary_text(spec), parse_mode="HTML", reply_markup=report_markup(spec)
    )


async def report_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        await query.answer()
        return
    action, _, spec = query.data.partition(":")
    await query.answer()
    r = report_range(spec)
    if r is None:
        return

    async def show(text, markup):
        try:
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
        except Exception:
            pass

    if action == "rep":
        await show(report_summary_text(spec), report_markup(spec))
    elif action == "repdet":
        for chunk in report_detail_chunks(spec):
            await query.message.reply_text(chunk, parse_mode="HTML")
    elif action == "repdel":
        n = len(report_entries(r[0], r[1]))
        await show(
            f"⚠️ <b>{r[2]}</b> এর <b>{n}</b> টি রেকর্ড মুছে ফেলবেন? এটা আর ফেরানো যাবে না।",
            InlineKeyboardMarkup([[
                ibtn("⚠️ হ্যাঁ, মুছুন", callback_data=f"repdelyes:{spec}", style=RED),
                ibtn("↩️ না", callback_data=f"rep:{spec}", style=GREEN),
            ]]),
        )
    elif action == "repdelyes":
        keep = [e for e in activity_log if e not in report_entries(r[0], r[1])]
        removed = len(activity_log) - len(keep)
        activity_log[:] = keep
        save_json_file(ACTIVITY_FILE, activity_log)
        await show(f"🗑️ {removed} টি রেকর্ড মুছে ফেলা হয়েছে।\n\n" + report_summary_text(spec), report_markup(spec))


# ============ অ্যাডমিন কমান্ড ============
async def online_notice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    for uid in load_registered_users():
        await safe_send(context, uid, tr(get_lang(uid), "online"))
    await update.message.reply_text("✅ অনলাইন নোটিশ পাঠানো হয়েছে!")


async def notice_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    txt = update.message.text.replace("/notice", "", 1).strip()
    if not txt:
        await update.message.reply_text("ব্যবহার: /notice [লেখা]")
        return
    for uid in load_registered_users():
        await safe_send(context, uid, tr(get_lang(uid), "notice", text=txt))
    await update.message.reply_text("✅ নোটিশ পাঠানো হয়েছে!")


async def add_task(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    txt = update.message.text.replace("/addtask", "", 1).strip()
    if not txt:
        await update.message.reply_text("ব্যবহার: /addtask [কাজের বিবরণ]")
        return
    gmail_tasks.append(txt)
    save_json_file(GMAIL_FILE, gmail_tasks)
    await update.message.reply_text(
        f"✅ জিমেইল কাজ যোগ করা হয়েছে! মোট: {len(gmail_tasks)} টি।"
    )


async def clear_tasks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    gmail_tasks.clear()
    save_json_file(GMAIL_FILE, gmail_tasks)
    await update.message.reply_text("🗑️ সমস্ত জিমেইল কাজ মুছে ফেলা হয়েছে!")


async def set_support_username(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ব্যবহার: /setsupportuser username (@ ছাড়া বা সহ, দুটোই চলবে)"""
    if update.effective_user.id != ADMIN_ID:
        return
    if not context.args:
        await update.message.reply_text("ব্যবহার: /setsupportuser username")
        return
    uname = context.args[0].lstrip("@").strip()
    settings["support_username"] = uname
    save_settings()
    await update.message.reply_text(f"✅ সাপোর্ট ইউজারনেম এখন @{uname}")


async def set_support_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ব্যবহার: /setsupportmsg পুরো বার্তা (ইউজার সাপোর্ট বাটনে চাপলে এটাই দেখবে)"""
    if update.effective_user.id != ADMIN_ID:
        return
    text = update.message.text.replace("/setsupportmsg", "", 1).strip()
    if not text:
        await update.message.reply_text("ব্যবহার: /setsupportmsg পুরো বার্তা")
        return
    settings["support_message"] = text
    save_settings()
    await update.message.reply_text("✅ সাপোর্ট বার্তা আপডেট করা হয়েছে।\n\nপ্রিভিউ:\n" + text)


async def reset_support_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    settings["support_message"] = ""
    save_settings()
    await update.message.reply_text(
        "✅ কাস্টম বার্তা সরানো হয়েছে। এখন থেকে শুধু ইউজারনেম দিয়ে ডিফল্ট বার্তা দেখাবে:\n\n"
        + get_support_message()
    )


async def set_referral_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ব্যবহার: /setreferraltext টেক্সট (রেফারেল বার্তার নিচে এটা যোগ হবে)"""
    if update.effective_user.id != ADMIN_ID:
        return
    text = update.message.text.replace("/setreferraltext", "", 1).strip()
    if not text:
        await update.message.reply_text("ব্যবহার: /setreferraltext টেক্সট")
        return
    settings["referral_extra"] = text
    save_settings()
    await update.message.reply_text("✅ রেফারেল মেসেজে এই লেখা যোগ হবে:\n\n" + text)


async def clear_referral_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    settings["referral_extra"] = ""
    save_settings()
    await update.message.reply_text("✅ রেফারেল মেসেজের অতিরিক্ত লেখা মুছে ফেলা হয়েছে।")


async def set_wd_icon(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/wdicon bkash [কাস্টম ইমোজি] — উইথড্র বাটনে লোগো বসায়; /wdicon bkash off — সরায়।"""
    if update.effective_user.id != ADMIN_ID:
        return
    msg = update.message
    args = context.args or []
    code = args[0].lower() if args else ""
    emoji_id = next((e.custom_emoji_id for e in msg.entities if e.type == "custom_emoji"), None)
    turn_off = len(args) > 1 and args[1].lower() == "off"
    if code not in WD_CODES or not (emoji_id or turn_off):
        await msg.reply_text(
            "ব্যবহার: /wdicon [binance|recharge|bkash|nagad] [কাস্টম ইমোজি]\n"
            "সরাতে: /wdicon bkash off"
        )
        return
    icons = dict(settings.get("wd_icons", {}))
    if turn_off:
        icons.pop(code, None)
    else:
        icons[code] = emoji_id
    settings["wd_icons"] = icons
    save_settings()
    await send_wd_keyboard(msg, "✅ আপডেট হয়েছে। নিচে বাটনগুলো দেখুন:", get_lang(ADMIN_ID))


# ---- দাম পরিবর্তনের সিস্টেম ----
# settings.json এর কোন key টা কোন সার্ভিসের দাম, আর বাটনে কী নামে দেখাবে
PRICE_LABELS = {
    "gmail_price": "📧 জিমেইল কাজ",
    "usd_rate": "🪙 ১ ডলার বিক্রি",
    "old_gmail_price": "📮 পুরাতন জিমেইল",
    "sell_gmail_price": "💹 জিমেইল বিক্রির দাম (আপনার আয়)",
    "new_user_bonus": "🎉 নতুন ইউজার বোনাস (একবার, ০ = বন্ধ)",
    "wd_binance_min": "🔶 Binance সর্বনিম্ন উত্তোলন",
    "wd_binance_fee": "🔶 Binance চার্জ",
    "wd_binance_rate": "🔶 ১ USDT = কত টাকা (হিসাবের জন্য)",
    "wd_recharge_min": "📲 রিচার্জ সর্বনিম্ন উত্তোলন",
    "wd_recharge_fee": "📲 রিচার্জ চার্জ",
    "wd_bkash_min": "🩷 বিকাশ সর্বনিম্ন উত্তোলন",
    "wd_bkash_fee": "🩷 বিকাশ চার্জ",
    "wd_nagad_min": "🧡 নগদ সর্বনিম্ন উত্তোলন",
    "wd_nagad_fee": "🧡 নগদ চার্জ",
    "referral_bonus": "🎁 রেফারেল বোনাস (১ জন রেফারে)",
}
COUNT_LABELS = {}  # (সংখ্যা ধরনের সেটিং এখন নেই)
# টেক্সট ধরনের সেটিং (সংখ্যা নয়)
TEXT_LABELS = {
    "support_username": "👮 সাপোর্ট আইডি",
}
PRICE_ALIASES = {
    "binance": "wd_binance_min",
    "binancefee": "wd_binance_fee",
    "binancerate": "wd_binance_rate",
    "recharge": "wd_recharge_min",
    "rechargefee": "wd_recharge_fee",
    "bkash": "wd_bkash_min",
    "bkashfee": "wd_bkash_fee",
    "nagad": "wd_nagad_min",
    "nagadfee": "wd_nagad_fee",
    "newbonus": "new_user_bonus",
    "gmail": "gmail_price",
    "usd": "usd_rate",
    "dollar": "usd_rate",
    "old": "old_gmail_price",
    "oldgmail": "old_gmail_price",
    "sgmail": "sell_gmail_price",
    "ref": "referral_bonus",
    "referral": "referral_bonus",
    "bonus": "referral_bonus",
}


# Binance এর সর্বনিম্ন ও চার্জ USDT তে, বাকি সব টাকায়
PRICE_UNITS = {"wd_binance_min": "USDT", "wd_binance_fee": "USDT"}


def price_unit(key):
    return PRICE_UNITS.get(key, "টাকা")


def format_amount(amount):
    return int(amount) if amount == int(amount) else amount


def price_panel_text():
    lines = ["⚙️ বর্তমান সেটিং:\n"]
    for key, label in PRICE_LABELS.items():
        lines.append(f"{label}: {sget(key)} {price_unit(key)}")
    for key, label in COUNT_LABELS.items():
        lines.append(f"{label}: {settings.get(key, 0)}")
    for key, label in TEXT_LABELS.items():
        lines.append(f"{label}: @{settings[key]}")
    lines.append("\n👇 যেটা বদলাতে চান সেটার বাটনে চাপ দিন")
    return "\n".join(lines)


def price_panel_markup():
    buttons = [
        ibtn(label, f"setprice_{key}", BLUE if i % 2 == 0 else GREEN)
        for i, (key, label) in enumerate({**PRICE_LABELS, **COUNT_LABELS, **TEXT_LABELS}.items())
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(rows)


async def prices_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/prices বা /showprices: বাটন দিয়ে সহজে সব দাম বদলানোর প্যানেল।"""
    if update.effective_user.id != ADMIN_ID:
        return
    await update.message.reply_text(price_panel_text(), reply_markup=price_panel_markup())


async def set_price(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ব্যবহার: /setprice [gmail|usd|old] [সংখ্যা]"""
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        service = context.args[0].lower()
        amount = float(context.args[1])
        if amount < 0:
            raise ValueError
    except Exception:
        await update.message.reply_text(
            "ব্যবহার: /setprice [নাম] [সংখ্যা]\n"
            "উদাহরণ: /setprice gmail 16\n"
            "রেফারেল বোনাস: /setprice ref 7 | নতুন ইউজার বোনাস: /setprice newbonus 1.30\n"
            "উইথড্র সর্বনিম্ন: /setprice bkash 40, nagad, recharge, binance 0.30 (USDT)\n"
            "উইথড্র চার্জ: /setprice bkashfee 5, nagadfee, rechargefee, binancefee 0.05\n"
            "১ USDT = কত টাকা: /setprice binancerate 120\n\n"
            "অথবা বাটন দিয়ে বদলাতে: /prices"
        )
        return
    if service not in PRICE_ALIASES:
        await update.message.reply_text("⚠️ নাম ঠিক নেই। বাটন দিয়ে বদলাতে /prices দিন, অথবা /setprice লিখে ব্যবহার দেখুন।")
        return
    key = PRICE_ALIASES[service]
    amount = format_amount(amount)
    settings[key] = amount
    save_settings()
    await update.message.reply_text(f"✅ {PRICE_LABELS[key]} এখন {amount} {price_unit(key)}।")


async def receive_price_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """প্যানেলের বাটন চাপার পর অ্যাডমিন নতুন দাম লিখলে এখানে আসে।"""
    if update.effective_user.id != ADMIN_ID:
        return ConversationHandler.END
    key = context.user_data.get("price_key")
    if key in TEXT_LABELS:
        value = (update.message.text or "").strip().lstrip("@")
        if not re.fullmatch(r"[A-Za-z0-9_]{4,32}", value):
            await update.message.reply_text(
                "⚠️ সঠিক ইউজারনেম লিখুন (ইংরেজি অক্ষর, সংখ্যা বা _; কমপক্ষে ৪ অক্ষর)।\n"
                "বাতিল করতে /cancel:"
            )
            return PRICE_INPUT
        settings[key] = value
        if key == "support_username":
            settings["support_message"] = ""  # নইলে পুরনো কাস্টম বার্তাই দেখাত
        save_settings()
        context.user_data.pop("price_key", None)
        await update.message.reply_text(
            f"✅ {TEXT_LABELS[key]} এখন @{value}\n\n" + price_panel_text(),
            reply_markup=price_panel_markup(),
        )
        return ConversationHandler.END
    if key not in PRICE_LABELS:
        return ConversationHandler.END
    try:
        amount = float((update.message.text or "").strip())
        if amount < 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("⚠️ শুধু সংখ্যা লিখুন (বাতিল করতে /cancel):")
        return PRICE_INPUT
    amount = format_amount(amount)
    settings[key] = amount
    save_settings()
    context.user_data.pop("price_key", None)
    await update.message.reply_text(
        f"✅ {PRICE_LABELS[key]} এখন {amount} {price_unit(key)}।\n\n" + price_panel_text(),
        reply_markup=price_panel_markup(),
    )
    return ConversationHandler.END


async def _do_reject(context, tid, kind, note, src_msg=None, ident=None):
    """কাজ রিজেক্ট করে ইউজারকে ডিফল্ট মেসেজের সাথে অ্যাডমিনের লেখা (এবং ছবি/ভিডিও থাকলে সেটিও) পাঠায়।"""
    text = tr(get_lang(tid), "rejected_" + kind)
    if ident:
        text += "\n" + acc_line(get_lang(tid), kind, ident)
    if note:
        text += f"\n\n📝 এডমিনের বার্তা:\n{note}"
    if src_msg is not None and len(text) > 1000:
        raise ValueError("caption too long")
    if src_msg is not None:
        await context.bot.copy_message(
            chat_id=tid, from_chat_id=src_msg.chat_id,
            message_id=src_msg.message_id, caption=text,
        )
    else:
        await context.bot.send_message(chat_id=tid, text=text)
    # মেসেজ সফলভাবে গেলে তবেই পেন্ডিং কমে
    st = get_user_stats(tid)
    sub_remove(st, kind, ident)
    update_log_status(tid, kind, ident, "bad")
    if st["pending"] > 0:
        st["pending"] -= 1
    save_user_stats()


def make_reject_handler(label, usage, kind):
    """/rejectg [User_ID] [ইচ্ছেমতো লেখা] — লেখাটা ইউজারের কাছেও যায়।"""
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != ADMIN_ID:
            return
        parts = (update.message.text or "").split(maxsplit=2)
        try:
            tid = int(parts[1])
        except (IndexError, ValueError):
            await update.message.reply_text(
                f"ব্যবহার: {usage} [User_ID] [জিমেইল] [ইচ্ছে হলে কারণ]\n"
                f"ছবি/ভিডিও পাঠাতে চাইলে সেটা পাঠিয়ে ক্যাপশনে লিখুন: {usage} [User_ID] [লেখা]"
            )
            return
        note = parts[2].strip() if len(parts) > 2 else ""
        ident, note = pull_ident(kind, note)
        if not ident:
            ident = sub_single(get_user_stats(tid), kind)
        try:
            await _do_reject(context, tid, kind, note, ident=ident)
            await update.message.reply_text(
                f"✅ ইউজার {tid} এর {label}কাজ রিজেক্ট করা হয়েছে।"
            )
        except Exception:
            await update.message.reply_text("❌ ইউজারকে মেসেজ পাঠানো যায়নি। User_ID ঠিক আছে কি না দেখুন।")

    return handler


def make_reject_media_handler(label, usage, kind):
    """ছবি/ভিডিও/ডকুমেন্ট পাঠিয়ে ক্যাপশনে /rejectg [User_ID] [লেখা] লিখলে ইউজার ছবিসহ কারণ পায়।"""
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != ADMIN_ID:
            return
        msg = update.message
        parts = (msg.caption or "").split(maxsplit=2)
        try:
            tid = int(parts[1])
        except (IndexError, ValueError):
            await msg.reply_text(f"ব্যবহার: ছবি পাঠিয়ে ক্যাপশনে লিখুন: {usage} [User_ID] [লেখা]")
            return
        note = parts[2].strip() if len(parts) > 2 else ""
        ident, note = pull_ident(kind, note)
        if not ident:
            ident = sub_single(get_user_stats(tid), kind)
        try:
            await _do_reject(context, tid, kind, note, src_msg=msg, ident=ident)
            await msg.reply_text(f"✅ ইউজার {tid} এর {label}কাজ ছবিসহ রিজেক্ট করা হয়েছে।")
        except Exception:
            await msg.reply_text("❌ পাঠানো যায়নি। লেখা ১০০০ অক্ষরের বেশি হলে ছোট করুন, না হলে User_ID ঠিক আছে কি না দেখুন।")

    return handler


reject_gmail = make_reject_handler("জিমেইল ", "/rejectg", "gmail")
reject_gmail_media = make_reject_media_handler("জিমেইল ", "/rejectg", "gmail")


async def add_balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        tid = int(context.args[0])
        amt = float(context.args[1])
    except Exception:
        await update.message.reply_text("ব্যবহার: /add [User_ID] [টাকা]")
        return

    st = get_user_stats(tid)
    st["balance"] += amt
    st["total_income"] = float(st.get("total_income", 0)) + amt
    if st.get("gmail_credit", 0) > 0:
        # এই জিমেইল কাজ "সম্পূর্ণ" বাটন থেকেই আগে গোনা হয়েছে, তাই দ্বিতীয়বার গোনা হবে না
        st["gmail_credit"] -= 1
    else:
        if st["pending"] > 0:
            st["pending"] -= 1
            log_resolve_oldest(tid, amt)
        st["completed"] += 1

    if not st["has_completed_first_task"]:
        st["has_completed_first_task"] = True
    save_user_stats()

    await update.message.reply_text(
        f"✅ ব্যালেন্স যোগ সফল। বর্তমান ব্যালেন্স: {st['balance']} টাকা।"
    )
    await safe_send(context, tid, tr(get_lang(tid), "approved", amt=amt))


async def cut_balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        tid = int(context.args[0])
        amt = float(context.args[1])
    except Exception:
        await update.message.reply_text("ব্যবহার: /cut [User_ID] [টাকা]")
        return
    st = get_user_stats(tid)
    st["balance"] = max(0.0, st["balance"] - amt)
    st["total_income"] = max(0.0, float(st.get("total_income", 0)) - amt)
    save_user_stats()
    notify = bool(settings.get("cut_notify", True))
    await update.message.reply_text(
        f"✅ ব্যালেন্স কাটা সফল। বর্তমান ব্যালেন্স: {st['balance']} টাকা।\n"
        + ("🔔 ইউজারকে মেসেজ পাঠানো হয়েছে।" if notify else "🔕 ইউজারকে কোনো মেসেজ পাঠানো হয়নি।")
    )
    if notify:
        await safe_send(context, tid, tr(get_lang(tid), "cut", amt=amt))


async def refund_balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ব্যবহার: /refund [User_ID] [টাকা] — ইউজারের ব্যালেন্সে টাকা ফেরত দেয় এবং ইউজারকে ফেরতের মেসেজ পাঠায়।
    (কাজের পরিসংখ্যান pending/completed বদলায় না)"""
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        tid = int(context.args[0])
        amt = float(context.args[1])
        if amt <= 0:
            raise ValueError
    except Exception:
        await update.message.reply_text("ব্যবহার: /refund [User_ID] [টাকা]")
        return
    st = get_user_stats(tid)
    st["balance"] += amt
    st["total_income"] = float(st.get("total_income", 0)) + amt
    save_user_stats()
    await update.message.reply_text(
        f"✅ ফেরত যোগ সফল। বর্তমান ব্যালেন্স: {st['balance']} টাকা।"
    )
    await safe_send(context, tid, tr(get_lang(tid), "refund", amt=format_amount(amt)))


async def cut_notice_setting(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ব্যবহার: /cutnotice on|off
    off থাকলে /cut দিয়ে ব্যালেন্স কাটলে ইউজার কোনো মেসেজ পাবে না; সে নিজে ব্যালেন্স বাটনে চাপলেই দেখবে।"""
    if update.effective_user.id != ADMIN_ID:
        return
    arg = (context.args[0].lower() if context.args else "")
    if arg in ("on", "yes", "1", "চালু"):
        settings["cut_notify"] = True
        save_settings()
    elif arg in ("off", "no", "0", "বন্ধ"):
        settings["cut_notify"] = False
        save_settings()
    elif arg:
        await update.message.reply_text("ব্যবহার: /cutnotice on  অথবা  /cutnotice off")
        return
    on = bool(settings.get("cut_notify", True))
    await update.message.reply_text(
        "🔔 টাকা কাটলে ইউজারকে মেসেজ যাবে (চালু)" if on
        else "🔕 টাকা কাটলে ইউজারকে কোনো মেসেজ যাবে না (বন্ধ) — ইউজার ব্যালেন্সে চাপলেই দেখবে।"
    )


async def set_ref_gmail(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ব্যবহার: /setrefgmail [সংখ্যা] — রেফার করা ইউজার কতটি জিমেইল জমা দিলে রেফারকারী বোনাস পাবে"""
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        n = int(context.args[0])
        if n < 1:
            raise ValueError
    except Exception:
        await update.message.reply_text(
            f"ব্যবহার: /setrefgmail [সংখ্যা]\nবর্তমান: {settings.get('referral_gmail_required', 4)} টি"
        )
        return
    settings["referral_gmail_required"] = n
    save_settings()
    await update.message.reply_text(f"✅ এখন থেকে রেফার করা ইউজার {n} টি জিমেইল জমা দিলে রেফারকারী বোনাস পাবে।")


async def handle_admin_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """অ্যাডমিন একটি ছবি পাঠিয়ে ক্যাপশনে /paid [User_ID] লিখলে
    সেই ছবি পেমেন্ট প্রমাণ হিসেবে ইউজারকে পাঠানো হয়।"""
    if update.effective_user.id != ADMIN_ID:
        return
    caption = (update.message.caption or "").strip()
    if not caption.lower().startswith("/paid"):
        return

    parts = caption.split(maxsplit=2)
    if len(parts) < 2:
        await update.message.reply_text(
            "ব্যবহার: ছবি পাঠানোর সময় ক্যাপশনে লিখুন:\n/paid [User_ID] [বার্তা (ঐচ্ছিক)]"
        )
        return
    try:
        tid = int(parts[1])
    except ValueError:
        await update.message.reply_text("সঠিক User_ID দিন।")
        return

    extra_note = parts[2].strip() if len(parts) > 2 else ""
    default_msg = "✅ আপনার উইথড্র সফলভাবে সম্পন্ন হয়েছে! নিচে পেমেন্টের প্রমাণ দেওয়া হলো:"
    caption_to_user = f"{default_msg}\n\n{extra_note}" if extra_note else default_msg

    photo = update.message.photo[-1].file_id
    try:
        await context.bot.send_photo(chat_id=tid, photo=photo, caption=caption_to_user)
        await update.message.reply_text(f"✅ ইউজার {tid}-কে পেমেন্ট প্রমাণ পাঠানো হয়েছে।")
    except Exception:
        await update.message.reply_text("❌ ছবি পাঠানো যায়নি। User_ID ঠিক আছে কি না দেখুন।")


async def user_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        tid = int(context.args[0])
    except Exception:
        await update.message.reply_text("ব্যবহার: /info [User_ID]")
        return

    if str(tid) not in user_data_db:
        await update.message.reply_text("⚠️ এই User_ID দিয়ে কোনো ইউজার পাওয়া যায়নি।")
        return

    st = get_user_stats(tid)
    status = "🚫 ব্লক করা" if tid in blocked_users else "✅ সক্রিয়"
    text = (
        f"👤 ইউজার তথ্য (<code>{tid}</code>)\n\n"
        f"✅ মোট সম্পন্ন কাজ: {st['completed']}\n"
        f"⏳ পেন্ডিং কাজ: {st['pending']}\n"
        f"💰 ব্যালেন্স: {st['balance']} টাকা\n"
        f"💸 পেন্ডিং উইথড্র: {st.get('wd_pending', 0)} টাকা\n"
        f"💰 মোট আয়: {st.get('total_income', 0)} টাকা\n"
        f"👥 মোট রেফার: {st['ref_count']} জন\n"
        f"💵 রেফারেল আয়: {st['ref_earnings']} টাকা\n"
        f"🔗 রেফারকারী: {st.get('referred_by') or 'নেই'}\n"
        f"📧 জিমেইল সাবমিট: {st.get('gmail_submitted', 0)} টি | সম্পূর্ণ: {st.get('gmail_completed', 0)} টি | রেফার বোনাস দেওয়া হয়েছে: {'হ্যাঁ' if st.get('ref_bonus_paid') else 'না'}\n"
        f"🔖 স্ট্যাটাস: {status}"
    )
    await update.message.reply_text(text, parse_mode="HTML")


async def total_users(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    await update.message.reply_text(
        f"📊 মোট ইউজার: {len(load_registered_users())} জন\n"
        f"🟢 সক্রিয়: {len(ug_segments()[0]['a'])} জন  |  🔴 নিষ্ক্রিয়: {len(ug_segments()[0]['d']) + len(ug_segments()[0]['n'])} জন\n"
        f"📂 জিমেইল কাজ: {len(gmail_tasks)} টি\n"
    )


# ============ মেনু টেক্সট হ্যান্ডলার ============
async def block_user_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        tid = int(context.args[0])
    except Exception:
        await update.message.reply_text("ব্যবহার: /block [User_ID]")
        return
    if tid == ADMIN_ID:
        await update.message.reply_text("❌ নিজেকে ব্লক করা যাবে না।")
        return
    blocked_users.add(tid)
    save_blocked_users()
    await update.message.reply_text(f"🚫 ইউজার {tid}-কে ব্লক করা হয়েছে।")
    await safe_send(context, tid, tr(get_lang(tid), "blocked"))


async def unblock_user_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        tid = int(context.args[0])
    except Exception:
        await update.message.reply_text("ব্যবহার: /unblock [User_ID]")
        return
    if tid in blocked_users:
        blocked_users.discard(tid)
        save_blocked_users()
        await update.message.reply_text(f"✅ ইউজার {tid}-কে আনব্লক করা হয়েছে।")
        await safe_send(context, tid, tr(get_lang(tid), "unblocked"))
    else:
        await update.message.reply_text("ℹ️ এই ইউজার ব্লক করা নেই।")


async def check_blocked(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """সব হ্যান্ডলারের আগে চলে; ব্লক করা ইউজারকে আটকে দেয়।"""
    user = update.effective_user
    if not user or user.id == ADMIN_ID:
        return
    if user.id in blocked_users:
        if update.callback_query:
            await update.callback_query.answer(
                "🚫 আপনাকে ব্লক করা হয়েছে।", show_alert=True
            )
        elif update.message:
            await update.message.reply_text(tr(get_lang(user.id), "blocked"))
        raise ApplicationHandlerStop


async def admin_send_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """অ্যাডমিন /msg [User_ID] [লেখা] দিয়ে যেকোনো ইউজারকে সরাসরি মেসেজ পাঠাতে পারেন।"""
    if update.effective_user.id != ADMIN_ID:
        return
    parts = (update.message.text or "").split(maxsplit=2)
    if len(parts) < 3:
        await update.message.reply_text("ব্যবহার: /msg [User_ID] [লেখা]")
        return
    try:
        tid = int(parts[1])
    except ValueError:
        await update.message.reply_text("সঠিক User_ID দিন।")
        return
    text = parts[2]
    ok = await safe_send(context, tid, tr(get_lang(tid), "admin_msg", text=text))
    if ok:
        await update.message.reply_text(f"✅ ইউজার {tid}-কে মেসেজ পাঠানো হয়েছে।")
    else:
        await update.message.reply_text("❌ মেসেজ পাঠানো যায়নি। User_ID ঠিক আছে কি না দেখুন।")


async def admin_ai_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """অ্যাডমিন /aimsg [User_ID] [লেখা] দিলে ইউজার সবার উপরে "Ai মেসেজ ⚡" দেখে,
    তার নিচে অ্যাডমিনের লেখা মেসেজটা দেখে।"""
    if update.effective_user.id != ADMIN_ID:
        return
    parts = (update.message.text or "").split(maxsplit=2)
    if len(parts) < 3:
        await update.message.reply_text("ব্যবহার: /aimsg [User_ID] [লেখা]")
        return
    try:
        tid = int(parts[1])
    except ValueError:
        await update.message.reply_text("সঠিক User_ID দিন।")
        return
    text = parts[2]
    ok = await safe_send(context, tid, tr(get_lang(tid), "ai_msg", text=text))
    if ok:
        await update.message.reply_text(f"✅ ইউজার {tid}-কে Ai মেসেজ পাঠানো হয়েছে।")
    else:
        await update.message.reply_text("❌ মেসেজ পাঠানো যায়নি। User_ID ঠিক আছে কি না দেখুন।")


# ============ ভিডিও/ভয়েস/ছবি সহ নোটিশ ও পার্সোনাল মেসেজ ============
async def _broadcast_media(application, from_chat, msg_id, caption):
    sent = failed = 0
    for uid in load_registered_users():
        try:
            await application.bot.copy_message(
                chat_id=uid, from_chat_id=from_chat, message_id=msg_id, caption=caption
            )
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)  # টেলিগ্রামের গতি-সীমা এড়াতে
    try:
        await application.bot.send_message(
            from_chat, f"✅ নোটিশ পাঠানো শেষ!\n📨 সফল: {sent} জন\n❌ ব্যর্থ: {failed} জন"
        )
    except Exception:
        pass


async def media_notice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ভিডিও/ভয়েস/ছবি/অডিও পাঠিয়ে ক্যাপশনে /notice লিখলে সব ইউজারের কাছে যাবে।
    ক্যাপশনের /notice এর পরের লেখাটাই নিচে দেখাবে।"""
    if update.effective_user.id != ADMIN_ID:
        return
    msg = update.message
    txt = (msg.caption or "").replace("/notice", "", 1).strip()
    caption = f"📢 নোটিশ:\n\n{txt}" if txt else "📢 নোটিশ"
    if len(caption) > 1000:
        await msg.reply_text("⚠️ লেখা বেশি বড়। ১০০০ অক্ষরের মধ্যে লিখুন।")
        return
    await msg.reply_text("⏳ সব ইউজারকে পাঠানো শুরু হয়েছে, শেষ হলে জানাব।")
    context.application.create_task(
        _broadcast_media(context.application, msg.chat_id, msg.message_id, caption)
    )


async def media_to_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ভয়েস/ভিডিও/ছবি পাঠিয়ে ক্যাপশনে `/msg USER_ID লেখা` লিখলে শুধু ওই ইউজারই পাবে।"""
    if update.effective_user.id != ADMIN_ID:
        return
    msg = update.message
    parts = (msg.caption or "").split(maxsplit=2)
    try:
        tid = int(parts[1])
    except (IndexError, ValueError):
        await msg.reply_text(
            "ব্যবহার: ভয়েস/ভিডিও পাঠিয়ে ক্যাপশনে লিখুন:\n/msg [User_ID] [লেখা]"
        )
        return
    text = parts[2] if len(parts) > 2 else ""
    caption = f"📩 এডমিনের মেসেজ:\n\n{text}" if text else "📩 এডমিনের মেসেজ"
    try:
        await context.bot.copy_message(
            chat_id=tid, from_chat_id=msg.chat_id, message_id=msg.message_id, caption=caption
        )
        await msg.reply_text(f"✅ ইউজার {tid}-কে পাঠানো হয়েছে।")
    except Exception:
        await msg.reply_text("❌ পাঠানো যায়নি। User_ID ঠিক আছে কি না বা ইউজার বট ব্লক করেছে কি না দেখুন।")


async def _bc_run(application, admin_chat, mode, payload):
    """সব ইউজারকে হুবহু মেসেজ পাঠায় — কোনো বাড়তি লেখা, হেডিং বা নোটিশ ট্যাগ ছাড়া।"""
    sent = failed = 0
    for uid in load_registered_users():
        if uid in blocked_users:
            continue
        try:
            if mode == "text":
                await application.bot.send_message(chat_id=uid, text=payload["text"])
            elif mode == "copy":
                await application.bot.copy_message(
                    chat_id=uid, from_chat_id=payload["chat"], message_id=payload["mid"]
                )
            else:  # copy_caption: ছবি/ভিডিও/অডিও ইত্যাদি, নতুন ক্যাপশনসহ
                try:
                    await application.bot.copy_message(
                        chat_id=uid, from_chat_id=payload["chat"], message_id=payload["mid"],
                        caption=payload["caption"],
                    )
                except Exception:
                    if payload["caption"] == "":
                        await application.bot.copy_message(
                            chat_id=uid, from_chat_id=payload["chat"], message_id=payload["mid"],
                            caption=" ",
                        )
                    else:
                        raise
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)
    try:
        await application.bot.send_message(
            admin_chat, f"✅ পাঠানো শেষ!\n📨 সফল: {sent} জন\n❌ ব্যর্থ: {failed} জন"
        )
    except Exception:
        pass


async def bc_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/bc — সব ইউজারকে শুধু আপনার লেখা মেসেজটিই পাঠায়, বাড়তি কিছু যোগ করে না।
    ১) কোনো মেসেজের (লেখা/ছবি/ভিডিও/ভয়েস/অডিও/স্টিকার যেকোনো কিছু) রিপ্লাই দিয়ে /bc লিখুন → সেটাই হুবহু সবার কাছে যাবে।
    ২) /bc [লেখা] → শুধু ওই লেখাটাই যাবে।"""
    if update.effective_user.id != ADMIN_ID:
        return
    msg = update.message
    if msg.reply_to_message:
        src = msg.reply_to_message
        await msg.reply_text("⏳ সব ইউজারকে পাঠানো শুরু হয়েছে, শেষ হলে জানাব।")
        context.application.create_task(
            _bc_run(context.application, msg.chat_id, "copy", {"chat": src.chat_id, "mid": src.message_id})
        )
        return
    txt = (msg.text or "").split(maxsplit=1)
    txt = txt[1].strip() if len(txt) > 1 else ""
    if not txt:
        await msg.reply_text(
            "ব্যবহার:\n"
            "• আপনার যেকোনো মেসেজ (লেখা/ছবি/ভিডিও/অডিও) লিখে পাঠান, তারপর সেটার রিপ্লাই দিয়ে /bc লিখুন\n"
            "• অথবা: /bc [লেখা]\n"
            "• ছবি/ভিডিও পাঠিয়ে ক্যাপশনে /bc [লেখা] লিখলেও হবে\n\n"
            "সবার কাছে শুধু আপনার মেসেজটিই যাবে, বাড়তি কিছু নয়।"
        )
        return
    await msg.reply_text("⏳ সব ইউজারকে পাঠানো শুরু হয়েছে, শেষ হলে জানাব।")
    context.application.create_task(_bc_run(context.application, msg.chat_id, "text", {"text": txt}))


async def bc_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """ছবি/ভিডিও/অডিও/ভয়েস/ডকুমেন্ট পাঠিয়ে ক্যাপশনে /bc [লেখা] লিখলে ক্যাপশনের লেখাসহ সবার কাছে যায়।"""
    if update.effective_user.id != ADMIN_ID:
        return
    msg = update.message
    parts = (msg.caption or "").split(maxsplit=1)
    caption = parts[1].strip() if len(parts) > 1 else ""
    if len(caption) > 1000:
        await msg.reply_text("⚠️ লেখা বেশি বড়। ১০০০ অক্ষরের মধ্যে লিখুন।")
        return
    await msg.reply_text("⏳ সব ইউজারকে পাঠানো শুরু হয়েছে, শেষ হলে জানাব।")
    context.application.create_task(
        _bc_run(context.application, msg.chat_id, "copy_caption",
                {"chat": msg.chat_id, "mid": msg.message_id, "caption": caption})
    )


def build_profile_text(uid, lang="bn"):
    """শুধু ইউজারের নিজের প্রোফাইল: কাজ, আয়, উইথড্র ও সাম্প্রতিক ইতিহাস এক জায়গায়।"""
    st = get_user_stats(uid)
    mine = [e for e in activity_log if e.get("u") == uid]
    ok = sum(1 for e in mine if e.get("s") == "ok")
    bad = sum(1 for e in mine if e.get("s") in ("bad", "late"))   # late = অনুমোদনের পরে নষ্ট ধরা পড়েছে
    pend = sum(1 for e in mine if e.get("s") == "pending")

    n = 5
    lines = [tr(lang, "profile_h_tasks", n=n)]
    recent = mine[-n:][::-1]
    if recent:
        for e in recent:
            ident = str(e.get("i") or "-")
            if len(ident) > 26:
                ident = ident[:25] + "…"
            lines.append(
                f"{STATUS_ICON.get(e.get('s'), '⏳')} {KIND_ICON.get(e.get('k'), '📄')} {ident} · {e.get('d', '')}"
            )
    else:
        lines.append(tr(lang, "profile_none"))

    lines.append("")
    lines.append(tr(lang, "profile_h_wd", n=3))
    my_wd = [e for e in withdraw_log if e.get("u") == uid][-3:][::-1]
    if my_wd:
        for e in my_wd:
            lines.append(
                f"{WD_ST_ICON.get(e.get('st'), '⏳')} {format_amount(float(e.get('a', 0)))} BDT · "
                f"{e.get('m', '')} · {str(e.get('t', ''))[:10]}"
            )
    else:
        lines.append(tr(lang, "profile_none"))
    lines.append("")
    lines.append(tr(lang, "profile_legend"))

    return tr(
        lang,
        "profile",
        uid=uid,
        joined=st.get("joined", "-"),
        total=len(mine),
        ok=ok,
        bad=bad,
        pend=pend,
        income=f"{float(st.get('total_income', 0) or 0):.2f}",
        balance=f"{float(st.get('balance', 0) or 0):.2f}",
        withdrawn=f"{float(st.get('total_withdrawn', 0) or 0):.2f}",
        wd_pending=f"{float(st.get('wd_pending', 0) or 0):.2f}",
        history="\n".join(lines),
    )


async def profile_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    lang = get_lang(user.id)
    await update.message.reply_text(
        build_profile_text(user.id, lang), reply_markup=get_main_keyboard(lang)
    )


async def handle_text_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text or ""
    user = update.effective_user
    save_user_id(user.id)
    lang = get_lang(user.id)
    if text.startswith("/"):
        return

    # রেফারেল
    if is_btn(text, "referral"):
        bot_info = await context.bot.get_me()
        ref_link = f"https://t.me/{bot_info.username}?start={user.id}"
        st = get_user_stats(user.id)
        msg = tr(
            lang,
            "referral",
            link=ref_link,
            bonus=format_amount(settings["referral_bonus"]),
            count=st["ref_count"],
            earn=st["ref_earnings"],
        )
        extra = settings.get("referral_extra", "").strip()
        if extra:
            msg += f"\n\n{extra}"
        import urllib.parse as _up
        share_url = "https://t.me/share/url?" + _up.urlencode(
            {"url": ref_link, "text": tr(lang, "share_text")}, quote_via=_up.quote
        )
        await update.message.reply_text(
            msg,
            reply_markup=InlineKeyboardMarkup([[ibtn(tr(lang, "share_btn"), url=share_url, style=GREEN)]]),
        )
        return

    # কাজ ক্যাটাগরি
    if is_btn(text, "tasks"):
        await update.message.reply_text(
            tr(lang, "tasks_cat"), reply_markup=get_task_sub_keyboard(lang)
        )
        return

    if is_btn(text, "cancel"):
        rotate_current_task(context)
        clear_task_state(context)
        await update.message.reply_text(
            tr(lang, "main_menu"), reply_markup=get_main_keyboard(lang)
        )
        return

    if is_btn(text, "gmail"):
        await update.message.reply_text(
            tr(lang, "gmail_info"), reply_markup=get_new_task_keyboard("gmail", lang)
        )
        return

    for kind, pattern in NEW_TASK_PATTERNS.items():
        if pattern.match(text):
            await NEW_TASK_SENDERS[kind](update.message, context, lang)
            return

    if is_btn(text, "task_back"):
        rotate_current_task(context)
        clear_task_state(context)
        await update.message.reply_text(
            tr(lang, "tasks_cat"), reply_markup=get_task_sub_keyboard(lang)
        )
        return

    if is_btn(text, "old_gmail"):
        label = tr(lang, "old_label", price=settings["old_gmail_price"])
        kb = [[ibtn(label, "old_gmail_info", GREEN)]]
        await update.message.reply_text(
            tr(lang, "old_info"), reply_markup=InlineKeyboardMarkup(kb)
        )
        return

    if is_btn(text, "language"):
        await update.message.reply_text(
            tr(lang, "choose_lang"), reply_markup=lang_keyboard()
        )
        return

    if is_btn(text, "sell_usd"):
        kb = [
            [
                InlineKeyboardButton(
                    tr(lang, "usd_rate", rate=settings["usd_rate"]),
                    callback_data="sell_usd_rate",
                )
            ]
        ]
        await update.message.reply_text(
            tr(lang, "usd_service"), reply_markup=InlineKeyboardMarkup(kb)
        )
        return

    # আমার প্রোফাইল ও ইতিহাস
    if is_btn(text, "profile"):
        await update.message.reply_text(
            build_profile_text(user.id, lang), reply_markup=get_main_keyboard(lang)
        )
        return

    # ব্যালেন্স
    if is_btn(text, "balance"):
        st = get_user_stats(user.id)
        msg = tr(
            lang,
            "balance",
            completed=st["completed"],
            pending=st["pending"],
            balance=f"{float(st['balance']):.2f}",
            wd_pending=f"{float(st.get('wd_pending', 0)):.2f}",
            income=f"{float(st.get('total_withdrawn', 0)):.2f}",
        )
        await update.message.reply_text(msg, reply_markup=get_main_keyboard(lang))
        return

    # টাকা উত্তোলন: মাধ্যমগুলো কিবোর্ড বাটনে, লেখার উপরে সর্বনিম্ন পরিমাণ ও চার্জ
    if is_btn(text, "withdraw"):
        await send_wd_keyboard(update.message, tr(lang, "wd_title"), lang)
        return

    if is_btn(text, "back"):
        await update.message.reply_text(tr(lang, "main_menu"), reply_markup=get_main_keyboard(lang))
        return

    if is_btn(text, "support"):
        await update.message.reply_text(
            get_support_message(lang), reply_markup=get_main_keyboard(lang)
        )
        return

    if is_btn(text, "cancel_task"):
        for mid in (update.message.message_id, context.user_data.get("last_task_msg_id")):
            if mid:
                try:
                    await context.bot.delete_message(chat_id=user.id, message_id=mid)
                except Exception:
                    pass
        rotate_current_task(context)
        clear_task_state(context)
        await update.message.reply_text(
            tr(lang, "main_menu"), reply_markup=get_main_keyboard(lang)
        )
        return

    # মেনুর কোনো অপশনের সাথে মিল নেই: /msg একমুখী, তাই ইউজারকে কিছু ফরোয়ার্ড করা হয় না
    return


async def send_gmail_task(message, context, lang):
    if not gmail_tasks:
        await message.reply_text(
            tr(lang, "no_gmail"), reply_markup=get_task_sub_keyboard(lang)
        )
        return
    task_text = claim_task("gmail", gmail_tasks, message.chat_id)
    if task_text is None:
        await message.reply_text(tr(lang, "tasks_busy"), reply_markup=get_task_sub_keyboard(lang))
        return
    context.user_data["current_task_text"] = task_text
    context.user_data["current_task_type"] = "gmail"
    sent = await message.reply_text(
        tr(lang, "gmail_task", task=task_text), reply_markup=get_task_keyboard(lang)
    )
    context.user_data["last_task_msg_id"] = sent.message_id
    return


NEW_TASK_SENDERS = {"gmail": send_gmail_task}


# ============ সাধারণ বাটন (কনভারসেশনের বাইরে) ============
async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    user = update.effective_user
    lang = get_lang(user.id)

    if data.startswith("lang_"):
        sl = data.split("_")[1]
        if sl not in LANGS:
            return
        lst = get_user_stats(user.id)
        lst["lang"] = sl
        save_user_stats()
        # চেক ও সেটের মাঝে কোনো await নেই, তাই দুবার চাপলেও বোনাস একবারই যায়
        if not lst.get("join_bonus_given"):
            lst["join_bonus_given"] = True
            amt = float(sget("new_user_bonus") or 0) if user.id != ADMIN_ID else 0.0
            if amt > 0:
                lst["balance"] = float(lst.get("balance", 0)) + amt
                lst["total_income"] = float(lst.get("total_income", 0)) + amt
                ledger_add("expense", amt, "নতুন ইউজার বোনাস", auto=True)
            save_user_stats()
            if amt > 0:
                await query.message.reply_text(tr(sl, "new_user_bonus", amt=f"{amt:.2f}"))
        await query.message.reply_text(
            tr(sl, "lang_set"), reply_markup=get_main_keyboard(sl)
        )
        return

    if data == "old_gmail_info":
        await query.message.reply_text(
            tr(lang, "old_gmail_contact", user=settings["support_username"]),
            reply_markup=get_task_sub_keyboard(lang),
        )
        return

    if data == "sell_usd_rate":
        kb = [[InlineKeyboardButton(tr(lang, "usd_start_btn"), callback_data="sell_usd_start")]]
        await query.message.reply_text(
            tr(lang, "usd_rate", rate=settings["usd_rate"]),
            reply_markup=InlineKeyboardMarkup(kb),
        )
        return


# ============ কনভারসেশন এন্ট্রি ============


async def conv_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    user = update.effective_user
    lang = get_lang(user.id)
    st = get_user_stats(user.id)

    if data.startswith("setprice_"):
        if user.id != ADMIN_ID:
            return ConversationHandler.END
        key = data[len("setprice_"):]
        if key in TEXT_LABELS:
            context.user_data["price_key"] = key
            await query.message.reply_text(
                f"{TEXT_LABELS[key]}\nবর্তমান: @{settings[key]}\n\n"
                "নতুন ইউজারনেম লিখুন (@ সহ বা ছাড়া, বাতিল করতে /cancel):"
            )
            return PRICE_INPUT
        if key in COUNT_LABELS:
            context.user_data["price_key"] = key
            await query.message.reply_text(
                f"{COUNT_LABELS[key]}\nবর্তমান: {settings.get(key, 0)}\n\n"
                "নতুন সংখ্যা (পূর্ণ সংখ্যা) লিখুন (বাতিল করতে /cancel):"
            )
            return PRICE_INPUT
        if key not in PRICE_LABELS:
            return ConversationHandler.END
        context.user_data["price_key"] = key
        await query.message.reply_text(
            f"{PRICE_LABELS[key]}\nবর্তমান: {sget(key)} {price_unit(key)}\n\n"
            "নতুন সংখ্যা লিখুন (বাতিল করতে /cancel):"
        )
        return PRICE_INPUT

    if data == "sell_usd_start":
        await query.message.reply_text(tr(lang, "usd_ask_amt"))
        return SELL_USD_AMT

    if data == "sell_usd_done":
        await query.message.reply_text(tr(lang, "usd_ask_proof"))
        return SELL_USD_PROOF

    if data in ("withdraw_bkash", "withdraw_nagad", "withdraw_recharge", "withdraw_binance"):
        # আগের পাঠানো পুরনো ইনলাইন বাটনের জন্য
        return await start_withdraw(query.message, context, user.id, data.split("_", 1)[1])

    return ConversationHandler.END


# ============ ডলার বিক্রি ============
async def receive_sell_usd_amt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_lang(update.effective_user.id)
    try:
        amt = float(update.message.text)
        if amt <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text(tr(lang, "usd_bad_num"))
        return SELL_USD_AMT
    context.user_data["sell_usd_amt"] = amt
    kb = [[InlineKeyboardButton("Payment Done ✅", callback_data="sell_usd_done")]]
    await update.message.reply_text(
        tr(
            lang,
            "usd_send",
            uid=BINANCE_UID,
            addr=USDT_BEP20_ADDRESS,
            amt=amt * settings["usd_rate"],
        ),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(kb),
    )
    return ConversationHandler.END


async def receive_sell_usd_proof(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_lang(update.effective_user.id)
    if update.message.photo:
        context.user_data["sell_usd_photo"] = update.message.photo[-1].file_id
        await update.message.reply_text(tr(lang, "usd_ask_acc"))
        return SELL_USD_ACC
    await update.message.reply_text(tr(lang, "usd_need_photo"))
    return SELL_USD_PROOF


async def receive_sell_usd_acc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    acc = update.message.text
    amt = context.user_data.get("sell_usd_amt", 0)
    text = (
        "🪙 ডলার সেল রিকোয়েস্ট\n"
        f"ইউজার: {esc(user.first_name)} (<code>{user.id}</code>)\n"
        f"পরিমাণ: {amt} USD\n"
        f"অ্যাকাউন্ট: <code>{esc(acc)}</code>"
    )
    await notify_admin(context, text, photo=context.user_data.get("sell_usd_photo"))
    context.user_data.pop("sell_usd_photo", None)
    lang = get_lang(user.id)
    await update.message.reply_text(
        tr(lang, "usd_req_ok"), reply_markup=get_main_keyboard(lang)
    )
    return ConversationHandler.END


# ============ উইথড্র ============
_BN_REV = str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")


def wd_limits(code):
    """(সর্বনিম্ন, চার্জ) — সবসময় টাকায়। Binance এ USDT সেটিংকে রেট দিয়ে টাকায় বদলানো হয়।"""
    if code == "binance":
        rate = float(sget("wd_binance_rate")) or 1.0
        return float(sget("wd_binance_min")) * rate, float(sget("wd_binance_fee")) * rate
    return float(sget(f"wd_{code}_min")), float(sget(f"wd_{code}_fee"))


def wd_min_display(lang, code):
    if code == "binance":
        mn_tk, _ = wd_limits(code)
        return f"{format(float(sget('wd_binance_min')), 'g')} USDT (≈ {mn_tk:.2f}৳)"
    s = f"{format(float(sget(f'wd_{code}_min')), 'g')}৳"
    return s.translate(_BN_REV) if lang == "bn" else s


async def start_withdraw(message, context, uid, code):
    """মাধ্যম বাছাইয়ের পর: ব্যালেন্স সর্বনিম্নের কম হলে আটকায়, নইলে নাম্বার/অ্যাড্রেস চায়।"""
    lang = get_lang(uid)
    st = get_user_stats(uid)
    min_tk, fee_tk = wd_limits(code)
    min_tk = max(min_tk, fee_tk + 0.01)
    if float(st["balance"]) < min_tk:
        await send_wd_keyboard(
            message,
            tr(lang, "wd_min_err2", min=wd_min_display(lang, code), bal=f"{float(st['balance']):.2f}"),
            lang,
        )
        return ConversationHandler.END
    context.user_data["withdraw_code"] = code
    # অ্যাডমিনকে সবসময় বাংলা নাম যায়; ইউজারকে তার ভাষার নাম দেখানো হয়
    context.user_data["withdraw_method"] = WD_ADMIN_NAME[code]
    context.user_data["withdraw_min"] = min_tk
    context.user_data["withdraw_fee"] = fee_tk
    if code == "binance":
        await message.reply_text(tr(lang, "wd_ask_binance"))
    else:
        await message.reply_text(tr(lang, "wd_ask_number", method=tr(lang, WD_TR_NAME[code])))
    return WITHDRAW_NUM


async def withdraw_entry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """উত্তোলন মেনুর কিবোর্ড বাটন (Binance/রিচার্জ/বিকাশ/নগদ) চাপলে।"""
    text = update.message.text or ""
    for code in WD_CODES:
        if WD_BTN_PATTERNS[code].match(text):
            return await start_withdraw(update.message, context, update.effective_user.id, code)
    return ConversationHandler.END


async def receive_withdraw_num(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_lang(update.effective_user.id)
    context.user_data["withdraw_info"] = update.message.text
    await update.message.reply_text(tr(lang, "wd_ask_amt"))
    return WITHDRAW_AMT


async def receive_withdraw_amt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    lang = get_lang(user.id)
    ud = context.user_data
    code = ud.get("withdraw_code", "bkash")
    try:
        amt = float((update.message.text or "").strip().translate(BN_DIGITS))
    except ValueError:
        await update.message.reply_text(tr(lang, "wd_bad_num"))
        return WITHDRAW_AMT

    min_amt, fee = wd_limits(code)
    min_amt = max(min_amt, fee + 0.01)
    if amt < min_amt:
        await update.message.reply_text(tr(lang, "wd_min_again2", min=wd_min_display(lang, code)))
        return WITHDRAW_AMT

    st = get_user_stats(user.id)
    if amt > float(st["balance"]):
        await update.message.reply_text(
            tr(lang, "wd_no_balance"), reply_markup=get_main_keyboard(lang)
        )
        return ConversationHandler.END

    st["balance"] = float(st["balance"]) - amt
    st["wd_pending"] = float(st.get("wd_pending", 0)) + amt
    save_user_stats()

    if code == "binance":
        rate = float(sget("wd_binance_rate")) or 1.0
        fee_txt = f"{format(float(sget('wd_binance_fee')), 'g')} USDT"
        net_txt = f"{max(0.0, amt / rate - float(sget('wd_binance_fee'))):.2f} USDT"
        admin_money = (
            f"পরিমাণ: {format_amount(amt)} টাকা (≈ {amt / rate:.2f} USDT)\n"
            f"➖ চার্জ: {fee_txt}\n✅ পাঠাতে হবে: {net_txt}\n"
        )
    else:
        fee_txt = f"{format(fee, 'g')} BDT"
        net_txt = f"{format(amt - fee, 'g')} BDT"
        admin_money = (
            f"পরিমাণ: {format_amount(amt)} টাকা\n"
            f"➖ চার্জ: {format(fee, 'g')} টাকা\n✅ পাঠাতে হবে: {format(amt - fee, 'g')} টাকা\n"
        )

    _wd_dups = wd_dup_users(user.id, ud.get("withdraw_info"))
    text = (
        "💸 উইথড্র রিকোয়েস্ট\n"
        f"ইউজার: {esc(user.first_name)} (<code>{user.id}</code>)\n"
        f"মাধ্যম: {esc(ud.get('withdraw_method', ''))}\n"
        + admin_money
        + f"তথ্য: <code>{esc(ud.get('withdraw_info'))}</code>"
    )
    if _wd_dups:
        text += (
            f"\n\n⚠️ <b>ডুপ্লিকেট নম্বর সন্দেহ!</b> এই তথ্য আগে {len(_wd_dups)} টি আলাদা ইউজার আইডি দিয়ে এসেছে: "
            + ", ".join(f"<code>{u}</code>" for u in _wd_dups[:5])
        )
    review_kb = InlineKeyboardMarkup([[
        ibtn("❌ বাতিল (ফেরত)", callback_data=f"wdx:{user.id}:{amt:.2f}", style=RED),
        ibtn("✅ পেমেন্ট হয়েছে", callback_data=f"wdok:{user.id}:{amt:.2f}", style=GREEN),
    ]])
    sent_adm = await notify_admin(context, text, reply_markup=review_kb)
    wd_record(user, ud, amt, sent_adm.message_id if sent_adm else None, dup=_wd_dups)
    await update.message.reply_text(
        tr(lang, "wd_ok2", amt=format_amount(amt), fee=fee_txt, net=net_txt),
        reply_markup=get_main_keyboard(lang),
    )
    return ConversationHandler.END


_wd_done = set()


async def wd_review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """উইথড্র রিকোয়েস্টের নিচের বাটন: ✅ পেমেন্ট হয়েছে / ❌ বাতিল (টাকা ফেরত)।"""
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        await query.answer()
        return
    try:
        code, uid_s, amt_s = query.data.split(":")
        tid, amt = int(uid_s), float(amt_s)
    except Exception:
        await query.answer()
        return
    key = (query.message.chat_id, query.message.message_id)
    if key in _wd_done:
        await query.answer("এই রিকোয়েস্ট আগেই সম্পন্ন করা হয়েছে।", show_alert=True)
        return
    _e = wd_lookup(tid, amt, query.message.message_id)
    if _e is not None and _e["st"] != "pending":
        await query.answer("এই রিকোয়েস্ট আগেই সম্পন্ন করা হয়েছে।", show_alert=True)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    _wd_done.add(key)
    wd_set_status(_e, "paid" if code == "wdok" else "cancelled")

    st = get_user_stats(tid)
    st["wd_pending"] = max(0.0, float(st.get("wd_pending", 0)) - amt)
    if code == "wdok":
        st["total_withdrawn"] = float(st.get("total_withdrawn", 0)) + amt
        save_user_stats()
        await safe_send(context, tid, tr(get_lang(tid), "wd_paid", amt=format_amount(amt)))
        result = "✅ <b>পেমেন্ট হয়েছে</b> (ইউজারকে মেসেজ গেছে)"
        await query.answer("✅ পেমেন্ট সম্পন্ন")
    else:
        st["balance"] = float(st.get("balance", 0)) + amt
        save_user_stats()
        await safe_send(context, tid, tr(get_lang(tid), "wd_rejected", amt=format_amount(amt)))
        result = "❌ <b>বাতিল করা হয়েছে</b> (টাকা ব্যালেন্সে ফেরত গেছে)"
        await query.answer("❌ বাতিল, টাকা ফেরত")
    try:
        if query.message.caption is not None:
            await query.edit_message_caption(
                caption=(query.message.caption_html or "") + "\n\n" + result,
                parse_mode="HTML", reply_markup=None,
            )
        else:
            await query.edit_message_text(
                text=(query.message.text_html or "") + "\n\n" + result,
                parse_mode="HTML", reply_markup=None,
            )
    except Exception:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass


# ============ কাজের স্ক্রিনশট জমা ============
async def ask_proof(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_lang(update.effective_user.id)
    if not context.user_data.get("current_task_text"):
        await update.message.reply_text(
            tr(lang, "no_active_task"),
            reply_markup=get_main_keyboard(lang),
        )
        return ConversationHandler.END
    await update.message.reply_text(tr(lang, "ask_screenshot"))
    return PROOF_SUBMIT


async def check_referral_bonus(context, user_id):
    """শর্ত: নতুন ইউজারের নির্ধারিত সংখ্যক (ডিফল্ট ৪টি) জিমেইল অ্যাডমিন "সম্পূর্ণ" করলে তবেই রেফারকারী বোনাস পায়।
    রিজেক্ট করা জিমেইল গোনা হয় না।
    সংখ্যা /setrefgmail দিয়ে বদলানো যায়; বোনাসের পরিমাণ অ্যাডমিন সেটিং (referral_bonus) থেকে আসে।"""
    st = get_user_stats(user_id)
    need = int(settings.get("referral_gmail_required", 4))
    if st.get("ref_bonus_paid") or st.get("gmail_completed", 0) < need:
        return
    rid = st.get("referred_by")
    if not rid:
        return
    st["ref_bonus_paid"] = True
    bonus = float(settings.get("referral_bonus", 5))
    rst = get_user_stats(rid)
    rst["balance"] += bonus
    rst["ref_earnings"] += bonus
    rst["total_income"] = float(rst.get("total_income", 0)) + bonus
    ledger_add("expense", bonus, "রেফারেল বোনাস", auto=True)
    save_user_stats()
    await safe_send(
        context, rid, tr(get_lang(rid), "ref_bonus", amt=format_amount(bonus))
    )


_gmail_review_done = set()


# ============ নষ্ট অ্যাকাউন্টের পরিচয় (জিমেইল) ============
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
GMAIL_LABEL_RE = re.compile(
    r"(?:user\s*name|username|gmail|e-?mail|ইউজার\s*নেম|ইউজারনেম|জিমেইল|ইমেইল)\s*[:：=\-]\s*([A-Za-z0-9._%+@-]{3,60})",
    re.I,
)


def extract_ident_from_text(kind, text):
    """অ্যাডমিনের কাছে আসা জমার লেখা থেকে জিমেইল বের করে (না পেলে None)।"""
    text = text or ""
    if "কাজের বিবরণ:" in text:
        text = text.split("কাজের বিবরণ:", 1)[1]
    if kind == "gmail":
        m = EMAIL_RE.search(text)
        if m:
            return m.group(0)
        m = GMAIL_LABEL_RE.search(text)
        return m.group(1).strip(".,;") if m else None
    return None


def pull_ident(kind, text):
    """অ্যাডমিনের কমান্ডের লেখা থেকে জিমেইল আলাদা করে। return: (জিমেইল বা None, বাকি লেখা)"""
    text = text or ""
    for tok in text.split():
        t = tok.strip(".,;:()")
        if kind == "gmail" and EMAIL_RE.fullmatch(t):
            return t, text.replace(tok, "", 1).strip()
    return None, text


TASK_PRICE_KEY = {"gmail": "gmail_price"}
SELL_PRICE_KEY = {"gmail": "sell_gmail_price"}


def approve_label(kind, ident):
    """মেসেজে দেখানো পরিচয়: জিমেইলের ইউজারনেম (@gmail.com ছাড়া)।"""
    if not ident:
        return "অ্যাকাউন্ট"
    return ident.split("@")[0]


def acc_line(lang, kind, ident):
    return tr(lang, "bad_acc_" + kind, x=ident) if ident else ""


# ইউজার কোন কোন অ্যাকাউন্ট জমা দিয়েছে (রিভিউ হওয়ার আগ পর্যন্ত) — কমান্ডে পরিচয় না দিলে ১টাই থাকলে সেটা ধরা হয়
def sub_add(st, kind, ident):
    if not ident:
        return
    lst = st.setdefault("subs_" + kind, [])
    lst.append(ident)
    del lst[:-30]


def sub_remove(st, kind, ident):
    lst = st.get("subs_" + kind, [])
    if ident in lst:
        lst.remove(ident)


def sub_single(st, kind):
    lst = st.get("subs_" + kind, [])
    return lst[0] if len(lst) == 1 else None


async def _user_label(context, user_id, st):
    name = st.get("name") or ""
    uname = st.get("username") or ""
    try:
        chat = await context.bot.get_chat(user_id)
        name = chat.full_name or chat.first_name or name
        uname = chat.username or uname
    except Exception:
        pass
    label = (
        f"👤 নাম: {html.escape(name) if name else 'অজানা'}\n"
        f"🆔 আইডি: <code>{user_id}</code>\n"
        + (f"🔗 ইউজারনেম: @{html.escape(uname)}\n" if uname else "")
    )
    return label


async def gmail_review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """অ্যাডমিনের কাছে আসা জিমেইল জমার নিচের ❌ রিজেক্ট / ✅ সম্পূর্ণ বাটনের কাজ।"""
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        await query.answer()
        return
    try:
        code, uid_s = query.data.split(":")
        tid = int(uid_s)
        prefix = code[:2]                     # gm
        action = code[2:]                     # ok / x
        kind = {"gm": "gmail"}[prefix]
    except Exception:
        await query.answer()
        return

    key = (query.message.chat_id, query.message.message_id)
    if key in _gmail_review_done:
        await query.answer("এই জমাটি আগেই সম্পন্ন করা হয়েছে।", show_alert=True)
        return
    if bulk_already_done(tid, kind, extract_ident_from_text(kind, query.message.caption or query.message.text)):
        _gmail_review_done.add(key)
        await query.answer("এই জমাটি বাল্ক রিভিউতে আগেই সম্পন্ন হয়েছে।", show_alert=True)
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        return
    _gmail_review_done.add(key)

    st = get_user_stats(tid)
    if st["pending"] > 0:
        st["pending"] -= 1
    ident = extract_ident_from_text(kind, query.message.caption or query.message.text)
    sub_remove(st, kind, ident)
    update_log_status(tid, kind, ident, "ok" if action == "ok" else "bad")

    final_markup = None
    if action == "ok":
        st["completed"] += 1
        # সম্পূর্ণ করা কাজ পরে /add দিলে আবার গোনা হবে না (সব ধরনের কাজের জন্য)
        st["gmail_credit"] = st.get("gmail_credit", 0) + 1
        if kind == "gmail":
            # শুধু জিমেইল রেফার বোনাসের হিসাবে গোনা হয়
            st["gmail_completed"] = st.get("gmail_completed", 0) + 1
        # কাজের দাম সরাসরি ব্যালেন্সে যোগ
        price = float(sget(TASK_PRICE_KEY[kind]))
        st["balance"] = float(st.get("balance", 0)) + price
        st["total_income"] = float(st.get("total_income", 0)) + price
        st["has_completed_first_task"] = True
        save_user_stats()
        await safe_send(
            context, tid,
            tr(get_lang(tid), "task_approved", x=approve_label(kind, ident), amt=f"{price:.2f}"),
        )
        if kind == "gmail":
            await check_referral_bonus(context, tid)
        result = f"✅ <b>সম্পূর্ণ করা হয়েছে</b> (+{price:.2f} টাকা ব্যালেন্সে গেছে, ইউজারকে মেসেজ গেছে)"
        final_markup = late_bad_markup(prefix, tid)  # পরে অ্যাকাউন্ট নষ্ট হলে এই বাটন চাপবেন
        await query.answer("✅ সম্পূর্ণ করা হয়েছে")
    else:
        save_user_stats()
        bad_text = tr(get_lang(tid), kind + "_bad")
        if ident:
            bad_text += "\n\n" + acc_line(get_lang(tid), kind, ident)
        await safe_send(context, tid, bad_text)
        result = "❌ <b>রিজেক্ট করা হয়েছে</b> (ইউজারকে মেসেজ গেছে)"
        if ident:
            result += f"\n🆔 {esc(ident)}"
        await query.answer("❌ রিজেক্ট করা হয়েছে")

    try:
        if query.message.caption is not None:
            await query.edit_message_caption(
                caption=(query.message.caption_html or "") + "\n\n" + result,
                parse_mode="HTML",
                reply_markup=final_markup,
            )
        else:
            await query.edit_message_text(
                text=(query.message.text_html or "") + "\n\n" + result,
                parse_mode="HTML",
                reply_markup=final_markup,
            )
    except Exception:
        try:
            await query.edit_message_reply_markup(reply_markup=final_markup)
        except Exception:
            pass


# ============ সম্পূর্ণ করার পরে অ্যাকাউন্ট নষ্ট হলে ============
# "✅ সম্পূর্ণ" চাপার পর কাজটি ইউজারের গণনায় (জিমেইল সেল) উঠে যায়।
# পরে অ্যাকাউন্ট নষ্ট হলে এখান থেকে ইউজারকে জানিয়ে সেই গণনা আবার কমিয়ে দেওয়া যায়।
_late_bad_done = set()
LATE_KIND = {"gm": "gmail"}
LATE_LABEL = {"gmail": "জিমেইল"}


def late_bad_markup(prefix, tid):
    return InlineKeyboardMarkup([[
        ibtn("⚠️ পরে নষ্ট হয়েছে", callback_data=f"{prefix}bad:{tid}", style=RED),
    ]])


async def apply_late_bad(context, tid, kind, cut_amt=0.0, note="", ident=None):
    """সম্পূর্ণ করা কাজ পরে নষ্ট: গণনা কমায়, (ইচ্ছে হলে) টাকা কাটে, ইউজারকে জানায়। return: অ্যাডমিনের জন্য সারাংশ।"""
    st = get_user_stats(tid)
    update_log_status(tid, kind, ident, "late")
    if st.get("completed", 0) > 0:
        st["completed"] -= 1
    if st.get("gmail_credit", 0) > 0:
        st["gmail_credit"] -= 1
    if kind == "gmail":
        st["gmail_completed"] = max(0, int(st.get("gmail_completed", 0)) - 1)
    cut_done = 0.0
    if cut_amt > 0:
        cut_done = min(cut_amt, float(st.get("balance", 0)))
        st["balance"] = max(0.0, float(st.get("balance", 0)) - cut_amt)
        st["total_income"] = max(0.0, float(st.get("total_income", 0)) - cut_amt)
    save_user_stats()
    profit_mark_late_cut(tid, kind, ident, cut_done)

    lang = get_lang(tid)
    text = tr(lang, "late_bad_" + kind)
    if ident:
        text += "\n\n" + acc_line(lang, kind, ident)
    if cut_amt > 0:
        text += "\n" + tr(lang, "late_bad_cut", amt=format_amount(cut_amt))
    if note:
        text += f"\n\n📝 এডমিনের বার্তা:\n{note}"
    sent = await safe_send(context, tid, text)

    out = (
        f"⚠️ {LATE_LABEL[kind]} কাজ পরে নষ্ট হিসেবে চিহ্নিত।\n"
        f"📉 ইউজারের মোট সম্পূর্ণ: {st['completed']} টি"
    )
    if kind == "gmail":
        out += f" | জিমেইল সেল: {st['gmail_completed']} টি"
    if cut_amt > 0:
        out += f"\n💸 কাটা হয়েছে: {format_amount(cut_amt)} টাকা (বর্তমান ব্যালেন্স: {format_amount(st['balance'])})"
    out += "\n🔔 ইউজারকে জানানো হয়েছে।" if sent else "\n❌ ইউজারকে মেসেজ পাঠানো যায়নি।"
    return out


async def late_bad_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """সম্পূর্ণ করা মেসেজের নিচের ⚠️ পরে নষ্ট হয়েছে বাটন (নিশ্চিত করার ধাপসহ)।"""
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        await query.answer()
        return
    try:
        code, uid_s = query.data.split(":")
        tid = int(uid_s)
        prefix = code[:2]
        action = code[2:]            # bad / badyes / badno
        kind = LATE_KIND[prefix]
    except Exception:
        await query.answer()
        return

    if action == "bad":
        await query.answer()
        await query.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup([[
            ibtn("✅ হ্যাঁ, নষ্ট", callback_data=f"{prefix}badyes:{tid}", style=RED),
            ibtn("↩️ না", callback_data=f"{prefix}badno:{tid}", style=GREEN),
        ]]))
        return
    if action == "badno":
        await query.answer()
        await query.edit_message_reply_markup(reply_markup=late_bad_markup(prefix, tid))
        return

    key = ("late", query.message.chat_id, query.message.message_id)
    if key in _late_bad_done:
        await query.answer("এটি আগেই নষ্ট হিসেবে করা হয়েছে।", show_alert=True)
        return
    _late_bad_done.add(key)
    ident = extract_ident_from_text(kind, query.message.caption or query.message.text)
    summary = await apply_late_bad(context, tid, kind, cut_amt=float(sget(TASK_PRICE_KEY[kind])), ident=ident)
    await query.answer("⚠️ নষ্ট হিসেবে চিহ্নিত, ইউজারকে জানানো হয়েছে")
    result = "⚠️ <b>পরে নষ্ট হয়েছে</b> (ইউজারকে মেসেজ গেছে, গণনা কমানো হয়েছে)"
    try:
        if query.message.caption is not None:
            await query.edit_message_caption(
                caption=(query.message.caption_html or "") + "\n\n" + result,
                parse_mode="HTML", reply_markup=None,
            )
        else:
            await query.edit_message_text(
                text=(query.message.text_html or "") + "\n\n" + result,
                parse_mode="HTML", reply_markup=None,
            )
    except Exception:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
    await context.bot.send_message(chat_id=ADMIN_ID, text=summary)


def make_late_bad_handler(kind, usage):
    """/badg [User_ID] [জিমেইল] [টাকা] [কারণ] — জিমেইল, টাকা, কারণ সবই ইচ্ছেমতো"""
    async def handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != ADMIN_ID:
            return
        raw = (update.message.text or "").split(maxsplit=2)
        try:
            tid = int(raw[1])
        except (IndexError, ValueError):
            ex = {"gmail": "abc@gmail.com"}[kind]
            await update.message.reply_text(
                f"ব্যবহার: {usage} [User_ID] [{ex}]\n"
                f"টাকাও কাটতে: {usage} [User_ID] {ex} 20\n"
                f"কারণসহ: {usage} [User_ID] {ex} 20 কারণ লেখা  (টাকা না কাটলে 0 দিন)\n\n"
                f"ফল: কাজটি ইউজারের সম্পূর্ণ/সেল গণনা থেকে বাদ যাবে এবং ইউজার নষ্ট অ্যাকাউন্টের পরিচয়সহ মেসেজ পাবে।"
            )
            return
        rest = raw[2] if len(raw) > 2 else ""
        ident, rest = pull_ident(kind, rest)
        amt, note = 0.0, ""
        rp = rest.split(maxsplit=1)
        if rp:
            try:
                amt = max(0.0, float(rp[0]))
                note = rp[1].strip() if len(rp) > 1 else ""
            except ValueError:
                note = rest.strip()
        summary = await apply_late_bad(context, tid, kind, amt, note, ident)
        await update.message.reply_text(summary)

    return handler


late_bad_gmail = make_late_bad_handler("gmail", "/badg")


async def receive_proof(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    lang = get_lang(user.id)

    if not update.message.photo:
        await update.message.reply_text(tr(lang, "need_photo"))
        return PROOF_SUBMIT

    photo = update.message.photo[-1].file_id
    st = get_user_stats(user.id)
    st["pending"] += 1

    ttype = context.user_data.get("current_task_type", "gmail")
    tdesc = context.user_data.get("current_task_text", "বিবরণ নেই")
    _dups = []
    if ttype == "gmail":
        st["gmail_submitted"] = st.get("gmail_submitted", 0) + 1
        _gid = extract_ident_from_text("gmail", tdesc)
        sub_add(st, "gmail", _gid)
        _dups = find_dup_submissions("gmail", _gid)
        log_submission(user, "gmail", _gid, dup=bool(_dups))
    save_user_stats()

    if ttype == "gmail" and tdesc in gmail_tasks:
        gmail_tasks.remove(tdesc)
        save_json_file(GMAIL_FILE, gmail_tasks)

    text = (
        "📩 স্ক্রিনশট জমা হয়েছে\n"
        f"ইউজার: {esc(user.first_name)} (<code>{user.id}</code>)\n"
        f"কাজের বিবরণ:\n{esc(tdesc[:(420 if _dups else 600)])}"
    )
    if _dups:
        text = dup_warning_text("gmail", _dups) + "\n\n" + text
    review_kb = None
    if ttype == "gmail":
        review_kb = InlineKeyboardMarkup([[
            ibtn("❌ রিজেক্ট", callback_data=f"gmx:{user.id}", style=RED),
            ibtn("✅ সম্পূর্ণ", callback_data=f"gmok:{user.id}", style=GREEN),
        ]])
    await notify_admin(context, text, photo=photo, reply_markup=review_kb)
    clear_task_state(context)
    await update.message.reply_text(tr(lang, "shot_ok"), reply_markup=get_main_keyboard(lang))
    return ConversationHandler.END


BN_DIGITS = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")


# ============ ক্যান্সেল / রাউটিং ============
async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lang = get_lang(update.effective_user.id)
    await update.message.reply_text(tr(lang, "cancelled"), reply_markup=get_main_keyboard(lang))
    return ConversationHandler.END


async def cancel_and_route(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """কনভারসেশনের মাঝে মেনু বাটন চাপলে সেটা চালু করে দেয়।"""
    if update.message.text in SUBMIT_TEXTS:
        return await ask_proof(update, context)
    await handle_text_messages(update, context)
    return ConversationHandler.END


async def setup_menu_commands(application):
    """চ্যাটবক্সের পাশের ☰ বাটনে কমান্ড লিস্ট দেখানোর জন্য।"""
    user_commands = [
        BotCommand("start", "বট শুরু করুন"),
        BotCommand("profile", "👤 আমার প্রোফাইল ও ইতিহাস"),
    ]
    admin_commands = [
        BotCommand("start", "বট শুরু করুন"),
        BotCommand("admin", "🛠️ অ্যাডমিন প্যানেল (সবকিছু বাটন দিয়ে)"),
        BotCommand("prices", "⚙️ দাম, উইথড্র লিমিট ও সাপোর্ট আইডি বদলান"),
        BotCommand("setprice", "✏️ কমান্ডে দাম বদলান (যেমন: /setprice old 12)"),
        BotCommand("wdicon", "উইথড্র বাটনে লোগো বসান"),
        BotCommand("backup", "💾 সব ইউজারের ডাটা এক ফাইলে ডাউনলোড করুন"),
        BotCommand("info", "ইউজারের ব্যালেন্স/কাজ/রেফার দেখুন"),
        BotCommand("users", "মোট ইউজার ও কাজের সংখ্যা"),
        BotCommand("activity", "👥 সক্রিয়/নিষ্ক্রিয় ইউজার, তালিকা ও মেসেজ"),
        BotCommand("add", "ইউজারের ব্যালেন্স যোগ করুন"),
        BotCommand("cut", "ইউজারের ব্যালেন্স কাটুন"),
        BotCommand("refund", "ইউজারকে টাকা ফেরত দিন (মেসেজসহ)"),
        BotCommand("cutnotice", "টাকা কাটলে ইউজারকে মেসেজ যাবে কি না (on/off)"),
        BotCommand("setrefgmail", "রেফার বোনাসের জন্য কয়টি জিমেইল লাগবে"),
        BotCommand("msg", "ইউজারকে মেসেজ (ভয়েস/ভিডিও পাঠিয়ে ক্যাপশনেও চলে)"),
        BotCommand("aimsg", "ইউজারকে \"Ai মেসেজ ⚡\" হেডিং সহ মেসেজ পাঠান"),
        BotCommand("block", "ইউজারকে ব্লক করুন"),
        BotCommand("unblock", "ইউজারকে আনব্লক করুন"),
        BotCommand("addtask", "জিমেইল কাজ যোগ করুন"),
        BotCommand("cleartasks", "সব জিমেইল কাজ মুছুন"),
        BotCommand("report", "📊 কে আজ কয়টি অ্যাকাউন্ট খুলেছে (তারিখ ধরে দেখুন/মুছুন)"),
        BotCommand("bulk", "📥 একসাথে অনেক কাজ অনুমোদন/রিজেক্ট"),
        BotCommand("fraud", "🛡️ ডুপ্লিকেট/ফ্রড সন্দেহের তালিকা"),
        BotCommand("dailyreport", "🗓️ এখনই ডেইলি রিপোর্ট দেখুন"),
        BotCommand("reporttime", "⏰ ডেইলি রিপোর্টের সময় (যেমন: /reporttime 23:30)"),
        BotCommand("badg", "⚠️ সম্পূর্ণ জিমেইল পরে নষ্ট — ইউজারকে জানান ও গণনা কমান"),
        BotCommand("showprices", "বর্তমান সব দাম দেখুন"),
        BotCommand("setsupportuser", "সাপোর্ট ইউজারনেম বদলান"),
        BotCommand("setsupportmsg", "সাপোর্ট বাটনের পুরো বার্তা কাস্টম করুন"),
        BotCommand("resetsupportmsg", "সাপোর্ট বার্তা ডিফল্টে ফেরান"),
        BotCommand("setreferraltext", "রেফারেল বার্তায় অতিরিক্ত লেখা যোগ করুন"),
        BotCommand("clearreferraltext", "রেফারেলের অতিরিক্ত লেখা মুছুন"),
        BotCommand("rejectg", "জিমেইল রিজেক্ট (সাথে কারণ/ছবি পাঠানো যায়)"),
        BotCommand("bc", "সবাইকে শুধু আপনার মেসেজটিই পাঠান (রিপ্লাই দিয়ে /bc)"),
        BotCommand("paid", "⚠️ ছবির ক্যাপশনে লিখুন: পেমেন্ট প্রুফ পাঠাতে"),
        BotCommand("online", "সব ইউজারকে অনলাইন নোটিশ"),
        BotCommand("notice", "সব ইউজারকে নোটিশ (ভিডিও/ভয়েস পাঠিয়ে ক্যাপশনেও চলে)"),
    ]
    application.create_task(auto_backup_loop(application))
    application.create_task(daily_report_loop(application))
    if os.getenv("RENDER") and not MONGODB_URI:
        try:
            await application.bot.send_message(
                ADMIN_ID,
                "⚠️ MONGODB_URI সেট করা নেই! Render রিস্টার্ট বা আপডেটে সব ইউজারের "
                "ব্যালেন্স মুছে যাবে। এখনই MongoDB সেট করুন।",
            )
        except Exception:
            pass
    await application.bot.set_my_commands(user_commands, scope=BotCommandScopeDefault())
    await application.bot.set_my_commands(
        admin_commands, scope=BotCommandScopeChat(chat_id=ADMIN_ID)
    )


# ============ টেলিগ্রাম বিজনেস (Chat Automation) অটো-রিপ্লাই ============
# কেউ আপনার প্রাইভেট চ্যাটে মেসেজ দিলে (আপনি সম্প্রতি ওই চ্যাটে রিপ্লাই না দিয়ে থাকলে)
# শুধুমাত্র নিচের একটি মেসেজই যাবে। অন্য কোনো উত্তর যাবে না।
# দরকার: python-telegram-bot ২১.১ বা নতুন ভার্সন।
BUSY_AUTO_REPLY = (
    "আসসালামু আলাইকুম। ✨ ধন্যবাদ। 🤠 আমি এই মুহূর্তে ব্যস্ত আছি, ফ্রি হয়েই উত্তর দিচ্ছি। 😊⏳"
)
# একই চ্যাটে এই মেসেজ কতক্ষণ পর পর যাবে (সেকেন্ড); ঘন ঘন মেসেজ দিলেও স্প্যাম হবে না
BIZ_COOLDOWN = int(os.getenv("BIZ_COOLDOWN") or 600)
# আপনি নিজে ওই চ্যাটে রিপ্লাই দিলে এত সেকেন্ড বট চুপ থাকবে
BIZ_OWNER_ACTIVE_SECONDS = int(os.getenv("BIZ_OWNER_ACTIVE_SECONDS") or 900)

_biz_owner_cache = {}   # business_connection_id -> মালিকের user id
_biz_owner_last = {}    # chat_id -> আপনি সর্বশেষ কখন ওই চ্যাটে মেসেজ দিয়েছেন
_biz_last_reply = {}    # chat_id -> সর্বশেষ অটো-রিপ্লাইয়ের সময়
_biz_seen = {}          # (chat_id, message_id) -> একই মেসেজে দুবার রিপ্লাই ঠেকাতে


async def _biz_send(bot, chat_id, text, connection_id):
    """business_connection_id দিয়ে মেসেজ পাঠায় (পুরনো PTB তে api_kwargs দিয়ে চেষ্টা করে)।"""
    try:
        await bot.send_message(chat_id=chat_id, text=text, business_connection_id=connection_id)
    except TypeError:
        await bot.send_message(
            chat_id=chat_id, text=text, api_kwargs={"business_connection_id": connection_id}
        )


async def _biz_owner_id(bot, connection_id):
    """এই কানেকশনের মালিক (আপনি) কে — যাতে আপনার নিজের মেসেজে বট রিপ্লাই না দেয়।"""
    if connection_id in _biz_owner_cache:
        return _biz_owner_cache[connection_id]
    try:
        conn = await bot.get_business_connection(connection_id)
        _biz_owner_cache[connection_id] = conn.user.id
        return conn.user.id
    except Exception as e:
        logging.warning("Business connection lookup failed: %s", e)
        return None


def _biz_cleanup(now):
    if len(_biz_seen) > 2000:
        for k in [k for k, ts in _biz_seen.items() if now - ts > 3600]:
            _biz_seen.pop(k, None)
    if len(_biz_last_reply) > 2000:
        for k in [k for k, ts in _biz_last_reply.items() if now - ts > 86400]:
            _biz_last_reply.pop(k, None)


async def handle_business_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.business_message
    conn_id = getattr(msg, "business_connection_id", None)
    sender = msg.from_user
    chat_id = msg.chat.id
    now = time.time()

    if not conn_id or not sender:
        return

    # ১) আপনার নিজের মেসেজ: রিপ্লাই নয়, শুধু মনে রাখি আপনি কথা বলছেন
    owner_id = await _biz_owner_id(context.bot, conn_id)
    if sender.id == ADMIN_ID or (owner_id is not None and sender.id == owner_id):
        _biz_owner_last[chat_id] = now
        return

    # ২) বট বা ব্লক করা ইউজারকে রিপ্লাই নয়
    if sender.is_bot or sender.id in blocked_users:
        return

    # ৩) আপনি সম্প্রতি রিপ্লাই দিয়ে থাকলে চুপ
    if now - _biz_owner_last.get(chat_id, 0) < BIZ_OWNER_ACTIVE_SECONDS:
        return

    # ৪) একই মেসেজে দুবার রিপ্লাই ঠেকানো
    key = (chat_id, msg.message_id)
    if key in _biz_seen:
        return
    _biz_seen[key] = now
    _biz_cleanup(now)

    # ৫) স্প্যাম ঠেকাতে কুলডাউন
    if now - _biz_last_reply.get(chat_id, 0) < BIZ_COOLDOWN:
        return
    _biz_last_reply[chat_id] = now
    try:
        await _biz_send(context.bot, chat_id, BUSY_AUTO_REPLY, conn_id)
    except Exception as e:
        _biz_last_reply.pop(chat_id, None)
        logging.error("Business reply failed (chat %s): %s", chat_id, e)


async def business_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """সবার আগে (group=-5) চলে। শুধু বিজনেস আপডেট ধরে সামলায় এবং বাকি হ্যান্ডলার থামিয়ে দেয়;
    সাধারণ আপডেটে কিছুই করে না, তাই বটের বাকি সব ফিচার আগের মতোই চলে।"""
    bc = getattr(update, "business_connection", None)
    if bc is not None:
        try:
            _biz_owner_cache[bc.id] = bc.user.id
        except Exception as e:
            logging.warning("Business connection update error: %s", e)
        raise ApplicationHandlerStop

    if getattr(update, "business_message", None) is not None:
        try:
            await handle_business_message(update, context)
        except ApplicationHandlerStop:
            raise
        except Exception as e:
            logging.error("Business message error: %s", e)
        raise ApplicationHandlerStop

    if (
        getattr(update, "edited_business_message", None) is not None
        or getattr(update, "deleted_business_messages", None) is not None
    ):
        raise ApplicationHandlerStop


# ============ মেইন ============
# ============ 💸 উইথড্র তালিকা + 🧑‍💻 কাজের ইতিহাস (অ্যাডমিন প্যানেল) ============
WD_FILTERS = {
    "p": "⏳ অপেক্ষায়",
    "d": "✅ পেমেন্ট হয়েছে",
    "x": "❌ বাতিল",
    "a": "📋 সব",
}
WD_FILTER_STATUS = {
    "p": ("pending",),
    "d": ("paid",),
    "x": ("cancelled",),
    "a": ("pending", "paid", "cancelled"),
}
WD_ST_ICON = {"pending": "⏳", "paid": "✅", "cancelled": "❌"}
WD_PAGE_SIZE = 6
WORK_PAGE_LIMIT = 3300
WORK_SPECS = (("today", "📅 আজ"), ("yest", "গতকাল"), ("7", "৭ দিন"), ("all", "সব"))


# ---- উইথড্র রেকর্ড ----
def wd_record(user, ud, amt, mid, dup=None):
    """ইউজার উইথড্র রিকোয়েস্ট দিলে স্থায়ী তালিকায় তোলে।"""
    n = bd_now()
    nid = max((e["id"] for e in withdraw_log), default=0) + 1
    withdraw_log.append({
        "id": nid,
        "t": n.isoformat(timespec="seconds"),
        "u": user.id,
        "n": getattr(user, "full_name", None) or getattr(user, "first_name", None) or "",
        "un": getattr(user, "username", None) or "",
        "m": ud.get("withdraw_method", ""),
        "a": float(amt),
        "info": str(ud.get("withdraw_info") or ""),
        "st": "pending",
        "mid": mid,
        **({"dup": list(dup)} if dup else {}),
    })
    if len(withdraw_log) > 3000:
        del withdraw_log[: len(withdraw_log) - 3000]
    save_json_file(WITHDRAW_FILE, withdraw_log)
    return nid


def wd_lookup(uid, amt, mid=None):
    """অ্যাডমিন মেসেজের আইডি দিয়ে রেকর্ড খোঁজে; পুরনো রিকোয়েস্টে না পেলে একই ইউজার+টাকার অপেক্ষমাণটা।"""
    if mid is not None:
        for e in withdraw_log:
            if e.get("mid") == mid:
                return e
    for e in withdraw_log:
        if e["u"] == uid and abs(float(e["a"]) - float(amt)) < 0.01 and e["st"] == "pending":
            return e
    return None


def wd_set_status(entry, status):
    if entry is None:
        return
    entry["st"] = status
    entry["pt"] = bd_now().isoformat(timespec="seconds")
    save_json_file(WITHDRAW_FILE, withdraw_log)


def wd_when(e):
    t = e.get("t", "")
    return f"{t[5:10]} {t[11:16]}"


def adm_wd_text(flt, page):
    sts = WD_FILTER_STATUS.get(flt, WD_FILTER_STATUS["p"])
    items = [e for e in withdraw_log if e["st"] in sts]
    items.sort(key=lambda e: e["id"], reverse=(flt != "p"))  # অপেক্ষমাণ: পুরনোটা আগে
    pages = max(1, (len(items) + WD_PAGE_SIZE - 1) // WD_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    chunk = items[page * WD_PAGE_SIZE:(page + 1) * WD_PAGE_SIZE]

    pend = [e for e in withdraw_log if e["st"] == "pending"]
    pend_sum = sum(float(e["a"]) for e in pend)
    paid = [e for e in withdraw_log if e["st"] == "paid"]
    today = bd_now().strftime("%Y-%m-%d")
    paid_today = sum(float(e["a"]) for e in paid if e.get("pt", "")[:10] == today)
    out = [
        f"💸 <b>উইথড্র রিকোয়েস্ট — {WD_FILTERS[flt]}</b>",
        f"⏳ অপেক্ষায়: <b>{len(pend)}</b> টি (মোট <b>{adm_num(pend_sum)}</b> টাকা)",
        f"✅ আজ পেমেন্ট দেওয়া: <b>{adm_num(paid_today)}</b> টাকা",
        "━━━━━━━━━━━━━━━━━━",
    ]
    if not chunk:
        out.append("\n📭 এই তালিকায় কিছু নেই।")
    for e in chunk:
        who = esc(e.get("n") or "অজানা") + (f" (@{esc(e['un'])})" if e.get("un") else "")
        out.append(
            f"\n<b>#{e['id']}</b> {WD_ST_ICON.get(e['st'], '')} <b>{adm_num(e['a'])} টাকা</b> — {esc(e.get('m', ''))}\n"
            f"👤 {who} <code>{e['u']}</code>\n"
            f"📱 <code>{esc(e.get('info', ''))}</code>"
            + (" ⚠️ ডুপ্লিকেট নম্বর" if e.get("dup") else "") + "\n"
            f"🕒 {wd_when(e)}"
        )
    if pages > 1:
        out.append(f"\n📄 পৃষ্ঠা {page + 1}/{pages}")
    return "\n".join(out), chunk, page, pages


def adm_wd_markup(flt, chunk, page, pages):
    rows = []
    for e in chunk:
        if e["st"] == "pending":
            rows.append([
                ibtn(f"✅ #{e['id']} পেমেন্ট হয়েছে", f"adm:wp:{e['id']}:{flt}", GREEN),
                ibtn(f"❌ #{e['id']} বাতিল", f"adm:wc:{e['id']}:{flt}", RED),
            ])
    rows.append([
        ibtn(label, f"adm:wl:{k}:0", BLUE if k == flt else None)
        for k, label in WD_FILTERS.items()
    ])
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(ibtn("◀️ আগে", f"adm:wl:{flt}:{page - 1}"))
        if page < pages - 1:
            nav.append(ibtn("পরে ▶️", f"adm:wl:{flt}:{page + 1}"))
        rows.append(nav)
    rows.append([ibtn("🏠 মেইন মেনু", "adm:home")])
    return InlineKeyboardMarkup(rows)


async def adm_wd_apply(context, entry, paid):
    """প্যানেল থেকে পেমেন্ট হয়েছে / বাতিল — আগের বাটনের হুবহু হিসাব।"""
    tid, amt = entry["u"], float(entry["a"])
    st = get_user_stats(tid)
    st["wd_pending"] = max(0.0, float(st.get("wd_pending", 0)) - amt)
    if paid:
        st["total_withdrawn"] = float(st.get("total_withdrawn", 0)) + amt
        save_user_stats()
        await safe_send(context, tid, tr(get_lang(tid), "wd_paid", amt=format_amount(amt)))
    else:
        st["balance"] = float(st.get("balance", 0)) + amt
        save_user_stats()
        await safe_send(context, tid, tr(get_lang(tid), "wd_rejected", amt=format_amount(amt)))
    wd_set_status(entry, "paid" if paid else "cancelled")
    mid = entry.get("mid")
    if mid:
        # আগের মেসেজের বাটন সরিয়ে দিই, যাতে দ্বিতীয়বার চাপা না যায়
        _wd_done.add((ADMIN_ID, mid))
        try:
            await context.bot.edit_message_reply_markup(
                chat_id=ADMIN_ID, message_id=mid, reply_markup=None
            )
        except Exception:
            pass


# ---- কাজের ইতিহাস ----
def adm_entry_label(e):
    i = e.get("i") or ""
    return i or "অজানা"


def adm_entry_line(e, multi):
    when = (e["d"][5:] + " " if multi else "") + e["t"][11:16]
    return (
        f"{KIND_ICON[e['k']]} <code>{esc(adm_entry_label(e))}</code> "
        f"{STATUS_ICON.get(e['s'], '')} {when}"
    )


def adm_work_pages(spec):
    r = report_range(spec)
    if r is None:
        r = report_range("today")
    a, b, label = r
    entries = report_entries(a, b)
    multi = a != b
    by_user = {}
    for e in entries:
        by_user.setdefault(e["u"], []).append(e)
    tot = {k: sum(1 for e in entries if e["k"] == k) for k in KIND_ICON}
    cnt_s = {s: sum(1 for e in entries if e["s"] == s) for s in STATUS_ICON}
    head = (
        f"🧑‍💻 <b>কাজের তালিকা: {label}</b>\n━━━━━━━━━━━━━━━━━━\n"
        f"👥 কাজ করেছে: <b>{len(by_user)}</b> জন\n"
        f"📧 জিমেইল: <b>{tot['gmail']}</b>\n"
        f"🧮 মোট অ্যাকাউন্ট: <b>{len(entries)}</b> টি\n"
        f"⏳ {cnt_s['pending']}  ✅ {cnt_s['ok']}  ❌ {cnt_s['bad']}  ⚠️ {cnt_s['late']}\n"
        "━━━━━━━━━━━━━━━━━━"
    )
    legend = "\n\n⏳ অপেক্ষায়  ✅ সম্পূর্ণ  ❌ রিজেক্ট  ⚠️ পরে নষ্ট"
    if not entries:
        return [head + "\n\n📭 এই সময়ে কেউ কোনো অ্যাকাউন্ট জমা দেয়নি।"]

    blocks = []
    for uid, es in sorted(by_user.items(), key=lambda kv: -len(kv[1])):
        es = sorted(es, key=lambda e: e["t"])
        cnt = {k: sum(1 for e in es if e["k"] == k) for k in KIND_ICON}
        parts = " ".join(f"{KIND_ICON[k]}{cnt[k]}" for k in KIND_ICON if cnt[k])
        title = (
            f"👤 <b>{_user_title(es[-1])}</b> <code>{uid}</code>\n"
            f"    মোট <b>{len(es)}</b> টি → {parts}"
        )
        cur, size = [title], len(title)
        for e in es:
            line = "    " + adm_entry_line(e, multi)
            if size + len(line) > WORK_PAGE_LIMIT - 200:
                blocks.append("\n".join(cur))
                cur = [f"👤 <b>{_user_title(es[-1])}</b> (চলমান)"]
                size = len(cur[0])
            cur.append(line)
            size += len(line) + 1
        blocks.append("\n".join(cur))

    pages, cur = [], head
    for blk in blocks:
        if len(cur) + len(blk) + 2 > WORK_PAGE_LIMIT:
            pages.append(cur)
            cur = ""
        cur += ("\n\n" if cur else "") + blk
    pages.append(cur)
    pages[-1] += legend
    return pages


def adm_work_markup(spec, page, pages):
    rows = [[
        ibtn(label, f"adm:wh:{k}:0", BLUE if k == spec else None) for k, label in WORK_SPECS
    ]]
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(ibtn("◀️ আগে", f"adm:wh:{spec}:{page - 1}"))
        nav.append(ibtn(f"📄 {page + 1}/{pages}", f"adm:wh:{spec}:{page}"))
        if page < pages - 1:
            nav.append(ibtn("পরে ▶️", f"adm:wh:{spec}:{page + 1}"))
        rows.append(nav)
    rows.append([ibtn("🏠 মেইন মেনু", "adm:home")])
    return InlineKeyboardMarkup(rows)


def adm_user_history_text(tid):
    es = [e for e in activity_log if e["u"] == tid]
    st = user_data_db.get(str(tid), {})
    name = esc(st.get("name") or (es[-1]["n"] if es else "") or "অজানা")
    today = bd_now().strftime("%Y-%m-%d")
    td = [e for e in es if e["d"] == today]

    def summ(lst):
        c = {k: sum(1 for e in lst if e["k"] == k) for k in KIND_ICON}
        return " ".join(f"{KIND_ICON[k]}{c[k]}" for k in KIND_ICON) + f" = <b>{len(lst)}</b> টি"

    out = [
        f"📋 <b>{name}</b> <code>{tid}</code> — কাজের ইতিহাস",
        f"📅 আজ: {summ(td)}",
        f"🗂️ সব সময়: {summ(es)}",
        "━━━━━━━━━━━━━━━━━━",
    ]
    if not es:
        out.append("\n📭 এখনও কোনো অ্যাকাউন্ট জমা দেয়নি।")
        return "\n".join(out)
    size = sum(len(x) for x in out)
    last_day = None
    shown = 0
    for e in sorted(es, key=lambda e: e["t"], reverse=True):
        piece = ""
        if e["d"] != last_day:
            piece += f"\n📅 <b>{e['d'][8:10]}-{e['d'][5:7]}-{e['d'][:4]}</b>\n"
            last_day = e["d"]
        piece += "  " + adm_entry_line(e, False) + "\n"
        if size + len(piece) > 3500:
            out.append(f"\n… আরও {len(es) - shown} টি (পুরনো)")
            break
        out.append(piece.rstrip("\n"))
        size += len(piece)
        shown += 1
    out.append("\n⏳ অপেক্ষায়  ✅ সম্পূর্ণ  ❌ রিজেক্ট  ⚠️ পরে নষ্ট")
    return "\n".join(out)


# ============ 🛡️ ফ্রড/ডুপ্লিকেট শনাক্তকরণ ============
# ১) একই জিমেইল আবার জমা পড়লে অ্যাডমিনের মেসেজে ⚠️ সতর্কতা + বাল্ক অনুমোদনে বাদ
# ২) একই উইথড্র নম্বর/তথ্য একাধিক ইউজার আইডি দিয়ে এলে অ্যাডমিনের মেসেজে ⚠️ সতর্কতা
DUP_STATUSES = ("pending", "ok", "late")   # রিজেক্ট হওয়া জমা ডুপ্লিকেট ধরা হয় না, ইউজার আবার চেষ্টা করতে পারবে
_dup_alerted = set()


def _ident_key(kind, ident):
    s = str(ident or "").strip().lower()
    return s


def find_dup_submissions(kind, ident):
    """একই পরিচয় (জিমেইল) আগে জমা পড়ে থাকলে সেই রেকর্ডগুলো। রিজেক্ট হওয়াগুলো ধরা হয় না।"""
    key = _ident_key(kind, ident)
    if not key:
        return []
    return [
        e for e in activity_log
        if e.get("k") == kind and e.get("s") in DUP_STATUSES and _ident_key(kind, e.get("i")) == key
    ]


def dup_warning_text(kind, dups):
    lines = [f"⚠️ <b>ডুপ্লিকেট সন্দেহ!</b> এই {KIND_NAME.get(kind, '')} আগে {len(dups)} বার জমা হয়েছে:"]
    for e in dups[-2:]:
        lines.append(
            f"• <code>{e['u']}</code> {esc((e.get('n') or '')[:20])} {STATUS_ICON.get(e.get('s'), '')} {e.get('d', '')}"
        )
    return "\n".join(lines)


def norm_wd_info(info):
    """উইথড্র নম্বর তুলনার জন্য এক রূপে আনে: শুধু সংখ্যা হলে শেষ ১০ অঙ্ক (+88, ০১৭.. সব এক), নইলে ছোট হাতের অক্ষর-সংখ্যা।"""
    s = str(info or "").translate(BN_DIGITS)
    compact = re.sub(r"[\s+\-()]", "", s)
    if compact.isdigit():
        return compact[-10:] if len(compact) >= 10 else compact
    return re.sub(r"[^a-z0-9]", "", s.lower())


def wd_dup_users(uid, info):
    """এই নম্বর/তথ্য আগে অন্য কোন কোন ইউজার আইডি দিয়ে উইথড্রে দেওয়া হয়েছে।"""
    key = norm_wd_info(info)
    if len(key) < 5:
        return []
    return sorted({e["u"] for e in withdraw_log if e["u"] != uid and norm_wd_info(e.get("info")) == key})


def fraud_groups():
    """(একাধিক ইউজারের উইথড্র নম্বর, একাধিকবার জমা পড়া অ্যাকাউন্ট) — দুটোই বড় গ্রুপ আগে।"""
    wd = {}
    for e in withdraw_log:
        key = norm_wd_info(e.get("info"))
        if len(key) < 5:
            continue
        g = wd.setdefault(key, {"info": e.get("info", ""), "users": {}})
        g["users"][e["u"]] = e.get("n") or ""
    wd_groups = sorted((g for g in wd.values() if len(g["users"]) >= 2), key=lambda g: -len(g["users"]))

    sub = {}
    for e in activity_log:
        if e.get("s") in DUP_STATUSES and _ident_key(e["k"], e.get("i")):
            sub.setdefault((e["k"], _ident_key(e["k"], e["i"])), []).append(e)
    sub_groups = sorted(
        ((k, v) for k, v in sub.items() if len(v) >= 2), key=lambda kv: -len(kv[1])
    )
    return wd_groups, sub_groups


def fraud_panel():
    wd_groups, sub_groups = fraud_groups()
    out = [
        "🛡️ <b>ফ্রড / ডুপ্লিকেট চেক</b>",
        "━━━━━━━━━━━━━━━━━━",
        f"💸 একাধিক ইউজারের একই উইথড্র নম্বর: <b>{len(wd_groups)}</b> টি",
    ]
    rows = []
    seen_users = []
    for g in wd_groups[:6]:
        ids = list(g["users"].keys())
        out.append(f"📱 <code>{esc(g['info'])}</code> — {len(ids)} জন: " + ", ".join(f"<code>{i}</code>" for i in ids[:5]))
        for i in ids[:5]:
            if i not in seen_users:
                seen_users.append(i)
    if len(wd_groups) > 6:
        out.append(f"… আরও {len(wd_groups) - 6} টি")
    out.append(f"\n🔁 একাধিকবার জমা পড়া অ্যাকাউন্ট: <b>{len(sub_groups)}</b> টি")
    for (kind, key), es in sub_groups[:6]:
        users = []
        for e in es:
            if e["u"] not in users:
                users.append(e["u"])
        out.append(
            f"{KIND_ICON.get(kind, '')} <code>{esc(key)}</code> — {len(es)} বার, ইউজার: "
            + ", ".join(f"<code>{u}</code>" for u in users[:4])
        )
        for u in users[:4]:
            if u not in seen_users:
                seen_users.append(u)
    if len(sub_groups) > 6:
        out.append(f"… আরও {len(sub_groups) - 6} টি")
    if not wd_groups and not sub_groups:
        out.append("\n✅ এখন কোনো সন্দেহজনক ডুপ্লিকেট নেই।")
    else:
        out.append("\n👇 ইউজার কার্ড খুলে ব্যালেন্স/ইতিহাস দেখে ব্লক করুন:")
    for i in range(0, min(len(seen_users), 8), 2):
        rows.append([ibtn(f"👤 {u}", f"adm:u:{u}", BLUE) for u in seen_users[i:i + 2]])
    rows.append([ibtn("🔄 রিফ্রেশ", "adm:fr"), ibtn("🏠 মেইন মেনু", "adm:home")])
    return "\n".join(out), InlineKeyboardMarkup(rows)


async def fraud_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/fraud — সন্দেহজনক ডুপ্লিকেট তালিকা।"""
    if update.effective_user.id != ADMIN_ID:
        return
    text, markup = fraud_panel()
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


# ============ 📥 বাল্ক রিভিউ (একসাথে অনেক কাজ অনুমোদন/রিজেক্ট) ============
BULK_KINDS = ("gmail",)
_bulk_lock = asyncio.Lock()
BULK_PAGE = 6


def log_resolve_oldest(uid, amt):
    """/add কমান্ড বা প্যানেল থেকে টাকা দিলে ওই ইউজারের সবচেয়ে পুরনো অপেক্ষমাণ জমাকে ✅ ধরে নেয়,
    যাতে বাল্ক রিভিউ একই কাজের টাকা দ্বিতীয়বার না দেয়।"""
    for e in activity_log:
        if e.get("u") == uid and e.get("s") == "pending":
            e["s"] = "ok"
            e["rd"] = bd_now().strftime("%Y-%m-%d")
            e["pr"] = float(amt)
            save_json_file(ACTIVITY_FILE, activity_log)
            return e
    return None


def bulk_candidates(kind=None, uid=None, safe_only=False):
    """অপেক্ষমাণ জমার তালিকা (পুরনোটা আগে)। নিরাপত্তা: ইউজারের st['pending'] সংখ্যার বেশি রেকর্ড ধরা হয় না,
    তাই আগেই অন্যভাবে নিষ্পত্তি হয়ে যাওয়া কাজ ভুলে আবার টাকা পাবে না।"""
    avail = {}
    out = []
    for e in activity_log:
        if e.get("s") != "pending":
            continue
        u = e["u"]
        if u not in avail:
            avail[u] = int((user_data_db.get(str(u)) or {}).get("pending", 0) or 0)
        if avail[u] <= 0:
            continue
        avail[u] -= 1
        if kind and e["k"] != kind:
            continue
        if uid is not None and u != uid:
            continue
        if safe_only and e.get("x"):
            continue
        out.append(e)
    return out


def bulk_scope(scope, approve):
    kind = scope if scope in BULK_KINDS else None
    uid = int(scope[1:]) if scope.startswith("u") and scope[1:].isdigit() else None
    es = bulk_candidates(kind=kind, uid=uid, safe_only=approve)
    if approve:
        es = [e for e in es if e["u"] not in blocked_users]
    return es


def bulk_price(e):
    return float(sget(TASK_PRICE_KEY[e["k"]]))


def bulk_overview():
    allp = bulk_candidates()
    by = {k: [e for e in allp if e["k"] == k] for k in BULK_KINDS}
    flagged = [e for e in allp if e.get("x")]
    out = [
        "📥 <b>বাল্ক রিভিউ</b>",
        f"⏳ অপেক্ষায় থাকা জমা: <b>{len(allp)}</b> টি ({len({e['u'] for e in allp})} জন ইউজার)",
        "━━━━━━━━━━━━━━━━━━",
    ]
    rows = []
    for k in BULK_KINDS:
        es = by[k]
        fl = sum(1 for e in es if e.get("x"))
        out.append(f"{KIND_ICON[k]} {KIND_NAME[k]}: <b>{len(es)}</b> টি" + (f"  (⚠️ সন্দেহজনক {fl})" if fl else ""))
        if es:
            safe = sum(1 for e in es if not e.get("x") and e["u"] not in blocked_users)
            rows.append([
                ibtn(f"✅ {KIND_NAME[k]} {safe} টি অনুমোদন", f"adm:rvc:a:{k}", GREEN),
                ibtn(f"❌ {len(es)} টি রিজেক্ট", f"adm:rvc:x:{k}", RED),
            ])
    if len([k for k in BULK_KINDS if by[k]]) > 1:
        rows.append([
            ibtn("✅ সব ধরনের অনুমোদন", "adm:rvc:a:all", GREEN),
            ibtn("❌ সব রিজেক্ট", "adm:rvc:x:all", RED),
        ])
    if not allp:
        out.append("\n📭 এখন কোনো অপেক্ষমাণ জমা নেই।")
    else:
        out.append("\n✅ অনুমোদনে ⚠️ সন্দেহজনক ও ব্লক করা ইউজারের জমা বাদ থাকে।")
        rows.append([ibtn("👤 ইউজার অনুযায়ী", "adm:rvu:0", BLUE)])
    if flagged:
        rows.append([ibtn(f"⚠️ সন্দেহজনক দেখুন ({len(flagged)})", "adm:rvf", RED)])
    rows.append([ibtn("🔄 রিফ্রেশ", "adm:rv"), ibtn("🏠 মেইন মেনু", "adm:home")])
    return "\n".join(out), InlineKeyboardMarkup(rows)


def bulk_users_page(page):
    groups = {}
    for e in bulk_candidates():
        groups.setdefault(e["u"], []).append(e)
    items = sorted(groups.items(), key=lambda kv: -len(kv[1]))
    pages = max(1, (len(items) + BULK_PAGE - 1) // BULK_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = items[page * BULK_PAGE:(page + 1) * BULK_PAGE]
    out = [f"👤 <b>ইউজার অনুযায়ী অপেক্ষমাণ জমা</b> ({len(items)} জন)", ""]
    rows = []
    for uid, es in chunk:
        nm = esc((es[-1].get("n") or "অজানা")[:18])
        parts = " ".join(f"{KIND_ICON[k]}{sum(1 for e in es if e['k'] == k)}" for k in BULK_KINDS if any(e["k"] == k for e in es))
        flag = " ⚠️" if any(e.get("x") for e in es) else ""
        out.append(f"• {nm} <code>{uid}</code> — {parts}{flag}")
        rows.append([
            ibtn(f"✅ {uid}", f"adm:rvc:a:u{uid}", GREEN),
            ibtn(f"❌ {uid}", f"adm:rvc:x:u{uid}", RED),
            ibtn("👤", f"adm:u:{uid}", BLUE),
        ])
    if not chunk:
        out.append("📭 কিছু নেই।")
    nav = []
    if page > 0:
        nav.append(ibtn("◀️ আগে", f"adm:rvu:{page - 1}"))
    if page < pages - 1:
        nav.append(ibtn("পরে ▶️", f"adm:rvu:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([ibtn("⬅️ বাল্ক মেনু", "adm:rv"), ibtn("🏠 মেইন মেনু", "adm:home")])
    return "\n".join(out), InlineKeyboardMarkup(rows)


def bulk_flagged_text():
    fl = [e for e in bulk_candidates() if e.get("x")]
    out = [f"⚠️ <b>সন্দেহজনক অপেক্ষমাণ জমা</b> ({len(fl)} টি)", "এগুলো বাল্ক অনুমোদনে বাদ থাকে। মূল মেসেজের বাটন থেকে আলাদাভাবে দেখে সিদ্ধান্ত নিন।", ""]
    rows = []
    for e in fl[:15]:
        out.append(f"{KIND_ICON[e['k']]} <code>{esc(e['i'] or 'অজানা')}</code> — <code>{e['u']}</code> {esc((e.get('n') or '')[:16])}")
    users = []
    for e in fl:
        if e["u"] not in users:
            users.append(e["u"])
    for i in range(0, min(len(users), 6), 2):
        rows.append([ibtn(f"👤 {u}", f"adm:u:{u}", BLUE) for u in users[i:i + 2]])
    if len(fl) > 15:
        out.append(f"… আরও {len(fl) - 15} টি")
    rows.append([ibtn("⬅️ বাল্ক মেনু", "adm:rv"), ibtn("🏠 মেইন মেনু", "adm:home")])
    return "\n".join(out), InlineKeyboardMarkup(rows)


def bulk_confirm(mode, scope):
    approve = mode == "a"
    es = bulk_scope(scope, approve)
    label = {"all": "সব ধরনের"}.get(scope) or (KIND_NAME[scope] if scope in BULK_KINDS else f"ইউজার {scope[1:]} এর")
    if not es:
        return "📭 এই তালিকায় এখন কিছু নেই।", InlineKeyboardMarkup([[ibtn("⬅️ বাল্ক মেনু", "adm:rv")]])
    if approve:
        money = sum(bulk_price(e) for e in es)
        skipped = len([e for e in bulk_candidates(
            kind=scope if scope in BULK_KINDS else None,
            uid=int(scope[1:]) if scope.startswith("u") and scope[1:].isdigit() else None,
        )]) - len(es)
        text = (
            f"✅ <b>{label} {len(es)} টি জমা অনুমোদন করবেন?</b>\n\n"
            f"💰 ইউজারদের ব্যালেন্সে মোট <b>+{adm_num(money)}</b> টাকা যোগ হবে\n"
            f"🔔 প্রতিটি ইউজারকে এপ্রুভ মেসেজ যাবে"
            + (f"\n⚠️ {skipped} টি (সন্দেহজনক/ব্লক) বাদ থাকবে" if skipped > 0 else "")
        )
    else:
        text = (
            f"❌ <b>{label} {len(es)} টি জমা রিজেক্ট করবেন?</b>\n\n"
            "🔔 প্রতিটি ইউজারকে \"অ্যাকাউন্ট নষ্ট\" মেসেজ যাবে। কোনো টাকা যোগ হবে না।"
        )
    return text, InlineKeyboardMarkup([[
        ibtn("✅ হ্যাঁ, করুন", f"adm:rvg:{mode}:{scope}", GREEN if approve else RED),
        ibtn("↩️ না", "adm:rv"),
    ]])


async def bulk_apply(context, entries, approve):
    """প্রতিটি জমা আলাদাভাবে ✅/❌ করে (আগের বাটনের হুবহু হিসাব)। return: (সফল, বাদ, মোট টাকা)।"""
    done = skipped = 0
    money = 0.0
    today = bd_now().strftime("%Y-%m-%d")
    gmail_users = []
    for n, e in enumerate(entries, 1):
        if e.get("s") != "pending":
            skipped += 1
            continue
        tid, kind = e["u"], e["k"]
        ident = e.get("i") or None
        st = get_user_stats(tid)
        if st["pending"] <= 0:
            skipped += 1
            continue
        st["pending"] -= 1
        sub_remove(st, kind, ident)
        e["s"] = "ok" if approve else "bad"
        e["rd"] = today
        e["b"] = 1                      # বাল্কে নিষ্পত্তি; মূল মেসেজের পুরনো বাটন ঠেকাতে
        lang = get_lang(tid)
        if approve:
            price = bulk_price(e)
            e["pr"] = price
            st["completed"] += 1
            st["gmail_credit"] = st.get("gmail_credit", 0) + 1
            if kind == "gmail":
                st["gmail_completed"] = st.get("gmail_completed", 0) + 1
                gmail_users.append(tid)
            st["balance"] = float(st.get("balance", 0)) + price
            st["total_income"] = float(st.get("total_income", 0)) + price
            st["has_completed_first_task"] = True
            money += price
            msg = tr(lang, "task_approved", x=approve_label(kind, ident), amt=f"{price:.2f}")
        else:
            msg = tr(lang, kind + "_bad")
            if ident:
                msg += "\n\n" + acc_line(lang, kind, ident)
        done += 1
        if n % 25 == 0:
            save_user_stats()
            save_json_file(ACTIVITY_FILE, activity_log)
        await safe_send(context, tid, msg)
        await asyncio.sleep(0.06)       # টেলিগ্রামের গতিসীমার মধ্যে থাকতে
    save_user_stats()
    save_json_file(ACTIVITY_FILE, activity_log)
    for tid in dict.fromkeys(gmail_users):
        try:
            await check_referral_bonus(context, tid)
        except Exception as ex:
            logging.warning("Bulk referral check failed (%s): %s", tid, ex)
    return done, skipped, money


async def bulk_job(application, chat_id, mode, scope):
    class _Ctx:                          # check_referral_bonus/safe_send শুধু .bot ব্যবহার করে
        bot = application.bot
    approve = mode == "a"
    try:
        async with _bulk_lock:
            es = bulk_scope(scope, approve)
            done, skipped, money = await bulk_apply(_Ctx, es, approve)
        text = (
            f"{'✅ বাল্ক অনুমোদন' if approve else '❌ বাল্ক রিজেক্ট'} শেষ!\n\n"
            f"📦 সম্পন্ন: {done} টি" + (f"\n⏭️ বাদ (আগেই নিষ্পত্তি): {skipped} টি" if skipped else "")
            + (f"\n💰 মোট যোগ হয়েছে: {adm_num(money)} টাকা" if approve else "")
        )
    except Exception as ex:
        logging.error("Bulk job failed: %s", ex)
        text = f"❌ বাল্ক কাজ মাঝপথে থেমে গেছে: {ex}\nবাল্ক মেনু খুলে বাকিগুলো আবার দেখুন।"
    try:
        await application.bot.send_message(
            chat_id, text, reply_markup=InlineKeyboardMarkup([[ibtn("📥 বাল্ক মেনু", "adm:rv")]])
        )
    except Exception as ex:
        logging.warning("Bulk report send failed: %s", ex)


async def bulk_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/bulk — বাল্ক রিভিউ মেনু।"""
    if update.effective_user.id != ADMIN_ID:
        return
    text, markup = bulk_overview()
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


def bulk_already_done(tid, kind, ident):
    """মূল রিভিউ মেসেজের পুরনো বাটন: কাজটা বাল্কে আগেই নিষ্পত্তি হয়ে গেছে কি না।"""
    if not ident:
        return False
    key = _ident_key(kind, ident)
    mine = [e for e in activity_log if e.get("u") == tid and e.get("k") == kind and _ident_key(kind, e.get("i")) == key]
    if any(e.get("s") == "pending" for e in mine):
        return False
    return any(e.get("b") for e in mine)


# ============ 🗓️ ডেইলি রিপোর্ট (প্রতিদিন রাতে নিজে থেকে) ============
def parse_hhmm(text):
    m = re.fullmatch(r"\s*([01]?\d|2[0-3])[:.]([0-5]\d)\s*", str(text or "").translate(BN_DIGITS))
    return (int(m.group(1)), int(m.group(2))) if m else None


def daily_report_text(day=None):
    day = day or bd_now().strftime("%Y-%m-%d")
    ents = [e for e in activity_log if e.get("d") == day]
    res = [e for e in activity_log if e.get("rd") == day]
    ok = [e for e in res if e.get("s") == "ok"]
    bad = [e for e in res if e.get("s") == "bad"]
    new_users = sum(1 for s in user_data_db.values() if s.get("joined") == day)
    req = [e for e in withdraw_log if str(e.get("t", ""))[:10] == day]
    paid = [e for e in withdraw_log if e.get("st") == "paid" and str(e.get("pt", ""))[:10] == day]
    canc = [e for e in withdraw_log if e.get("st") == "cancelled" and str(e.get("pt", ""))[:10] == day]
    pend_wd = [e for e in withdraw_log if e.get("st") == "pending"]
    kinds = {k: sum(1 for e in ents if e["k"] == k) for k in BULK_KINDS}
    pay_tasks = sum(float(e.get("pr", 0) or 0) for e in ok)
    dup_sub = [e for e in ents if e.get("x")]
    dup_wd = [e for e in req if e.get("dup")]
    pend_rev = len(bulk_candidates())

    def stock(n):
        return f"{n}" if n > 0 else "0 🔴"

    d = datetime.strptime(day, "%Y-%m-%d")
    return (
        f"🗓️ <b>ডেইলি রিপোর্ট — {d:%d-%m-%Y}</b>\n━━━━━━━━━━━━━━━━━━\n"
        f"👥 নতুন ইউজার: <b>{new_users}</b> জন  |  মোট: <b>{len(load_registered_users())}</b>\n"
        f"🧑‍💻 কাজ করেছে: <b>{len({e['u'] for e in ents})}</b> জন\n\n"
        f"📥 <b>জমা পড়েছে: {len(ents)} টি</b>\n"
        f"📧 {kinds['gmail']}\n\n"
        f"✅ অনুমোদন: <b>{len(ok)}</b> টি (💰 {adm_num(pay_tasks)} টাকা)\n"
        f"❌ রিজেক্ট: <b>{len(bad)}</b> টি\n"
        f"⏳ রিভিউয়ের অপেক্ষায় (এখন): <b>{pend_rev}</b> টি\n\n"
        f"💸 <b>উইথড্র</b>\n"
        f"🆕 রিকোয়েস্ট: {len(req)} টি ({adm_num(sum(float(e['a']) for e in req))} টাকা)\n"
        f"✅ পেমেন্ট দেওয়া: {len(paid)} টি ({adm_num(sum(float(e['a']) for e in paid))} টাকা)\n"
        f"❌ বাতিল: {len(canc)} টি\n"
        f"⏳ এখনও বাকি: {len(pend_wd)} টি ({adm_num(sum(float(e['a']) for e in pend_wd))} টাকা)\n\n"
        f"🛡️ ডুপ্লিকেট সন্দেহ: জমা {len(dup_sub)} টি, উইথড্র {len(dup_wd)} টি\n"
        f"📦 স্টক — 📧 {stock(len(gmail_tasks))}"
        + "\n\n" + profit_short_text(day)
    )


def daily_report_markup(day):
    return InlineKeyboardMarkup([
        [ibtn("📋 কে কয়টি জমা দিয়েছে", f"rep:{day}", BLUE)],
        [ibtn("📥 বাল্ক রিভিউ", "adm:rv", GREEN), ibtn("🛡️ ফ্রড চেক", "adm:fr")],
    ])


async def daily_report_loop(application):
    """প্রতি মিনিটে দেখে: সময় হলে এবং আজ পাঠানো না হয়ে থাকলে অ্যাডমিনকে রিপোর্ট পাঠায়।
    রাত ১২টা পেরোলে নতুন দিন, তাই রিস্টার্ট হলেও একই দিনের রিপোর্ট দুবার যায় না।"""
    await asyncio.sleep(20)
    while True:
        try:
            if bool(sget("daily_report")):
                n = bd_now()
                today = n.strftime("%Y-%m-%d")
                hm = parse_hhmm(sget("daily_report_time")) or (23, 55)
                if sget("daily_report_last") != today and (n.hour, n.minute) >= hm:
                    await application.bot.send_message(
                        ADMIN_ID, daily_report_text(today), parse_mode="HTML",
                        reply_markup=daily_report_markup(today),
                    )
                    settings["daily_report_last"] = today
                    save_settings()
        except Exception as e:
            logging.warning("Daily report failed: %s", e)
        await asyncio.sleep(60)


async def dailyreport_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/dailyreport — এখনই আজকের রিপোর্ট। /dailyreport 02-12 — অন্য দিনের (শুধু নতুন সিস্টেমের পরের দিনগুলোর পূর্ণ তথ্য থাকে)।"""
    if update.effective_user.id != ADMIN_ID:
        return
    day = bd_now().strftime("%Y-%m-%d")
    if context.args:
        d = parse_report_date(context.args[0])
        if d is None:
            await update.message.reply_text("ব্যবহার: /dailyreport  বা  /dailyreport 02-12")
            return
        day = d.strftime("%Y-%m-%d")
    await update.message.reply_text(
        daily_report_text(day), parse_mode="HTML", reply_markup=daily_report_markup(day)
    )


async def reporttime_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/reporttime 23:30 — ডেইলি রিপোর্টের সময় (বাংলাদেশ সময়)। /reporttime off — বন্ধ, /reporttime on — চালু।"""
    if update.effective_user.id != ADMIN_ID:
        return
    arg = (context.args[0].strip().lower() if context.args else "")
    if arg in ("off", "on"):
        settings["daily_report"] = arg == "on"
        save_settings()
        await update.message.reply_text(f"🗓️ ডেইলি রিপোর্ট এখন {'চালু ✅' if arg == 'on' else 'বন্ধ ❌'}")
        return
    hm = parse_hhmm(arg)
    if hm is None:
        await update.message.reply_text(
            f"ব্যবহার: /reporttime 23:30  (২৪ ঘণ্টার হিসাব, বাংলাদেশ সময়)\n"
            f"/reporttime off — বন্ধ  |  /reporttime on — চালু\n\n"
            f"এখন: {sget('daily_report_time')} ({'চালু' if sget('daily_report') else 'বন্ধ'})"
        )
        return
    settings["daily_report_time"] = f"{hm[0]:02d}:{hm[1]:02d}"
    settings["daily_report"] = True
    settings["daily_report_last"] = ""   # আজ সময় পেরিয়ে না গেলে আজই নতুন সময়ে যাবে
    save_settings()
    await update.message.reply_text(f"✅ ডেইলি রিপোর্ট প্রতিদিন রাত {settings['daily_report_time']} এ আসবে।")


# ---- অ্যাডমিন প্যানেলের বাটন (adm:rv.., adm:fr.., adm:dr) ----
# ============ 👥 ইউজার সক্রিয়তা, সার্চ ও কাজে ফেরানোর মেসেজ ============
# সক্রিয়  = গত N দিনে (ডিফল্ট ৭, প্যানেল থেকে বদলানো যায়) অন্তত একটি কাজ জমা দিয়েছে
# থেমে যাওয়া = আগে কাজ করেছে, কিন্তু গত N দিনে কিছু জমা দেয়নি      } দুটো মিলে "নিষ্ক্রিয়"
# কখনো কাজ করেনি = জয়েন করে N দিনের বেশি হয়েছে, তবু একটাও কাজ জমা দেয়নি }
# নতুন = জয়েন করে N দিন হয়নি এবং এখনো কাজ করেনি (এদের কাউকে মেসেজ পাঠানো হয় না, সময় দেওয়া হয়)
# ব্লক করা ও যাদের বটে মেসেজ পৌঁছায় না (বট ব্লক করেছে) তারা কোনো তালিকায় ধরা হয় না।
UG_TITLE = {
    "a": "🟢 সক্রিয় ইউজার",
    "i": "🔴 নিষ্ক্রিয় ইউজার",
    "d": "🟠 থেমে যাওয়া ইউজার",
    "n": "⚪ যারা কখনো কাজ করেননি",
    "w": "🆕 নতুন ইউজার",
}
UG_LABEL = {"a": "🟢 সক্রিয়", "d": "🟠 থেমে গেছে", "n": "⚪ কখনো কাজ করেননি", "w": "🆕 নতুন"}
UG_ICON = {"a": "🟢", "d": "🟠", "n": "⚪", "w": "🆕"}
UG_DAY_CHOICES = (3, 7, 14, 30)
NUDGE_COOLDOWN = 24 * 3600   # একই ইউজারকে ২৪ ঘণ্টায় দুবার মেসেজ নয় (ভুলে দুবার চাপলেও স্প্যাম হবে না)
_nudge_lock = asyncio.Lock()


def _ug_date(text):
    try:
        return datetime.strptime(str(text), "%Y-%m-%d").date()
    except Exception:
        return None


def ug_last_work_map():
    """ইউজার আইডি -> শেষ কাজ জমার তারিখ (YYYY-MM-DD)। অ্যাক্টিভিটি লগ + ইউজারের নিজের রেকর্ড দুটোই দেখে।"""
    m = {}
    for e in activity_log:
        u, d = e.get("u"), e.get("d")
        if u is not None and d and d > m.get(u, ""):
            m[u] = d
    for k, st in user_data_db.items():
        d = st.get("last_work")
        if d and str(k).lstrip("-").isdigit() and d > m.get(int(k), ""):
            m[int(k)] = d
    return m


def ug_status(uid, lw, days, today):
    """a=সক্রিয়, d=থেমে গেছে, n=কখনো কাজ করেনি, w=নতুন"""
    lwd = _ug_date(lw) if lw else None
    if lwd:
        return "a" if (today - lwd).days <= days else "d"
    j = _ug_date(user_data_db.get(str(uid), {}).get("joined"))
    if j and (today - j).days <= days:
        return "w"
    return "n"


def ug_segments():
    days = int(sget("active_days") or 7)
    today = bd_now().date()
    lw = ug_last_work_map()
    seg = {"a": [], "d": [], "n": [], "w": []}
    blocked = unreach = 0
    for uid in load_registered_users():
        if uid == ADMIN_ID:
            continue
        if uid in blocked_users:
            blocked += 1
            continue
        if user_data_db.get(str(uid), {}).get("unreachable"):
            unreach += 1
            continue
        seg[ug_status(uid, lw.get(uid), days, today)].append(uid)
    seg["a"].sort(key=lambda u: lw.get(u, ""), reverse=True)
    seg["d"].sort(key=lambda u: lw.get(u, ""), reverse=True)   # সবচেয়ে সম্প্রতি থেমেছে যারা, তারা আগে (ফেরানো সহজ)
    for k in ("n", "w"):
        seg[k].sort(key=lambda u: str(user_data_db.get(str(u), {}).get("joined") or ""), reverse=True)
    return seg, days, blocked, unreach, lw


def ug_pick(seg, code):
    return seg["d"] + seg["n"] if code == "i" else list(seg.get(code, []))


def ug_ago(date_text, today=None):
    d = _ug_date(date_text) if date_text else None
    if not d:
        return None
    n = (( today or bd_now().date()) - d).days
    return "আজ" if n <= 0 else ("গতকাল" if n == 1 else f"{n} দিন আগে")


def ug_overview():
    seg, days, blocked, unreach, _ = ug_segments()
    na, nd, nn, nw = len(seg["a"]), len(seg["d"]), len(seg["n"]), len(seg["w"])
    total = na + nd + nn + nw
    pct = f"{na * 100 // total}%" if total else "—"
    text = (
        "👥 <b>ইউজার সক্রিয়তা</b>\n"
        f"<i>সক্রিয় = গত {days} দিনে অন্তত একটি কাজ জমা দিয়েছে</i>\n\n"
        f"🟢 সক্রিয়: <b>{na}</b> জন ({pct})\n"
        f"🔴 নিষ্ক্রিয়: <b>{nd + nn}</b> জন\n"
        f"   ├ 🟠 আগে কাজ করত, এখন থেমে আছে: {nd}\n"
        f"   └ ⚪ কখনো কাজ করেনি: {nn}\n"
        f"🆕 নতুন (এখনো {days} দিন হয়নি): <b>{nw}</b> জন\n\n"
        f"🚫 ব্লক করা: {blocked} জন  |  📵 বটে মেসেজ পৌঁছায় না: {unreach} জন\n"
        "<i>(শেষের দুই দল কোনো তালিকা বা মেসেজে ধরা হয় না)</i>"
    )
    markup = InlineKeyboardMarkup([
        [ibtn("🟢 সক্রিয় তালিকা", "adm:ugl:a:0", GREEN), ibtn("🔴 নিষ্ক্রিয় তালিকা", "adm:ugl:i:0", RED)],
        [ibtn("🟠 থেমে যাওয়া", "adm:ugl:d:0"), ibtn("⚪ কখনো কাজ করেনি", "adm:ugl:n:0")],
        [ibtn("🆕 নতুন ইউজার", "adm:ugl:w:0")],
        [ibtn(f"📩 সক্রিয়দের উৎসাহের মেসেজ ({na})", "adm:ugm:a", GREEN)],
        [ibtn(f"📩 নিষ্ক্রিয়দের ফেরানোর মেসেজ ({nd + nn})", "adm:ugm:i", BLUE)],
        [ibtn("🔎 নাম / আইডি / নম্বর দিয়ে খুঁজুন", "adm:find", BLUE)],
        [ibtn(f"⏱️ সক্রিয়তার সময়: {days} দিন (বদলান)", "adm:ugt")],
        [ibtn("🏠 মেইন মেনু", "adm:home")],
    ])
    return text, markup


UG_PER_PAGE = 8


def ug_list_page(code, page):
    if code not in UG_TITLE:
        code = "a"
    seg, days, _, _, lw = ug_segments()
    ids = ug_pick(seg, code)
    pages = max(1, -(-len(ids) // UG_PER_PAGE))
    page = max(0, min(page, pages - 1))
    chunk = ids[page * UG_PER_PAGE:(page + 1) * UG_PER_PAGE]
    today = bd_now().date()
    lines = [f"{UG_TITLE[code]} — <b>{len(ids)}</b> জন  (পাতা {page + 1}/{pages})\n"]
    if not chunk:
        lines.append("কেউ নেই।")
    for i, uid in enumerate(chunk, 1):
        st = user_data_db.get(str(uid), {})
        un = f" @{esc(st['username'])}" if st.get("username") else ""
        if lw.get(uid):
            tail = f"শেষ কাজ: {ug_ago(lw[uid], today)}"
        elif st.get("joined"):
            tail = f"জয়েন: {esc(st['joined'])}"
        else:
            tail = "জয়েন তারিখ অজানা"
        tag = f"{UG_ICON[ug_status(uid, lw.get(uid), days, today)]} " if code == "i" else ""
        lines.append(
            f"{i}. {tag}<b>{esc(st.get('name') or 'নাম নেই')}</b>{un} · <code>{uid}</code>\n"
            f"     📅 {tail} · 💰 {adm_num(st.get('balance', 0))} টাকা · ✅ {st.get('completed', 0)}"
        )
    rows = []
    nums = [ibtn(str(i), f"adm:u:{uid}") for i, uid in enumerate(chunk, 1)]
    for k in range(0, len(nums), 4):
        rows.append(nums[k:k + 4])
    nav = []
    if page > 0:
        nav.append(ibtn("⬅️ আগের", f"adm:ugl:{code}:{page - 1}"))
    if page < pages - 1:
        nav.append(ibtn("পরের ➡️", f"adm:ugl:{code}:{page + 1}"))
    if nav:
        rows.append(nav)
    if code in ("a", "i"):
        rows.append([ibtn("📩 এদের মেসেজ পাঠান", f"adm:ugm:{code}", GREEN)])
    rows.append([ibtn("⬅️ সক্রিয়তা", "adm:ug"), ibtn("🏠 মেইন মেনু", "adm:home")])
    lines.append("\n👆 নম্বরের বাটনে চাপলে ইউজারের কার্ড খুলবে")
    return "\n".join(lines), InlineKeyboardMarkup(rows)


# ---- সার্চ: নাম, ইউজারনেম, আইডি, উইথড্রের নম্বর/তথ্য, জমা দেওয়া জিমেইল/UID ----
def adm_search_users(q):
    q = (q or "").strip()
    ql = q.lower().lstrip("@")
    qd = re.sub(r"\D", "", q.translate(BN_DIGITS))
    hits, seen = [], set()

    def add(uid):
        try:
            uid = int(uid)
        except Exception:
            return
        if uid not in seen and str(uid) in user_data_db:
            seen.add(uid)
            hits.append(uid)

    if qd and qd in user_data_db:          # হুবহু আইডি সবার আগে
        add(qd)
    if len(ql) >= 2:
        for uid, st in user_data_db.items():
            if ql in (st.get("name") or "").lower() or ql in (st.get("username") or "").lower():
                add(uid)
    if len(qd) >= 5:
        for uid in user_data_db:
            if qd in uid:
                add(uid)
    if len(qd) >= 6:                         # উইথড্রে দেওয়া বিকাশ/নগদ/রিচার্জ নম্বর
        for e in withdraw_log:
            if qd in re.sub(r"\D", "", str(e.get("info") or "")):
                add(e.get("u"))
    if len(ql) >= 4:                         # Binance অ্যাড্রেস, জমা দেওয়া জিমেইল
        for e in withdraw_log:
            if ql in str(e.get("info") or "").lower():
                add(e.get("u"))
        for e in activity_log:
            if ql in str(e.get("i") or "").lower():
                add(e.get("u"))
    return hits


def adm_search_result_view(q, ids):
    seg_days = int(sget("active_days") or 7)
    today = bd_now().date()
    lw = ug_last_work_map()
    shown = ids[:10]
    lines = [f"🔎 <b>{len(ids)} জন পাওয়া গেছে</b> — “{esc(q)}”\n"]
    for i, uid in enumerate(shown, 1):
        st = user_data_db.get(str(uid), {})
        icon = "🚫" if uid in blocked_users else UG_ICON[ug_status(uid, lw.get(uid), seg_days, today)]
        un = f" @{esc(st['username'])}" if st.get("username") else ""
        lines.append(f"{i}. {icon} <b>{esc(st.get('name') or 'নাম নেই')}</b>{un} · <code>{uid}</code>")
    if len(ids) > len(shown):
        lines.append(f"\n… আরও {len(ids) - len(shown)} জন। আরও নির্দিষ্ট করে লিখলে কমে আসবে।")
    lines.append("\n👆 নম্বরের বাটনে চাপুন, অথবা অন্য কিছু লিখে আবার খুঁজুন")
    nums = [ibtn(str(i), f"adm:u:{uid}") for i, uid in enumerate(shown, 1)]
    rows = [nums[k:k + 5] for k in range(0, len(nums), 5)]
    rows.append([ibtn("👥 সক্রিয়তা", "adm:ug"), ibtn("❌ বন্ধ করুন", "adm:home", RED)])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


# ---- কাজে ফেরানোর / উৎসাহের মেসেজ ----
def ug_build_message(code, st, lang, custom=None):
    full = (st.get("name") or "").strip()
    name = full.split()[0] if full else tr(lang, "nudge_friend")
    if custom:
        return custom.replace("{name}", name)
    text = tr(
        lang, "nudge_active" if code == "a" else "nudge_inactive",
        name=name, price=format_amount(sget("gmail_price")),
    )
    bal = float(st.get("balance", 0) or 0)
    if code == "i" and bal > 0:
        text += "\n\n" + tr(lang, "nudge_balance", balance=format_amount(round(bal, 2)))
    return text


def ug_can_nudge(uid):
    return time.time() - float(user_data_db.get(str(uid), {}).get("nudged_at", 0) or 0) > NUDGE_COOLDOWN


def ug_msg_screen(code):
    seg, days, _, _, _ = ug_segments()
    base = ug_pick(seg, code)
    can = [u for u in base if ug_can_nudge(u)]
    sample = ug_build_message(code, {"name": "রহিম উদ্দিন", "balance": 25}, "bn")
    skipped = len(base) - len(can)
    text = (
        f"📩 <b>{UG_TITLE[code]}দের মেসেজ</b>\n\n"
        f"👥 পাঠানো হবে: <b>{len(can)}</b> জন"
        + (f"  (গত ২৪ ঘণ্টায় পেয়েছে বলে {skipped} জন বাদ)" if skipped else "")
        + "\n\n🔎 নমুনা — প্রত্যেকে নিজের ভাষায়, নিজের নাম বসানো মেসেজ পাবে:\n"
        "━━━━━━━━━━\n" + esc(sample) + "\n━━━━━━━━━━"
    )
    rows = []
    if can:
        rows.append([ibtn(f"🚀 এই মেসেজ পাঠান ({len(can)} জন)", f"adm:ugg:{code}", GREEN)])
    rows.append([ibtn("✏️ নিজের মেসেজ লিখুন", f"adm:ugw:{code}", BLUE)])
    rows.append([ibtn("⬅️ সক্রিয়তা", "adm:ug"), ibtn("🏠 মেইন মেনু", "adm:home")])
    return text, InlineKeyboardMarkup(rows)


async def _ug_send_one(bot, uid, text):
    for _ in range(2):
        try:
            await bot.send_message(chat_id=uid, text=text)
            return "ok"
        except RetryAfter as e:
            ra = e.retry_after
            await asyncio.sleep((ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra)) + 1)
        except Forbidden:
            return "gone"      # ইউজার বট ব্লক করেছে / অ্যাকাউন্ট ডিলিট
        except Exception:
            return "fail"
    return "fail"


async def ug_send_run(application, admin_chat, code, custom=None):
    async with _nudge_lock:
        seg, *_ = ug_segments()
        base = ug_pick(seg, code)
        targets = [u for u in base if ug_can_nudge(u)]
        sent = gone = failed = 0
        for uid in targets:
            st = user_data_db.get(str(uid), {})
            res = await _ug_send_one(
                application.bot, uid, ug_build_message(code, st, st.get("lang", "bn"), custom)
            )
            if res == "ok":
                st["nudged_at"] = time.time()
                sent += 1
            elif res == "gone":
                st["unreachable"] = True
                gone += 1
            else:
                failed += 1
            await asyncio.sleep(0.05)
        save_user_stats()
        try:
            await application.bot.send_message(
                admin_chat,
                f"✅ {UG_TITLE[code]}দের মেসেজ পাঠানো শেষ!\n"
                f"📨 সফল: {sent} জন\n"
                f"📵 বট ব্লক করেছে (এখন থেকে বাদ): {gone} জন\n"
                f"❌ অন্য কারণে ব্যর্থ: {failed} জন\n"
                f"⏭️ ২৪ ঘণ্টার মধ্যে পেয়েছে বলে বাদ: {len(base) - len(targets)} জন",
            )
        except Exception:
            pass


async def touch_user(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """যে ইউজার আগে বট ব্লক করেছিল সে আবার বটে এলে তাকে আবার পৌঁছানো-যায় তালিকায় ফেরায়।"""
    u = update.effective_user
    if not u:
        return
    st = user_data_db.get(str(u.id))
    if st and st.get("unreachable"):
        st.pop("unreachable", None)
        save_user_stats()


async def activity_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    text, markup = ug_overview()
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=markup)


ADM_EXTRA_ACTS = ("rv", "rvu", "rvf", "rvc", "rvg", "fr", "dr", "ug", "ugl", "ugt", "ugm", "ugg", "ugw", "ugc")


async def adm_extra_callback(query, context, parts):
    act = parts[1]
    if act == "rv":
        text, markup = bulk_overview()
        await _adm_show(query, text, markup)
    elif act == "rvu":
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        text, markup = bulk_users_page(page)
        await _adm_show(query, text, markup)
    elif act == "rvf":
        text, markup = bulk_flagged_text()
        await _adm_show(query, text, markup)
    elif act == "rvc" and len(parts) > 3 and parts[2] in ("a", "x"):
        text, markup = bulk_confirm(parts[2], parts[3])
        await _adm_show(query, text, markup)
    elif act == "rvg" and len(parts) > 3 and parts[2] in ("a", "x"):
        if _bulk_lock.locked():
            await _adm_show(query, "⏳ আগের বাল্ক কাজ এখনও চলছে। শেষ হলে জানাব।", adm_back_markup())
            return
        es = bulk_scope(parts[3], parts[2] == "a")
        if not es:
            await _adm_show(query, "📭 এখন কিছু নেই (হয়তো আগেই নিষ্পত্তি হয়েছে)।", adm_back_markup([[ibtn("📥 বাল্ক মেনু", "adm:rv")]]))
            return
        await _adm_show(
            query, f"⏳ {len(es)} টি জমার কাজ শুরু হয়েছে। শেষ হলে এখানে জানাব।", adm_back_markup()
        )
        context.application.create_task(bulk_job(context.application, query.message.chat_id, parts[2], parts[3]))
    elif act == "fr":
        text, markup = fraud_panel()
        await _adm_show(query, text, markup)
    elif act == "dr":
        settings["daily_report"] = not bool(sget("daily_report"))
        save_settings()
        await _adm_show(query, adm_home_text(), adm_home_markup())
    elif act == "ug":
        adm_clear(context)
        text, markup = ug_overview()
        await _adm_show(query, text, markup)
    elif act == "ugl":
        code = parts[2] if len(parts) > 2 else "a"
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        text, markup = ug_list_page(code, page)
        await _adm_show(query, text, markup)
    elif act == "ugt":
        cur = int(sget("active_days") or 7)
        settings["active_days"] = UG_DAY_CHOICES[(UG_DAY_CHOICES.index(cur) + 1) % len(UG_DAY_CHOICES)] \
            if cur in UG_DAY_CHOICES else 7
        save_settings()
        text, markup = ug_overview()
        await _adm_show(query, text, markup)
    elif act == "ugm" and len(parts) > 2 and parts[2] in ("a", "i"):
        adm_clear(context)
        text, markup = ug_msg_screen(parts[2])
        await _adm_show(query, text, markup)
    elif act == "ugg" and len(parts) > 2 and parts[2] in ("a", "i"):
        if _nudge_lock.locked():
            await _adm_show(query, "⏳ আগের মেসেজ পাঠানো এখনও চলছে। শেষ হলে জানাব।", adm_back_markup())
            return
        await _adm_show(query, "⏳ মেসেজ পাঠানো শুরু হয়েছে, শেষ হলে এখানে জানাব।", adm_back_markup([[ibtn("⬅️ সক্রিয়তা", "adm:ug")]]))
        context.application.create_task(ug_send_run(context.application, query.message.chat_id, parts[2]))
    elif act == "ugw" and len(parts) > 2 and parts[2] in ("a", "i"):
        adm_set_wait(context, "ugtext", code=parts[2])
        await _adm_show(
            query,
            f"✏️ <b>{UG_TITLE[parts[2]]}দের নিজের মেসেজ</b>\n\nযা পাঠাতে চান লিখে পাঠান। "
            "লেখার মধ্যে <code>{name}</code> লিখলে প্রতিজনের নাম বসে যাবে।",
            InlineKeyboardMarkup([[ibtn("❌ বাতিল", f"adm:ugm:{parts[2]}", RED)]]),
        )
    elif act == "ugc" and len(parts) > 2 and parts[2] in ("a", "i"):
        st = context.user_data.get("adm") or {}
        if st.get("mode") != "ug_confirm" or st.get("code") != parts[2] or not st.get("text"):
            await _adm_show(query, "⚠️ পাঠানোর মতো মেসেজ নেই। আবার চেষ্টা করুন।", adm_back_markup([[ibtn("⬅️ সক্রিয়তা", "adm:ug")]]))
            return
        if _nudge_lock.locked():
            await _adm_show(query, "⏳ আগের মেসেজ পাঠানো এখনও চলছে। শেষ হলে জানাব।", adm_back_markup())
            return
        custom = st["text"]
        adm_clear(context)
        await _adm_show(query, "⏳ মেসেজ পাঠানো শুরু হয়েছে, শেষ হলে এখানে জানাব।", adm_back_markup([[ibtn("⬅️ সক্রিয়তা", "adm:ug")]]))
        context.application.create_task(ug_send_run(context.application, query.message.chat_id, parts[2], custom))


# ============ 🛠️ অ্যাডমিন প্যানেল (/admin) ============
# সব কাজ বাটন দিয়ে: পরিসংখ্যান, ইউজার ম্যানেজ, ব্রডকাস্ট, দাম/সেটিং, কাজ যোগ, রিপোর্ট, ব্যাকআপ।
# আগের সব কমান্ড (/add, /cut, /block ইত্যাদি) আগের মতোই কাজ করবে।
ADM_WAIT_TTL = 600  # লেখা চাওয়ার পর ১০ মিনিটের মধ্যে না লিখলে অবস্থা নিজে থেকে বাতিল


def adm_set_wait(context, mode, **extra):
    context.user_data["adm"] = {"mode": mode, "ts": time.time(), **extra}


def adm_clear(context):
    context.user_data.pop("adm", None)


def adm_num(x):
    try:
        x = float(x)
    except Exception:
        return 0
    return int(x) if x == int(x) else round(x, 2)


def adm_home_text():
    users = load_registered_users()
    _today = bd_now().strftime("%Y-%m-%d")
    _td = [e for e in activity_log if e["d"] == _today]
    _wp = [e for e in withdraw_log if e["st"] == "pending"]
    _sg = ug_segments()[0]
    return (
        "🛠️ <b>অ্যাডমিন প্যানেল</b>\n\n"
        f"🧑‍💻 আজ কাজ করেছে: <b>{len(set(e['u'] for e in _td))}</b> জন  |  অ্যাকাউন্ট: <b>{len(_td)}</b> টি\n"
        f"💸 অপেক্ষায় উইথড্র: <b>{len(_wp)}</b> টি ({adm_num(sum(float(e['a']) for e in _wp))} টাকা)\n\n"
        f"👥 ইউজার: <b>{len(users)}</b> জন  |  🚫 ব্লক: <b>{len(blocked_users)}</b> জন\n"
        f"🟢 সক্রিয়: <b>{len(_sg['a'])}</b>  |  🔴 নিষ্ক্রিয়: <b>{len(_sg['d']) + len(_sg['n'])}</b>\n"
        f"📧 জিমেইল কাজ: <b>{len(gmail_tasks)}</b>\n\n"
        "👇 যেটা করতে চান সেটার বাটনে চাপ দিন"
    )


def adm_home_markup():
    cn = bool(settings.get("cut_notify", True))
    return InlineKeyboardMarkup([
        [ibtn("🧑‍💻 আজকের কাজের তালিকা", "adm:wh:today:0", GREEN)],
        [ibtn("💰 লাভ-ক্ষতির হিসাব", "pl:today", GREEN)],
        [ibtn("💸 উইথড্র রিকোয়েস্ট", "adm:wl:p:0", GREEN)],
        [ibtn(f"📥 বাল্ক রিভিউ ({len(bulk_candidates())})", "adm:rv", GREEN), ibtn("🛡️ ফ্রড চেক", "adm:fr", RED)],
        [ibtn("📊 পরিসংখ্যান", "adm:stats", BLUE), ibtn("🔎 ইউজার খুঁজুন", "adm:find", BLUE)],
        [ibtn("👥 সক্রিয়/নিষ্ক্রিয় ইউজার ও মেসেজ", "adm:ug", GREEN)],
        [ibtn("📢 সবাইকে মেসেজ", "adm:bc", BLUE), ibtn("⚙️ দাম ও সেটিং", "adm:set", BLUE)],
        [ibtn("📧 জিমেইল কাজ", "adm:gm"), ibtn("🚫 ব্লক লিস্ট", "adm:bl")],
        [ibtn("💾 ব্যাকআপ", "adm:bk")],
        [ibtn(f"🔔 টাকা কাটলে ইউজারকে মেসেজ: {'চালু ✅' if cn else 'বন্ধ ❌'}", "adm:cn")],
        [ibtn(f"🗓️ ডেইলি রিপোর্ট: {'চালু ✅' if sget('daily_report') else 'বন্ধ ❌'} ({sget('daily_report_time')})", "adm:dr")],
    ])


def adm_back_markup(extra_rows=None):
    rows = list(extra_rows or [])
    rows.append([ibtn("🏠 মেইন মেনু", "adm:home")])
    return InlineKeyboardMarkup(rows)


def adm_cancel_markup():
    return InlineKeyboardMarkup([[ibtn("❌ বাতিল", "adm:home", RED)]])


def adm_stats_text():
    sts = list(user_data_db.values())
    bal = sum(float(s.get("balance", 0) or 0) for s in sts)
    wdp = sum(float(s.get("wd_pending", 0) or 0) for s in sts)
    done = sum(int(s.get("completed", 0) or 0) for s in sts)
    pend = sum(int(s.get("pending", 0) or 0) for s in sts)
    refs = sum(int(s.get("ref_count", 0) or 0) for s in sts)
    return (
        "📊 <b>পরিসংখ্যান</b>\n\n"
        f"👥 মোট ইউজার: <b>{len(load_registered_users())}</b> জন\n"
        f"🚫 ব্লক করা: <b>{len(blocked_users)}</b> জন\n"
        f"✅ মোট সম্পন্ন কাজ: <b>{done}</b>\n"
        f"⏳ পেন্ডিং কাজ: <b>{pend}</b>\n"
        f"👥 মোট রেফার: <b>{refs}</b>\n\n"
        f"💰 ইউজারদের মোট ব্যালেন্স: <b>{adm_num(bal)}</b> টাকা\n"
        f"💸 পেন্ডিং উইথড্র: <b>{adm_num(wdp)}</b> টাকা\n\n"
        f"📧 জিমেইল কাজ: {len(gmail_tasks)} টি"
    )


def adm_top_text(n=10):
    rows = sorted(
        user_data_db.items(), key=lambda kv: float(kv[1].get("balance", 0) or 0), reverse=True
    )[:n]
    lines = [f"🏆 <b>ব্যালেন্স অনুযায়ী টপ {n}</b>\n"]
    for i, (uid, s) in enumerate(rows, 1):
        nm = esc(s.get("name") or "—")
        lines.append(f"{i}. <code>{uid}</code> {nm} — {adm_num(s.get('balance', 0))} টাকা")
    return "\n".join(lines)


def adm_find_user(text):
    """ইউজার আইডি (সংখ্যা) বা @ইউজারনেম দিয়ে ইউজার খোঁজে।"""
    t = text.strip()
    if t.lstrip("-").isdigit():
        return int(t) if t in user_data_db or str(int(t)) in user_data_db else None
    uname = t.lstrip("@").lower()
    if not uname:
        return None
    for uid, s in user_data_db.items():
        if (s.get("username") or "").lower() == uname:
            return int(uid)
    return None


def adm_user_card(tid):
    if str(tid) not in user_data_db:
        return None, None
    st = get_user_stats(tid)
    blocked = tid in blocked_users
    uname = f"@{esc(st['username'])}" if st.get("username") else "—"
    _lw = ug_last_work_map().get(tid)
    _stt = ug_status(tid, _lw, int(sget("active_days") or 7), bd_now().date())
    text = (
        f"👤 <b>{esc(st.get('name') or 'নাম নেই')}</b> ({uname})\n"
        f"🆔 <code>{tid}</code>\n\n"
        f"💰 ব্যালেন্স: <b>{adm_num(st['balance'])}</b> টাকা\n"
        f"💸 পেন্ডিং উইথড্র: {adm_num(st.get('wd_pending', 0))} টাকা\n"
        f"💵 মোট আয়: {adm_num(st.get('total_income', 0))} টাকা\n"
        f"✅ সম্পন্ন: {st['completed']}  |  ⏳ পেন্ডিং: {st['pending']}\n"
        f"👥 রেফার: {st['ref_count']} জন (আয় {adm_num(st['ref_earnings'])} টাকা)\n"
        f"🔗 রেফারকারী: {st.get('referred_by') or 'নেই'}\n"
        f"📧 জিমেইল সাবমিট: {st.get('gmail_submitted', 0)} | সম্পূর্ণ: {st.get('gmail_completed', 0)}\n"
        f"📅 শেষ কাজ: {ug_ago(_lw) or 'কখনো করেননি'}  |  সক্রিয়তা: {UG_LABEL[_stt]}\n"
        f"🔖 স্ট্যাটাস: {'🚫 ব্লক করা' if blocked else '✅ সক্রিয়'}"
    )
    block_btn = (
        ibtn("✅ আনব্লক করুন", f"adm:uu:{tid}", GREEN)
        if blocked
        else ibtn("🚫 ব্লক করুন", f"adm:ub:{tid}", RED)
    )
    markup = InlineKeyboardMarkup([
        [ibtn("✅ কাজের টাকা দিন (/add)", f"adm:ua:{tid}", GREEN)],
        [ibtn("🎁 বোনাস/ফেরত", f"adm:ur:{tid}", BLUE), ibtn("➖ টাকা কাটুন", f"adm:uc:{tid}", RED)],
        [ibtn("✉️ মেসেজ পাঠান", f"adm:um:{tid}", BLUE), block_btn],
        [ibtn("📋 কাজের ইতিহাস", f"adm:uh:{tid}", GREEN)],
        [ibtn("🔄 রিফ্রেশ", f"adm:u:{tid}"), ibtn("🏠 মেইন মেনু", "adm:home")],
    ])
    return text, markup


async def _adm_show(query, text, markup=None, html=True):
    try:
        await query.edit_message_text(
            text, reply_markup=markup, parse_mode="HTML" if html else None
        )
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


# ---- টাকা যোগ/ফেরত/কাটা (আগের /add, /refund, /cut এর হুবহু হিসাব) ----
async def adm_do_add(context, tid, amt):
    st = get_user_stats(tid)
    st["balance"] += amt
    st["total_income"] = float(st.get("total_income", 0)) + amt
    if st.get("gmail_credit", 0) > 0:
        st["gmail_credit"] -= 1
    else:
        if st["pending"] > 0:
            st["pending"] -= 1
            log_resolve_oldest(tid, amt)
        st["completed"] += 1
    if not st["has_completed_first_task"]:
        st["has_completed_first_task"] = True
    save_user_stats()
    await safe_send(context, tid, tr(get_lang(tid), "approved", amt=amt))


async def adm_do_refund(context, tid, amt):
    st = get_user_stats(tid)
    st["balance"] += amt
    st["total_income"] = float(st.get("total_income", 0)) + amt
    save_user_stats()
    await safe_send(context, tid, tr(get_lang(tid), "refund", amt=format_amount(amt)))


async def adm_do_cut(context, tid, amt):
    st = get_user_stats(tid)
    st["balance"] = max(0.0, st["balance"] - amt)
    st["total_income"] = max(0.0, float(st.get("total_income", 0)) - amt)
    save_user_stats()
    if bool(settings.get("cut_notify", True)):
        await safe_send(context, tid, tr(get_lang(tid), "cut", amt=amt))


def adm_gmail_menu():
    text = (
        "📧 <b>জিমেইল কাজ</b>\n\n"
        f"📦 এখন আছে: <b>{len(gmail_tasks)}</b> টি\n\n"
        "➕ যোগ করতে বাটন চাপুন, তারপর কাজের লেখা পাঠান (একটা মেসেজ = একটা কাজ)।"
    )
    markup = InlineKeyboardMarkup([
        [ibtn("➕ কাজ যোগ করুন", "adm:gma", GREEN)],
        [ibtn("📋 তালিকা দেখুন", "adm:gml", BLUE), ibtn("🗑️ সব মুছুন", "adm:gmc", RED)],
        [ibtn("🏠 মেইন মেনু", "adm:home")],
    ])
    return text, markup


# ---- কমান্ড ----
async def admin_panel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/admin — অ্যাডমিনের মেইন বাটন প্যানেল।"""
    if update.effective_user.id != ADMIN_ID:
        return
    adm_clear(context)
    await update.message.reply_text(
        adm_home_text(), parse_mode="HTML", reply_markup=adm_home_markup()
    )


# ---- বাটন ----
async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        await query.answer()
        return
    parts = (query.data or "").split(":")
    act = parts[1] if len(parts) > 1 else "home"
    arg = parts[2] if len(parts) > 2 else None
    if act not in ("ub", "wp", "wc"):  # এগুলো নিজে উত্তর দেয় (সতর্কবার্তা/টোস্ট দেখানোর জন্য)
        await query.answer()
    if act in ADM_EXTRA_ACTS:
        await adm_extra_callback(query, context, parts)
        return
    tid = int(arg) if arg and arg.lstrip("-").isdigit() else None

    if act == "home":
        adm_clear(context)
        await _adm_show(query, adm_home_text(), adm_home_markup())

    elif act == "stats":
        adm_clear(context)
        await _adm_show(
            query, adm_stats_text(),
            adm_back_markup([[ibtn("🏆 টপ ১০ ব্যালেন্স", "adm:top", BLUE)]]),
        )

    elif act == "top":
        await _adm_show(query, adm_top_text(), adm_back_markup([[ibtn("⬅️ পরিসংখ্যান", "adm:stats")]]))

    elif act == "find":
        adm_set_wait(context, "find")
        await _adm_show(
            query,
            "🔎 <b>ইউজার খুঁজুন</b>\n\nযেকোনো একটা লিখে পাঠান:\n"
            "• নাম (বা নামের অংশ)\n• @ইউজারনেম\n• User ID\n• উইথড্রে দেওয়া নম্বর (বিকাশ/নগদ/রিচার্জ)\n• জমা দেওয়া জিমেইল",
            adm_cancel_markup(),
        )

    elif act == "u" and tid is not None:
        adm_clear(context)
        text, markup = adm_user_card(tid)
        if text is None:
            await _adm_show(query, "⚠️ ইউজার পাওয়া যায়নি।", adm_back_markup())
        else:
            await _adm_show(query, text, markup)

    elif act in ("ua", "ur", "uc") and tid is not None:
        mode = {"ua": "add", "ur": "refund", "uc": "cut"}[act]
        title = {
            "add": "✅ কাজের টাকা দিন (পেন্ডিং কমবে, সম্পন্ন বাড়বে)",
            "refund": "🎁 বোনাস/ফেরত (শুধু ব্যালেন্সে টাকা যোগ)",
            "cut": "➖ টাকা কাটুন",
        }[mode]
        adm_set_wait(context, mode, uid=tid)
        await _adm_show(
            query,
            f"{title}\n🆔 <code>{tid}</code>\n\nকত টাকা? শুধু সংখ্যা লিখুন:",
            InlineKeyboardMarkup([[ibtn("❌ বাতিল", f"adm:u:{tid}", RED)]]),
        )

    elif act == "um" and tid is not None:
        adm_set_wait(context, "msg", uid=tid)
        await _adm_show(
            query,
            f"✉️ ইউজার <code>{tid}</code>-কে কী মেসেজ পাঠাবেন? লিখে পাঠান:",
            InlineKeyboardMarkup([[ibtn("❌ বাতিল", f"adm:u:{tid}", RED)]]),
        )

    elif act == "ub" and tid is not None:
        if tid == ADMIN_ID:
            await query.answer("❌ নিজেকে ব্লক করা যাবে না।", show_alert=True)
            return
        await query.answer()
        blocked_users.add(tid)
        save_blocked_users()
        await safe_send(context, tid, tr(get_lang(tid), "blocked"))
        text, markup = adm_user_card(tid)
        await _adm_show(query, text, markup)

    elif act == "uu" and tid is not None:
        blocked_users.discard(tid)
        save_blocked_users()
        await safe_send(context, tid, tr(get_lang(tid), "unblocked"))
        text, markup = adm_user_card(tid)
        await _adm_show(query, text, markup)

    elif act == "bc":
        adm_set_wait(context, "bc")
        await _adm_show(
            query,
            "📢 <b>সবাইকে মেসেজ</b>\n\nযা পাঠাতে চান সেটা এখন পাঠান — লেখা, ছবি, ভিডিও, ভয়েস, ফাইল "
            "যেকোনো কিছু। হুবহু সবার কাছে যাবে।\n\n(পাঠানোর আগে আপনাকে একবার নিশ্চিত করতে বলা হবে)",
            adm_cancel_markup(),
        )

    elif act == "bcgo":
        st = context.user_data.get("adm") or {}
        if st.get("mode") != "bc_confirm":
            await _adm_show(query, "⚠️ পাঠানোর মতো কিছু নেই। আবার চেষ্টা করুন।", adm_back_markup())
            return
        payload = {"chat": st["chat"], "mid": st["mid"]}
        adm_clear(context)
        await _adm_show(query, "⏳ সবাইকে পাঠানো শুরু হয়েছে, শেষ হলে জানাব।", adm_back_markup())
        context.application.create_task(
            _bc_run(context.application, query.message.chat_id, "copy", payload)
        )

    elif act == "set":
        adm_clear(context)
        rows = list(price_panel_markup().inline_keyboard)
        await query.message.reply_text(
            price_panel_text(), reply_markup=InlineKeyboardMarkup(rows)
        )

    elif act == "cn":
        settings["cut_notify"] = not bool(settings.get("cut_notify", True))
        save_settings()
        await _adm_show(query, adm_home_text(), adm_home_markup())

    elif act == "gm":
        adm_clear(context)
        text, markup = adm_gmail_menu()
        await _adm_show(query, text, markup)

    elif act == "gma":
        adm_set_wait(context, "gtask")
        await _adm_show(
            query,
            "📧 কাজের লেখা পাঠান (একটা মেসেজ = একটা কাজ)।\nএকের পর এক অনেকগুলো পাঠাতে পারেন, শেষ হলে নিচের বাটন চাপুন।",
            InlineKeyboardMarkup([[ibtn("✅ শেষ করুন", "adm:gm", GREEN)]]),
        )

    elif act == "gml":
        if not gmail_tasks:
            body = "কোনো কাজ নেই।"
        else:
            body = "\n".join(
                f"{i}. {esc(t[:70])}{'…' if len(t) > 70 else ''}"
                for i, t in enumerate(gmail_tasks[:20], 1)
            )
            if len(gmail_tasks) > 20:
                body += f"\n… আরও {len(gmail_tasks) - 20} টি"
        await _adm_show(
            query, f"📋 <b>জিমেইল কাজ ({len(gmail_tasks)} টি)</b>\n\n{body}",
            adm_back_markup([[ibtn("⬅️ জিমেইল মেনু", "adm:gm")]]),
        )

    elif act == "gmc":
        await _adm_show(
            query, f"⚠️ সব {len(gmail_tasks)} টি জিমেইল কাজ মুছে ফেলবেন? ফেরানো যাবে না।",
            InlineKeyboardMarkup([[
                ibtn("🗑️ হ্যাঁ, মুছুন", "adm:gmcy", RED), ibtn("❌ না", "adm:gm", GREEN),
            ]]),
        )

    elif act == "gmcy":
        gmail_tasks.clear()
        save_json_file(GMAIL_FILE, gmail_tasks)
        text, markup = adm_gmail_menu()
        await _adm_show(query, "🗑️ সব মুছে ফেলা হয়েছে।\n\n" + text, markup)

    elif act == "rep":
        adm_clear(context)
        await query.message.reply_text(
            report_summary_text("today"), parse_mode="HTML", reply_markup=report_markup("today")
        )

    elif act == "bl":
        adm_clear(context)
        ids = sorted(blocked_users)
        if not ids:
            await _adm_show(query, "🚫 <b>ব্লক লিস্ট</b>\n\nকেউ ব্লক নেই।", adm_back_markup())
            return
        rows = [[ibtn(f"✅ আনব্লক {u}", f"adm:bu:{u}", GREEN)] for u in ids[:20]]
        await _adm_show(
            query,
            f"🚫 <b>ব্লক লিস্ট ({len(ids)} জন)</b>\n\nআনব্লক করতে আইডির বাটনে চাপুন:",
            adm_back_markup(rows),
        )

    elif act == "bu" and tid is not None:
        blocked_users.discard(tid)
        save_blocked_users()
        await safe_send(context, tid, tr(get_lang(tid), "unblocked"))
        ids = sorted(blocked_users)
        rows = [[ibtn(f"✅ আনব্লক {u}", f"adm:bu:{u}", GREEN)] for u in ids[:20]]
        await _adm_show(
            query,
            f"✅ {tid} আনব্লক হয়েছে।\n\n🚫 <b>ব্লক লিস্ট ({len(ids)} জন)</b>"
            if ids else f"✅ {tid} আনব্লক হয়েছে।\n\nএখন কেউ ব্লক নেই।",
            adm_back_markup(rows),
        )

    elif act == "wh":
        adm_clear(context)
        spec = arg if arg in ("today", "yest", "7", "all") else "today"
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        pages = adm_work_pages(spec)
        page = max(0, min(page, len(pages) - 1))
        await _adm_show(query, pages[page], adm_work_markup(spec, page, len(pages)))

    elif act == "uh" and tid is not None:
        await _adm_show(
            query, adm_user_history_text(tid),
            adm_back_markup([[ibtn("⬅️ ইউজার কার্ড", f"adm:u:{tid}")]]),
        )

    elif act == "wl":
        adm_clear(context)
        flt = arg if arg in WD_FILTERS else "p"
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        text, chunk, page, pages = adm_wd_text(flt, page)
        await _adm_show(query, text, adm_wd_markup(flt, chunk, page, pages))

    elif act in ("wp", "wc") and tid is not None:
        flt = parts[3] if len(parts) > 3 and parts[3] in WD_FILTERS else "p"
        entry = next((e for e in withdraw_log if e["id"] == tid), None)
        if entry is None or entry["st"] != "pending":
            await query.answer("এই রিকোয়েস্ট আগেই সম্পন্ন করা হয়েছে।", show_alert=True)
        else:
            await adm_wd_apply(context, entry, paid=(act == "wp"))
            await query.answer("✅ পেমেন্ট সম্পন্ন, ইউজারকে জানানো হয়েছে" if act == "wp" else "❌ বাতিল, টাকা ফেরত গেছে")
        text, chunk, page, pages = adm_wd_text(flt, 0)
        await _adm_show(query, text, adm_wd_markup(flt, chunk, page, pages))

    elif act == "bk":
        raw = build_backup_bytes()
        await query.message.reply_document(
            document=io.BytesIO(raw),
            filename=backup_filename(),
            caption=(
                f"💾 ব্যাকআপ ফাইল\n👥 ইউজার: {len(user_data_db)} জন\n"
                "ফিরিয়ে আনতে: এই ফাইলটা বটে পাঠিয়ে ক্যাপশনে /restore লিখুন।"
            ),
        )


# ---- অ্যাডমিনের পাঠানো লেখা/মেসেজ (প্যানেল কিছু চাইলে) ----
async def adm_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if msg is None or update.effective_user.id != ADMIN_ID:
        return
    st = context.user_data.get("adm")
    if not st:
        return  # প্যানেল কিছু চায়নি, সাধারণ হ্যান্ডলাররা কাজ করুক
    if time.time() - st.get("ts", 0) > ADM_WAIT_TTL:
        adm_clear(context)
        return
    mode = st["mode"]
    text = (msg.text or "").strip()

    if mode == "find":
        ids = adm_search_users(text) if text else []
        if not ids:
            st["ts"] = time.time()
            await msg.reply_text(
                "⚠️ কাউকে পাওয়া যায়নি।\nনাম, @ইউজারনেম, User ID, উইথড্রের নম্বর বা জিমেইল লিখে আবার চেষ্টা করুন:",
                reply_markup=adm_cancel_markup(),
            )
        elif len(ids) == 1:
            adm_clear(context)
            card, markup = adm_user_card(ids[0])
            await msg.reply_text(card, parse_mode="HTML", reply_markup=markup)
        else:
            st["ts"] = time.time()   # আবার খুঁজতে চাইলে লিখতে পারবেন
            view, markup = adm_search_result_view(text, ids)
            await msg.reply_text(view, parse_mode="HTML", reply_markup=markup)
        raise ApplicationHandlerStop

    if mode == "ugtext":
        code = st["code"]
        if not text:
            await msg.reply_text("⚠️ শুধু লেখা পাঠান।")
            raise ApplicationHandlerStop
        if len(text) > 3500:
            await msg.reply_text("⚠️ মেসেজটা অনেক বড় (সর্বোচ্চ ৩৫০০ অক্ষর)। ছোট করে পাঠান।")
            raise ApplicationHandlerStop
        context.user_data["adm"] = {"mode": "ug_confirm", "ts": time.time(), "code": code, "text": text}
        seg, *_ = ug_segments()
        n = len([u for u in ug_pick(seg, code) if ug_can_nudge(u)])
        await msg.reply_text(
            f"📩 <b>{UG_TITLE[code]}দের</b> <b>{n}</b> জনকে এই মেসেজ যাবে:\n━━━━━━━━━━\n"
            f"{esc(text.replace('{name}', 'রহিম'))}\n━━━━━━━━━━\nপাঠাবেন?",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                ibtn("🚀 হ্যাঁ, পাঠান", f"adm:ugc:{code}", GREEN), ibtn("❌ বাতিল", "adm:ug", RED),
            ]]),
        )
        raise ApplicationHandlerStop

    if mode in ("add", "refund", "cut"):
        tid = st["uid"]
        try:
            amt = float(text)
            if amt <= 0:
                raise ValueError
        except ValueError:
            await msg.reply_text(
                "⚠️ শুধু সংখ্যা লিখুন (০ এর বেশি):",
                reply_markup=InlineKeyboardMarkup([[ibtn("❌ বাতিল", f"adm:u:{tid}", RED)]]),
            )
            raise ApplicationHandlerStop
        amt = format_amount(amt)
        if mode == "add":
            await adm_do_add(context, tid, amt)
            done = f"✅ {amt} টাকা যোগ হয়েছে (কাজ অনুমোদন)।"
        elif mode == "refund":
            await adm_do_refund(context, tid, amt)
            done = f"✅ {amt} টাকা ফেরত/বোনাস দেওয়া হয়েছে।"
        else:
            await adm_do_cut(context, tid, amt)
            done = f"✅ {amt} টাকা কাটা হয়েছে।"
        adm_clear(context)
        card, markup = adm_user_card(tid)
        await msg.reply_text(done + "\n\n" + card, parse_mode="HTML", reply_markup=markup)
        raise ApplicationHandlerStop

    if mode == "msg":
        tid = st["uid"]
        if not text:
            await msg.reply_text("⚠️ শুধু লেখা পাঠান।")
            raise ApplicationHandlerStop
        ok = await safe_send(context, tid, tr(get_lang(tid), "admin_msg", text=text))
        adm_clear(context)
        card, markup = adm_user_card(tid)
        await msg.reply_text(
            ("✅ মেসেজ পাঠানো হয়েছে।" if ok else "❌ মেসেজ পাঠানো যায়নি।") + "\n\n" + card,
            parse_mode="HTML", reply_markup=markup,
        )
        raise ApplicationHandlerStop

    if mode == "bc":
        n = len([u for u in load_registered_users() if u not in blocked_users])
        context.user_data["adm"] = {
            "mode": "bc_confirm", "ts": time.time(), "chat": msg.chat_id, "mid": msg.message_id,
        }
        await msg.reply_text(
            f"📢 উপরের মেসেজটা <b>{n}</b> জন ইউজারকে যাবে। পাঠাবেন?",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                ibtn("🚀 হ্যাঁ, পাঠান", "adm:bcgo", GREEN), ibtn("❌ বাতিল", "adm:home", RED),
            ]]),
        )
        raise ApplicationHandlerStop

    if mode == "gtask":
        if not text:
            await msg.reply_text("⚠️ শুধু লেখা পাঠান।")
            raise ApplicationHandlerStop
        gmail_tasks.append(text)
        save_json_file(GMAIL_FILE, gmail_tasks)
        st["ts"] = time.time()
        await msg.reply_text(
            f"✅ যোগ হয়েছে! মোট: {len(gmail_tasks)} টি।\nআরও থাকলে পাঠান, নইলে শেষ করুন:",
            reply_markup=InlineKeyboardMarkup([[ibtn("✅ শেষ করুন", "adm:gm", GREEN)]]),
        )
        raise ApplicationHandlerStop


# ============ 💰 লাভ-ক্ষতির হিসাব ============
# আয়   = সম্পূর্ণ (✅) করা প্রতিটি অ্যাকাউন্টের "বিক্রির দাম" (/prices এ সেট করা)
# খরচ  = ওই অ্যাকাউন্টের জন্য ইউজারকে দেওয়া দাম (জিমেইল)
# পরে নষ্ট হলে: আয় ফেরত যায়, আর ইউজারের কাছ থেকে যা কাটা গেছে তা খরচ থেকে কমে
# বোনাস (জয়েনিং/রেফারেল) অটো খরচে ওঠে; অন্য আয়/খরচ /income ও /expense দিয়ে হাতে যোগ হয়।
# উইথড্রের টাকা আলাদা খরচ নয় (কাজের দামেই গোনা হয়ে গেছে), তাই দুবার ধরা হয় না।
def ledger_add(typ, amt, note="", auto=False):
    n = bd_now()
    nid = max((int(x.get("i", 0)) for x in profit_ledger), default=0) + 1
    profit_ledger.append({
        "i": nid, "t": n.isoformat(timespec="seconds"), "d": n.strftime("%Y-%m-%d"),
        "y": typ, "a": float(amt), "n": note, **({"au": 1} if auto else {}),
    })
    save_json_file(PROFIT_FILE, profit_ledger)
    return nid


def profit_mark_late_cut(uid, kind, ident, cut_done):
    """পরে নষ্ট হলে ইউজারের কাছ থেকে কত কাটা গেছে তা সংশ্লিষ্ট রেকর্ডে লিখে রাখে।"""
    for e in reversed(activity_log):
        if e["u"] == uid and e["k"] == kind and e["s"] == "late" and "lc" not in e \
                and (not ident or not e["i"] or e["i"] == ident):
            e["lc"] = float(cut_done or 0)
            save_json_file(ACTIVITY_FILE, activity_log)
            return


def profit_range(spec):
    if spec == "month":
        t = bd_now().date()
        return t.replace(day=1), t, f"এই মাস ({t:%m-%Y})"
    return report_range(spec)


def profit_calc(a, b):
    sa, sb = a.strftime("%Y-%m-%d"), b.strftime("%Y-%m-%d")
    kinds = {k: {"n": 0, "inc": 0.0, "cost": 0.0, "late": 0, "rev": 0.0, "rec": 0.0, "bad": 0}
             for k in KIND_ICON}
    for e in activity_log:
        k = e.get("k")
        if k not in kinds:
            continue
        st, rd = e.get("s"), e.get("rd")
        sp = e.get("sp")
        if sp is None:   # এই সিস্টেম আসার আগের অনুমোদিত কাজ: এখনকার বিক্রির দাম ধরা হয়
            sp = float(sget(SELL_PRICE_KEY[k]) or 0)
        pr = e.get("pr")
        if pr is None:
            pr = float(sget(TASK_PRICE_KEY[k]) or 0)
        d = kinds[k]
        if st in ("ok", "late") and rd and sa <= rd <= sb:
            d["n"] += 1
            d["inc"] += float(sp)
            d["cost"] += float(pr)
        if st == "late":
            ld = e.get("ld") or rd
            if ld and sa <= ld <= sb:
                d["late"] += 1
                d["rev"] += float(sp)
                d["rec"] += float(e.get("lc", 0) or 0)
        if st == "bad" and rd and sa <= rd <= sb:
            d["bad"] += 1
    ent = [x for x in profit_ledger if sa <= x.get("d", "") <= sb]
    man_inc = sum(float(x["a"]) for x in ent if x.get("y") == "income")
    bonus = sum(float(x["a"]) for x in ent if x.get("y") == "expense" and x.get("au"))
    man_exp = sum(float(x["a"]) for x in ent if x.get("y") == "expense" and not x.get("au"))
    income = sum(d["inc"] - d["rev"] for d in kinds.values()) + man_inc
    cost = sum(d["cost"] - d["rec"] for d in kinds.values()) + bonus + man_exp
    return {"kinds": kinds, "man_inc": man_inc, "bonus": bonus, "man_exp": man_exp,
            "income": income, "cost": cost, "net": income - cost}


def _net_line(net):
    if net > 0:
        return f"📈 <b>নিট লাভ: {adm_num(net)} টাকা ✅</b>"
    if net < 0:
        return f"📉 <b>নিট ক্ষতি: {adm_num(-net)} টাকা ❌</b>"
    return "➖ <b>লাভও নেই ক্ষতিও নেই (০ টাকা)</b>"


def profit_text(spec):
    r = profit_range(spec)
    if r is None:
        return None
    a, b, label = r
    c = profit_calc(a, b)
    lines = [f"💰 <b>লাভ-ক্ষতির হিসাব: {label}</b>", "━━━━━━━━━━━━━━━━━━"]
    unset = []
    for k, d in c["kinds"].items():
        if d["n"] == 0 and d["late"] == 0:
            continue
        gain = d["inc"] - d["cost"]
        lines.append(f"{KIND_ICON[k]} <b>{d['n']}</b> টি বিক্রি | আয় {adm_num(d['inc'])} − খরচ {adm_num(d['cost'])} = "
                     f"{'লাভ' if gain >= 0 else 'ক্ষতি'} {adm_num(abs(gain))}")
        if d["late"]:
            lines.append(f"   ⚠️ পরে নষ্ট {d['late']} টি (আয় −{adm_num(d['rev'])}, ইউজারের কাছ থেকে কাটা +{adm_num(d['rec'])})")
        if d["n"] and float(sget(SELL_PRICE_KEY[k]) or 0) == 0:
            unset.append(KIND_ICON[k])
    if len(lines) == 2:
        lines.append("📭 এই সময়ে কোনো অনুমোদিত কাজ নেই।")
    extra = []
    if c["man_inc"]:
        extra.append(f"➕ হাতে যোগ করা আয়: {adm_num(c['man_inc'])} টাকা")
    if c["bonus"]:
        extra.append(f"🎁 বোনাস খরচ (নতুন ইউজার + রেফারেল): {adm_num(c['bonus'])} টাকা")
    if c["man_exp"]:
        extra.append(f"➖ অন্যান্য খরচ: {adm_num(c['man_exp'])} টাকা")
    if extra:
        lines.append("")
        lines.extend(extra)
    lines += ["━━━━━━━━━━━━━━━━━━",
              f"💵 মোট আয়: <b>{adm_num(c['income'])}</b> টাকা",
              f"💸 মোট খরচ: <b>{adm_num(c['cost'])}</b> টাকা",
              _net_line(c["net"])]
    if unset:
        lines.append(f"\n⚠️ {' '.join(unset)} এর বিক্রির দাম সেট করা নেই, তাই আয় ০ ধরা হয়েছে। /prices এ গিয়ে সেট করুন।")
    return "\n".join(lines)


def profit_short_text(day):
    d = datetime.strptime(day, "%Y-%m-%d").date()
    c = profit_calc(d, d)
    return (f"💰 <b>লাভ-ক্ষতি</b>: আয় {adm_num(c['income'])} − খরচ {adm_num(c['cost'])}\n"
            + _net_line(c["net"]))


def profit_markup(spec):
    def b(t, s):
        return ibtn(t, f"pl:{s}", BLUE if spec == s else None)
    return InlineKeyboardMarkup([
        [b("📅 আজ", "today"), b("গতকাল", "yest"), b("৭ দিন", "7")],
        [b("এই মাস", "month"), b("সব সময়", "all")],
        [ibtn("🏠 মেইন মেনু", "adm:home")],
    ])


async def profit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/profit — আজকের লাভ-ক্ষতি। /profit yest | 7 | month | all | 02-12"""
    if update.effective_user.id != ADMIN_ID:
        return
    spec = (context.args[0].strip().lower() if context.args else "today")
    spec = {"gotokal": "yest", "yesterday": "yest", "week": "7"}.get(spec, spec)
    text = profit_text(spec)
    if text is None:
        await update.message.reply_text("ব্যবহার: /profit  বা  /profit yest | 7 | month | all | 02-12")
        return
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=profit_markup(spec))


async def profit_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if update.effective_user.id != ADMIN_ID:
        await query.answer()
        return
    await query.answer()
    spec = (query.data or "pl:today").split(":", 1)[1]
    text = profit_text(spec)
    if text is None:
        return
    try:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=profit_markup(spec))
    except BadRequest:
        pass   # একই লেখা আবার চাপলে টেলিগ্রাম এরর দেয়; ঠিক আছে


def _parse_ledger_args(args):
    if not args:
        return None
    try:
        amt = float(args[0].translate(BN_DIGITS))
    except ValueError:
        return None
    if amt <= 0:
        return None
    return amt, " ".join(args[1:]).strip()


async def income_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/income 500 পুরনো জিমেইল বিক্রি — হাতে আয় যোগ"""
    if update.effective_user.id != ADMIN_ID:
        return
    r = _parse_ledger_args(context.args)
    if not r:
        await update.message.reply_text("ব্যবহার: /income [টাকা] [কিসের আয়]\nউদাহরণ: /income 500 পুরনো জিমেইল বিক্রি")
        return
    nid = ledger_add("income", r[0], r[1] or "আয়")
    await update.message.reply_text(f"✅ আয় যোগ হয়েছে: {adm_num(r[0])} টাকা (আইডি {nid})\nভুল হলে /delentry {nid}")


async def expense_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/expense 200 প্রক্সি/সিম খরচ — হাতে খরচ যোগ"""
    if update.effective_user.id != ADMIN_ID:
        return
    r = _parse_ledger_args(context.args)
    if not r:
        await update.message.reply_text("ব্যবহার: /expense [টাকা] [কিসের খরচ]\nউদাহরণ: /expense 200 প্রক্সি খরচ")
        return
    nid = ledger_add("expense", r[0], r[1] or "খরচ")
    await update.message.reply_text(f"✅ খরচ যোগ হয়েছে: {adm_num(r[0])} টাকা (আইডি {nid})\nভুল হলে /delentry {nid}")


async def ledger_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/ledger — আজকের খাতার এন্ট্রি। /ledger all — সর্বশেষ ২৫টি"""
    if update.effective_user.id != ADMIN_ID:
        return
    show_all = bool(context.args and context.args[0].lower() == "all")
    today = bd_now().strftime("%Y-%m-%d")
    rows = [x for x in profit_ledger if show_all or x.get("d") == today][-25:]
    if not rows:
        await update.message.reply_text("📭 খাতায় কোনো এন্ট্রি নেই।")
        return
    out = ["📒 <b>খাতা</b>\n"]
    for x in rows:
        sign = "➕" if x["y"] == "income" else "➖"
        out.append(f"{x['i']}. {sign} {adm_num(x['a'])} টাকা — {esc(x.get('n') or '')} <i>({x['d'][5:]})</i>{' 🤖' if x.get('au') else ''}")
    out.append("\n🤖 = অটো (বোনাস)। মুছতে: /delentry [আইডি]")
    await update.message.reply_text("\n".join(out), parse_mode="HTML")


async def delentry_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/delentry 5 — খাতার একটি এন্ট্রি মোছে"""
    if update.effective_user.id != ADMIN_ID:
        return
    try:
        nid = int(context.args[0])
    except Exception:
        await update.message.reply_text("ব্যবহার: /delentry [আইডি] (আইডি দেখতে /ledger)")
        return
    for i, x in enumerate(profit_ledger):
        if int(x.get("i", -1)) == nid:
            profit_ledger.pop(i)
            save_json_file(PROFIT_FILE, profit_ledger)
            await update.message.reply_text(f"🗑️ আইডি {nid} মুছে ফেলা হয়েছে।")
            return
    await update.message.reply_text("⚠️ এই আইডি পাওয়া যায়নি।")


def main():
    start_keepalive()
    import telegram

    print("MOMIN_NEW v2 চালু হচ্ছে | python-telegram-bot", telegram.__version__)
    app = ApplicationBuilder().token(TOKEN).post_init(setup_menu_commands).build()

    # টেলিগ্রাম বিজনেস (Chat Automation) আপডেট সবার আগে ধরে অটো-রিপ্লাই দেয়; সাধারণ আপডেটে কিছু করে না
    app.add_handler(TypeHandler(Update, business_router), group=-5)
    # বট-ব্লক করা ইউজার ফিরে এলে তাকে আবার মেসেজের তালিকায় ফেরায়
    app.add_handler(TypeHandler(Update, touch_user), group=-6)

    # ব্লক করা ইউজারকে সবকিছুর আগে আটকে দিতে group=-1 (সবার আগে চলে)
    app.add_handler(MessageHandler(filters.ALL, check_blocked), group=-3)
    app.add_handler(CallbackQueryHandler(check_blocked), group=-3)
    # 🛠️ অ্যাডমিন প্যানেলের লেখা-ইনপুট (প্যানেল কিছু চাইলেই কেবল কাজ করে, নইলে ছেড়ে দেয়)
    app.add_handler(
        MessageHandler(filters.ALL & ~filters.COMMAND & filters.User(user_id=ADMIN_ID), adm_input),
        group=-4,
    )

    conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(
                conv_callback,
                pattern=r"^(withdraw_|sell_usd_start$|sell_usd_done$|setprice_)",
            ),
            MessageHandler(
                filters.Regex("^(" + "|".join(re.escape(t) for t in SUBMIT_TEXTS) + ")$"),
                ask_proof,
            ),
            MessageHandler(
                filters.Regex(WD_BTN_REGEX),
                withdraw_entry,
            ),
        ],
        states={
            WITHDRAW_NUM: [MessageHandler(TEXT_INPUT, receive_withdraw_num)],
            WITHDRAW_AMT: [MessageHandler(TEXT_INPUT, receive_withdraw_amt)],
            PRICE_INPUT: [MessageHandler(TEXT_INPUT, receive_price_input)],
            SELL_USD_AMT: [MessageHandler(TEXT_INPUT, receive_sell_usd_amt)],
            SELL_USD_PROOF: [MessageHandler(filters.PHOTO | TEXT_INPUT, receive_sell_usd_proof)],
            SELL_USD_ACC: [MessageHandler(TEXT_INPUT, receive_sell_usd_acc)],
            PROOF_SUBMIT: [MessageHandler(filters.PHOTO | TEXT_INPUT, receive_proof)],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            MessageHandler(MENU_FILTER, cancel_and_route),
        ],
        allow_reentry=True,
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("profile", profile_command))
    app.add_handler(CommandHandler(["admin", "panel"], admin_panel_cmd))
    app.add_handler(CommandHandler("backup", backup_command))
    app.add_handler(
        MessageHandler(filters.Document.ALL & filters.CaptionRegex(r"^/restore"), restore_command)
    )
    app.add_handler(CommandHandler("online", online_notice))
    app.add_handler(CommandHandler("notice", notice_command))
    app.add_handler(
        MessageHandler(
            (filters.VIDEO | filters.VOICE | filters.PHOTO | filters.AUDIO | filters.Document.ALL) & filters.CaptionRegex(r"^/notice"), media_notice
        )
    )
    app.add_handler(
        MessageHandler(
            (filters.VIDEO | filters.VOICE | filters.PHOTO | filters.AUDIO | filters.Document.ALL) & filters.CaptionRegex(r"^/msg"), media_to_user
        )
    )
    app.add_handler(CommandHandler("settings", prices_panel))
    app.add_handler(CommandHandler("addtask", add_task))
    app.add_handler(CommandHandler("cleartasks", clear_tasks))
    app.add_handler(CommandHandler("report", report_cmd))
    app.add_handler(CommandHandler("bulk", bulk_cmd))
    app.add_handler(CommandHandler("fraud", fraud_cmd))
    app.add_handler(CommandHandler("dailyreport", dailyreport_cmd))
    app.add_handler(CommandHandler("profit", profit_cmd))
    app.add_handler(CommandHandler("income", income_cmd))
    app.add_handler(CommandHandler("expense", expense_cmd))
    app.add_handler(CommandHandler("ledger", ledger_cmd))
    app.add_handler(CommandHandler("delentry", delentry_cmd))
    app.add_handler(CallbackQueryHandler(profit_callback, pattern=r"^pl:"))
    app.add_handler(CommandHandler("reporttime", reporttime_cmd))
    app.add_handler(CallbackQueryHandler(report_callback, pattern=r"^rep(det|del|delyes)?:"))
    app.add_handler(CommandHandler("badg", late_bad_gmail))
    app.add_handler(CommandHandler("setprice", set_price))
    app.add_handler(CommandHandler("wdicon", set_wd_icon))
    app.add_handler(CommandHandler("showprices", prices_panel))
    app.add_handler(CommandHandler("prices", prices_panel))
    app.add_handler(CommandHandler("setsupportuser", set_support_username))
    app.add_handler(CommandHandler("setsupportmsg", set_support_message))
    app.add_handler(CommandHandler("resetsupportmsg", reset_support_message))
    app.add_handler(CommandHandler("setreferraltext", set_referral_text))
    app.add_handler(CommandHandler("clearreferraltext", clear_referral_text))
    app.add_handler(CommandHandler("rejectg", reject_gmail))
    _media_f = (filters.VIDEO | filters.VOICE | filters.PHOTO | filters.AUDIO | filters.Document.ALL)
    app.add_handler(MessageHandler(_media_f & filters.CaptionRegex(r"^/rejectg"), reject_gmail_media))
    app.add_handler(CommandHandler("bc", bc_command))
    app.add_handler(CommandHandler("broadcast", bc_command))
    app.add_handler(MessageHandler(_media_f & filters.CaptionRegex(r"^/(bc|broadcast)"), bc_media))
    app.add_handler(CommandHandler("add", add_balance))
    app.add_handler(CommandHandler("cut", cut_balance))
    app.add_handler(CommandHandler("refund", refund_balance))
    app.add_handler(CommandHandler("cutnotice", cut_notice_setting))
    app.add_handler(CommandHandler("setrefgmail", set_ref_gmail))
    app.add_handler(CommandHandler("users", total_users))
    app.add_handler(CommandHandler("activity", activity_cmd))
    app.add_handler(CommandHandler("info", user_info))
    app.add_handler(CommandHandler("block", block_user_cmd))
    app.add_handler(CommandHandler("unblock", unblock_user_cmd))
    app.add_handler(CommandHandler("msg", admin_send_message))
    app.add_handler(CommandHandler("aimsg", admin_ai_message))
    app.add_handler(
        MessageHandler(filters.PHOTO & filters.User(user_id=ADMIN_ID), handle_admin_photo)
    )
    app.add_handler(CallbackQueryHandler(gmail_review, pattern=r"^(gmok|gmx):[0-9]+$"))
    app.add_handler(CallbackQueryHandler(late_bad_cb, pattern=r"^(gm)(bad|badyes|badno):[0-9]+$"))
    app.add_handler(CallbackQueryHandler(admin_callback, pattern=r"^adm:"))
    app.add_handler(CallbackQueryHandler(wd_review, pattern=r"^wd(ok|x):[0-9]+:[0-9.]+$"))
    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(button_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_messages))

    print("Bot is running successfully with all features...")
    # business_message / business_connection আপডেট পেতে সব ধরনের আপডেট চালু রাখা হলো
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
