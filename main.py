import asyncio
import hashlib
import hmac
import io
import json
import os
import re
import sqlite3
import time
from html import escape
from urllib.parse import parse_qsl

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, ChatJoinRequest, ChatMemberUpdated, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message, WebAppInfo)

TOKEN = os.environ["BOT_TOKEN"]
_ADMIN_LIST = [int(x) for x in os.environ["ADMIN_IDS"].replace(" ", "").split(",") if x]
ADMINS = set(_ADMIN_LIST)
OWNER = int(os.getenv("OWNER_ID", _ADMIN_LIST[0]))  # havola yaratish huquqi faqat egasida
WEBAPP_URL = os.environ["WEBAPP_URL"].rstrip("/")
STORAGE = int(os.environ["STORAGE_CHANNEL"])          # kinolar ombori (yopiq kanal ID)
PROTECT = os.getenv("PROTECT", "1") == "1"            # kinoni uzatish/saqlashni taqiqlash
DATABASE_URL = os.getenv("DATABASE_URL")              # bo'lsa Postgres, bo'lmasa SQLite
DB_PATH = os.getenv("DB_PATH", "/data/kino.db")
BASE = os.path.dirname(os.path.abspath(__file__))

if not DATABASE_URL:
    try:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    except OSError:
        DB_PATH = os.path.join(BASE, "kino.db")


# ---------- Baza (SQLite yoki Postgres) ----------
def db(sql, args=(), fetch=False):
    if DATABASE_URL:
        import psycopg2
        import psycopg2.extras
        c = psycopg2.connect(DATABASE_URL)
        try:
            with c, c.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(sql.replace("?", "%s"), args)
                return [dict(r) for r in cur.fetchall()] if fetch else None
        finally:
            c.close()
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    try:
        cur = c.execute(sql, args)
        c.commit()
        return [dict(r) for r in cur.fetchall()] if fetch else None
    finally:
        c.close()


def init_db():
    db("CREATE TABLE IF NOT EXISTS users(id BIGINT PRIMARY KEY, ts BIGINT)")
    db("CREATE TABLE IF NOT EXISTS films(code TEXT PRIMARY KEY, name TEXT, msg_id BIGINT, views INTEGER DEFAULT 0, ts BIGINT)")
    db("CREATE TABLE IF NOT EXISTS channels(chat_id BIGINT PRIMARY KEY, title TEXT, mode TEXT, link TEXT)")
    db("CREATE TABLE IF NOT EXISTS reqs(chat_id BIGINT, uid BIGINT, PRIMARY KEY(chat_id, uid))")
    db("CREATE TABLE IF NOT EXISTS series(id BIGINT PRIMARY KEY, name TEXT, poster TEXT, ts BIGINT)")
    db("CREATE TABLE IF NOT EXISTS series_eps(sid BIGINT, ep INTEGER, msg_id BIGINT, PRIMARY KEY(sid, ep))")
    db("CREATE TABLE IF NOT EXISTS links(name TEXT PRIMARY KEY, by_id BIGINT, ts BIGINT)")
    db("CREATE TABLE IF NOT EXISTS link_users(name TEXT, uid BIGINT, is_new INTEGER, ts BIGINT, PRIMARY KEY(name, uid))")
    db("CREATE TABLE IF NOT EXISTS emoji(slot TEXT PRIMARY KEY, eid TEXT)")
    db("CREATE TABLE IF NOT EXISTS view_log(ts BIGINT, uid BIGINT, kind TEXT, ref TEXT)")
    db("CREATE TABLE IF NOT EXISTS series_views(sid BIGINT PRIMARY KEY, views INTEGER DEFAULT 0)")
    db("CREATE TABLE IF NOT EXISTS prices(kind TEXT, ref TEXT, price BIGINT, card TEXT, holder TEXT, PRIMARY KEY(kind, ref))")
    db("CREATE TABLE IF NOT EXISTS buys(uid BIGINT, kind TEXT, ref TEXT, ts BIGINT, PRIMARY KEY(uid, kind, ref))")
    db("CREATE TABLE IF NOT EXISTS pays(id BIGINT PRIMARY KEY, uid BIGINT, kind TEXT, ref TEXT, status TEXT, ts BIGINT, file_uid TEXT)")
    db("CREATE TABLE IF NOT EXISTS pending(uid BIGINT PRIMARY KEY, kind TEXT, ref TEXT, ts BIGINT)")
    db("CREATE TABLE IF NOT EXISTS comments(id BIGINT PRIMARY KEY, kind TEXT, ref TEXT, uid BIGINT, name TEXT, "
       "username TEXT, photo TEXT, body TEXT, parent BIGINT, ts BIGINT)")
    db("CREATE TABLE IF NOT EXISTS comment_likes(cid BIGINT, uid BIGINT, PRIMARY KEY(cid, uid))")
    db("CREATE TABLE IF NOT EXISTS chan_users(chat_id BIGINT, uid BIGINT, joined INTEGER DEFAULT 0, ts BIGINT, PRIMARY KEY(chat_id, uid))")
    db("CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT)")
    db("CREATE TABLE IF NOT EXISTS posts(kind TEXT, ref TEXT, chat_id BIGINT, msg_id BIGINT, mtype TEXT, file_id TEXT, "
       "thumb TEXT, genre TEXT, quality TEXT, lang TEXT, status TEXT, PRIMARY KEY(kind, ref))")
    db("CREATE TABLE IF NOT EXISTS main_chans(chat_id BIGINT PRIMARY KEY, title TEXT)")
    db("CREATE TABLE IF NOT EXISTS post_msgs(kind TEXT, ref TEXT, chat_id BIGINT, msg_id BIGINT, PRIMARY KEY(kind, ref, chat_id))")
    db("CREATE TABLE IF NOT EXISTS req_chats(chat_id BIGINT PRIMARY KEY, title TEXT, auto INTEGER DEFAULT 0)")
    db("CREATE TABLE IF NOT EXISTS join_reqs(chat_id BIGINT, uid BIGINT, ts BIGINT, status TEXT, PRIMARY KEY(chat_id, uid))")
    db("CREATE TABLE IF NOT EXISTS art(code TEXT PRIMARY KEY, file_id TEXT)")  # kino/multfilm web ilova rasmi
    for ddl in ("ALTER TABLE films ADD COLUMN cat TEXT DEFAULT 'film'", "ALTER TABLE series ADD COLUMN code TEXT",
                "ALTER TABLE channels ADD COLUMN target INTEGER",  # NULL: eski kanal, 0: cheksiz, N: limit
                "ALTER TABLE prices ADD COLUMN sale INTEGER DEFAULT 0"):  # aksiya foizi
        try:
            db(ddl)
        except Exception:
            pass  # ustun allaqachon bor
    # eski bitta asosiy kanal va uning postlari yangi tuzilmaga ko'chiriladi (qayta ishga tushsa ham xavfsiz)
    old = db("SELECT k, v FROM settings WHERE k IN ('main_channel','main_title')", (), True)
    oc = {r["k"]: r["v"] for r in old}
    if oc.get("main_channel"):
        db("INSERT INTO main_chans(chat_id,title) VALUES(?,?) ON CONFLICT DO NOTHING",
           (int(oc["main_channel"]), oc.get("main_title") or ""))
        db("DELETE FROM settings WHERE k IN ('main_channel','main_title')")
    for r in db("SELECT kind, ref, chat_id, msg_id FROM posts WHERE msg_id IS NOT NULL AND chat_id IS NOT NULL", (), True):
        db("INSERT INTO post_msgs(kind,ref,chat_id,msg_id) VALUES(?,?,?,?) ON CONFLICT DO NOTHING",
           (r["kind"], r["ref"], r["chat_id"], r["msg_id"]))
    db("UPDATE posts SET msg_id=NULL, chat_id=NULL")
    # Bot avval yozib qo'ygan so'rovlar (reqs) ham «Zayafkalar»ga qo'shiladi; mavjud holatlar o'zgarmaydi
    for r in db("SELECT chat_id, title FROM channels WHERE mode='request'", (), True):
        db("INSERT INTO req_chats(chat_id,title,auto) VALUES(?,?,0) ON CONFLICT DO NOTHING", (r["chat_id"], r["title"]))
    db("INSERT INTO join_reqs(chat_id,uid,ts,status) SELECT chat_id, uid, 0, 'wait' FROM reqs "
       "WHERE chat_id IN (SELECT chat_id FROM channels WHERE mode='request') ON CONFLICT DO NOTHING")


def touch(uid):
    db("INSERT INTO users(id,ts) VALUES(?,?) ON CONFLICT DO NOTHING", (uid, int(time.time())))


def get_film(code):
    r = db("SELECT * FROM films WHERE code=?", (str(code).strip().lower(),), True)
    return r[0] if r else None


def search(q):
    q = q.strip().casefold()
    return [f for f in db("SELECT code, name, COALESCE(cat,'film') AS cat FROM films ORDER BY ts DESC", (), True)
            if q in f["name"].casefold()]


def get_series(sid):
    r = db("SELECT * FROM series WHERE id=?", (int(sid),), True)
    return r[0] if r else None


def get_series_by_code(code):
    r = db("SELECT * FROM series WHERE LOWER(code)=?", (str(code).strip().lower(),), True)
    return r[0] if r else None


def code_taken(code, skip_series=None, skip_film=None):
    """Kod kino/multfilm yoki serialda bandmi? (band bo'lsa nimada ekanini qaytaradi)"""
    code = str(code).strip().lower()
    f = get_film(code)
    if f and f["code"] != (skip_film or ""):
        return "kinoda"
    sr = get_series_by_code(code)
    if sr and sr["id"] != skip_series:
        return "serialda"
    return None


def search_series(q):
    q = q.strip().casefold()
    return [s for s in db("SELECT id,name FROM series ORDER BY id DESC", (), True)
            if q in s["name"].casefold()]


_posters = {}
_lock = asyncio.Lock()


# ---------- Telegram initData ----------
def verify_user(init):
    try:
        d = dict(parse_qsl(init, keep_blank_values=True))
        h = d.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(d.items()))
        key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(hmac.new(key, check.encode(), hashlib.sha256).hexdigest(), h):
            return None
        if time.time() - int(d.get("auth_date", "0")) > 86400:
            return None
        user = json.loads(d["user"])
        user["id"] = int(user["id"])
        return user
    except Exception:
        return None


def verify_init(init):
    u = verify_user(init)
    return u["id"] if u else None


# ---------- Premium emoji (ruxsat bo'lmasa oddiy emojiga qaytadi) ----------
SLOTS = {"hello": "👋", "search": "🔎", "admin": "⚙", "check": "✅", "film": "🎬", "series": "📺", "top": "🏆", "watch": "🎥"}
SLOT_INFO = {"hello": "salomlashuv xabari", "search": "«Kinolarni qidirish» tugmasi", "admin": "«Admin panel» tugmasi",
             "check": "«Tekshirish» tugmasi", "film": "kino sarlavhasi", "series": "serial sarlavhasi", "top": "Top 10 sarlavhasi", "watch": "kanal postidagi «Tomosha qilish» tugmasi va sarlavhasi"}
_eids = {}
_plain = {}
_prem_broken = False
_icons_on = False
_CE = re.compile(r'<tg-emoji emoji-id="\d+">(.*?)</tg-emoji>', re.S)


def load_emoji():
    global _eids, _prem_broken, _icons_on
    _eids = {r["slot"]: r["eid"] for r in db("SELECT slot,eid FROM emoji", (), True)}
    _icons_on = "_icons" in _eids
    _eids.pop("_icons", None)
    _prem_broken = False


def em(slot):
    i = None if _prem_broken else _eids.get(slot)
    return f'<tg-emoji emoji-id="{i}">{SLOTS[slot]}</tg-emoji>' if i else SLOTS[slot]


STK_SLOTS = {"hello": "Salomlashuv (/start)", "check": "Obuna tasdiqlanganda", "paid": "To'lov tasdiqlanganda"}


async def send_stk(chat_id, slot):
    fid = _eids.get("st_" + slot)
    if fid:
        try:
            await bot.send_sticker(chat_id, fid)
        except Exception:
            pass


def _strip_premium(method):
    for f in ("text", "caption"):
        v = getattr(method, f, None)
        if isinstance(v, str) and "<tg-emoji" in v:
            setattr(method, f, _CE.sub(r"\1", v))
    rows = getattr(getattr(method, "reply_markup", None), "inline_keyboard", None) or []
    for row in rows:
        for b in row:
            if getattr(b, "icon_custom_emoji_id", None):
                b.icon_custom_emoji_id = None
                b.text = _plain.get(b.text, b.text)


class SafeBot(Bot):
    async def __call__(self, method, *a, **kw):
        global _prem_broken
        try:
            return await super().__call__(method, *a, **kw)
        except TelegramBadRequest as e:
            msg = str(e).lower()
            if _prem_broken or not any(k in msg for k in ("emoji", "icon", "entit", "button")):
                raise
            _prem_broken = True  # premium emoji ruxsat etilmagan: oddiy emojiga o'tamiz
            _strip_premium(method)
            return await super().__call__(method, *a, **kw)


bot = SafeBot(TOKEN)
dp = Dispatcher()
ADM = F.from_user.id.in_(ADMINS)


def btn(text, cd=None, url=None, web=None, slot=None):
    plain = f"{SLOTS[slot]} {text}" if slot else text
    kw = dict(callback_data=cd, url=url, web_app=WebAppInfo(url=web) if web else None)
    eid = None if (_prem_broken or not slot or not _icons_on) else _eids.get(slot)
    if eid:
        try:
            b = InlineKeyboardButton(text=text, icon_custom_emoji_id=eid, **kw)
            _plain[text] = plain
            return b
        except Exception:
            pass
    return InlineKeyboardButton(text=plain, **kw)


def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def home_txt():
    return f"{em('hello')} Kino kodini yuboring yoki «Kinolarni qidirish» tugmasini bosing 👇"


ADM_KB = kb([[btn("➕ Kino qo'shish", "a:add"), btn("🗑 Kino o'chirish", "a:del")],
             [btn("🧸 Multfilm qo'shish", "a:addc"), btn("💰 To'lovlar", "a:pays")],
             [btn("📺 Serial qo'shish", "a:ser"), btn("🔗 Havolalar", "a:links")],
             [btn("🎞 Kinolar ro'yxati", "a:list"), btn("📢 Majburiy kanallar", "a:ch")],
             [btn("📊 Statistika", "a:stat"), btn("📣 Xabar yuborish", "a:bc")],
             [btn("🏆 Top 10", "a:top"), btn("💎 Premium emoji", "a:emoji")],
             [btn("🎭 Stikerlar", "a:stk"), btn("📡 Asosiy kanallar", "a:main")],
             [btn("🖼 Kino/multfilm rasmi", "a:art"), btn("✅ Zayafkalar", "a:jr")]])


def home_kb(uid):
    rows = [[btn("Kinolarni qidirish", web=WEBAPP_URL, slot="search")]]
    if uid in ADMINS:
        rows.append([btn("Admin panel", "a:menu", slot="admin")])
    return kb(rows)


# ---------- Obunani tekshirish ----------
AUTO_DROP = os.getenv("AUTO_DROP", "1") == "1"  # 0 qo'ysangiz, avtomatik uzilish o'chadi


def get_channel(chat_id):
    r = db("SELECT * FROM channels WHERE chat_id=?", (chat_id,), True)
    return r[0] if r else None


def joined_count(chat_id):
    return db("SELECT COUNT(*) AS n FROM chan_users WHERE chat_id=? AND joined=1", (chat_id,), True)[0]["n"]


def remove_channel(chat_id):
    for tbl in ("channels", "reqs", "chan_users"):
        db(f"DELETE FROM {tbl} WHERE chat_id=?", (chat_id,))


async def tell_admins(text):
    for a in ADMINS:
        try:
            await bot.send_message(a, text)
        except Exception:
            pass


async def check_limit(chat_id):
    """Buyurtma qilingan obunachi soni to'lgan bo'lsa, kanalni majburiy obunadan uzadi."""
    ch = get_channel(chat_id)
    if not ch or not ch["target"]:
        return False
    n = joined_count(chat_id)
    if n < ch["target"]:
        return False
    remove_channel(chat_id)  # shu yergacha await yo'q: ikki marta uzilib, ikki marta xabar ketmaydi
    unit = "odam havolani ochdi" if ch["mode"] == "link" else "obunachi"
    await tell_admins(f"🎉 «{ch['title']}» buyurtmasi bajarildi: {n}/{ch['target']} {unit}.\n"
                      "Majburiy obunadan avtomatik uzildi.")
    return True


