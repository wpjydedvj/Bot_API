import itertools
import json
import secrets
import sqlite3
import threading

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
    PUBLIC_BASE_URL = "http://78.154.103.47:12517"
if not PUBLIC_BASE_URL or "سرور" in str(PUBLIC_BASE_URL) or "example" in str(PUBLIC_BASE_URL):
    PUBLIC_BASE_URL = "http://78.154.103.47:12517"
try:
    from config import SERVER_PORT
except ImportError:
    SERVER_PORT = 12517

DB = "gateway.db"
_counter = itertools.count()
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
        row = conn.execute("SELECT value FROM settings WHERE key='master_key'").fetchone()
        if not row:
            conn.execute("INSERT INTO settings VALUES('master_key', ?)", ("sk-logix-" + secrets.token_urlsafe(24),))


def master_key():
    with db() as conn:
        return conn.execute("SELECT value FROM settings WHERE key='master_key'").fetchone()[0]


def providers():
    with db() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM providers ORDER BY id")]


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
        prompt = _price_value(pricing, "prompt", "input", "input_price")
        completion = _price_value(pricing, "completion", "output", "output_price")
        if prompt is not None and completion is not None:
            return prompt == 0 and completion == 0
        if prompt is not None or completion is not None:
            # قیمت ناقص: فقط صفرِ قطعیِ هر دو طرف رایگان است
            return False
    if item.get("free") is True or item.get("is_free") is True:
        return True
    return model_id.endswith((":free", "-free", "/free")) or ":free" in model_id


def check_key(authorization):
    if not authorization or authorization.removeprefix("Bearer ").strip() != master_key():
        raise HTTPException(401, "کلید API اشتباه است")


@api.get("/v1/models")
async def models(authorization: str | None = Header(None)):
    check_key(authorization)
    data = []
    for p in providers():
        for m in json.loads(p["models"] or "[]"):
            data.append({"id": m, "object": "model", "owned_by": p["name"]})
    return {"object": "list", "data": data}


