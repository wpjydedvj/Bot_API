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

from config import ADMIN_ID, BOT_TOKEN, PUBLIC_BASE_URL

DB = "gateway.db"
_counter = itertools.count()
_client = httpx.AsyncClient(timeout=180)
api = FastAPI(title="LOGIX API Gateway")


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
        "🔀 دروازه API ترکیبی\n━━━━━━━━━━━━━━\nهمه API سایت‌ها را اینجا بده؛ یک آدرس پایه و یک کلید API ترکیبی تحویل بگیر.",
        reply_markup=menu(),
    )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if q.data == "add":
        context.user_data["flow"] = {"step": "name"}
        await q.edit_message_text("⭐ اسم سایت را بفرست؛ مثلاً PiRouter")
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
            f"🔑 کلید و آدرس ترکیبی تو\n━━━━━━━━━━━━━━\n🌐 آدرس پایه:\n{PUBLIC_BASE_URL.rstrip('/')}/v1\n\n🔑 کلید API:\n{master_key()}\n\n⚠️ این کلید را به کسی نده.",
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
    if step == "name":
        flow.update(name=text, step="base")
        await update.effective_message.reply_text("🌐 آدرس پایه سایت را بفرست؛ مثلاً https://api.example.com/v1")
    elif step == "base":
        flow.update(base_url=text.rstrip("/"), step="key")
        await update.effective_message.reply_text("🔑 کلید API سایت را بفرست. پیامت بلافاصله پاک می‌شود.")
    elif step == "key":
        try:
            await update.effective_message.delete()
        except Exception:
            pass
        flow["api_key"] = text
        await update.effective_message.reply_text("🔍 دارم مدل‌های رایگان سایت را خودم پیدا می‌کنم…")
        free_models = []
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(flow["base_url"] + "/models", headers={"Authorization": f"Bearer {text}"})
            for item in resp.json().get("data", []):
                model_id = str(item.get("id", ""))
                pricing = item.get("pricing") or {}
                prices = [str(pricing.get(k, "")) for k in ("prompt", "completion", "input", "output")]
                is_free = "free" in model_id.lower() or (prices and all(v in ("0", "0.0", "0.00", "") for v in prices) and any(v for v in prices))
                if model_id and is_free:
                    free_models.append(model_id)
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
                "✅ مدل‌های رایگان خودکار انتخاب شدند\n━━━━━━━━━━━━━━\n" + "\n".join(f"🆓 {m}" for m in free_models) + "\n\nمدل‌های پولی انتخاب نشدند.",
                reply_markup=menu(),
            )
            return
        flow["step"] = "models"
        await update.effective_message.reply_text("🤖 مدل رایگانی پیدا نشد؛ اسم مدل‌ها را با کاما بفرست یا «لغو» بنویس.")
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
    init_db()
    threading.Thread(
        target=lambda: uvicorn.run(api, host="0.0.0.0", port=8000, log_level="warning"),
        daemon=True,
    ).start()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