async def count_join(chat_id, uid, from_bot=False):
    """Bot orqali kelgan yangi obunachini bir marta sanaydi.
    from_bot=False bo'lsa, faqat bot obuna bo'lishni so'ragan odam sanaladi."""
    ch = get_channel(chat_id)
    if not ch or uid in ADMINS:
        return
    row = db("SELECT joined FROM chan_users WHERE chat_id=? AND uid=?", (chat_id, uid), True)
    if (row and row[0]["joined"]) or (not row and not from_bot):
        return
    db("INSERT INTO chan_users(chat_id,uid,joined,ts) VALUES(?,?,1,?) "
       "ON CONFLICT(chat_id,uid) DO UPDATE SET joined=1, ts=excluded.ts", (chat_id, uid, int(time.time())))
    await check_limit(chat_id)


async def disconnect_channel(chat_id):
    """Eski qoida: faqat limit sozlanmagan (target NULL) so'rovli kanallar uchun."""
    ch = get_channel(chat_id)
    if not ch or ch["mode"] != "request" or ch["target"] is not None:
        return
    remove_channel(chat_id)
    await tell_admins(f"🔌 «{ch['title']}» majburiy obunadan uzildi: so'rov yuborgan foydalanuvchi tasdiqlandi.\n"
                      "Qayta ulash: Admin panel → Majburiy kanallar.")


async def is_sub(uid, ch):
    if ch["mode"] == "link":  # ixtiyoriy havola: foydalanuvchi uni bir marta ochgan bo'lishi kerak
        return bool(db("SELECT 1 AS x FROM chan_users WHERE chat_id=? AND uid=? AND joined<>0", (ch["chat_id"], uid), True))
    try:
        m = await bot.get_chat_member(ch["chat_id"], uid)
        if m.status in ("member", "administrator", "creator"):
            if (AUTO_DROP and ch["mode"] == "request" and ch["target"] is None
                    and db("SELECT 1 AS x FROM reqs WHERE chat_id=? AND uid=?", (ch["chat_id"], uid), True)):
                await disconnect_channel(ch["chat_id"])  # bu odam so'rov yuborgan edi va tasdiqlangan
            return True
        if m.status == "restricted" and getattr(m, "is_member", False):
            return True
    except Exception:
        pass
    if ch["mode"] == "request":
        return bool(db("SELECT 1 AS x FROM reqs WHERE chat_id=? AND uid=?", (ch["chat_id"], uid), True))
    return False


async def missing(uid):
    if uid in ADMINS:
        return []
    chs = db("SELECT * FROM channels", (), True)
    if not chs:
        return []
    res = await asyncio.gather(*[is_sub(uid, c) for c in chs])
    asked = {r["chat_id"]: r["joined"] for r in db("SELECT chat_id, joined FROM chan_users WHERE uid=?", (uid,), True)}
    for c, ok in zip(chs, res):
        if not ok and c["chat_id"] not in asked:  # bu odamdan obuna so'raldi: keyin qo'shilsa sanaladi
            db("INSERT INTO chan_users(chat_id,uid,joined,ts) VALUES(?,?,0,?) ON CONFLICT DO NOTHING",
               (c["chat_id"], uid, int(time.time())))
        elif ok and asked.get(c["chat_id"]) == 0:
            await count_join(c["chat_id"], uid)
    return [c for c, ok in zip(chs, res) if not ok]


def sub_kb(miss, code=None):
    rows = [[btn("🔗 " + c["title"], web=f"{WEBAPP_URL}/?l={c['chat_id']}") if c["mode"] == "link"
             else btn("📢 " + c["title"], url=c["link"])] for c in miss]
    rows.append([btn("Tekshirish", "chk:" + (code or ""), slot="check")])
    return kb(rows)


async def gate(uid, chat_id, code=None):
    miss = await missing(uid)
    if not miss:
        return True
    await bot.send_message(chat_id, "Davom etish uchun kanallarga obuna bo'ling, so'ng «Tekshirish» tugmasini bosing 👇",
                           reply_markup=sub_kb(miss, code))
    return False


def log_view(uid, kind, ref):
    if uid not in ADMINS:  # admin sinovlari statistikani buzmasin
        db("INSERT INTO view_log(ts,uid,kind,ref) VALUES(?,?,?,?)", (int(time.time()), uid, kind, str(ref)))


