import itertools
import json
import secrets
import sqlite3
import threading
import time

import httpx
import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from config import ADMIN_ID, BOT_TOKEN
try:
    from config import PUBLIC_BASE_URL
except ImportError:
    PUBLIC_BASE_URL = "https://logix-gateway.wispbyte.app"
if True:
    PUBLIC_BASE_URL = "https://logix-gateway.wispbyte.app"
try:
    from config import SERVER_PORT
except ImportError:
    pass
SERVER_PORT = 17498

DB = "gateway.db"
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"


def provider_headers(api_key):
    # بعضی سایت‌ها (مثل apinex) درخواست بدون هدر مرورگر را با Cloudflare رد می‌کنند
    return {"Authorization": f"Bearer {api_key}", "User-Agent": BROWSER_UA, "Accept": "application/json"}
_counter = itertools.count()
_credit_warned = {}
_client = httpx.AsyncClient(timeout=180)
api = FastAPI(title="Model Hub")


def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS providers(id INTEGER PRIMARY KEY, name TEXT, base_url TEXT, api_key TEXT, models TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS master_keys(id INTEGER PRIMARY KEY, name TEXT, key TEXT)")
        cols = [r[1] for r in conn.execute("PRAGMA table_info(providers)")]
        if "master_key_id" not in cols:
            conn.execute("ALTER TABLE providers ADD COLUMN master_key_id INTEGER DEFAULT 0")
        for col, typ in [("fast_first","INTEGER DEFAULT 1"),("healthy","INTEGER DEFAULT 1"),("requests","INTEGER DEFAULT 0"),("errors","INTEGER DEFAULT 0"),("latency","REAL DEFAULT 0"),("last_error_at","REAL DEFAULT 0")]:
            if col not in cols:
                conn.execute(f"ALTER TABLE providers ADD COLUMN {col} {typ}")
        conn.execute("CREATE TABLE IF NOT EXISTS model_stats(model TEXT PRIMARY KEY, requests INTEGER DEFAULT 0, errors INTEGER DEFAULT 0)")
        row = conn.execute("SELECT value FROM settings WHERE key='master_key'").fetchone()
        if not row:
            conn.execute("INSERT INTO settings VALUES('master_key', ?)", ("sk-logix-" + secrets.token_urlsafe(24),))


def master_key():
    with db() as conn:
        return conn.execute("SELECT value FROM settings WHERE key='master_key'").fetchone()[0]


def notify_admin(text):
    try:
        httpx.post(f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                   json={"chat_id": ADMIN_ID, "text": text}, timeout=15)
    except Exception as exc:
        print("NOTIFY ERROR", exc, flush=True)


def providers(master_key_id=None):
    with db() as conn:
        if master_key_id is None:
            return [dict(r) for r in conn.execute("SELECT * FROM providers ORDER BY id")]
        return [dict(r) for r in conn.execute("SELECT * FROM providers WHERE master_key_id=? ORDER BY id", (master_key_id,))]


def master_keys():
    with db() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM master_keys ORDER BY id")]
    return [{"id": 0, "name": "کلید اصلی", "key": master_key()}] + rows


def _price_value(pricing, *keys):
    for key in keys:
        if key in pricing and pricing[key] not in (None, ""):
            try:
                return float(str(pricing[key]).replace("$", "").strip())
            except ValueError:
                return None
    return None


def is_free_model(item):
    """مدل فقط وقتی رایگان حساب می‌شود که قیمتش واقعاً صفر باشد.

    اسمِ دارای free به‌تنهایی کافی نیست: بعضی سایت‌ها (مثل PiRouter)
    مدل‌های free قدیمی را با قیمت پولی در فهرست نگه می‌دارند و تست
    موفقِ آن‌ها یعنی از موجودی کاربر کم شده است. فقط وقتی سایت هیچ
    اطلاع قیمت نمی‌دهد، برچسب free در اسم مدل ملاک می‌شود.
    """
    model_id = str(item.get("id", "")).lower()
    if not model_id:
        return False
    pricing = item.get("pricing") or {}
    if isinstance(pricing, dict) and pricing:
        prompt = _price_value(pricing, "prompt", "input", "input_price", "dollarsPer1M", "input_per_million_usd")
        completion = _price_value(pricing, "completion", "output", "output_price", "outputDollarsPer1M", "output_per_million_usd")
        if prompt is not None and completion is not None:
            return prompt == 0 and completion == 0
        if prompt is not None or completion is not None:
            # قیمت ناقص: فقط صفرِ قطعیِ هر دو طرف رایگان است
            return False
    # قیمت‌های صفرِ تخت (مثل فهرست عمومی apinex) هم ملاک‌اند
    flat_in = _price_value(item, "dollarsPer1M", "input_price")
    flat_out = _price_value(item, "outputDollarsPer1M", "output_price")
    if flat_in is not None and flat_out is not None:
        return flat_in == 0 and flat_out == 0
    if item.get("free") is True or item.get("is_free") is True or item.get("allowFree") is True:
        return True
    tags = item.get("tags") or []
    if any(str(t).lower() == "free" for t in tags):
        return True
    # هر قالب قیمت دیگری: اگر همه عددهای قیمت صفر بودند رایگان است
    def _nums(obj):
        out = []
        if isinstance(obj, dict):
            for k, v in obj.items():
                if any(w in str(k).lower() for w in ("price", "cost", "usd", "per_million", "per1m")):
                    try:
                        out.append(float(str(v).replace("$", "").strip()))
                    except Exception:
                        pass
                out += _nums(v)
        elif isinstance(obj, list):
            for v in obj:
                out += _nums(v)
        return out
    nums = _nums(item.get("pricing") or {})
    if nums and all(n == 0 for n in nums):
        return True
    if str(item.get("provider", "")).lower() == "free" or str(item.get("category", "")).lower() == "free":
        return True
    # apinex مدل رایگان را با پیشوند free/ نشان می‌دهد، نه پسوند
    return model_id.startswith("free/") or model_id.endswith((":free", "-free", "/free")) or ":free" in model_id


def check_key(authorization):
    token = authorization.removeprefix("Bearer ").strip() if authorization else ""
    for item in master_keys():
        if token == item["key"]:
            return item["id"]
    raise HTTPException(401, "کلید API اشتباه است")


@api.get("/v1/models")
async def models(authorization: str | None = Header(None)):
    key_id = check_key(authorization)
    data = []
    for p in providers(key_id):
        for m in json.loads(p["models"] or "[]"):
            data.append({"id": m, "object": "model", "owned_by": p["name"]})
    return {"object": "list", "data": data}


@api.post("/v1/chat/completions")
async def chat(request: Request, authorization: str | None = Header(None)):
    key_id = check_key(authorization)
    body = await request.json()
    model = body.get("model", "")
    pool = [p for p in providers(key_id) if model in json.loads(p["models"] or "[]")] or providers(key_id)
    now = time.time()
    fresh = [p for p in pool if p.get("healthy", 1) or now - (p.get("last_error_at") or 0) > 300]
    pool = fresh or pool
    pool.sort(key=lambda p: (0 if p.get("fast_first", 1) and p.get("latency") else 1, p.get("latency") or 999))
    if pool and not any(p.get("fast_first", 1) for p in pool):
        start = next(_counter) % len(pool)
        pool = pool[start:] + pool[:start]
    last = "سایتی اضافه نشده است"
    for p in pool:
        try:
            started = time.perf_counter()
            resp = await _client.post(
                p["base_url"].rstrip("/") + "/chat/completions",
                json=body,
                headers=provider_headers(p["api_key"]),
            )
            elapsed = time.perf_counter() - started
            with db() as conn:
                old = p.get("latency") or elapsed
                conn.execute("UPDATE providers SET requests=requests+1, healthy=?, latency=?, last_error_at=? WHERE id=?",
                             (1 if resp.status_code == 200 else 0, round(old * 0.7 + elapsed * 0.3, 3),
                              0 if resp.status_code == 200 else time.time(), p["id"]))
                conn.execute("INSERT INTO model_stats(model, requests, errors) VALUES(?,1,?) "
                             "ON CONFLICT(model) DO UPDATE SET requests=requests+1, errors=errors+excluded.errors",
                             (model, 0 if resp.status_code == 200 else 1))
                if resp.status_code != 200:
                    conn.execute("UPDATE providers SET errors=errors+1 WHERE id=?", (p["id"],))
            if resp.status_code in (401, 402, 403):
                print("CREDIT WARNING", p["name"], resp.status_code, flush=True)
                if time.time() - _credit_warned.get(p["id"], 0) > 3600:
                    _credit_warned[p["id"]] = time.time()
                    threading.Thread(target=notify_admin, daemon=True, args=(
                        f"⚠️ هشدار اعتبار مرکز مدل‌ها\n━━━━━━━━━━━━━━\n🌐 سایت {p['name']} خطای {resp.status_code} داد؛ احتمالاً اعتبار یا کلیدش تمام شده است.",)).start()
            if resp.status_code == 200:
                data = resp.json()
                data["gateway_provider"] = p["name"]
                return JSONResponse(data)
            last = f"{p['name']}: خطای {resp.status_code}"
        except Exception as exc:
            last = f"{p['name']}: {exc}"
    raise HTTPException(502, last)


def btn(text, data, style="primary"):
    return InlineKeyboardButton(text, callback_data=data, style=style)


def menu():
    return InlineKeyboardMarkup([
        [btn("⭐ افزودن سایت", "add", "success"), btn("🌐 سایت‌های من", "list", "primary")],
        [btn("🔑 کلید و آدرس من", "mykey", "success"), btn("🔐 APIهای من", "keys", "success")],
        [btn("📦 انبار سایت‌ها", "warehouse", "primary"), btn("🩺 تست سایت‌ها", "test", "success")],
        [btn("📊 آمار مصرف", "stats", "primary"), btn("✏️ ویرایش سایت", "edit", "primary")],
        [btn("🗑️ حذف سایت", "delete", "danger"), btn("🔄 کلید جدید", "newkey", "danger")],
    ])


def back_kb():
    return InlineKeyboardMarkup([[btn("🔙 بازگشت", "back", "danger")]])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    old_id = context.user_data.get("menu_id")
    if old_id:
        try:
            await context.bot.delete_message(update.effective_chat.id, old_id)
        except Exception:
            pass
    msg = await update.effective_message.reply_text(
        "✨🔀 مرکز مدل‌ها 🔀✨\n━━━━━━━━━━━━━━━━━━\n\n👋 سلام داش، خوش آمدی!\n\n🌐 همه API سایت‌ها را اینجا بده\n🔑 یک آدرس پایه و یک کلید ترکیبی تحویل بگیر\n🤖 مدل‌ها را خودت با شماره انتخاب کن\n📦 سایت‌ها را در انبار نگه دار یا روی API دلخواه فعال کن\n\n━━━━━━━━━━━━━━━━━━\n🚀 از منوی زیر شروع کن:",
        reply_markup=menu(),
    )
    context.user_data["menu_id"] = msg.message_id


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if q.data == "add":
        kb = [[btn(f"🔐 {k['name']}", f"addto:{k['id']}", "success")] for k in master_keys()]
        kb.append([btn("📦 بگذار در انبار", "addto:-1", "primary")])
        await q.edit_message_text("سایت روی کدام API برود یا در انبار بماند؟", reply_markup=InlineKeyboardMarkup(kb + [[btn("🔙 برگشت", "back", "danger")]]))
    elif q.data.startswith("addto:"):
        context.user_data["flow"] = {"step": "base", "master_key_id": int(q.data.split(":")[1])}
        await q.edit_message_text("🌐 آدرس پایه سایت را بفرست؛ مثلاً https://api.example.com/v1", reply_markup=back_kb())
    elif q.data.startswith("mode:"):
        flow = context.user_data.setdefault("flow", {})
        flow.update(step="base", mode=q.data.split(":")[1])
        await q.edit_message_text("🌐 آدرس پایه سایت را بفرست؛ مثلاً https://api.example.com/v1", reply_markup=back_kb())
    elif q.data == "keys":
        kb = [[btn("⭐ ساخت API جدید", "new_api", "success")]]
        kb += [[btn(f"🗑️ حذف {k['name']}", f"delkey:{k['id']}", "danger")] for k in master_keys() if k["id"] != 0]
        text = "🔐 APIهای من\n━━━━━━━━━━━━━━\n" + "\n\n".join(f"{i+1}️⃣ 🔐 {k['name']}\n`{k['key']}`" for i, k in enumerate(master_keys()))
        await q.edit_message_text(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb + [[btn("🔙 برگشت", "back", "danger")]]))
    elif q.data.startswith("delkey:"):
        kid = int(q.data.split(":")[1])
        with db() as conn:
            conn.execute("UPDATE providers SET master_key_id=-1 WHERE master_key_id=?", (kid,))
            conn.execute("DELETE FROM master_keys WHERE id=?", (kid,))
        await q.edit_message_text("✅ API حذف شد و سایت‌هایش به انبار رفتند.", reply_markup=menu())
    elif q.data == "new_api":
        context.user_data["flow"] = {"step": "api_name"}
        await q.edit_message_text("🔐 اسم API جدید را بفرست؛ مثلاً API فروش", reply_markup=back_kb())
    elif q.data == "edit":
        rows = providers()
        kb = InlineKeyboardMarkup([[btn(f"✏️ {r['name']}", f"edit:{r['id']}", "primary")] for r in rows] + [[btn("🔙 بازگشت", "back", "danger")]])
        await q.edit_message_text("کدام سایت ویرایش شود؟", reply_markup=kb)
    elif q.data.startswith("edit:"):
        context.user_data["flow"] = {"step": "edit_base", "pid": int(q.data.split(":")[1])}
        await q.edit_message_text("🌐 آدرس پایه جدید را بفرست یا «همان» بنویس.", reply_markup=back_kb())
    elif q.data == "fastmenu":
        rows = providers()
        kb = InlineKeyboardMarkup([[btn(f"{'🟢' if r.get('fast_first',1) else '🔴'} {r['name']}", f"fast:{r['id']}", "success" if r.get('fast_first',1) else "danger")] for r in rows])
        await q.edit_message_text("⚡ سریع‌ترین مدل برای هر سایت روشن یا خاموش شود؟", reply_markup=kb)
    elif q.data.startswith("fast:"):
        pid = int(q.data.split(":")[1])
        with db() as conn:
            conn.execute("UPDATE providers SET fast_first=1-fast_first WHERE id=?", (pid,))
        await q.edit_message_text("✅ تنظیم سریع‌ترین مدل عوض شد.", reply_markup=menu())
    elif q.data == "warehouse":
        rows = providers(-1)
        text = "📦 انبار سایت‌ها\n━━━━━━━━━━━━━━\n" + ("\n".join(f"• {p['name']} | {len(json.loads(p['models'] or '[]'))} مدل" for p in rows) or "انبار خالی است.")
        kb = InlineKeyboardMarkup([[btn(f"🚀 فعال‌کردن {r['name']}", f"activate:{r['id']}", "success")] for r in rows] + [[btn("🔙 بازگشت", "back", "danger")]])
        await q.edit_message_text(text, reply_markup=kb if rows else menu())
    elif q.data.startswith("activate:"):
        pid = q.data.split(":")[1]
        kb = InlineKeyboardMarkup([[btn(f"🔐 {k['name']}", f"activate_to:{pid}:{k['id']}", "success")] for k in master_keys()] + [[btn("🔙 بازگشت", "back", "danger")]])
        await q.edit_message_text("📦 سایت انباری روی کدام API فعال شود؟", reply_markup=kb)
    elif q.data.startswith("activate_to:"):
        _, pid, kid = q.data.split(":")
        with db() as conn:
            conn.execute("UPDATE providers SET master_key_id=? WHERE id=?", (int(kid), int(pid)))
        await q.edit_message_text("✅ سایت از انبار فعال شد.", reply_markup=menu())
    elif q.data == "list":
        rows = providers()
        text = "🌐 سایت‌های من\n━━━━━━━━━━━━━━\n" + ("\n".join(f"• {p['name']}\n  {p['base_url']}\n  مدل‌ها: {', '.join(json.loads(p['models'] or '[]'))}" for p in rows) or "هنوز سایتی اضافه نشده است.")
        await q.edit_message_text(text[:3900], reply_markup=menu())
    elif q.data == "delete":
        rows = providers()
        if not rows:
            await q.edit_message_text("سایتی برای حذف نیست.", reply_markup=menu())
        else:
            kb = InlineKeyboardMarkup([[btn(f"🗑️ {r['name']}", f"del:{r['id']}", "danger")] for r in rows] + [[btn("🔙 بازگشت", "back", "danger")]])
            await q.edit_message_text("کدام سایت حذف شود؟", reply_markup=kb)
    elif q.data.startswith("del:"):
        with db() as conn:
            conn.execute("DELETE FROM providers WHERE id=?", (int(q.data.split(":")[1]),))
        await q.edit_message_text("✅ سایت حذف شد.", reply_markup=menu())
    elif q.data == "test":
        lines = ["🩺 تست سایت‌ها", "━━━━━━━━━━━━━━"]
        for prov in providers():
            try:
                started = time.perf_counter()
                async with httpx.AsyncClient(timeout=20) as client:
                    resp = await client.get(prov["base_url"] + "/models", headers=provider_headers(prov["api_key"]))
                elapsed = time.perf_counter() - started
                with db() as conn:
                    conn.execute("UPDATE providers SET healthy=?, latency=?, last_error_at=? WHERE id=?",
                                 (1 if resp.status_code == 200 else 0, round(elapsed, 3),
                                  0 if resp.status_code == 200 else time.time(), prov["id"]))
                lines.append(f"{'🟢' if resp.status_code == 200 else '🔴'} {prov['name']}: {resp.status_code} | ⚡ {elapsed:.2f} ثانیه")
            except Exception:
                with db() as conn:
                    conn.execute("UPDATE providers SET healthy=0, last_error_at=? WHERE id=?", (time.time(), prov["id"]))
                lines.append(f"🔴 {prov['name']}: پاسخ نداد")
        await q.edit_message_text("\n".join(lines) or "سایتی نیست.", reply_markup=menu())
    elif q.data == "stats":
        lines = [f"📊 آمار مصرف\n━━━━━━━━━━━━━━\n🌐 سایت‌ها: {len(providers())}\n🤖 مدل‌ها: {sum(len(json.loads(p['models'] or '[]')) for p in providers())}"]
        for r in providers():
            lines.append(f"• {r['name']}: {r.get('requests',0)} درخواست | {r.get('errors',0)} خطا | {'🟢 سالم' if r.get('healthy',1) else '🔴 خراب'}")
        with db() as conn:
            mrows = conn.execute("SELECT * FROM model_stats ORDER BY requests DESC LIMIT 15").fetchall()
        if mrows:
            lines.append("━━━━━━━━━━━━━━\n🤖 مدل‌ها:")
            lines += [f"• {r['model']}: {r['requests']} درخواست | {r['errors']} خطا" for r in mrows]
        await q.edit_message_text("\n".join(lines)[:3900], reply_markup=menu())
    elif q.data == "refresh_free":
        await q.edit_message_text("🔍 دارم مدل رایگان جدید همه سایت‌ها را چک می‌کنم…")
        found = check_new_free_models()
        await q.edit_message_text(found or "🆓 مدل رایگان جدیدی پیدا نشد؛ فهرست سایت‌ها همان قبلی است.", reply_markup=menu())
    elif q.data == "mykey":
        await q.edit_message_text(
            f"🔑 مشخصات ترکیبی تو\n━━━━━━━━━━━━━━\nروی هر کدام بزن تا کپی شود:\n\n🌐 آدرس پایه:\n`{PUBLIC_BASE_URL.rstrip('/')}/v1`\n\n🔑 کلید API:\n`{master_key()}`\n\n⚠️ این کلید را به کسی نده.",
            parse_mode="Markdown",
            reply_markup=menu(),
        )
    elif q.data in ("back", "cancel"):
        context.user_data.pop("flow", None)
        await q.edit_message_text("🔀 مرکز مدل‌ها", reply_markup=menu())
    elif q.data == "newkey":
        key = "sk-logix-" + secrets.token_urlsafe(24)
        with db() as conn:
            conn.execute("UPDATE settings SET value=? WHERE key='master_key'", (key,))
        await q.edit_message_text(f"🔄 کلید جدید ساخته شد\n━━━━━━━━━━━━━━\n🔑 {key}", reply_markup=menu())


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    flow = context.user_data.get("flow")
    if not flow:
        await start(update, context)
        return
    text = update.effective_message.text.strip()
    if text in ("لغو", "cancel", "/cancel"):
        context.user_data.pop("flow", None)
        await update.effective_message.reply_text("لغو شد.", reply_markup=menu())
        return
    step = flow["step"]
    if step == "edit_base":
        if text != "همان":
            with db() as conn:
                conn.execute("UPDATE providers SET base_url=? WHERE id=?", (text.rstrip("/"), flow["pid"]))
        flow["step"] = "edit_key"
        await update.effective_message.reply_text("🔑 کلید جدید را بفرست یا «همان» بنویس.")
        return
    if step == "edit_key":
        try:
            await update.effective_message.delete()
        except Exception:
            pass
        if text != "همان":
            with db() as conn:
                conn.execute("UPDATE providers SET api_key=? WHERE id=?", (text, flow["pid"]))
        flow["step"] = "edit_models"
        await update.effective_message.reply_text("🤖 اسم مدل‌ها را با کاما بفرست یا «همان» بنویس تا مدل‌های فعلی بمانند.")
        return
    if step == "edit_models":
        if text != "همان":
            models = [m.strip() for m in text.replace("،", ",").split(",") if m.strip()]
            with db() as conn:
                conn.execute("UPDATE providers SET models=? WHERE id=?", (json.dumps(models), flow["pid"]))
        context.user_data.pop("flow", None)
        await update.effective_message.reply_text("✅ سایت ویرایش شد.", reply_markup=menu())
        return
    if step == "api_name":
        key = "sk-logix-" + secrets.token_urlsafe(24)
        with db() as conn:
            conn.execute("INSERT INTO master_keys(name, key) VALUES(?,?)", (text, key))
        context.user_data.pop("flow", None)
        await update.effective_message.reply_text(f"✅ API جدید ساخته شد\n━━━━━━━━━━━━━━\n🔐 {text}\n`{key}`\n\n🌐 آدرس پایه:\n`{PUBLIC_BASE_URL.rstrip('/')}/v1`", parse_mode="Markdown", reply_markup=menu())
        return
    if step == "base":
        from urllib.parse import urlparse
        flow["name"] = urlparse(text if "://" in text else "https://" + text).hostname or "سایت"
        base = text.strip().rstrip("/")
        if "://" not in base:
            base = "https://" + base
        if base.endswith("/chat/completions"):
            base = base[: -len("/chat/completions")]
        from urllib.parse import urlparse as _up
        if _up(base).path in ("", "/"):
            base += "/v1"
        flow.update(base_url=base, step="key")
        await update.effective_message.reply_text("🔑 کلید API سایت را بفرست. پیامت بلافاصله پاک می‌شود.")
    elif step == "key":
        try:
            await update.effective_message.delete()
        except Exception:
            pass
        flow["api_key"] = text
        await update.effective_message.reply_text("🔍 دارم مدل‌های رایگان سایت را پیدا و تست می‌کنم…")
        free_models = []
        diag = ""
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                resp = await client.get(flow["base_url"] + "/models", headers=provider_headers(text))
                print("MODELS CHECK", flow["base_url"], resp.status_code, flush=True)
                items = []
                if resp.status_code == 200:
                    payload = resp.json()
                    items = payload.get("data") or payload.get("models") or []
                else:
                    diag = f"فهرست مدل‌های سایت جواب {resp.status_code} داد"
                    print("MODELS BODY", resp.text[:200], flush=True)
                all_ids = [str(i.get("id")) for i in items if isinstance(i, dict)]
                flow["items"] = items
                if flow.get("mode") == "all":
                    candidates = all_ids
                elif flow.get("mode") == "manual":
                    flow["all_ids"] = all_ids
                    candidates = []
                else:
                    candidates = [str(item.get("id")) for item in items if isinstance(item, dict) and is_free_model(item)]
                # apinex: فهرست عمومی مدل‌ها بدون کلید در دسترس است و مدل رایگان free/ دارد
                if not candidates and "apinex.bond" in flow["base_url"]:
                    pub = await client.get("https://apinex.bond/api/public/models", headers={"User-Agent": BROWSER_UA, "Accept": "application/json"})
                    print("APINEX PUBLIC MODELS", pub.status_code, flush=True)
                    if pub.status_code == 200:
                        pub_items = pub.json().get("models", [])
                        candidates = [str(i["id"]) for i in pub_items if is_free_model(i) and i.get("health", "live") == "live"]
                        if candidates:
                            diag = ""
                if not candidates and flow.get("mode") == "free":
                    # قوانین و صفحه‌های سایت خوانده می‌شود؛ مدلی که نزدیک کلمه free آمده باشد نامزد است
                    from urllib.parse import urlparse as _u
                    host = _u(flow["base_url"]).hostname or ""
                    root = "https://" + host.removeprefix("api.")
                    for path in ("", "/pricing", "/models", "/free"):
                        try:
                            page = await client.get(root + path, headers={"User-Agent": BROWSER_UA})
                            text_page = page.text.lower()
                            for mid in all_ids:
                                idx = text_page.find(mid.lower())
                                if idx >= 0 and "free" in text_page[max(0, idx-300):idx+300]:
                                    candidates.append(mid)
                        except Exception:
                            pass
                    candidates = list(dict.fromkeys(candidates))
                print("FREE CANDIDATES", len(candidates), candidates[:5], flush=True)
                if candidates and not diag:
                    # تست نمونه‌ای: تست همه مدل‌ها به محدودیت درخواست سایت می‌خورد؛
                    # قیمت صفرِ همه از فهرست سایت ثابت شده و جواب‌دادن نمونه یعنی کلید و حساب فعال است
                    tested_ok = 0
                    last_status = None
                    for model_id in candidates[:5]:
                        try:
                            test = await client.post(
                                flow["base_url"] + "/chat/completions",
                                json={"model": model_id, "messages": [{"role": "user", "content": "سلام"}], "max_tokens": 16},
                                headers=provider_headers(text),
                                timeout=30,
                            )
                            print("MODEL TEST", model_id, test.status_code, flush=True)
                            last_status = test.status_code
                            if test.status_code == 200:
                                tested_ok += 1
                                break
                        except Exception as exc:
                            print("MODEL TEST ERROR", model_id, exc, flush=True)
                    if tested_ok:
                        free_models = candidates
                    else:
                        diag = f"{len(candidates)} مدل رایگان پیدا شد ولی تستشان جواب {last_status} داد؛ یعنی کلید، فعال‌بودن حساب رایگان سایت، یا مسدودشدن سرور توسط سایت مشکل دارد"
                elif not candidates and not diag:
                    diag = f"سایت {len(items)} مدل دارد ولی هیچ‌کدام رایگانِ قیمت‌صفر نیستند"
        except Exception as exc:
            print("MODELS ERROR", exc, flush=True)
            diag = "اتصال به سایت برقرار نشد"
            free_models = []
        if flow.get("mode") == "manual" and flow.get("all_ids"):
            flow["step"] = "pick"
            lines = [f"{i+1} _ {m}" for i, m in enumerate(flow["all_ids"][:80])]
            await update.effective_message.reply_text("✏️ شماره مدل‌هایی که می‌خواهی را با فاصله بفرست؛ مثلاً 1 3 5\n━━━━━━━━━━━━━━\n" + "\n".join(lines))
            return
        if False and free_models:
            flow["step"] = "pick"
            flow["all_ids"] = free_models
            lines = [f"{i+1} _ {m}" for i, m in enumerate(free_models)]
            await update.effective_message.reply_text(f"🆓 مدل‌های رایگان پیدا شد\n━━━━━━━━━━━━━━\n📊 تعداد: {len(free_models)} مدل\n━━━━━━━━━━━━━━\n" + "\n".join(lines) + "\n\nهمه را می‌خواهی؟ «0» بفرست. تکی می‌خواهی؟ شماره‌ها را بفرست؛ مثلاً 1 3")
            return
        if free_models and not flow.get("items"):
            with db() as conn:
                conn.execute(
                    "INSERT INTO providers(name, base_url, api_key, models, master_key_id) VALUES(?,?,?,?,?)",
                    (flow["name"], flow["base_url"], text, json.dumps(free_models), flow.get("master_key_id", 0)),
                )
            context.user_data.pop("flow", None)
            await update.effective_message.reply_text(
                "✅ مدل‌های رایگان تست و انتخاب شدند\n━━━━━━━━━━━━━━\n" + "\n".join(f"🆓 {m}" for m in free_models) + "\n\nقیمت همه صفر است و تست نمونه‌ای هم جواب داد.",
                reply_markup=menu(),
            )
            return
        if flow.get("items"):
            flow["step"] = "pick"
            flow["all_ids"] = [str(i.get("id")) for i in flow["items"] if isinstance(i, dict)]
            def _emoji_num(n):
                if n == 10:
                    return "🔟"
                return "".join(d + "️⃣" for d in str(n))
            groups = {}
            for idx, item in enumerate(flow["items"], 1):
                brand = str(item.get("id","")).split("/")[0] if "/" in str(item.get("id","")) else str(item.get("owned_by") or "دیگر")
                groups.setdefault(brand, []).append(f'{_emoji_num(idx)} "{item.get(chr(105)+chr(100))}"')
            text_out = "📋 فهرست مدل‌های سایت\n━━━━━━━━━━━━━━━━━━\n\n🔎 از طریق سایت مدل‌های موردنظر خود را بررسی کنید و شماره آن‌ها را ارسال کنید.\n\n📝 مثال: \"1 3 5\"\n\n"
            text_out += f"🏢 {flow['name'].upper()}\n━━━━━━━━━━━━━━━━━━\n\n"
            text_out += "\n\n".join("\n".join(lines) for lines in groups.values())
            fa = str(len(flow["all_ids"])).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))
            text_out += f"\n\n━━━━━━━━━━━━━━━━━━\n📌 تعداد کل مدل‌ها: {fa} مدل"
            chunks = [text_out[i:i+3500] for i in range(0, len(text_out), 3500)]
            for chunk in chunks[:-1]:
                await update.effective_message.reply_text(chunk)
            await update.effective_message.reply_text(chunks[-1], reply_markup=InlineKeyboardMarkup([[btn("🔙 بازگشت", "back", "danger")]]))
            return
        flow["step"] = "models"
        await update.effective_message.reply_text(
            "🤖 مدل رایگانی پیدا نشد | نسخه ۲۱-۱۰\n━━━━━━━━━━━━━━\n"
            + f"🌐 آدرس بررسی‌شده: {flow['base_url']}/models\n"
            + (f"⚠️ علت: {diag}\n" if diag else "")
            + "اسم مدل‌ها را با کاما بفرست یا «لغو» بنویس.\n"
            + "⚠️ اگر آدرس بالا اشتباه است، لغو کن و آدرس درست سایت را دوباره بده."
        )
    elif step == "pick":
        if text in ("همه", "همرو", "all", "0"):
            models = flow.get("all_ids", [])
        else:
            nums = [int(n) for n in text.replace(",", " ").split() if n.isdigit()]
            models = [flow["all_ids"][n-1] for n in nums if 1 <= n <= len(flow.get("all_ids", []))]
        with db() as conn:
            conn.execute("INSERT INTO providers(name, base_url, api_key, models, master_key_id) VALUES(?,?,?,?,?)", (flow["name"], flow["base_url"], flow["api_key"], json.dumps(models), flow.get("master_key_id", 0)))
        context.user_data.pop("flow", None)
        await update.effective_message.reply_text("✅ مدل‌های انتخابی اضافه شدند\n━━━━━━━━━━━━━━\n" + "\n".join(f"🤖 {m}" for m in models), reply_markup=menu())
    elif step == "models":
        models = [m.strip() for m in text.replace("،", ",").split(",") if m.strip()]
        with db() as conn:
            conn.execute(
                "INSERT INTO providers(name, base_url, api_key, models, master_key_id) VALUES(?,?,?,?,?)",
                (flow["name"], flow["base_url"], flow["api_key"], json.dumps(models), flow.get("master_key_id", 0)),
            )
        context.user_data.pop("flow", None)
        await update.effective_message.reply_text(
            f"✅ سایت {flow['name']} اضافه شد\n━━━━━━━━━━━━━━\nحالا از دکمه «🔑 کلید و آدرس من» کلید ترکیبی‌ات را بگیر.",
            reply_markup=menu(),
        )