@api.post("/v1/chat/completions")
async def chat(request: Request, authorization: str | None = Header(None)):
    check_key(authorization)
    body = await request.json()
    model = body.get("model", "")
    pool = [p for p in providers() if model in json.loads(p["models"] or "[]")] or providers()
    if pool:
        start = next(_counter) % len(pool)
        pool = pool[start:] + pool[:start]
    last = "سایتی اضافه نشده است"
    for p in pool:
        try:
            resp = await _client.post(
                p["base_url"].rstrip("/") + "/chat/completions",
                json=body,
                headers={"Authorization": f"Bearer {p['api_key']}"},
            )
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
        [btn("🔑 کلید و آدرس من", "mykey", "success")],
        [btn("🩺 تست سایت‌ها", "test", "success"), btn("📊 آمار مصرف", "stats", "primary")],
        [btn("🆓 مدل رایگان جدید", "refresh_free", "success"), btn("🗑️ حذف سایت", "delete", "danger")],
        [btn("🔄 کلید جدید", "newkey", "danger")],
    ])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return
    await update.effective_message.reply_text(
        "🔀 مرکز مدل‌ها\n━━━━━━━━━━━━━━\nهمه API سایت‌ها را اینجا بده؛ یک آدرس پایه و یک کلید API ترکیبی تحویل بگیر.",
        reply_markup=menu(),
    )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if q.data == "add":
        context.user_data["flow"] = {"step": "base"}
        await q.edit_message_text("🌐 آدرس پایه سایت را بفرست؛ مثلاً https://api.example.com/v1")
    elif q.data == "list":
        rows = providers()
        text = "🌐 سایت‌های من\n━━━━━━━━━━━━━━\n" + ("\n".join(f"• {p['name']}\n  {p['base_url']}\n  مدل‌ها: {', '.join(json.loads(p['models'] or '[]'))}" for p in rows) or "هنوز سایتی اضافه نشده است.")
        await q.edit_message_text(text, reply_markup=menu())
    elif q.data == "delete":
        rows = providers()
        if not rows:
            await q.edit_message_text("سایتی برای حذف نیست.", reply_markup=menu())
        else:
            kb = InlineKeyboardMarkup([[btn(f"🗑️ {r['name']}", f"del:{r['id']}", "danger")] for r in rows])
            await q.edit_message_text("کدام سایت حذف شود؟", reply_markup=kb)
    elif q.data.startswith("del:"):
        with db() as conn:
            conn.execute("DELETE FROM providers WHERE id=?", (int(q.data.split(":")[1]),))
        await q.edit_message_text("✅ سایت حذف شد.", reply_markup=menu())
    elif q.data == "test":
        lines = ["🩺 تست سایت‌ها", "━━━━━━━━━━━━━━"]
        for prov in providers():
            try:
                async with httpx.AsyncClient(timeout=20) as client:
                    resp = await client.get(prov["base_url"] + "/models", headers={"Authorization": f"Bearer {prov['api_key']}"})
                lines.append(f"{'🟢' if resp.status_code == 200 else '🔴'} {prov['name']}: {resp.status_code}")
            except Exception:
                lines.append(f"🔴 {prov['name']}: پاسخ نداد")
        await q.edit_message_text("\n".join(lines) or "سایتی نیست.", reply_markup=menu())
    elif q.data == "stats":
        await q.edit_message_text(f"📊 آمار مصرف\n━━━━━━━━━━━━━━\n🌐 سایت‌ها: {len(providers())}\n🤖 مدل‌ها: {sum(len(json.loads(p['models'] or '[]')) for p in providers())}", reply_markup=menu())
    elif q.data == "refresh_free":
        await q.edit_message_text("🆓 برای پیدا کردن مدل رایگان جدید، سایت را دوباره از «⭐ افزودن سایت» اضافه کن تا فهرست تازه گرفته شود.", reply_markup=menu())
    elif q.data == "mykey":
        await q.edit_message_text(
            f"🔑 مشخصات ترکیبی تو\n━━━━━━━━━━━━━━\nروی هر کدام بزن تا کپی شود:\n\n🌐 آدرس پایه:\n`{PUBLIC_BASE_URL.rstrip('/')}/v1`\n\n🔑 کلید API:\n`{master_key()}`\n\n⚠️ این کلید را به کسی نده.",
            parse_mode="Markdown",
            reply_markup=menu(),
        )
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
    step = flow["step"]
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
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                resp = await client.get(flow["base_url"] + "/models", headers={"Authorization": f"Bearer {text}", "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36", "Accept": "application/json"})
                print("MODELS CHECK", flow["base_url"], resp.status_code, flush=True)
                items = resp.json().get("data", []) if resp.status_code == 200 else []
                print("MODELS TOTAL", len(items), flush=True)
                candidates = [str(item.get("id")) for item in items if is_free_model(item)]
                for model_id in candidates[:20]:
                    try:
                        test = await client.post(
                            flow["base_url"] + "/chat/completions",
                            json={"model": model_id, "messages": [{"role": "user", "content": "سلام"}], "max_tokens": 16},
                            headers={"Authorization": f"Bearer {text}", "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"},
                            timeout=30,
                        )
                        print("MODEL TEST", model_id, test.status_code, flush=True)
                        if test.status_code == 200:
                            free_models.append(model_id)
                    except Exception as exc:
                        print("MODEL TEST ERROR", model_id, exc, flush=True)
        except Exception:
            free_models = []
        if free_models:
            with db() as conn:
                conn.execute(
                    "INSERT INTO providers(name, base_url, api_key, models) VALUES(?,?,?,?)",
                    (flow["name"], flow["base_url"], text, json.dumps(free_models)),
                )
            context.user_data.pop("flow", None)
            await update.effective_message.reply_text(
                "✅ مدل‌های رایگان تست و انتخاب شدند\n━━━━━━━━━━━━━━\n" + "\n".join(f"🆓 {m}" for m in free_models) + "\n\nفقط مدل‌هایی ماندند که واقعاً جواب دادند.",
                reply_markup=menu(),
            )
            return
        flow["step"] = "models"
        await update.effective_message.reply_text(
            "🤖 مدل رایگانی پیدا نشد\n━━━━━━━━━━━━━━\n"
            f"🌐 آدرس بررسی‌شده: {flow['base_url']}/models\n"
            "اسم مدل‌ها را با کاما بفرست یا «لغو» بنویس.\n"
            "⚠️ اگر آدرس بالا اشتباه است، لغو کن و آدرس درست سایت را دوباره بده."
        )
    elif step == "models":
        models = [m.strip() for m in text.replace("،", ",").split(",") if m.strip()]
        with db() as conn:
            conn.execute(
                "INSERT INTO providers(name, base_url, api_key, models) VALUES(?,?,?,?)",
                (flow["name"], flow["base_url"], flow["api_key"], json.dumps(models)),
            )
        context.user_data.pop("flow", None)
        await update.effective_message.reply_text(
            f"✅ سایت {flow['name']} اضافه شد\n━━━━━━━━━━━━━━\nحالا از دکمه «🔑 کلید و آدرس من» کلید ترکیبی‌ات را بگیر.",
            reply_markup=menu(),
        )


def main():
    print("🌐 مرکز مدل‌ها روشن شد | سایت:", PUBLIC_BASE_URL, "| پورت:", SERVER_PORT, flush=True)
    init_db()
    threading.Thread(
        target=lambda: uvicorn.run(api, host="0.0.0.0", port=SERVER_PORT, log_level="warning"),
        daemon=True,
    ).start()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