def sale_price(base, sale):
    """Aksiya foizi ayirilgan narx (so'mgacha pastga yaxlitlanadi)."""
    return max(1, int(base) * (100 - int(sale or 0)) // 100)


def price_of(kind, ref):
    """price: to'lanadigan narx, base: aksiyasiz narx, sale: foiz."""
    r = db("SELECT price, card, holder, sale FROM prices WHERE kind=? AND ref=?", (kind, str(ref)), True)
    if not r or (r[0]["price"] or 0) <= 0:
        return None
    p = r[0]
    return {**p, "base": p["price"], "sale": p["sale"] or 0, "price": sale_price(p["price"], p["sale"])}


def has_buy(uid, kind, ref):
    return uid in ADMINS or bool(db("SELECT 1 AS x FROM buys WHERE uid=? AND kind=? AND ref=?", (uid, kind, str(ref)), True))


def money(n):
    return f"{int(n):,}".replace(",", " ")


def item_name(kind, ref):
    if kind == "film":
        f = get_film(ref)
        return f["name"] if f else str(ref)
    s = get_series(int(ref)) if str(ref).isdigit() else None
    return s["name"] if s else str(ref)


async def paywall(chat_id, kind, ref, name):
    """Pullik bo'lsa va sotib olinmagan bo'lsa: to'lov ma'lumotini yuboradi va False qaytaradi."""
    pr = price_of(kind, ref)
    if not pr or has_buy(chat_id, kind, ref):
        return True
    db("INSERT INTO pending(uid,kind,ref,ts) VALUES(?,?,?,?) ON CONFLICT(uid) DO UPDATE SET "
       "kind=excluded.kind, ref=excluded.ref, ts=excluded.ts", (chat_id, kind, str(ref), int(time.time())))
    holder = f"\n👤 {escape(pr['holder'])}" if pr["holder"] else ""
    cost = f"<b>{money(pr['price'])} so'm</b>"
    if pr["sale"]:
        cost = f"<s>{money(pr['base'])}</s> {cost}\n🔥 <b>AKSIYA: −{pr['sale']}%</b>"
    await bot.send_message(
        chat_id,
        f"🔒 <b>{escape(name)}</b> — pullik.\n\nNarxi: {cost}\n"
        f"💳 Karta: <code>{escape(pr['card'])}</code>{holder}\n\n"
        "To'lovni qilgach, <b>chek</b> (screenshot) rasmini shu yerga yuboring. Tasdiqlangach darhol yuboriladi.",
        parse_mode="HTML")
    return False


async def send_film(chat_id, f):
    if not await paywall(chat_id, "film", f["code"], f["name"]):
        return
    await bot.copy_message(chat_id, STORAGE, f["msg_id"], parse_mode="HTML", protect_content=PROTECT,
                           caption=f"{em('film')} <b>{escape(f['name'])}</b>\nKod: <code>{escape(f['code'])}</code>")
    db("UPDATE films SET views=views+1 WHERE code=?", (f["code"],))
    log_view(chat_id, "film", f["code"])


async def copy_store(chat_id, msg_id):
    for _ in range(5):
        try:
            return await bot.copy_message(STORAGE, chat_id, msg_id)
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
    raise RuntimeError("flood")


PAGE = 40


def eps_kb(sid, page=0):
    eps = [r["ep"] for r in db("SELECT ep FROM series_eps WHERE sid=? ORDER BY ep", (sid,), True)]
    if not eps:
        return None
    part = eps[page * PAGE:(page + 1) * PAGE]
    rows = [[btn(f"{e}-qism", f"e:{sid}:{e}") for e in part[i:i + 4]] for i in range(0, len(part), 4)]
    nav = []
    if page > 0:
        nav.append(btn("⬅️", f"sp:{sid}:{page - 1}"))
    if (page + 1) * PAGE < len(eps):
        nav.append(btn("➡️", f"sp:{sid}:{page + 1}"))
    if nav:
        rows.append(nav)
    return kb(rows)


async def send_series(chat_id, sid):
    s = get_series(sid)
    if not s:
        await bot.send_message(chat_id, "Serial topilmadi.")
        return
    if not await paywall(chat_id, "ser", sid, s["name"]):
        return
    n = db("SELECT COUNT(*) AS n FROM series_eps WHERE sid=?", (sid,), True)[0]["n"]
    code_line = f"\nKod: <code>{escape(s['code'])}</code>" if s.get("code") else ""
    await bot.send_photo(chat_id, s["poster"], parse_mode="HTML", reply_markup=eps_kb(sid),
                         caption=f"{em('series')} <b>{escape(s['name'])}</b>{code_line}\nQismlar: {n}\nKerakli qismni tanlang 👇")


async def send_episode(chat_id, sid, ep):
    r = db("SELECT msg_id FROM series_eps WHERE sid=? AND ep=?", (sid, ep), True)
    s = get_series(sid)
    if not (r and s):
        return False
    if not await paywall(chat_id, "ser", sid, s["name"]):
        return True
    await bot.copy_message(chat_id, STORAGE, r[0]["msg_id"], parse_mode="HTML", protect_content=PROTECT,
                           caption=f"{em('series')} <b>{escape(s['name'])}</b> — {ep}-qism")
    db("INSERT INTO series_views(sid,views) VALUES(?,1) ON CONFLICT(sid) DO UPDATE SET views=series_views.views+1", (sid,))
    log_view(chat_id, "ser", sid)
    return True


async def deliver(chat_id, code):
    if code.startswith("film_"):
        f = get_film(code[5:])
        if f:
            await send_film(chat_id, f)
            return True
    elif code.startswith("ser_") and code[4:].isdigit():
        if get_series(int(code[4:])):
            await send_series(chat_id, int(code[4:]))
            return True
    elif code.startswith("ep_"):
        parts = code[3:].split("_")
        if len(parts) == 2 and all(x.isdigit() for x in parts):
            return await send_episode(chat_id, int(parts[0]), int(parts[1]))
    return False


# ---------- Foydalanuvchi qismi ----------
@dp.message(CommandStart())
async def start(m: Message, command: CommandObject, state: FSMContext):
    await state.clear()
    uid = m.from_user.id
    is_new = not db("SELECT 1 AS x FROM users WHERE id=?", (uid,), True)
    touch(uid)
    arg = command.args or ""
    if uid in ADMINS and arg.startswith("rasm_") and get_film(arg[5:]):
        await ask_film_art(m, state, get_film(arg[5:]))
        return
    if uid in ADMINS and re.fullmatch(r"rasms_[0-9]{1,12}", arg) and get_series(int(arg[6:])):
        sr = get_series(int(arg[6:]))
        await state.update_data(sid=sr["id"])
        await state.set_state(SerPoster.photo)
        await m.answer(f"🖼 «{sr['name']}» uchun yangi rasmni yuboring. Bekor qilish: /cancel")
        return
    code = arg if arg.startswith(("film_", "ser_", "ep_")) else None
    if arg and not code and db("SELECT 1 AS x FROM links WHERE name=?", (arg.lower(),), True):
        db("INSERT INTO link_users(name,uid,is_new,ts) VALUES(?,?,?,?) ON CONFLICT DO NOTHING",
           (arg.lower(), uid, 1 if is_new else 0, int(time.time())))
    if not await gate(uid, m.chat.id, code):
        return
    if code:
        if await deliver(m.chat.id, code):
            return
        await m.answer("Topilmadi.")
    await send_stk(m.chat.id, "hello")
    await m.answer(home_txt(), parse_mode="HTML", reply_markup=home_kb(uid))


@dp.callback_query(F.data.startswith("chk:"))
async def chk(cb: CallbackQuery):
    if await missing(cb.from_user.id):
        await cb.answer("Hali hammasiga obuna bo'lmadingiz", show_alert=True)
        return
    code = cb.data[4:]
    await cb.message.edit_text("Obuna tasdiqlandi ✅")
    await send_stk(cb.message.chat.id, "check")
    if not (code and await deliver(cb.message.chat.id, code)):
        await cb.message.answer(home_txt(), parse_mode="HTML", reply_markup=home_kb(cb.from_user.id))
    await cb.answer()


@dp.callback_query(F.data.startswith("f:"))
async def pick(cb: CallbackQuery):
    code = cb.data[2:]
    await cb.answer()
    if not await gate(cb.from_user.id, cb.message.chat.id, "film_" + code):
        return
    f = get_film(code)
    if f:
        await send_film(cb.message.chat.id, f)


@dp.callback_query(F.data.startswith("s:"))
async def ser_pick(cb: CallbackQuery):
    sid = cb.data[2:]
    await cb.answer()
    if not await gate(cb.from_user.id, cb.message.chat.id, "ser_" + sid):
        return
    if sid.isdigit():
        await send_series(cb.message.chat.id, int(sid))


@dp.callback_query(F.data.startswith("sp:"))
async def ser_page(cb: CallbackQuery):
    _, sid, page = cb.data.split(":")
    await cb.message.edit_reply_markup(reply_markup=eps_kb(int(sid), int(page)))
    await cb.answer()


@dp.callback_query(F.data.startswith("e:"))
async def ep_cb(cb: CallbackQuery):
    _, sid, ep = cb.data.split(":")
    await cb.answer()
    if not await gate(cb.from_user.id, cb.message.chat.id, "ser_" + sid):
        return
    await send_episode(cb.message.chat.id, int(sid), int(ep))


@dp.chat_join_request()
async def join_req(e: ChatJoinRequest):
    # Har bir so'rov yozib qo'yiladi. Avto-qabul yoqilmagan bo'lsa, tasdiqlashni admin «✅ Zayafkalar» orqali qiladi.
    db("INSERT INTO req_chats(chat_id,title,auto) VALUES(?,?,0) ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title",
       (e.chat.id, (e.chat.title or str(e.chat.id))[:60]))
    db("INSERT INTO join_reqs(chat_id,uid,ts,status) VALUES(?,?,?,'wait') "
       "ON CONFLICT(chat_id,uid) DO UPDATE SET status='wait', ts=excluded.ts", (e.chat.id, e.from_user.id, int(time.time())))
    ch = get_channel(e.chat.id)
    if ch:
        db("INSERT INTO reqs(chat_id,uid) VALUES(?,?) ON CONFLICT DO NOTHING", (e.chat.id, e.from_user.id))
        if ch["mode"] == "request":
            via_bot = bool(e.invite_link and e.invite_link.invite_link == ch["link"])
            await count_join(e.chat.id, e.from_user.id, via_bot)
    if db("SELECT 1 AS x FROM req_chats WHERE chat_id=? AND auto=1", (e.chat.id,), True):
        await approve_one(e.chat.id, e.from_user.id)


FATAL = ("rights", "administrator", "chat not found", "kicked", "forbidden", "not a member", "have no")


async def approve_one(chat_id, uid):
    """'ok' | 'bad' (so'rov eskirgan / odam allaqachon a'zo) | 'fatal' (botda huquq yo'q: so'rovlar saqlanib qoladi)."""
    for _ in range(4):
        try:
            await bot.approve_chat_join_request(chat_id, uid)
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
            continue
        except Exception as e:
            if any(k in str(e).lower() for k in FATAL):
                return "fatal"
            db("UPDATE join_reqs SET status='bad' WHERE chat_id=? AND uid=?", (chat_id, uid))
            return "bad"
        db("UPDATE join_reqs SET status='ok' WHERE chat_id=? AND uid=?", (chat_id, uid))
        return "ok"
    return "fatal"


_jr_busy = set()


async def approve_all(chat_id, admin_chat):
    ok = bad = 0
    fatal = False
    try:
        while not fatal:
            rows = db("SELECT uid FROM join_reqs WHERE chat_id=? AND status='wait' ORDER BY ts LIMIT 200", (chat_id,), True)
            if not rows:
                break
            for r in rows:
                res = await approve_one(chat_id, r["uid"])
                if res == "fatal":
                    fatal = True
                    break
                ok += res == "ok"
                bad += res == "bad"
                await asyncio.sleep(0.05)  # Telegram limiti: soniyasiga ~30 ta
    finally:
        _jr_busy.discard(chat_id)
    left = db("SELECT COUNT(*) AS n FROM join_reqs WHERE chat_id=? AND status='wait'", (chat_id,), True)[0]["n"]
    text = f"✅ Qabul qilindi: {ok}"
    if bad:
        text += f"\n⚠️ Eskirgan yoki allaqachon a'zo: {bad}"
    if fatal:
        text += (f"\n⛔ To'xtadi: botda «a'zolarni qo'shish» (taklif qilish) huquqi yo'q yoki u kanalda admin emas. "
                 f"Qolgan: {left}. Huquqni berib, qayta bosing.")
    t = await tg_pending(chat_id)
    if t:
        text += f"\n📲 Telegramda hali kutayotgan: {t}" + (" (botga noma'lum, ilovada qabul qiling)" if t and not left else "")
    await bot.send_message(admin_chat, text, reply_markup=ADM_KB)


@dp.callback_query(F.data == "a:jr", ADM)
async def a_jr(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    chats = req_chats()
    tgn = await asyncio.gather(*[tg_pending(c["chat_id"]) for c in chats])
    rows = [[btn(f"{c['title']} — ⏳ {c['n'] if t is None or t <= c['n'] else t}" + (" · 🤖" if c["auto"] else ""), f"jr:{c['chat_id']}")]
            for c, t in zip(chats, tgn)]
    rows.append([btn("⬅️ Admin panel", "a:menu")])
    await cb.message.answer(
        "✅ <b>Zayafkalar (qo'shilish so'rovlari)</b>\n\nBot faqat <b>o'zi ko'rgan</b> so'rovlarni qabul qila oladi: shu yangilanishdan "
        "keyin kelganlarini. Bot kanal/guruhda admin va «a'zolarni qo'shish» huquqiga ega bo'lishi kerak.\n\n"
        "Eski so'rovlarni Telegram botlarga ko'rsatmaydi. Ularni bir marta Telegram ilovasida qabul qiling: kanal → "
        "so'rovlar ro'yxati → «Hammasini qabul qilish». Shundan keyin hammasini bot o'zi qiladi: "
        "kanalni tanlab «🤖 Avto-qabul»ni yoqing.\n\n" + ("" if rows[:-1] else "Hali so'rov kelmagan."),
        parse_mode="HTML", reply_markup=kb(rows))
    await cb.answer()


async def tg_pending(chat_id):
    """Telegram o'zi aytgan kutayotgan so'rovlar soni: faqat shu bot yaratgan so'rovli havola bo'yicha. Bilinmasa None."""
    ch = get_channel(chat_id)
    if not ch or ch["mode"] != "request" or "t.me/+" not in (ch["link"] or ""):
        return None
    try:
        return (await bot.edit_chat_invite_link(chat_id, ch["link"])).pending_join_request_count
    except Exception:
        return None


def req_chats():
    return db("SELECT c.chat_id, c.title, c.auto, (SELECT COUNT(*) FROM join_reqs j WHERE j.chat_id=c.chat_id AND j.status='wait') AS n "
              "FROM req_chats c ORDER BY c.chat_id DESC", (), True)


async def show_jr(msg, chat_id, edit=False):
    c = [x for x in req_chats() if x["chat_id"] == chat_id]
    if not c:
        await msg.answer("Topilmadi.")
        return
    c = c[0]
    t = await tg_pending(chat_id)
    text = f"✅ {c['title']}\n\n⏳ Botga ma'lum kutayotgan so'rovlar: {c['n']}\n"
    if t is not None:
        text += f"📲 Telegram hisobi (bot havolasi bo'yicha): {t}\n"
        if t > c["n"]:
            text += (f"⚠️ {t - c['n']} tasi botga noma'lum (bot ko'rmagan yoki boshqa havoladan). "
                     "Ularni Telegram ilovasida qabul qiling.\n")
    text += f"🤖 Avto-qabul: {'yoqilgan' if c['auto'] else "o'chiq"}"
    rows = []
    if c["n"]:
        rows.append([btn(f"✅ Hammasini qabul qilish ({c['n']})", f"jra:{chat_id}")])
    rows.append([btn("🤖 Avto-qabulni " + ("o'chirish" if c["auto"] else "yoqish"), f"jrt:{chat_id}")])
    rows.append([btn("⬅️ Ro'yxat", "a:jr")])
    try:
        await (msg.edit_text if edit else msg.answer)(text, reply_markup=kb(rows))
    except TelegramBadRequest:
        pass


@dp.callback_query(F.data.regexp(r"^jr:-?\d+$"), ADM)
async def jr_view(cb: CallbackQuery):
    await show_jr(cb.message, int(cb.data[3:]))
    await cb.answer()


@dp.callback_query(F.data.regexp(r"^jra:-?\d+$"), ADM)
async def jr_all(cb: CallbackQuery):
    cid = int(cb.data[4:])
    if cid in _jr_busy:
        await cb.answer("Qabul qilish davom etyapti, kuting", show_alert=True)
        return
    _jr_busy.add(cid)
    t = asyncio.create_task(approve_all(cid, cb.message.chat.id))
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    await cb.message.answer("Qabul qilish boshlandi. Tugagach xabar beraman (taxminan 1 daqiqada 1500 ta).")
    await cb.answer()


@dp.callback_query(F.data.regexp(r"^jrt:-?\d+$"), ADM)
async def jr_toggle(cb: CallbackQuery):
    cid = int(cb.data[4:])
    db("UPDATE req_chats SET auto = 1 - COALESCE(auto,0) WHERE chat_id=?", (cid,))
    await show_jr(cb.message, cid, edit=True)
    await cb.answer("O'zgartirildi")


def delete_comments(kind, ref):
    db("DELETE FROM comment_likes WHERE cid IN (SELECT id FROM comments WHERE kind=? AND ref=?)", (kind, str(ref)))
    db("DELETE FROM comments WHERE kind=? AND ref=?", (kind, str(ref)))


# ---------- Asosiy kanal postlari ----------
DEFAULT_LANG = "O‘zbek tilida"
STATUS_DONE, STATUS_GOING = "Tugallangan", "Davom etmoqda"


def get_setting(k):
    r = db("SELECT v FROM settings WHERE k=?", (k,), True)
    return r[0]["v"] if r else None


def set_setting(k, v):
    db("INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


def get_post(kind, ref):
    r = db("SELECT * FROM posts WHERE kind=? AND ref=?", (kind, str(ref)), True)
    return r[0] if r else None


def save_post(kind, ref, d, status):
    """Post ma'lumotini saqlaydi. Eski xabar raqami (agar bo'lsa) o'chirilmaydi: publish uni almashtiradi."""
    m = d["media"]
    db("INSERT INTO posts(kind,ref,mtype,file_id,thumb,genre,quality,lang,status) VALUES(?,?,?,?,?,?,?,?,?) "
       "ON CONFLICT(kind,ref) DO UPDATE SET mtype=excluded.mtype, file_id=excluded.file_id, thumb=excluded.thumb, "
       "genre=excluded.genre, quality=excluded.quality, lang=excluded.lang, status=excluded.status",
       (kind, str(ref), m["type"], m["id"], m["thumb"], d.get("genre", ""), d.get("quality", ""),
        d.get("lang") or DEFAULT_LANG, status))


def media_of(m):
    if m.photo:
        return {"type": "photo", "id": m.photo[-1].file_id, "thumb": m.photo[-1].file_id}
    v = m.animation or m.video
    return {"type": "animation" if m.animation else "video", "id": v.file_id,
            "thumb": v.thumbnail.file_id if v.thumbnail else ""}


def post_caption(kind, ref, post):
    if kind == "film":
        it = get_film(ref)
        name, code, parts = it["name"], it["code"], 1
    else:
        it = get_series(int(ref))
        name, code = it["name"], it.get("code")
        parts = db("SELECT COUNT(*) AS n FROM series_eps WHERE sid=?", (int(ref),), True)[0]["n"]
    lang = post["lang"] or DEFAULT_LANG
    flag = "🇺🇿" if "zbek" in lang.lower() else "🌐"
    info = [f"Qism: {parts} ta", f"Holati: {post['status'] or STATUS_DONE}"]
    if post["quality"]:
        info.append(f"Sifati: {escape(post['quality'])}")
    if post["genre"]:
        info.append(f"Janri: {escape(post['genre'])}")
    box = "╭───────────────\n" + "\n".join("├‣ " + x for x in info) + "\n╰───────────────"
    quote = [f"🔑 Kod: <code>{escape(code)}</code>"] if code else []
    pr = price_of(kind, ref)
    if pr:
        if pr["sale"]:
            quote.append(f"💰 Narx: <s>{money(pr['base'])}</s> {money(pr['price'])} so'm")
            quote.append(f"🔥 SKIDKA −{pr['sale']}%")
        else:
            quote.append(f"💰 Narx: {money(pr['price'])} so'm")
    quoted = "\n\n<blockquote>" + "\n".join(quote) + "</blockquote>" if quote else ""
    return (f"{em('watch')} <b>Nomi: {escape(name)}</b>\n\n{flag} {escape(lang)} ✅\n\n{box}{quoted}\n\n"
            "Tomosha qilish tugmasini bosing 🔰")


async def post_kb(kind, ref):
    arg = f"film_{ref}" if kind == "film" else f"ser_{ref}"
    return kb([[btn("Tomosha qilish ✅", url=f"https://t.me/{(await bot.me()).username}?start={arg}", slot="watch")]])


async def tg_retry(call):
    try:
        return await call()
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after + 1)
        return await call()


def main_chans():
    return db("SELECT chat_id, title FROM main_chans ORDER BY chat_id DESC", (), True)


def post_msgs(kind, ref):
    return db("SELECT chat_id, msg_id FROM post_msgs WHERE kind=? AND ref=?", (kind, str(ref)), True)


async def publish(kind, ref, missing_only=False):
    """Barcha asosiy kanallarga post yuboradi.
    (yuborilgan soni, xatolar ro'yxati) qaytaradi. missing_only: faqat posti yo'q kanallarga."""
    post, chans = get_post(kind, ref), main_chans()
    if not post:
        return 0, ["Bu kontent uchun post ma'lumoti yo'q."]
    if not chans:
        return 0, ["Asosiy kanal ulanmagan. Admin panel → 📡 Asosiy kanallar."]
    have = {r["chat_id"]: r["msg_id"] for r in post_msgs(kind, ref)}
    ok, errs = 0, []
    send = {"photo": bot.send_photo, "video": bot.send_video, "animation": bot.send_animation}[post["mtype"]]
    for c in chans:
        if missing_only and c["chat_id"] in have:
            ok += 1
            continue
        try:
            caption, markup = post_caption(kind, ref, post), await post_kb(kind, ref)
            msg = await tg_retry(lambda: send(c["chat_id"], post["file_id"], caption=caption, parse_mode="HTML", reply_markup=markup))
        except Exception as e:
            errs.append(f"{c['title'] or c['chat_id']}: {str(e)[:120]}")
            continue
        old = have.get(c["chat_id"])
        db("INSERT INTO post_msgs(kind,ref,chat_id,msg_id) VALUES(?,?,?,?) ON CONFLICT(kind,ref,chat_id) DO UPDATE SET msg_id=excluded.msg_id",
           (kind, str(ref), c["chat_id"], msg.message_id))
        if old:  # shu kanalda eski post bo'lsa, u almashtiriladi
            await delete_post_message(c["chat_id"], old)
        ok += 1
    return ok, errs


async def refresh_post(kind, ref):
    """Kanallardagi postlarni yangilaydi: "ok", "none" (post yo'q) yoki "fail" (bittasi ham yangilanmasa/xato bo'lsa)."""
    post, msgs = get_post(kind, ref), post_msgs(kind, ref)
    if not post or not msgs:
        return "none"
    res = "ok"
    for r in msgs:
        try:
            caption, markup = post_caption(kind, ref, post), await post_kb(kind, ref)
            await tg_retry(lambda: bot.edit_message_caption(chat_id=r["chat_id"], message_id=r["msg_id"],
                                                            caption=caption, parse_mode="HTML", reply_markup=markup))
        except Exception as e:
            if "not modified" not in str(e).lower():
                res = "fail"
    return res


async def delete_post_message(chat_id, msg_id):
    try:
        await bot.delete_message(chat_id, msg_id)
    except Exception:
        pass


async def remove_post(kind, ref):
    msgs = post_msgs(kind, ref)
    db("DELETE FROM posts WHERE kind=? AND ref=?", (kind, str(ref)))
    db("DELETE FROM post_msgs WHERE kind=? AND ref=?", (kind, str(ref)))
    for r in msgs:
        await delete_post_message(r["chat_id"], r["msg_id"])


async def publish_report(msg, kind, ref, missing_only=False):
    ok, errs = await publish(kind, ref, missing_only)
    total = len(main_chans())
    if errs:
        await msg.answer(f"⚠️ Postlar: {ok}/{total} kanalga yuborildi.\n" + "\n".join(errs[:6]),
                         reply_markup=kb([[btn("📤 Qolganlariga qayta yuborish", f"pp:{kind}:{ref}")]]))
    else:
        await msg.answer(f"📡 Post {ok} ta kanalga yuborildi ✅")


# ---------- Admin panel (ikkala admin uchun bir xil) ----------
class AddFilm(StatesGroup):
    media = State()
    video = State()
    code = State()
    name = State()
    genre = State()
    quality = State()
    lang = State()
    poster = State()


class FilmPoster(StatesGroup):
    code = State()
    photo = State()


class DelFilm(StatesGroup):
    code = State()


class AddChan(StatesGroup):
    target = State()
    chat = State()
    mode = State()


class AddLink(StatesGroup):
    target = State()
    url = State()
    title = State()


class MainChan(StatesGroup):
    chat = State()


class EditChan(StatesGroup):
    target = State()
    title = State()
    link = State()


class Broadcast(StatesGroup):
    msg = State()


class AddSer(StatesGroup):
    media = State()
    name = State()
    code = State()
    poster = State()
    genre = State()
    quality = State()
    lang = State()
    status = State()
    eps = State()


class SerPoster(StatesGroup):
    photo = State()


class NewLink(StatesGroup):
    name = State()


class EmojiPick(StatesGroup):
    wait = State()


class StickerPick(StatesGroup):
    wait = State()


@dp.message(Command("admin"), ADM)
async def admin_cmd(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("⚙ Admin panel", reply_markup=ADM_KB)


@dp.callback_query(F.data == "a:menu", ADM)
async def a_menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.message.answer("⚙ Admin panel", reply_markup=ADM_KB)
    await cb.answer()


@dp.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Bekor qilindi.", reply_markup=ADM_KB if m.from_user.id in ADMINS else home_kb(m.from_user.id))


# --- kino qo'shish ---
@dp.callback_query(F.data == "a:add", ADM)
async def a_add(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.update_data(cat="film")
    await state.set_state(AddFilm.media)
    await cb.message.answer("🖼 Avval kanal posti uchun rasm yoki qisqa video yuboring.\nBekor qilish: /cancel")
    await cb.answer()


@dp.callback_query(F.data == "a:addc", ADM)
async def a_addc(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.update_data(cat="cartoon")
    await state.set_state(AddFilm.media)
    await cb.message.answer("🧸 Avval multfilm posti uchun rasm yoki qisqa video yuboring.\nBekor qilish: /cancel")
    await cb.answer()


@dp.message(AddFilm.media, F.photo | F.video | F.animation, ADM)
async def af_media(m: Message, state: FSMContext):
    await state.update_data(media=media_of(m))
    await state.set_state(AddFilm.video)
    what = "multfilmning" if (await state.get_data()).get("cat") == "cartoon" else "kinoning"
    await m.answer(f"✅ Qabul qilindi. Endi {what} o'zini (to'liq video yoki fayl) yuboring:")


@dp.message(AddSer.media, F.photo | F.video | F.animation, ADM)
async def ser_media(m: Message, state: FSMContext):
    await state.update_data(media=media_of(m))
    await state.set_state(AddSer.name)
    await m.answer("✅ Qabul qilindi. Serial nomini yozing:")


@dp.message(AddFilm.media, ADM)
@dp.message(AddSer.media, ADM)
async def media_bad(m: Message):
    await m.answer("Rasm yoki qisqa video yuboring (fayl ko'rinishida emas). Bekor qilish: /cancel")


@dp.message(AddFilm.video, F.video | F.document, ADM)
async def af_video(m: Message, state: FSMContext):
    try:
        cp = await copy_store(m.chat.id, m.message_id)
    except Exception:
        await m.answer("Ombor kanaliga yuborib bo'lmadi. Bot kanalda admin ekanini va STORAGE_CHANNEL to'g'riligini tekshiring.")
        return
    await state.update_data(msg_id=cp.message_id)
    await state.set_state(AddFilm.code)
    await m.answer("Kino kodini yozing (lotin harf, raqam, _ yoki -; masalan 105):")


@dp.message(AddFilm.video, ADM)
async def af_video_bad(m: Message):
    await m.answer("Video yoki fayl yuboring. Bekor qilish: /cancel")


@dp.message(AddFilm.code, F.text, ADM)
async def af_code(m: Message, state: FSMContext):
    code = m.text.strip().lower()
    if not re.fullmatch(r"[a-z0-9_-]{1,32}", code):
        await m.answer("Kod faqat lotin harf, raqam, _ yoki - bo'lsin (32 belgigacha). Qayta yozing:")
        return
    if get_series_by_code(code):
        await m.answer("Bu kod serialda band. Boshqa kod yozing:")
        return
    await state.update_data(code=code)
    await state.set_state(AddFilm.name)
    note = "\n⚠️ Bu kod band, eski kino almashtiriladi." if get_film(code) else ""
    await m.answer("Kino nomini yozing:" + note)


@dp.message(AddFilm.name, F.text, ADM)
async def af_name(m: Message, state: FSMContext):
    await state.update_data(name=m.text.strip()[:80])
    await state.set_state(AddFilm.poster)
    await m.answer(ASK_POSTER, parse_mode="HTML")


@dp.message(AddFilm.poster, F.photo, ADM)
async def af_poster(m: Message, state: FSMContext):
    await state.update_data(poster=m.photo[-1].file_id)
    await state.set_state(AddFilm.genre)
    await m.answer(ASK_GENRE)


@dp.message(AddFilm.poster, ADM)
async def af_poster_bad(m: Message):
    await m.answer("Rasmni oddiy rasm (photo) qilib yuboring, fayl yoki video emas. Bekor qilish: /cancel")


def set_art(code, file_id):
    db("INSERT INTO art(code,file_id) VALUES(?,?) ON CONFLICT(code) DO UPDATE SET file_id=excluded.file_id", (code, file_id))


ASK_POSTER = ("📱 Endi <b>WEB ILOVA</b> uchun rasm yuboring.\nU kanalga ketmaydi. Ilovada qanday shaklda yuborsangiz, "
              "shunday ko'rinadi.")
ASK_GENRE = "🎭 Janrini yozing (masalan: Sarguzasht, komediya). Kerak bo'lmasa - yuboring:"
ASK_QUALITY = "📀 Sifatini yozing (masalan: 1080p). Kerak bo'lmasa - yuboring:"
ASK_LANG = f"🌐 Tilini yozing. «{DEFAULT_LANG}» bo'lsa - yuboring:"


def field(text):
    t = " ".join(text.split())[:60]
    return "" if t == "-" else t


@dp.message(AddFilm.genre, F.text, ADM)
async def af_genre(m: Message, state: FSMContext):
    await state.update_data(genre=field(m.text))
    await state.set_state(AddFilm.quality)
    await m.answer(ASK_QUALITY)


@dp.message(AddFilm.quality, F.text, ADM)
async def af_quality(m: Message, state: FSMContext):
    await state.update_data(quality=field(m.text))
    await state.set_state(AddFilm.lang)
    await m.answer(ASK_LANG)


@dp.message(AddFilm.lang, F.text, ADM)
async def af_lang(m: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()  # ikki marta yozilsa, ikki post ketmasin
    name, lang = d["name"], field(m.text)
    cat = "cartoon" if d.get("cat") == "cartoon" else "film"
    db("INSERT INTO films(code,name,msg_id,views,ts,cat) VALUES(?,?,?,0,?,?) "
       "ON CONFLICT(code) DO UPDATE SET name=excluded.name, msg_id=excluded.msg_id, cat=excluded.cat",
       (d["code"], name, d["msg_id"], int(time.time()), cat))
    set_art(d["code"], d["poster"])
    save_post("film", d["code"], {**d, "lang": lang}, STATUS_DONE)
    sect = "Multfilmlar" if cat == "cartoon" else "Kinolar"
    await m.answer(f"✅ Qo'shildi\nKod: {d['code']}\nNom: {name}\nWeb ilovada «{sect}» bo'limida ko'rinadi.", reply_markup=ADM_KB)
    await publish_report(m, "film", d["code"])


# --- kino o'chirish ---
@dp.callback_query(F.data == "a:del", ADM)
async def a_del(cb: CallbackQuery, state: FSMContext):
    await state.set_state(DelFilm.code)
    await cb.message.answer("O'chiriladigan kino kodini yozing. Bekor qilish: /cancel")
    await cb.answer()


@dp.message(DelFilm.code, F.text, ADM)
async def df_code(m: Message, state: FSMContext):
    f = get_film(m.text)
    if not f:
        await m.answer("Bunday kod yo'q. Qayta yozing yoki /cancel")
        return
    db("DELETE FROM films WHERE code=?", (f["code"],))
    db("DELETE FROM prices WHERE kind='film' AND ref=?", (f["code"],))
    db("DELETE FROM buys WHERE kind='film' AND ref=?", (f["code"],))
    delete_comments("film", f["code"])
    db("DELETE FROM art WHERE code=?", (f["code"],))
    await remove_post("film", f["code"])
    try:
        await bot.delete_message(STORAGE, f["msg_id"])
    except Exception:
        pass
    await state.clear()
    await m.answer(f"🗑 O'chirildi: {f['code']} — {f['name']}", reply_markup=ADM_KB)


# --- ro'yxat va statistika ---
@dp.callback_query(F.data == "a:list", ADM)
async def a_list(cb: CallbackQuery):
    rows = db("SELECT code, name, views, COALESCE(cat,'film') AS cat FROM films ORDER BY ts DESC", (), True)
    text = "\n".join(f"{'🧸 ' if r['cat'] == 'cartoon' else ''}{r['code']} — {r['name']} (👁 {r['views']})" for r in rows) or "Hozircha kino yo'q."
    await cb.message.answer(text[:4000], reply_markup=ADM_KB)
    await cb.answer()


@dp.callback_query(F.data == "a:stat", ADM)
async def a_stat(cb: CallbackQuery):
    u = db("SELECT COUNT(*) AS n FROM users", (), True)[0]["n"]
    f = db("SELECT COUNT(*) AS n, COALESCE(SUM(views),0) AS v FROM films", (), True)[0]
    c = db("SELECT COUNT(*) AS n FROM channels", (), True)[0]["n"]
    sr = db("SELECT COUNT(*) AS n FROM series", (), True)[0]["n"]
    ep = db("SELECT COUNT(*) AS n FROM series_eps", (), True)[0]["n"]
    await cb.message.answer(f"👥 Foydalanuvchilar: {u}\n🎬 Kinolar: {f['n']}\n📺 Seriallar: {sr} ({ep} qism)\n"
                            f"👁 Kinolar ko'rilishi: {f['v']}\n📢 Majburiy kanallar: {c}", reply_markup=ADM_KB)
    await cb.answer()


# --- majburiy kanallar / guruhlar ---
MODE_NAME = {"open": "oddiy", "request": "so'rovli", "link": "havola"}
LINK_RE = r"https://[^\s]{3,500}"


def limit_text(ch):
    if ch["target"]:
        return f"{joined_count(ch['chat_id'])}/{ch['target']}"
    return "cheksiz" if ch["target"] == 0 else "limit qo'yilmagan"


def channels_kb():
    rows = [[btn(f"⚙️ {c['title']} ({MODE_NAME.get(c['mode'], c['mode'])}, {limit_text(c)})", f"ci:{c['chat_id']}")]
            for c in db("SELECT * FROM channels", (), True)]
    rows.append([btn("➕ Kanal/guruh qo'shish", "a:addch")])
    rows.append([btn("🔗 Ixtiyoriy havola qo'shish", "a:addln")])
    rows.append([btn("⬅️ Admin panel", "a:menu")])
    return kb(rows)


def channel_card(ch):
    cid = ch["chat_id"]
    n = joined_count(cid)
    if ch["target"]:
        prog = f"🎯 Buyurtma: {ch['target']} ta\n👥 Qo'shildi: {n} ta\n⏳ Qoldi: {max(0, ch['target'] - n)} ta"
    elif ch["target"] == 0:
        prog = f"🎯 Limit: cheksiz\n👥 Bot orqali qo'shildi: {n} ta"
    else:
        extra = " Birinchi so'rov tasdiqlanganda uziladi." if AUTO_DROP and ch["mode"] == "request" else ""
        prog = f"🎯 Limit qo'yilmagan (eski ulanish).{extra}\n👥 Bot orqali qo'shildi: {n} ta"
    if ch["mode"] == "link":
        prog = prog.replace("Bot orqali qo'shildi", "Havolani ochdi").replace("Qo'shildi", "Havolani ochdi")
    text = f"📢 {ch['title']}\nTuri: {MODE_NAME.get(ch['mode'], ch['mode'])}\nHavola: {ch['link']}\n\n{prog}"
    other = "open" if ch["mode"] == "request" else "request"
    rows = [[btn("🎯 Obunachi soni", f"ce:t:{cid}"), btn("🔄 Hisobni nollash", f"ce:r:{cid}")],
                     [btn("✏️ Nomi", f"ce:n:{cid}"), btn("🔗 Havolasi", f"ce:l:{cid}")],
            [btn("🔁 " + ("Oddiy obunaga" if other == "open" else "So'rovli obunaga") + " o'tkazish", f"cmx:{other}:{cid}")],
            [btn("🗑 Uzish", f"dc:{cid}")],
            [btn("⬅️ Ro'yxat", "a:ch")]]
    if ch["mode"] == "link":
        del rows[2]
    return text, kb(rows)


async def show_channel(msg, chat_id):
    ch = get_channel(chat_id)
    if not ch:
        await msg.answer("Bu kanal endi ulanmagan.", reply_markup=channels_kb())
        return
    text, markup = channel_card(ch)
    await msg.answer(text, reply_markup=markup, disable_web_page_preview=True)


async def make_link(c, mode):
    if mode == "request":
        return (await bot.create_chat_invite_link(c.id, name="kino", creates_join_request=True)).invite_link
    if c.username:
        return "https://t.me/" + c.username
    return (await bot.create_chat_invite_link(c.id, name="kino")).invite_link


def parse_target(text):
    t = re.sub(r"[\s,.']", "", text or "")
    return int(t) if re.fullmatch(r"[0-9]{1,7}", t) else None


@dp.callback_query(F.data == "a:ch", ADM)
async def a_ch(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.message.answer("📢 Majburiy obuna kanal va guruhlari (tahrirlash uchun bosing):", reply_markup=channels_kb())
    await cb.answer()


@dp.callback_query(F.data.startswith("ci:"), ADM)
async def ci(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show_channel(cb.message, int(cb.data[3:]))
    await cb.answer()


@dp.callback_query(F.data.startswith("dc:"), ADM)
async def dc(cb: CallbackQuery):
    ch = get_channel(int(cb.data[3:]))
    if not ch:
        await cb.answer("Bu kanal allaqachon uzilgan")
        return
    await cb.message.answer(f"«{ch['title']}» majburiy obunadan uzilsinmi? Hisob ham o'chadi.",
                            reply_markup=kb([[btn("✅ Ha, uzish", f"dcy:{ch['chat_id']}"),
                                              btn("❌ Yo'q", f"ci:{ch['chat_id']}")]]))
    await cb.answer()


@dp.callback_query(F.data.startswith("dcy:"), ADM)
async def dcy(cb: CallbackQuery):
    remove_channel(int(cb.data[4:]))
    await cb.answer("Uzildi")
    await cb.message.edit_text("🗑 Majburiy obunadan uzildi.", reply_markup=channels_kb())


@dp.callback_query(F.data.startswith("ce:"), ADM)
async def ce(cb: CallbackQuery, state: FSMContext):
    _, what, cid = cb.data.split(":")
    cid = int(cid)
    if not get_channel(cid):
        await cb.answer("Bu kanal endi ulanmagan", show_alert=True)
        return
    if what == "r":
        # bot orqali sanalganlar 0 dan boshlanadi; avval sanalgan odam qayta sanalmaydi
        db("UPDATE chan_users SET joined=2 WHERE chat_id=? AND joined=1", (cid,))
        await show_channel(cb.message, cid)
        await cb.answer("Hisob nollandi")
        return
    st, ask = {"t": (EditChan.target, "Nechta obunachi qo'shilishi kerak? Raqam yozing (masalan 250). 0 = cheksiz."),
               "n": (EditChan.title, "Tugmada ko'rinadigan yangi nomni yozing:"),
               "l": (EditChan.link, "Yangi havolani yuboring (https://...):")}[what]
    await state.set_state(st)
    await state.update_data(cid=cid)
    await cb.message.answer(ask + "\nBekor qilish: /cancel")
    await cb.answer()


@dp.message(EditChan.target, F.text, ADM)
async def ec_target(m: Message, state: FSMContext):
    n = parse_target(m.text)
    if n is None:
        await m.answer("Faqat raqam yozing (masalan 250), 0 = cheksiz:")
        return
    cid = (await state.get_data())["cid"]
    await state.clear()
    db("UPDATE channels SET target=? WHERE chat_id=?", (n, cid))
    if not await check_limit(cid):  # yangi son allaqachon to'lgan bo'lsa, darhol uziladi
        await show_channel(m, cid)


@dp.message(EditChan.title, F.text, ADM)
async def ec_title(m: Message, state: FSMContext):
    cid = (await state.get_data())["cid"]
    await state.clear()
    db("UPDATE channels SET title=? WHERE chat_id=?", (m.text.strip()[:60], cid))
    await show_channel(m, cid)


@dp.message(EditChan.link, F.text, ADM)
async def ec_link(m: Message, state: FSMContext):
    link = m.text.strip()
    cid = (await state.get_data())["cid"]
    ch = get_channel(cid)
    any_url = bool(ch and ch["mode"] == "link")
    if not re.fullmatch(LINK_RE if any_url else r"https://t\.me/\S+", link):
        await m.answer(f"Havola {'https://' if any_url else 'https://t.me/'} bilan boshlansin. Qayta yuboring:")
        return
    await state.clear()
    db("UPDATE channels SET link=? WHERE chat_id=?", (link, cid))
    await show_channel(m, cid)


@dp.callback_query(F.data.startswith("cmx:"), ADM)
async def cmx(cb: CallbackQuery):
    _, mode, cid = cb.data.split(":")
    cid = int(cid)
    ch = get_channel(cid)
    if not ch or ch["mode"] == "link" or mode not in ("open", "request"):
        await cb.answer("Bu kanal endi ulanmagan", show_alert=True)
        return
    try:
        link = await make_link(await bot.get_chat(cid), mode)
    except Exception:
        await cb.answer("Havola yaratib bo'lmadi. Bot admin ekanini va havola yaratish ruxsatini tekshiring.", show_alert=True)
        return
    # Eski ulanishda turi almashsa, birdan uzilib ketmasligi uchun limit "cheksiz" bo'ladi
    target = 0 if ch["target"] is None else ch["target"]
    db("UPDATE channels SET mode=?, link=?, target=? WHERE chat_id=?", (mode, link, target, cid))
    await show_channel(cb.message, cid)
    await cb.answer("O'zgartirildi")


@dp.callback_query(F.data == "a:addch", ADM)
async def a_addch(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(AddChan.target)
    await cb.message.answer("🎯 Nechta obunachi qo'shilishi kerak? Raqam yozing (masalan 250).\n"
                            "Shuncha odam qo'shilishi bilan majburiy obunadan avtomatik uziladi. 0 = cheksiz.\n"
                            "Bekor qilish: /cancel")
    await cb.answer()


@dp.message(AddChan.target, F.text, ADM)
async def ac_target(m: Message, state: FSMContext):
    n = parse_target(m.text)
    if n is None:
        await m.answer("Faqat raqam yozing (masalan 250), 0 = cheksiz:")
        return
    await state.update_data(target=n)
    await state.set_state(AddChan.chat)
    await m.answer("Endi kanal yoki guruhning @username yoki ID (-100...) sini yuboring. Bot u yerda admin bo'lishi kerak.\n"
                   "Bekor qilish: /cancel")


@dp.message(AddChan.chat, F.text, ADM)
async def ac_chat(m: Message, state: FSMContext):
    await state.update_data(raw=m.text.strip())
    await state.set_state(AddChan.mode)
    await m.answer("Obuna turini tanlang:", reply_markup=kb([[btn("Oddiy obuna", "cm:open")],
                                                            [btn("So'rov bilan qo'shilish", "cm:request")]]))


@dp.callback_query(AddChan.mode, F.data.startswith("cm:"), ADM)
async def ac_mode(cb: CallbackQuery, state: FSMContext):
    mode = cb.data[3:]
    d = await state.get_data()
    raw, target = d["raw"], d.get("target", 0)
    chat = int(raw) if raw.lstrip("-").isdigit() else (raw if raw.startswith("@") else "@" + raw)
    try:
        c = await bot.get_chat(chat)
        me = await bot.get_chat_member(c.id, (await bot.me()).id)
        if me.status not in ("administrator", "creator"):
            raise ValueError("not admin")
        link = await make_link(c, mode)
    except Exception:
        await cb.message.answer("Kanal/guruh topilmadi yoki bot unda admin emas (havola yaratish ruxsati ham kerak).",
                                reply_markup=ADM_KB)
        await state.clear()
        await cb.answer()
        return
    remove_channel(c.id)  # qayta ulansa, yangi buyurtma: hisob 0 dan boshlanadi
    db("INSERT INTO channels(chat_id,title,mode,link,target) VALUES(?,?,?,?,?)", (c.id, c.title, mode, link, target))
    await state.clear()
    goal = f"{target} ta obunachi" if target else "cheksiz"
    await cb.message.answer(f"✅ Qo'shildi: {c.title}\n🎯 Buyurtma: {goal}", reply_markup=ADM_KB)
    await cb.answer()


# --- ixtiyoriy havola (referral, boshqa bot va h.k.) ---
@dp.callback_query(F.data == "a:addln", ADM)
async def a_addln(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(AddLink.target)
    await cb.message.answer("🎯 Havolani nechta odam ochishi kerak? Raqam yozing (masalan 250). 0 = cheksiz.\nBekor qilish: /cancel")
    await cb.answer()


@dp.message(AddLink.target, F.text, ADM)
async def al_target(m: Message, state: FSMContext):
    n = parse_target(m.text)
    if n is None:
        await m.answer("Faqat raqam yozing (masalan 250), 0 = cheksiz:")
        return
    await state.update_data(target=n)
    await state.set_state(AddLink.url)
    await m.answer("Havolani yuboring. Masalan botning referral havolasi:\nhttps://t.me/botnomi?start=12345")


@dp.message(AddLink.url, F.text, ADM)
async def al_url(m: Message, state: FSMContext):
    url = m.text.strip()
    if not re.fullmatch(LINK_RE, url):
        await m.answer("Havola https:// bilan boshlansin va bo'sh joysiz bo'lsin. Qayta yuboring:")
        return
    await state.update_data(url=url)
    await state.set_state(AddLink.title)
    await m.answer("Tugmada ko'rinadigan nomni yozing (masalan: Sovg'a boti):")


@dp.message(AddLink.title, F.text, ADM)
async def al_title(m: Message, state: FSMContext):
    d = await state.get_data()
    lid = int(time.time() * 1000)  # musbat son: kanal ID lari (manfiy) bilan to'qnashmaydi
    db("INSERT INTO channels(chat_id,title,mode,link,target) VALUES(?,?,?,?,?)",
       (lid, m.text.strip()[:60], "link", d["url"], d["target"]))
    await state.clear()
    await show_channel(m, lid)


# --- xabar yuborish ---
_tasks = set()


async def do_broadcast(admin_chat, src_chat, msg_id):
    ok = bad = 0
    for r in db("SELECT id FROM users", (), True):
        try:
            await bot.copy_message(r["id"], src_chat, msg_id)
            ok += 1
        except Exception:
            bad += 1
        await asyncio.sleep(0.05)
    await bot.send_message(admin_chat, f"📣 Yuborildi: {ok}, yetmadi: {bad}", reply_markup=ADM_KB)


@dp.callback_query(F.data == "a:bc", ADM)
async def a_bc(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Broadcast.msg)
    await cb.message.answer("Hammaga yuboriladigan xabarni yuboring (matn, rasm yoki video).\nBekor qilish: /cancel")
    await cb.answer()


@dp.message(Broadcast.msg, ADM)
async def bc_msg(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Yuborish boshlandi…")
    t = asyncio.create_task(do_broadcast(m.chat.id, m.chat.id, m.message_id))
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


# --- seriallar ---
@dp.callback_query(F.data == "a:ser", ADM)
async def a_ser(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    rows = [[btn(f"📺 {s['name']}" + (f" [{s['code']}]" if s["code"] else "") + " (+qism)", f"sa:{s['id']}"),
             btn("🖼", f"sph:{s['id']}"), btn("🗑", f"sd:{s['id']}")]
            for s in db("SELECT id,name,code FROM series ORDER BY id", (), True)]
    rows.append([btn("➕ Yangi serial", "a:newser")])
    await cb.message.answer("📺 Seriallar. Qism qo'shish uchun nomini bosing (🖼 rasmni almashtirish, 🗑 o'chirish):", reply_markup=kb(rows))
    await cb.answer()


@dp.callback_query(F.data == "a:newser", ADM)
async def a_newser(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(AddSer.media)
    await cb.message.answer("🖼 Avval serial posti uchun rasm yoki qisqa video yuboring.\nBekor qilish: /cancel")
    await cb.answer()


@dp.message(AddSer.name, F.text, ADM)
async def ser_name(m: Message, state: FSMContext):
    await state.update_data(name=m.text.strip()[:80])
    await state.set_state(AddSer.code)
    await m.answer("Serial kodini yozing (lotin harf, raqam, _ yoki -; masalan merlin). Foydalanuvchi shu kodni yozib serialni oladi:")


@dp.message(AddSer.code, F.text, ADM)
async def ser_code(m: Message, state: FSMContext):
    code = m.text.strip().lower()
    if not re.fullmatch(r"[a-z0-9_-]{1,32}", code):
        await m.answer("Kod faqat lotin harf, raqam, _ yoki - bo'lsin (32 gacha). Qayta yozing:")
        return
    taken = code_taken(code)
    if taken:
        await m.answer(f"Bu kod {taken} band. Boshqa kod yozing:")
        return
    await state.update_data(code=code)
    await state.set_state(AddSer.poster)
    await m.answer(ASK_POSTER, parse_mode="HTML")


@dp.message(AddSer.code, ADM)
async def ser_code_bad(m: Message):
    await m.answer("Kodni matn bilan yozing. Bekor qilish: /cancel")


@dp.message(AddSer.poster, F.photo, ADM)
async def ser_poster(m: Message, state: FSMContext):
    await state.update_data(poster=m.photo[-1].file_id)
    await state.set_state(AddSer.genre)
    await m.answer(ASK_GENRE)


@dp.message(AddSer.genre, F.text, ADM)
async def ser_genre(m: Message, state: FSMContext):
    await state.update_data(genre=field(m.text))
    await state.set_state(AddSer.quality)
    await m.answer(ASK_QUALITY)


@dp.message(AddSer.quality, F.text, ADM)
async def ser_quality(m: Message, state: FSMContext):
    await state.update_data(quality=field(m.text))
    await state.set_state(AddSer.lang)
    await m.answer(ASK_LANG)


@dp.message(AddSer.lang, F.text, ADM)
async def ser_lang(m: Message, state: FSMContext):
    await state.update_data(lang=field(m.text))
    await state.set_state(AddSer.status)
    await m.answer("📌 Serial holatini tanlang:", reply_markup=kb([[btn("✅ " + STATUS_DONE, "sst:done"),
                                                                    btn("⏳ " + STATUS_GOING, "sst:going")]]))


@dp.callback_query(AddSer.status, F.data.startswith("sst:"), ADM)
async def ser_status(cb: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    await state.set_state(AddSer.eps)
    async with _lock:
        sid = db("SELECT COALESCE(MAX(id),0) AS n FROM series", (), True)[0]["n"] + 1
        db("INSERT INTO series(id,name,poster,ts,code) VALUES(?,?,?,?,?)",
           (sid, d["name"], d["poster"], int(time.time()), d.get("code")))
    save_post("ser", sid, d, STATUS_DONE if cb.data == "sst:done" else STATUS_GOING)
    await state.update_data(sid=sid)
    await cb.message.answer(f"«{d['name']}» yaratildi ✅ (kod: {d.get('code')})\nEndi qismlarni (video yoki fayl) yuboring. "
                            "Hammasini birdaniga yuborsangiz ham bo'ladi (10 ta va undan ko'p).\n"
                            "Tugatgach /tugatish yozing — shunda kanalga post ketadi.")
    await cb.answer()


@dp.message(AddSer.poster, ADM)
async def ser_poster_bad(m: Message):
    await m.answer("Rasm (photo) yuboring. Bekor qilish: /cancel")


@dp.callback_query(F.data.startswith("sa:"), ADM)
async def sa(cb: CallbackQuery, state: FSMContext):
    s = get_series(int(cb.data[3:]))
    if not s:
        await cb.answer("Serial topilmadi")
        return
    await state.update_data(sid=s["id"], name=s["name"])
    await state.set_state(AddSer.eps)
    await cb.message.answer(f"«{s['name']}» ga yangi qismlarni yuboring (birdaniga ko'p yuborsangiz ham bo'ladi).\n"
                            "Tugatgach /tugatish yozing.")
    await cb.answer()


_buf = {}


def enqueue(chat_id, sid, msg_id):
    b = _buf.setdefault(chat_id, {"ids": [], "task": None, "ok": 0, "bad": 0})
    b["sid"] = sid
    b["ids"].append(msg_id)
    if b["task"] is None:
        b["task"] = asyncio.create_task(_worker(chat_id))


async def _worker(chat_id):
    b = _buf[chat_id]
    await asyncio.sleep(3)  # hammasi yetib kelishini kutamiz
    await bot.send_message(chat_id, "⏳ Qismlar qabul qilinmoqda, kuting…")
    while b["ids"]:
        ids = sorted(b["ids"])  # tartib: admin yuborgan xabar raqami bo'yicha
        b["ids"].clear()
        for mid in ids:
            try:
                cp = await copy_store(chat_id, mid)
            except Exception:
                b["bad"] += 1
                continue
            async with _lock:
                ep = db("SELECT COALESCE(MAX(ep),0) AS n FROM series_eps WHERE sid=?", (b["sid"],), True)[0]["n"] + 1
                db("INSERT INTO series_eps(sid,ep,msg_id) VALUES(?,?,?)", (b["sid"], ep, cp.message_id))
            b["ok"] += 1
        await asyncio.sleep(2)  # yana yangi kelganlar bormi
    _buf.pop(chat_id, None)
    total = db("SELECT COUNT(*) AS n FROM series_eps WHERE sid=?", (b["sid"],), True)[0]["n"]
    text = f"✅ {b['ok']} ta qism qabul qilindi (serialda jami {total} qism)."
    if b["bad"]:
        text += f"\n⚠️ {b['bad']} ta qism yuborilmadi, ularni qayta yuboring."
    await bot.send_message(chat_id, text + "\nYana qism yuboring yoki /tugatish yozing.")


@dp.message(Command("tugatish"), AddSer.eps, ADM)
async def ser_done(m: Message, state: FSMContext):
    b = _buf.get(m.chat.id)
    if b and b["task"]:
        try:
            await b["task"]  # hamma qism ombor kanaliga o'tib bo'lguncha kutamiz
        except Exception:
            pass
    sid = (await state.get_data())["sid"]
    s = get_series(sid)
    n = db("SELECT COUNT(*) AS n FROM series_eps WHERE sid=?", (sid,), True)[0]["n"]
    await state.clear()
    await m.answer(f"✅ Tayyor: {s['name']} — {n} qism.\nWeb ilovada «Seriallar» bo'limida ko'rinadi.", reply_markup=ADM_KB)
    post = get_post("ser", sid)
    if not post or not n:
        return
    if not post_msgs("ser", sid):
        await publish_report(m, "ser", sid)
    elif await refresh_post("ser", sid) == "fail":
        await m.answer("⚠️ Kanaldagi postdagi qismlar sonini yangilab bo'lmadi.")
    if post["status"] == STATUS_GOING:
        await m.answer("Serial hali davom etyaptimi?", reply_markup=kb([[btn("✅ Serial tugallandi", f"sfin:{sid}")]]))


@dp.message(AddSer.eps, F.video | F.document, ADM)
async def ser_ep(m: Message, state: FSMContext):
    sid = (await state.get_data())["sid"]
    enqueue(m.chat.id, sid, m.message_id)


@dp.message(AddSer.eps, ADM)
async def ser_ep_bad(m: Message):
    await m.answer("Video yoki fayl yuboring. Tugatish uchun /tugatish yozing.")


@dp.callback_query(F.data.startswith("sd:"), ADM)
async def sd(cb: CallbackQuery):
    s = get_series(int(cb.data[3:]))
    if not s:
        await cb.answer("Serial topilmadi")
        return
    await cb.message.answer(f"«{s['name']}» seriali va barcha qismlari o'chiriladi. Ishonchingiz komilmi?",
                            reply_markup=kb([[btn("✅ Ha, o'chirish", f"sdy:{s['id']}"), btn("❌ Yo'q", "a:ser")]]))
    await cb.answer()


@dp.callback_query(F.data.startswith("sdy:"), ADM)
async def sdy(cb: CallbackQuery):
    sid = int(cb.data[4:])
    ids = [r["msg_id"] for r in db("SELECT msg_id FROM series_eps WHERE sid=?", (sid,), True)]
    for i in range(0, len(ids), 100):
        try:
            await bot.delete_messages(STORAGE, ids[i:i + 100])
        except Exception:
            pass
    db("DELETE FROM series_eps WHERE sid=?", (sid,))
    db("DELETE FROM series WHERE id=?", (sid,))
    db("DELETE FROM series_views WHERE sid=?", (sid,))
    db("DELETE FROM prices WHERE kind='ser' AND ref=?", (str(sid),))
    db("DELETE FROM buys WHERE kind='ser' AND ref=?", (str(sid),))
    delete_comments("ser", sid)
    await remove_post("ser", sid)
    _posters.pop(sid, None)
    await cb.message.answer("🗑 Serial o'chirildi.", reply_markup=ADM_KB)
    await cb.answer()


@dp.callback_query(F.data.startswith("sfin:"), ADM)
async def sfin(cb: CallbackQuery):
    sid = cb.data[5:]
    if not get_series(int(sid)):
        await cb.answer("Serial topilmadi")
        return
    db("UPDATE posts SET status=? WHERE kind='ser' AND ref=?", (STATUS_DONE, sid))
    res = await refresh_post("ser", sid)
    await cb.answer("Post yangilanmadi" if res == "fail" else "Holati: " + STATUS_DONE, show_alert=res == "fail")


@dp.callback_query(F.data.startswith("pp:"), ADM)
async def pp(cb: CallbackQuery):
    _, kind, ref = cb.data.split(":", 2)
    post = get_post(kind, ref)
    if not post:
        await cb.answer("Topilmadi", show_alert=True)
        return
    await cb.answer("Yuborilmoqda…")
    await publish_report(cb.message, kind, ref, missing_only=True)


# --- kino/multfilm rasmi (web ilova) ---
async def ask_film_art(msg, state, f):
    await state.set_state(FilmPoster.photo)
    await state.update_data(code=f["code"])
    await msg.answer(f"🖼 «{f['name']}» (kod: {f['code']}) uchun web ilova rasmini yuboring.\nBekor qilish: /cancel")


@dp.callback_query(F.data == "a:art", ADM)
async def a_art(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(FilmPoster.code)
    have = {r["code"] for r in db("SELECT code FROM art", (), True)}
    bare = [f["code"] for f in db("SELECT code FROM films ORDER BY ts DESC", (), True) if f["code"] not in have]
    left = (f"\n\nRasmsiz: {len(bare)} ta. Kodlar: " + ", ".join(bare[:60]) + (" …" if len(bare) > 60 else "")) if bare else ""
    await cb.message.answer("Kino yoki multfilm kodini yozing. Tugatish: /cancel" + left)
    await cb.answer()


@dp.message(FilmPoster.code, F.text, ADM)
async def fp_code(m: Message, state: FSMContext):
    f = get_film(m.text)
    if not f:
        await m.answer("Bunday kod yo'q. Qayta yozing yoki /cancel")
        return
    await ask_film_art(m, state, f)


@dp.message(FilmPoster.photo, F.photo, ADM)
async def fp_photo(m: Message, state: FSMContext):
    code = (await state.get_data())["code"]
    if not get_film(code):
        await state.clear()
        await m.answer("Bu kino endi yo'q.", reply_markup=ADM_KB)
        return
    set_art(code, m.photo[-1].file_id)
    await state.set_state(FilmPoster.code)  # ketma-ket ko'p rasm qo'yish qulay bo'lsin
    await m.answer("✅ Rasm saqlandi.\nYana rasm qo'yish uchun keyingi kodni yozing. Tugatish: /cancel", reply_markup=ADM_KB)


@dp.message(FilmPoster.photo, ADM)
async def fp_bad(m: Message):
    await m.answer("Rasmni oddiy rasm (photo) qilib yuboring. Bekor qilish: /cancel")


# --- asosiy kanallar (bir nechta) ---
MAX_MAIN = 10


@dp.callback_query(F.data == "a:main", ADM)
async def a_main(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    chans = main_chans()
    now = "\n".join(f"✅ {c['title'] or c['chat_id']}" for c in chans) or "❌ Hali ulanmagan"
    rows = [[btn(f"🗑 {c['title'] or c['chat_id']}", f"mc:del:{c['chat_id']}")] for c in chans]
    if len(chans) < MAX_MAIN:
        rows.append([btn("➕ Kanal qo'shish", "mc:set")])
    rows.append([btn("⬅️ Admin panel", "a:menu")])
    await cb.message.answer(f"📡 Asosiy kanallar ({len(chans)})\n{now}\n\nYangi kino, multfilm va seriallar hammasiga post qilinadi. "
                            "Kanalni uzish uchun nomini bosing.", reply_markup=kb(rows))
    await cb.answer()


@dp.callback_query(F.data == "mc:set", ADM)
async def mc_set(cb: CallbackQuery, state: FSMContext):
    await state.set_state(MainChan.chat)
    await cb.message.answer("Kanalning @username yoki ID (-100...) sini yuboring. Bot kanalda admin bo'lishi "
                            "va xabar joylash ruxsatiga ega bo'lishi kerak.\nBekor qilish: /cancel")
    await cb.answer()


@dp.callback_query(F.data.startswith("mc:del:"), ADM)
async def mc_del(cb: CallbackQuery):
    cid = int(cb.data[7:])
    db("DELETE FROM main_chans WHERE chat_id=?", (cid,))
    db("DELETE FROM post_msgs WHERE chat_id=?", (cid,))
    await cb.message.answer("🗑 Kanal uzildi. Eski postlar kanalda qoladi, bot ularni endi yangilamaydi.", reply_markup=ADM_KB)
    await cb.answer()


@dp.message(MainChan.chat, F.text, ADM)
async def mc_chat(m: Message, state: FSMContext):
    raw = m.text.strip().replace("https://t.me/", "@")
    chat = int(raw) if raw.lstrip("-").isdigit() else (raw if raw.startswith("@") else "@" + raw)
    try:
        c = await bot.get_chat(chat)
        me = await bot.get_chat_member(c.id, (await bot.me()).id)
        if me.status != "creator" and (me.status != "administrator" or getattr(me, "can_post_messages", None) is False):
            raise ValueError("no rights")
    except Exception:
        await m.answer("Kanal topilmadi yoki botda xabar joylash ruxsati yo'q. Qayta yuboring yoki /cancel")
        return
    if len(main_chans()) >= MAX_MAIN and not db("SELECT 1 AS x FROM main_chans WHERE chat_id=?", (c.id,), True):
        await state.clear()
        await m.answer(f"Eng ko'pi bilan {MAX_MAIN} ta kanal ulanadi.", reply_markup=ADM_KB)
        return
    db("INSERT INTO main_chans(chat_id,title) VALUES(?,?) ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title", (c.id, c.title))
    await state.clear()
    await m.answer(f"✅ Ulandi: {c.title}\nJami kanallar: {len(main_chans())}. Yangi qo'shiladigan kontent hammasiga ketadi.",
                   reply_markup=ADM_KB)


# --- serial rasmini almashtirish ---
@dp.callback_query(F.data.startswith("sph:"), ADM)
async def sph(cb: CallbackQuery, state: FSMContext):
    s = get_series(int(cb.data[4:]))
    if not s:
        await cb.answer("Serial topilmadi")
        return
    await state.update_data(sid=s["id"])
    await state.set_state(SerPoster.photo)
    await cb.message.answer(f"«{s['name']}» uchun yangi rasmni yuboring. Bekor qilish: /cancel")
    await cb.answer()


@dp.message(SerPoster.photo, F.photo, ADM)
async def sph_photo(m: Message, state: FSMContext):
    sid = (await state.get_data())["sid"]
    db("UPDATE series SET poster=? WHERE id=?", (m.photo[-1].file_id, sid))
    _posters.pop(sid, None)
    await state.clear()
    await m.answer("🖼 Rasm almashtirildi ✅", reply_markup=ADM_KB)


@dp.message(SerPoster.photo, ADM)
async def sph_bad(m: Message):
    await m.answer("Rasm (photo) yuboring. Bekor qilish: /cancel")


# --- shaxsiy havolalar (yaratish faqat egasiga, ko'rish ikkala adminga) ---
@dp.callback_query(F.data == "a:links", ADM)
async def a_links(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    uname = (await bot.me()).username
    rows = db("SELECT l.name, (SELECT COUNT(*) FROM link_users u WHERE u.name=l.name) AS n, "
              "(SELECT COUNT(*) FROM link_users u WHERE u.name=l.name AND u.is_new=1) AS nw "
              "FROM links l ORDER BY l.ts DESC", (), True)
    text = "🔗 Havolalar\n\n" + ("\n".join(
        f"🔗 {r['name']}\nhttps://t.me/{uname}?start={r['name']}\n👥 {r['n']} odam (yangi: {r['nw']})\n" for r in rows)
        or "Hozircha havola yo'q.")
    markup = None
    if cb.from_user.id == OWNER:
        markup = kb([[btn("➕ Havola yaratish", "a:newlink")]] + [[btn(f"🗑 {r['name']}", f"ld:{r['name']}")] for r in rows[:20]])
    else:
        text += "\nHavolani faqat bot egasi yaratadi."
    await cb.message.answer(text[:4000], reply_markup=markup, disable_web_page_preview=True)
    await cb.answer()


@dp.callback_query(F.data == "a:newlink", F.from_user.id == OWNER)
async def a_newlink(cb: CallbackQuery, state: FSMContext):
    await state.set_state(NewLink.name)
    await cb.message.answer("Havola uchun nom yozing (lotin harf, raqam, _ yoki -; masalan insta1).\nBekor qilish: /cancel")
    await cb.answer()


@dp.message(NewLink.name, F.text, F.from_user.id == OWNER)
async def newlink_name(m: Message, state: FSMContext):
    name = m.text.strip().lower()
    if not re.fullmatch(r"[a-z0-9_-]{1,32}", name) or name.startswith(("film_", "ser_", "ep_")):
        await m.answer("Nom faqat lotin harf, raqam, _ yoki - bo'lsin (32 gacha), film_, ser_, ep_ bilan boshlanmasin. Qayta yozing:")
        return
    if db("SELECT 1 AS x FROM links WHERE name=?", (name,), True):
        await m.answer("Bu nom band. Boshqa nom yozing:")
        return
    db("INSERT INTO links(name,by_id,ts) VALUES(?,?,?)", (name, m.from_user.id, int(time.time())))
    await state.clear()
    uname = (await bot.me()).username
    await m.answer(f"✅ Havola tayyor:\nhttps://t.me/{uname}?start={name}\n\nShu havola orqali kirganlar sanaladi. "
                   "Statistikani ikkala admin «🔗 Havolalar» bo'limida ko'radi.", reply_markup=ADM_KB)


@dp.callback_query(F.data.startswith("ld:"), F.from_user.id == OWNER)
async def link_del(cb: CallbackQuery):
    name = cb.data[3:]
    db("DELETE FROM link_users WHERE name=?", (name,))
    db("DELETE FROM links WHERE name=?", (name,))
    await cb.answer("O'chirildi")
    await cb.message.answer(f"🗑 Havola o'chirildi: {name}", reply_markup=ADM_KB)


@dp.chat_member()
async def on_member(e: ChatMemberUpdated):
    new, old = e.new_chat_member, e.old_chat_member
    inside = new.status == "member" or (new.status == "restricted" and getattr(new, "is_member", False))
    was_out = old.status in ("left", "kicked") or (old.status == "restricted" and not getattr(old, "is_member", False))
    if not (inside and was_out):
        return
    ch = get_channel(e.chat.id)
    if not ch:
        return
    uid = new.user.id
    # Eski qoida (limit sozlanmagan so'rovli kanal): so'rov tasdiqlansa, kanal uziladi
    if (AUTO_DROP and ch["target"] is None and getattr(e, "via_join_request", False)
            and db("SELECT 1 AS x FROM reqs WHERE chat_id=? AND uid=?", (e.chat.id, uid), True)):
        await disconnect_channel(e.chat.id)
        return
    link = getattr(e, "invite_link", None)
    await count_join(e.chat.id, uid, bool(link and link.invite_link == ch["link"]))


# --- Top 10 statistikasi ---
@dp.callback_query(F.data == "a:top", ADM)
async def a_top(cb: CallbackQuery):
    fl = db("SELECT code,name,views FROM films ORDER BY views DESC, ts DESC", (), True)[:10]
    sl = db("SELECT s.id AS id, s.name AS name, COALESCE(v.views,0) AS views FROM series s "
            "LEFT JOIN series_views v ON v.sid=s.id ORDER BY COALESCE(v.views,0) DESC, s.id DESC", (), True)[:10]
    medal = ["🥇", "🥈", "🥉"] + [f"{i}." for i in range(4, 11)]

    def lines(rows):
        return "\n".join(f"{medal[i]} {escape(r['name'])} — 👁 {r['views'] or 0}" for i, r in enumerate(rows)) or "Hozircha yo'q."
    text = (f"{em('top')} <b>Eng ko'p ko'rilgan kinolar (Top 10)</b>\n\n{lines(fl)}\n\n"
            f"📺 <b>Seriallar (qismlar ko'rilishi)</b>\n\n{lines(sl)}")
    await cb.message.answer(text[:4000], parse_mode="HTML", reply_markup=ADM_KB)
    await cb.answer()


# --- Premium emoji (Premium bo'lmasa ham ID olish yo'llari) ---
@dp.callback_query(F.data == "a:emoji", ADM)
async def a_emoji(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    rows = [[btn(f"{SLOTS[k]} {SLOT_INFO[k]}" + (" ✅" if k in _eids else ""), f"em:{k}")] for k in SLOTS]
    rows += [[btn("🎭 Stikerlar", "a:stk")], [btn("⬅️ Admin panel", "a:menu")]]
    await cb.message.answer(
        "💎 <b>Premium emoji</b>\n\nEng oson yo'l: botga <b>premium emoji-stiker</b> yuboring, bot qaysi joyga qo'yishni so'raydi.\n\nYoki:\n"
        "1) Quyidan joyni tanlang.\n"
        "2) Premium emoji ishlatilgan istalgan xabarni (masalan boshqa kanal yoki do'stingizdan) botga <b>forward</b> qiling. "
        "Bot emojini o'zi oladi va saqlaydi.\n\n"
        "Qo'shimcha: /emoji PAKET_HAVOLASI, /testemoji joy, /emojis, /delemoji joy.\n\n"
        "⚠️ Telegram ba'zan bot egasidan Premium yoki Fragment username talab qiladi. Ruxsat bo'lmasa bot oddiy emoji ko'rsatadi; "
        "u holda «🎭 Stikerlar» bo'limidan foydalaning, u har doim ishlaydi.",
        parse_mode="HTML", reply_markup=kb(rows))
    await cb.answer()


@dp.callback_query(F.data.startswith("em:"), ADM)
async def em_pick(cb: CallbackQuery, state: FSMContext):
    slot = cb.data[3:]
    if slot not in SLOTS:
        await cb.answer()
        return
    await state.update_data(slot=slot)
    await state.set_state(EmojiPick.wait)
    await cb.message.answer(f"«{SLOT_INFO[slot]}» uchun premium emoji ishlatilgan xabarni botga forward qiling "
                            "(yoki emoji ID'sini yozing).\nBekor qilish: /cancel")
    await cb.answer()


BTN_SLOTS = ("search", "admin", "check", "watch")


def ce_ids(m):
    """Xabardan premium emoji ID: matndagi emoji, premium emoji-stiker yoki yozilgan ID."""
    ids = [e.custom_emoji_id for e in (m.entities or m.caption_entities or []) if e.type == "custom_emoji"]
    st = getattr(m, "sticker", None)
    if st and getattr(st, "custom_emoji_id", None):
        ids.append(st.custom_emoji_id)
    if not ids and m.text and m.text.strip().isdigit():
        ids = [m.text.strip()]
    return ids


async def save_emoji(slot, eid):
    """Saqlaydi. Tugmali joy bo'lsa, tugma ikonkalarini ham yoqadi. Emoji belgisini yoki None qaytaradi."""
    try:
        sts = await bot.get_custom_emoji_stickers([eid])
        if not sts:
            return None
    except Exception:
        return None
    db("INSERT INTO emoji(slot,eid) VALUES(?,?) ON CONFLICT(slot) DO UPDATE SET eid=excluded.eid", (slot, eid))
    if slot in BTN_SLOTS:
        db("INSERT INTO emoji(slot,eid) VALUES('_icons','1') ON CONFLICT(slot) DO UPDATE SET eid='1'")
    load_emoji()
    return sts[0].emoji or "✅"


NOT_CE = ("Bu oddiy (yoki katta effektli) stiker, tugma va xabar matniga qo'yib bo'lmaydi.\n"
          "Tugma va matn uchun <b>premium emoji</b> kerak: stikerni emoji paketidan yuboring "
          "(emoji klaviaturasida premium emoji yoki «Emoji» paketidagi stiker). "
          "Oddiy stikerni esa «🎭 Stikerlar» bo'limida ishlating.")


@dp.message(EmojiPick.wait, ADM)
async def em_set(m: Message, state: FSMContext):
    ids = ce_ids(m)
    if not ids:
        await m.answer(NOT_CE if m.sticker else "Premium emoji topilmadi. Premium emoji yoki emoji-stiker yuboring "
                       "(yoki ID yozing). Bekor qilish: /cancel", parse_mode="HTML")
        return
    slot = (await state.get_data())["slot"]
    ch = await save_emoji(slot, ids[0])
    if not ch:
        await m.answer("Bu emoji Telegram'da topilmadi. Boshqasini yuboring.")
        return
    await state.clear()
    await m.answer(f"✅ «{SLOT_INFO[slot]}» uchun {ch} saqlandi.\nTekshirish: /testemoji {slot}", reply_markup=ADM_KB)


@dp.message(F.sticker, ADM, StateFilter(None))
async def got_sticker(m: Message):
    """Admin premium emoji-stiker yuborsa: qaysi joyga qo'yishni so'raydi."""
    cid = getattr(m.sticker, "custom_emoji_id", None)
    if not cid:
        await m.answer(NOT_CE, parse_mode="HTML")
        return
    rows = [[btn(f"{SLOTS[k]} {SLOT_INFO[k]}", f"ems:{k}:{cid}")] for k in SLOTS]
    await m.answer(f"{m.sticker.emoji or ''} Bu premium emoji. Qayerga qo'yaylik?", reply_markup=kb(rows))


@dp.callback_query(F.data.startswith("ems:"), ADM)
async def ems(cb: CallbackQuery):
    _, slot, cid = cb.data.split(":", 2)
    if slot not in SLOTS or not cid.isdigit():
        await cb.answer()
        return
    ch = await save_emoji(slot, cid)
    if not ch:
        await cb.answer("Emoji topilmadi", show_alert=True)
        return
    await cb.message.answer(f"✅ «{SLOT_INFO[slot]}» uchun {ch} saqlandi.\nTekshirish: /testemoji {slot}")
    await cb.answer()


@dp.callback_query(F.data == "a:stk", ADM)
async def a_stk(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    rows = []
    for k, t in STK_SLOTS.items():
        has_s = bool(_eids.get("st_" + k))
        rows.append([btn(t + (" ✅" if has_s else ""), f"stk:{k}")] + ([btn("🗑", f"stkd:{k}")] if has_s else []))
    rows.append([btn("⬅️ Admin panel", "a:menu")])
    await cb.message.answer(
        "🎭 <b>Stikerlar</b>\n\nJoyni tanlang va botga stikerni yuboring. Istalgan stiker bo'ladi: animatsiyali, premium ham "
        "(premium stikerni boshqa chatdan forward qilsangiz ham bo'ladi). Bot shu stikerni tegishli paytda o'zi yuboradi. "
        "Premium obuna ham, maxsus ruxsat ham kerak emas.", parse_mode="HTML", reply_markup=kb(rows))
    await cb.answer()


@dp.callback_query(F.data.startswith("stk:"), ADM)
async def stk_pick(cb: CallbackQuery, state: FSMContext):
    slot = cb.data[4:]
    if slot not in STK_SLOTS:
        await cb.answer()
        return
    await state.update_data(slot=slot)
    await state.set_state(StickerPick.wait)
    await cb.message.answer(f"«{STK_SLOTS[slot]}» uchun stikerni yuboring (yoki forward qiling).\nBekor qilish: /cancel")
    await cb.answer()


@dp.callback_query(F.data.startswith("stkd:"), ADM)
async def stk_del(cb: CallbackQuery):
    slot = cb.data[5:]
    db("DELETE FROM emoji WHERE slot=?", ("st_" + slot,))
    load_emoji()
    await cb.answer("O'chirildi")
    await cb.message.answer(f"🗑 «{STK_SLOTS.get(slot, slot)}» stikeri o'chirildi.", reply_markup=ADM_KB)


@dp.message(StickerPick.wait, F.sticker, ADM)
async def stk_set(m: Message, state: FSMContext):
    slot = (await state.get_data())["slot"]
    db("INSERT INTO emoji(slot,eid) VALUES(?,?) ON CONFLICT(slot) DO UPDATE SET eid=excluded.eid", ("st_" + slot, m.sticker.file_id))
    load_emoji()
    await state.clear()
    await m.answer("✅ Stiker saqlandi. Foydalanuvchiga shunday yuboriladi:")
    await send_stk(m.chat.id, slot)
    await m.answer("Tayyor.", reply_markup=ADM_KB)


@dp.message(StickerPick.wait, ADM)
async def stk_bad(m: Message):
    await m.answer("Stiker yuboring (yoki forward qiling). Bekor qilish: /cancel")


@dp.message(Command("emoji"), ADM)
async def cmd_emoji(m: Message, command: CommandObject):
    name = (command.args or "").strip().rstrip("/").split("/")[-1].split("?")[0]
    if not name:
        await m.answer("Paket havolasini yozing: /emoji https://t.me/addemoji/NOMI")
        return
    try:
        st = await bot.get_sticker_set(name)
    except Exception:
        await m.answer("Paket topilmadi. Havola t.me/addemoji/... ko'rinishida bo'lsin.")
        return
    items = [x for x in st.stickers if getattr(x, "custom_emoji_id", None)]
    if not items:
        await m.answer("Bu emoji paketi emas (oddiy stiker paketi).")
        return
    lines = [f"{i}) {x.emoji or ''} <code>{x.custom_emoji_id}</code>" for i, x in enumerate(items, 1)]
    chunk = ""
    for ln in lines:
        if len(chunk) + len(ln) > 3500:
            await m.answer(chunk, parse_mode="HTML")
            chunk = ""
        chunk += ln + "\n"
    await m.answer(chunk + "\nKerakli ID'ni bosib nusxalang va: /setemoji slot ID", parse_mode="HTML")


@dp.message(Command("setemoji"), ADM)
async def cmd_setemoji(m: Message, command: CommandObject):
    parts = (command.args or "").split()
    if len(parts) != 2 or parts[0] not in SLOTS or not parts[1].isdigit():
        await m.answer("Format: /setemoji slot ID\nSlotlar: " + ", ".join(SLOTS))
        return
    try:
        sts = await bot.get_custom_emoji_stickers([parts[1]])
        if not sts:
            raise ValueError("yo'q")
    except Exception:
        await m.answer("Bunday emoji ID topilmadi.")
        return
    db("INSERT INTO emoji(slot,eid) VALUES(?,?) ON CONFLICT(slot) DO UPDATE SET eid=excluded.eid", (parts[0], parts[1]))
    load_emoji()
    await m.answer(f"✅ {parts[0]} uchun {sts[0].emoji or ''} saqlandi. Tekshirish uchun /start yuboring.")


@dp.message(Command("delemoji"), ADM)
async def cmd_delemoji(m: Message, command: CommandObject):
    slot = (command.args or "").strip()
    if slot not in SLOTS:
        await m.answer("Slotlar: " + ", ".join(SLOTS))
        return
    db("DELETE FROM emoji WHERE slot=?", (slot,))
    load_emoji()
    await m.answer(f"🗑 {slot} o'chirildi.")


@dp.message(Command("emojis"), ADM)
async def cmd_emojis(m: Message):
    await m.answer("\n".join(f"{k}: {_eids.get(k, '—')}" for k in SLOTS) +
                   f"\n\nTugma ikonkalari: {'yoqilgan' if _icons_on else 'oʻchiq'} (/btnicons on yoki off)")


@dp.message(Command("btnicons"), ADM)
async def cmd_btnicons(m: Message, command: CommandObject):
    arg = (command.args or "").strip().lower()
    if arg not in ("on", "off"):
        await m.answer(f"Tugma ikonkalari hozir: {'yoqilgan' if _icons_on else 'oʻchiq'}.\n/btnicons on yoki /btnicons off")
        return
    if arg == "on":
        db("INSERT INTO emoji(slot,eid) VALUES('_icons','1') ON CONFLICT(slot) DO UPDATE SET eid='1'")
    else:
        db("DELETE FROM emoji WHERE slot='_icons'")
    load_emoji()
    await m.answer("Tugma ikonkalari " + ("yoqildi. Ko'rinmasa, /btnicons off qiling." if arg == "on" else "o'chirildi (oddiy emoji ishlaydi).") +
                   "\nTekshirish: /start")


@dp.message(Command("testemoji"), ADM)
async def cmd_testemoji(m: Message, command: CommandObject):
    slot = (command.args or "search").strip()
    eid = _eids.get(slot)
    if slot not in SLOTS or not eid:
        await m.answer("Avval /setemoji bilan o'rnating. Slotlar: " + ", ".join(SLOTS))
        return
    await m.answer(f'1) Matn ichida: <tg-emoji emoji-id="{eid}">{SLOTS[slot]}</tg-emoji>  — premium emoji ko\'rinyaptimi?',
                   parse_mode="HTML")
    try:
        kbd = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Tugma sinovi", callback_data="noop",
                                                                           icon_custom_emoji_id=eid)]])
        await m.answer("2) Tugmada ikonka ko'rinyaptimi?", reply_markup=kbd)
    except Exception as e:
        await m.answer(f"Tugma sinovi bajarilmadi: {e}")
    load_emoji()


@dp.callback_query(F.data == "noop")
async def noop(cb: CallbackQuery):
    await cb.answer()


def _has_ce(m: Message):
    return any(e.type == "custom_emoji" for e in (m.entities or m.caption_entities or []))


@dp.message(_has_ce, ADM, StateFilter(None))
async def got_ce(m: Message):
    ids = []
    for e in (m.entities or m.caption_entities or []):
        if e.type == "custom_emoji" and e.custom_emoji_id not in ids:
            ids.append(e.custom_emoji_id)
    chars = {}
    try:
        for x in await bot.get_custom_emoji_stickers(ids[:200]):
            chars[x.custom_emoji_id] = x.emoji or ""
    except Exception:
        pass
    await m.answer("Topilgan premium emoji ID'lar:\n" + "\n".join(
        f"{i}) {chars.get(v, '')} <code>{v}</code>" for i, v in enumerate(ids, 1)) + "\n\nO'rnatish: /setemoji slot ID",
        parse_mode="HTML")


# --- to'lovlar ---
@dp.callback_query(F.data == "a:pays", ADM)
async def a_pays(cb: CallbackQuery):
    rows = db("SELECT kind, ref, price, sale FROM prices WHERE price > 0", (), True)
    lines = [f"{'📺' if r['kind'] == 'ser' else '🎬'} {escape(item_name(r['kind'], r['ref']))} — "
             f"{money(sale_price(r['price'], r['sale']))} so'm" + (f" (🔥 −{r['sale']}%)" if r["sale"] else "")
             for r in rows]
    ok = db("SELECT COUNT(*) AS n FROM pays WHERE status='ok'", (), True)[0]["n"]
    wait = db("SELECT COUNT(*) AS n FROM pays WHERE status='pending'", (), True)[0]["n"]
    await cb.message.answer(
        "💰 <b>Pullik kontent</b>\n\n" + ("\n".join(lines) or "Hozircha pullik kontent yo'q.") +
        f"\n\n✅ Tasdiqlangan to'lovlar: {ok}\n⏳ Kutilayotgan cheklar: {wait}\n\n"
        "Narx va kartani web ilovada o'zgartirasiz: kino yoki serialni bosing → 💰 Narx va karta.",
        parse_mode="HTML", reply_markup=ADM_KB)
    await cb.answer()


@dp.message(F.photo | F.document, ~ADM, StateFilter(None))
async def receipt(m: Message):
    uid = m.from_user.id
    pd = db("SELECT kind, ref FROM pending WHERE uid=?", (uid,), True)
    if not pd:
        return  # to'lov so'ralmagan, oddiy rasmga e'tibor bermaymiz
    kind, ref = pd[0]["kind"], pd[0]["ref"]
    pr = price_of(kind, ref)
    if not pr:
        await m.answer("Bu kontent endi bepul. Kodni qayta yuboring.")
        return
    fid = m.photo[-1].file_unique_id if m.photo else m.document.file_unique_id
    dup = db("SELECT 1 AS x FROM pays WHERE file_uid=?", (fid,), True)
    async with _lock:
        pid = db("SELECT COALESCE(MAX(id),0) AS n FROM pays", (), True)[0]["n"] + 1
        db("INSERT INTO pays(id,uid,kind,ref,status,ts,file_uid) VALUES(?,?,?,?,?,?,?)",
           (pid, uid, kind, ref, "pending", int(time.time()), fid))
    note = (f"🧾 Yangi chek #{pid}\n👤 {m.from_user.full_name} (id {uid})\n"
            f"{'📺' if kind == 'ser' else '🎬'} {item_name(kind, ref)}\n💰 {money(pr['price'])} so'm")
    if pr["sale"]:
        note += f" (aksiya −{pr['sale']}%, asl narx {money(pr['base'])})"
    if dup:
        note += "\n⚠️ Bu chek rasmi avval ham yuborilgan!"
    kbd = kb([[btn("✅ Tasdiqlash", f"pa:{pid}"), btn("❌ Rad etish", f"pn:{pid}")]])
    for a in ADMINS:
        try:
            await m.copy_to(a, caption=note, reply_markup=kbd)
        except Exception:
            pass
    await m.answer("Chek qabul qilindi ✅ Tasdiqlanishini kuting, odatda bir necha daqiqa.")


@dp.callback_query(F.data.regexp(r"^p[an]:\d+$"), ADM)
async def pay_decide(cb: CallbackQuery):
    act, pid = cb.data.split(":")
    row = db("SELECT * FROM pays WHERE id=?", (int(pid),), True)
    if not row:
        await cb.answer("Topilmadi")
        return
    p = row[0]
    if p["status"] != "pending":
        await cb.answer("Bu chek allaqachon ko'rib chiqilgan", show_alert=True)
        return
    who = cb.from_user.full_name
    if act == "pa":
        db("UPDATE pays SET status='ok' WHERE id=?", (p["id"],))
        db("INSERT INTO buys(uid,kind,ref,ts) VALUES(?,?,?,?) ON CONFLICT DO NOTHING", (p["uid"], p["kind"], p["ref"], int(time.time())))
        db("DELETE FROM pending WHERE uid=?", (p["uid"],))
        mark = f"✅ Tasdiqladi: {who}"
        try:
            await send_stk(p["uid"], "paid")
            await bot.send_message(p["uid"], "✅ To'lov tasdiqlandi! Mana kontentingiz 👇")
            if p["kind"] == "film":
                f = get_film(p["ref"])
                if f:
                    await send_film(p["uid"], f)
            else:
                await send_series(p["uid"], int(p["ref"]))
        except Exception:
            mark += " (foydalanuvchiga yetib bormadi)"
    else:
        db("UPDATE pays SET status='no' WHERE id=?", (p["id"],))
        mark = f"❌ Rad etdi: {who}"
        try:
            await bot.send_message(p["uid"], "Chek tasdiqlanmadi. Iltimos, to'lov chekini aniq rasmda qayta yuboring.")
        except Exception:
            pass
    try:
        await cb.message.edit_caption(caption=(cb.message.caption or "") + f"\n\n{mark}", reply_markup=None)
    except Exception:
        pass
    await cb.answer(mark)


# --- /stats: faqat adminlar uchun ---
PERIODS = [(86400, "1 kunlik"), (43200, "12 soatlik"), (18000, "5 soatlik"), (3600, "1 soatlik")]
PERIOD_NAME = {86400: "1 kun", 43200: "12 soat", 18000: "5 soat", 3600: "1 soat"}


def period_kb(mode):
    btns = [btn(f"{lbl} analiz", f"st:{mode}:{sec}") for sec, lbl in PERIODS]
    return kb([btns[:2], btns[2:], [btn("⬅️ Bo'limlar", "st:menu")]])


def stats_general(since, name):
    total = db("SELECT COUNT(*) AS n FROM users", (), True)[0]["n"]
    new = db("SELECT COUNT(*) AS n FROM users WHERE ts >= ?", (since,), True)[0]["n"]
    v = db("SELECT COUNT(*) AS n, COUNT(DISTINCT uid) AS u FROM view_log WHERE ts >= ?", (since,), True)[0]
    top = db("SELECT kind, ref, COUNT(*) AS n FROM view_log WHERE ts >= ? GROUP BY kind, ref ORDER BY COUNT(*) DESC",
             (since,), True)[:10]
    lines = "\n".join(f"{i}. {'📺' if t['kind'] == 'ser' else '🎬'} {escape(item_name(t['kind'], t['ref']))} — 👁 {t['n']}"
                      for i, t in enumerate(top, 1)) or "Bu davrda ko'rishlar bo'lmadi."
    return (f"📊 <b>Umumiy analiz</b> (oxirgi {name})\n\n"
            f"🆕 Botga kelgan yangi odamlar: <b>{new}</b>\n👤 Jami foydalanuvchilar: {total}\n"
            f"👁 Ko'rishlar: <b>{v['n']}</b> (noyob odam: {v['u']})\n\n🔥 <b>Eng ko'p ko'rilganlar:</b>\n{lines}")


def stats_links(since, name):
    rows = db("SELECT name, ts FROM links ORDER BY ts DESC", (), True)[:15]
    if not rows:
        return "🔗 Havolalar hali yo'q. Admin panel → 🔗 Havolalar bo'limida yaratiladi."
    out = []
    for r in rows:
        c = db("SELECT COUNT(*) AS n, COALESCE(SUM(is_new),0) AS nw FROM link_users WHERE name=? AND ts >= ?",
               (r["name"], since), True)[0]
        tot = db("SELECT COUNT(*) AS n FROM link_users WHERE name=?", (r["name"],), True)[0]["n"]
        top = db("SELECT v.kind AS kind, v.ref AS ref, COUNT(*) AS n FROM view_log v "
                 "JOIN link_users l ON l.uid = v.uid AND l.name = ? WHERE v.ts >= ? "
                 "GROUP BY v.kind, v.ref ORDER BY COUNT(*) DESC", (r["name"], since), True)[:3]
        films = ", ".join(f"{escape(item_name(t['kind'], t['ref']))} ({t['n']})" for t in top) or "—"
        out.append(f"🔗 <b>{escape(r['name'])}</b>\n   👥 {c['n']} odam (yangi: {c['nw']}) · jami: {tot}\n   🎬 {films}")
    return f"🔗 <b>Havolalar analizi</b> (oxirgi {name})\n\n" + "\n\n".join(out)


@dp.message(Command("stats"), ADM)
async def cmd_stats(m: Message):
    await m.answer("📊 <b>Statistika</b>\n\nQaysi bo'limni ko'rasiz?", parse_mode="HTML",
                   reply_markup=kb([[btn("📊 Umumiy", "st:g"), btn("🔗 Havolalar", "st:l")]]))


@dp.callback_query(F.data == "st:menu", ADM)
async def st_back(cb: CallbackQuery):
    await cb.message.edit_text("📊 Statistika\n\nQaysi bo'limni ko'rasiz?",
                               reply_markup=kb([[btn("📊 Umumiy", "st:g"), btn("🔗 Havolalar", "st:l")]]))
    await cb.answer()


@dp.callback_query(F.data.in_({"st:g", "st:l"}), ADM)
async def st_menu(cb: CallbackQuery):
    await cb.message.edit_text("📊 Davrni tanlang:", reply_markup=period_kb(cb.data[3:]))
    await cb.answer()


@dp.callback_query(F.data.regexp(r"^st:[gl]:\d+$"), ADM)
async def st_show(cb: CallbackQuery):
    _, mode, sec = cb.data.split(":")
    sec = int(sec)
    since = int(time.time()) - sec
    name = PERIOD_NAME.get(sec, f"{sec // 60} daqiqa")
    text = stats_general(since, name) if mode == "g" else stats_links(since, name)
    try:
        await cb.message.edit_text(text[:4000], parse_mode="HTML", reply_markup=period_kb(mode))
    except TelegramBadRequest:
        pass  # xabar o'zgarmagan bo'lsa
    await cb.answer()


# ---------- Kod yoki nom yozilganda ----------
@dp.message(F.text, ~F.text.startswith("/"), StateFilter(None))
async def text(m: Message):
    uid = m.from_user.id
    touch(uid)
    q = m.text.strip()
    f = get_film(q)
    sr = None if f else get_series_by_code(q)
    gc = ("film_" + f["code"]) if f else (("ser_" + str(sr["id"])) if sr else None)
    if not await gate(uid, m.chat.id, gc):
        return
    if f:
        await send_film(m.chat.id, f)
        return
    if sr:
        await send_series(m.chat.id, sr["id"])
        return
    rows = [[btn(("🧸 " if r["cat"] == "cartoon" else "🎬 ") + r["name"], "f:" + r["code"])] for r in search(q)[:10]]
    rows += [[btn("📺 " + r["name"], "s:" + str(r["id"]))] for r in search_series(q)[:10]]
    if not rows:
        await m.answer("Topilmadi 😕 Kodni tekshiring yoki «Kinolarni qidirish» tugmasini bosing.", reply_markup=home_kb(uid))
        return
    await m.answer("Topilganlar:", reply_markup=kb(rows))


# ---------- Veb qism (Mini App) ----------
def uid_of(r):
    return verify_init(r.headers.get("X-Init-Data", ""))


async def index(_):
    return web.FileResponse(os.path.join(BASE, "index.html"), headers={"Cache-Control": "no-store"})


async def health(_):
    return web.Response(text="ok")


async def state_api(r):
    uid = uid_of(r)
    if not uid:
        return web.json_response({"ok": False})
    touch(uid)
    miss = await missing(uid)
    data = {"ok": True, "bot": (await bot.me()).username, "films": [], "series": [], "admin": uid in ADMINS,
            "missing": [{"title": c["title"], "link": c["link"],
                         "link_id": c["chat_id"] if c["mode"] == "link" else 0} for c in miss]}
    if not miss:
        adm = uid in ADMINS
        prc = {(x["kind"], x["ref"]): x for x in db("SELECT kind, ref, price, card, holder, sale FROM prices WHERE price > 0", (), True)}
        ncom = {(x["kind"], x["ref"]): x["n"] for x in db("SELECT kind, ref, COUNT(*) AS n FROM comments GROUP BY kind, ref", (), True)}
        mine = {(x["kind"], x["ref"]) for x in db("SELECT kind, ref FROM buys WHERE uid=?", (uid,), True)}

        def paid_info(kind, ref):
            pp = prc.get((kind, str(ref)))
            if not pp:
                return {"price": 0, "owned": True, "comments": ncom.get((kind, str(ref)), 0)}
            out = {"price": sale_price(pp["price"], pp["sale"]), "base": pp["price"], "sale": pp["sale"] or 0,
                   "owned": adm or (kind, str(ref)) in mine, "comments": ncom.get((kind, str(ref)), 0)}
            if adm:
                out.update(card=pp["card"], holder=pp["holder"] or "")
            return out
        arts = {x["code"]: hashlib.md5(x["file_id"].encode()).hexdigest()[:8]
                for x in db("SELECT code, file_id FROM art", (), True)}
        data["films"] = [{**f, "art": arts.get(f["code"], ""), **paid_info("film", f["code"])} for f in db(
            "SELECT code, name, COALESCE(views,0) AS views, COALESCE(cat,'film') AS cat FROM films ORDER BY ts DESC", (), True)]
        vw = {r["sid"]: (r["views"] or 0) for r in db("SELECT sid, views FROM series_views", (), True)}
        by = {}
        for r in db("SELECT sid, ep FROM series_eps ORDER BY sid, ep", (), True):
            by.setdefault(r["sid"], []).append(r["ep"])
        data["series"] = [{"id": x["id"], "name": x["name"], "code": x["code"] or "", "n": len(by[x["id"]]), "eps": by[x["id"]],
                           "v": hashlib.md5(x["poster"].encode()).hexdigest()[:8],
                           "views": vw.get(x["id"], 0), **paid_info("ser", x["id"])}
                          for x in db("SELECT id, name, poster, code FROM series ORDER BY id DESC", (), True) if x["id"] in by]
        data["top"] = [r for r in db("SELECT code,name,views FROM films ORDER BY views DESC, ts DESC", (), True)[:10]
                       if (r["views"] or 0) > 0]
    return web.json_response(data)


async def poster(r):
    try:
        sid = int(r.match_info["id"])
    except ValueError:
        raise web.HTTPNotFound()
    data = _posters.get(sid)
    if data is None:
        s = get_series(sid)
        if not s:
            raise web.HTTPNotFound()
        f = await bot.get_file(s["poster"])
        buf = io.BytesIO()
        await bot.download_file(f.file_path, buf)
        data = buf.getvalue()
        if len(_posters) > 200:
            _posters.clear()
        _posters[sid] = data
    return web.Response(body=data, content_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})


_arts = {}  # file_id -> rasm


async def art(r):
    """Kino/multfilmning web ilova uchun alohida yuborilgan rasmi (kanal posti bunga aloqasiz)."""
    row = db("SELECT file_id FROM art WHERE code=?", (r.match_info["ref"],), True)
    if not row:
        raise web.HTTPNotFound()
    fid = row[0]["file_id"]
    data = _arts.get(fid)
    if data is None:
        try:
            f = await bot.get_file(fid)
            buf = io.BytesIO()
            await bot.download_file(f.file_path, buf)
        except Exception:
            raise web.HTTPNotFound()
        data = buf.getvalue()
        if len(_arts) > 200:
            _arts.clear()
        _arts[fid] = data
    return web.Response(body=data, content_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})


def _link_row(raw):
    ch = get_channel(int(raw)) if re.fullmatch(r"[0-9]{1,18}", str(raw)) else None
    return ch if ch and ch["mode"] == "link" else None


async def link_api(r):
    """GET: havola ma'lumoti. POST: foydalanuvchi havolani ochdi (sanaladi)."""
    uid = uid_of(r)
    if not uid:
        return _err("Ilovani Telegram bot orqali oching", 403)
    raw = r.query.get("id") if r.method == "GET" else (await _body(r)).get("id")
    ch = _link_row(raw)
    if not ch:
        return _err("Bu havola endi faol emas. Botga qaytib «Tekshirish» tugmasini bosing.", 404)
    out = {"title": ch["title"], "url": ch["link"]}
    if r.method == "POST":
        await count_join(ch["chat_id"], uid, True)
    return web.json_response(out)


async def film_code(r):
    if uid_of(r) not in ADMINS:
        return web.json_response({"error": "Ruxsat yo'q"}, status=403)
    try:
        d = await r.json()
    except Exception:
        return web.json_response({"error": "Noto'g'ri so'rov"}, status=400)
    old, new = str(d.get("old", "")).strip().lower(), str(d.get("new", "")).strip().lower()
    if not re.fullmatch(r"[a-z0-9_-]{1,32}", new):
        return web.json_response({"error": "Kod faqat lotin harf, raqam, _ yoki - bo'lsin (32 gacha)"}, status=400)
    if not get_film(old):
        return web.json_response({"error": "Kino topilmadi"}, status=404)
    if new != old and code_taken(new):
        return web.json_response({"error": "Bu kod band"}, status=400)
    db("UPDATE films SET code=? WHERE code=?", (new, old))
    if new != old:
        db("DELETE FROM posts WHERE kind='film' AND ref=?", (new,))
        db("DELETE FROM post_msgs WHERE kind='film' AND ref=?", (new,))
        db("DELETE FROM art WHERE code=?", (new,))
        db("UPDATE art SET code=? WHERE code=?", (new, old))
    for tbl in ("prices", "buys", "pending", "pays", "comments", "posts", "post_msgs"):
        db(f"UPDATE {tbl} SET ref=? WHERE kind='film' AND ref=?", (new, old))
    return web.json_response({"ok": True, "post": await refresh_post("film", new)})


async def series_code(r):
    if uid_of(r) not in ADMINS:
        return web.json_response({"error": "Ruxsat yo'q"}, status=403)
    try:
        d = await r.json()
        sid, code = int(d.get("id")), str(d.get("code", "")).strip().lower()
    except Exception:
        return web.json_response({"error": "Noto'g'ri so'rov"}, status=400)
    if not get_series(sid):
        return web.json_response({"error": "Serial topilmadi"}, status=404)
    if not re.fullmatch(r"[a-z0-9_-]{1,32}", code):
        return web.json_response({"error": "Kod faqat lotin harf, raqam, _ yoki - bo'lsin (32 gacha)"}, status=400)
    taken = code_taken(code, skip_series=sid)
    if taken:
        return web.json_response({"error": f"Bu kod {taken} band"}, status=400)
    db("UPDATE series SET code=? WHERE id=?", (code, sid))
    return web.json_response({"ok": True, "post": await refresh_post("ser", sid)})


async def film_cat(r):
    if uid_of(r) not in ADMINS:
        return web.json_response({"error": "Ruxsat yo'q"}, status=403)
    try:
        d = await r.json()
    except Exception:
        return web.json_response({"error": "Noto'g'ri so'rov"}, status=400)
    code, cat = str(d.get("code", "")).strip().lower(), d.get("cat")
    if cat not in ("film", "cartoon") or not get_film(code):
        return web.json_response({"error": "Topilmadi"}, status=400)
    db("UPDATE films SET cat=? WHERE code=?", (cat, code))
    return web.json_response({"ok": True})


async def price_set(r):
    if uid_of(r) not in ADMINS:
        return web.json_response({"error": "Ruxsat yo'q"}, status=403)
    try:
        d = await r.json()
        kind, ref = d.get("kind"), str(d.get("ref", "")).strip()
        if kind == "film":
            ref = ref.lower()
            found = bool(get_film(ref))
        elif kind == "ser":
            found = ref.isdigit() and bool(get_series(int(ref)))
        else:
            found = False
        if not found:
            return web.json_response({"error": "Kino yoki serial topilmadi"}, status=400)
        price = int(d.get("price") or 0)
        if price <= 0:
            db("DELETE FROM prices WHERE kind=? AND ref=?", (kind, ref))
            return web.json_response({"ok": True, "post": await refresh_post(kind, ref)})
        if price > 100_000_000:
            return web.json_response({"error": "Narx juda katta"}, status=400)
        card = re.sub(r"\D", "", str(d.get("card", "")))
        if not (12 <= len(card) <= 19):
            return web.json_response({"error": "Karta raqami 12-19 ta raqamdan iborat bo'lsin"}, status=400)
        card = " ".join(card[i:i + 4] for i in range(0, len(card), 4))
        holder = str(d.get("holder", "")).strip()[:40]
        sale = int(d.get("sale") or 0)
        if not (0 <= sale <= 99):
            return web.json_response({"error": "Aksiya foizi 0 dan 99 gacha bo'lsin"}, status=400)
    except Exception:
        return web.json_response({"error": "Noto'g'ri ma'lumot"}, status=400)
    db("INSERT INTO prices(kind,ref,price,card,holder,sale) VALUES(?,?,?,?,?,?) ON CONFLICT(kind,ref) DO UPDATE SET "
       "price=excluded.price, card=excluded.card, holder=excluded.holder, sale=excluded.sale",
       (kind, ref, price, card, holder, sale))
    return web.json_response({"ok": True, "post": await refresh_post(kind, ref)})


# ---------- Izohlar ----------
COMMENT_MAX = 500
COMMENT_GAP = 5  # bitta odam necha soniyada bir marta yozishi mumkin
_last_comment = {}
_avatars = {}  # uid -> (vaqt, rasm yoki None)


def _err(text, status=400):
    return web.json_response({"error": text}, status=status)


def item_ref(kind, ref):
    """Kino/serial mavjud bo'lsa, bazadagi ref qiymatini qaytaradi."""
    ref = str(ref or "").strip()
    if kind == "film":
        f = get_film(ref)
        return f["code"] if f else None
    if kind == "ser" and re.fullmatch(r"[0-9]{1,12}", ref) and get_series(int(ref)):
        return str(int(ref))
    return None


async def comment_user(r):
    """(foydalanuvchi, xato javobi). Majburiy obuna bu yerda ham tekshiriladi."""
    u = verify_user(r.headers.get("X-Init-Data", ""))
    if not u:
        return None, _err("Ilovani Telegram bot orqali oching", 403)
    if await missing(u["id"]):
        return None, _err("Avval kanallarga obuna bo'ling", 403)
    return u, None


async def _body(r):
    try:
        d = await r.json()
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


async def comments_list(r):
    u, bad = await comment_user(r)
    if bad:
        return bad
    kind = r.query.get("kind")
    ref = item_ref(kind, r.query.get("ref"))
    if ref is None:
        return _err("Topilmadi", 404)
    uid = u["id"]
    rows = db("SELECT c.id, c.uid, c.name, c.username, c.body, c.parent, c.ts, "
              "(SELECT COUNT(*) FROM comment_likes l WHERE l.cid=c.id) AS likes, "
              "(SELECT COUNT(*) FROM comment_likes l WHERE l.cid=c.id AND l.uid=?) AS liked "
              "FROM comments c WHERE c.kind=? AND c.ref=? ORDER BY c.id DESC LIMIT 300", (uid, kind, ref), True)
    total = db("SELECT COUNT(*) AS n FROM comments WHERE kind=? AND ref=?", (kind, ref), True)[0]["n"]
    items = [{"id": x["id"], "uid": x["uid"], "name": x["name"], "username": x["username"] or "", "text": x["body"],
              "parent": x["parent"] or 0, "ts": x["ts"], "likes": x["likes"], "liked": bool(x["liked"]),
              "author": x["uid"] in ADMINS, "can_delete": x["uid"] == uid or uid in ADMINS} for x in rows]
    return web.json_response({"items": items, "total": total, "now": int(time.time())})


async def comment_add(r):
    u, bad = await comment_user(r)
    if bad:
        return bad
    d = await _body(r)
    kind = d.get("kind")
    ref = item_ref(kind, d.get("ref"))
    if ref is None:
        return _err("Topilmadi", 404)
    text = str(d.get("text") or "").replace("\x00", "").strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    if not text:
        return _err("Izoh yozing")
    if len(text) > COMMENT_MAX:
        return _err(f"Izoh {COMMENT_MAX} belgidan oshmasin")
    uid = u["id"]
    if uid not in ADMINS and time.time() - _last_comment.get(uid, 0) < COMMENT_GAP:
        return _err("Biroz kutib, qayta yuboring", 429)
    parent = d.get("parent") or 0
    if parent:
        p = db("SELECT id, parent FROM comments WHERE id=? AND kind=? AND ref=?",
               (int(parent) if str(parent).isdigit() else 0, kind, ref), True)
        if not p:
            return _err("Javob berilayotgan izoh o'chirilgan", 404)
        parent = p[0]["parent"] or p[0]["id"]  # Instagram kabi: javoblar bir pog'onada
    name = " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x).strip()[:80] or "Foydalanuvchi"
    async with _lock:
        cid = db("SELECT COALESCE(MAX(id),0) AS n FROM comments", (), True)[0]["n"] + 1
        db("INSERT INTO comments(id,kind,ref,uid,name,username,photo,body,parent,ts) VALUES(?,?,?,?,?,?,?,?,?,?)",
           (cid, kind, ref, uid, name, (u.get("username") or "")[:40], str(u.get("photo_url") or "")[:300],
            text, parent, int(time.time())))
    _last_comment[uid] = time.time()
    return web.json_response({"ok": True, "id": cid})


async def comment_like(r):
    u, bad = await comment_user(r)
    if bad:
        return bad
    cid = str((await _body(r)).get("id", ""))
    if not (cid.isdigit() and db("SELECT 1 AS x FROM comments WHERE id=?", (int(cid),), True)):
        return _err("Izoh topilmadi", 404)
    cid, uid = int(cid), u["id"]
    liked = not db("SELECT 1 AS x FROM comment_likes WHERE cid=? AND uid=?", (cid, uid), True)
    if liked:
        db("INSERT INTO comment_likes(cid,uid) VALUES(?,?) ON CONFLICT DO NOTHING", (cid, uid))
    else:
        db("DELETE FROM comment_likes WHERE cid=? AND uid=?", (cid, uid))
    n = db("SELECT COUNT(*) AS n FROM comment_likes WHERE cid=?", (cid,), True)[0]["n"]
    return web.json_response({"liked": liked, "likes": n})


async def comment_delete(r):
    uid = uid_of(r)
    cid = str((await _body(r)).get("id", ""))
    row = db("SELECT uid FROM comments WHERE id=?", (int(cid),), True) if cid.isdigit() else []
    if not row:
        return _err("Izoh topilmadi", 404)
    if not uid or (uid != row[0]["uid"] and uid not in ADMINS):
        return _err("Ruxsat yo'q", 403)
    cid = int(cid)
    db("DELETE FROM comment_likes WHERE cid IN (SELECT id FROM comments WHERE id=? OR parent=?)", (cid, cid))
    db("DELETE FROM comments WHERE id=? OR parent=?", (cid, cid))
    return web.json_response({"ok": True})


async def avatar(r):
    """Izoh yozganlarning Telegram profil rasmi (bot tokeni brauzerga chiqmaydi)."""
    raw = r.match_info["uid"]
    if not re.fullmatch(r"[0-9]{1,15}", raw):
        raise web.HTTPNotFound()
    uid = int(raw)
    hit = _avatars.get(uid)
    if not hit or time.time() - hit[0] > 3600:
        row = db("SELECT photo FROM comments WHERE uid=? ORDER BY id DESC LIMIT 1", (uid,), True)
        if not row:
            raise web.HTTPNotFound()
        data = None
        try:
            ph = await bot.get_user_profile_photos(uid, limit=1)
            if ph.photos:
                f = await bot.get_file(ph.photos[0][0].file_id)  # eng kichik o'lcham
                buf = io.BytesIO()
                await bot.download_file(f.file_path, buf)
                data = buf.getvalue()
        except Exception:
            pass
        if len(_avatars) > 500:
            _avatars.clear()
        hit = _avatars[uid] = (time.time(), data or row[0]["photo"] or None)
    data = hit[1]
    if isinstance(data, bytes):
        return web.Response(body=data, content_type="image/jpeg", headers={"Cache-Control": "public, max-age=3600"})
    if data and data.startswith("https://t.me/"):  # rasm botga yopiq bo'lsa, Telegram bergan havola
        raise web.HTTPFound(data)
    raise web.HTTPNotFound()


async def main():
    init_db()
    load_emoji()
    app = web.Application()
    app.add_routes([web.get("/", index), web.get("/health", health), web.get("/api/state", state_api),
                    web.get("/poster/{id}", poster),
                    web.post("/api/admin/film-code", film_code),
                    web.post("/api/admin/price", price_set), web.post("/api/admin/film-cat", film_cat),
                    web.post("/api/admin/series-code", series_code),
                    web.get("/api/comments", comments_list), web.post("/api/comments", comment_add),
                    web.post("/api/comments/like", comment_like), web.post("/api/comments/delete", comment_delete),
                    web.get("/avatar/{uid}", avatar), web.get("/art/{ref}", art),
                    web.get("/api/link", link_api), web.post("/api/link", link_api)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