def check_new_free_models():
    """فهرست هر سایت را می‌گیرد و مدل رایگانِ اضافه‌نشده را برمی‌گرداند."""
    lines = []
    for prov in providers():
        try:
            resp = httpx.get(prov["base_url"].rstrip("/") + "/models",
                             headers=provider_headers(prov["api_key"]), timeout=30)
            if resp.status_code != 200:
                continue
            payload = resp.json()
            items = payload.get("data") or payload.get("models") or []
            have = set(json.loads(prov["models"] or "[]"))
            new = [str(i["id"]) for i in items if isinstance(i, dict) and i.get("id")
                   and is_free_model(i) and str(i["id"]) not in have]
            if new:
                lines.append(f"🌐 {prov['name']}:\n" + "\n".join(f"🆓 {m}" for m in new[:20]))
        except Exception as exc:
            print("FREE CHECK ERROR", prov["name"], exc, flush=True)
    if lines:
        return "🆓 مدل رایگان جدید پیدا شد\n━━━━━━━━━━━━━━\n" + "\n\n".join(lines) + "\n\nبرای اضافه‌کردن، سایت را از «⭐ افزودن سایت» دوباره اضافه کن و شماره‌ها را انتخاب کن."
    return ""


def start_tunnel():
    global PUBLIC_BASE_URL
    try:
        import os, re, subprocess, urllib.request
        exe = "./cloudflared"
        if not os.path.exists(exe):
            urllib.request.urlretrieve("https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64", exe)
            os.chmod(exe, 0o755)
        proc = subprocess.Popen([exe, "tunnel", "--protocol", "http2", "--url", f"http://localhost:{SERVER_PORT}"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for line in proc.stdout:
            m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
            if m:
                PUBLIC_BASE_URL = m.group(0)
                print("TUNNEL", PUBLIC_BASE_URL, flush=True)
    except Exception as exc:
        print("TUNNEL ERROR", exc, flush=True)


def main():
    print("🌐 مرکز مدل‌ها روشن شد | نسخه ۲۱-۱۰ | | سایت:", PUBLIC_BASE_URL, "| پورت:", SERVER_PORT, flush=True)
    init_db()
    threading.Thread(
        target=lambda: uvicorn.run(api, host="0.0.0.0", port=SERVER_PORT, log_level="warning"),
        daemon=True,
    ).start()
    threading.Thread(target=start_tunnel, daemon=True).start()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    def _daily():
        while True:
            time.sleep(86400)
            print("DAILY FREE CHECK", flush=True)
            found = check_new_free_models()
            if found:
                notify_admin(found)
    threading.Thread(target=_daily, daemon=True).start()
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
