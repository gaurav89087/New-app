from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import tempfile
import time
import io
from collections import defaultdict
from pathlib import Path
from datetime import datetime, timezone, timedelta
from urllib.parse import quote

import requests
import qrcode
from bson import ObjectId
from bson.errors import InvalidId
from pymongo import MongoClient, ASCENDING, ReturnDocument
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from gradio_client import Client, handle_file

# -------------------- Bot configuration --------------------
TELEGRAM_TOKEN = "8636253113:AAFD3Yg-z3k2bfZMaQFATIPSjatIhCdRu4E"
ADMIN_IDS = {8693298627}

# -------------------- Database and runtime settings --------------------
SPACE_ID = "kulkas2pintu/QWEN_EDIT_IMAGE"
MONGO_URI = "mongodb+srv://jrandhir46_db_user:Bxy323s-wNZegga@cluster0.qv2tiqy.mongodb.net/rupserush_bot?retryWrites=true&w=majority&tlsAllowInvalidCertificates=true"
MONGO_DB = "qwen_image_bot"
USER_COOLDOWN_SECONDS = 30
MAX_TELEGRAM_IMAGE_BYTES = 10 * 1024 * 1024
ANONYMOUS_MAX_PARALLEL_JOBS = 1
TOKEN_COOLDOWN_HOURS = 24

# -------------------- Payzy Gateway Config --------------------
PAYZY_BASE_URL = "https://payzy-gateway.site"
PAYZY_MERCHANT_TOKEN = "RP-M-0E862D2E0F91B751ECC17B62"
PAYZY_UPI_ID = "payzyxdas@fam"
PAYZY_PAYEE_NAME = "Payzy Gateway"

CREDIT_PRICE_INR = 10
MIN_DEPOSIT_INR = 20
PAYMENT_VERIFY_INTERVAL = 10
PAYMENT_EXPIRY_MINUTES = 15
AMOUNT_OPTIONS = [20, 50, 100, 200, 500]

mongo = MongoClient(MONGO_URI, serverSelectionTimeoutMS=8000)
db = mongo[MONGO_DB]
styles_col = db["styles"]
tokens_col = db["tokens"]
users_col = db["users"]
payments_col = db["payments"]

styles_col.create_index([("key", ASCENDING)], unique=True)
tokens_col.create_index([("created_at", ASCENDING)])
tokens_col.create_index([("enabled", ASCENDING), ("disabled_until", ASCENDING), ("in_use", ASCENDING)])
users_col.create_index([("created_at", ASCENDING)])
payments_col.create_index([("invoice_id", ASCENDING)], unique=True)
payments_col.create_index([("user_id", ASCENDING), ("status", ASCENDING)])
payments_col.create_index([("created_at", ASCENDING)])

HF_PROXY = ""
if HF_PROXY:
    os.environ["HTTP_PROXY"] = HF_PROXY
    os.environ["HTTPS_PROXY"] = HF_PROXY

logging.basicConfig(format="%(asctime)s | %(levelname)s | %(message)s", level=logging.INFO)
logger = logging.getLogger("qwen-admin-bot")

last_request_at = defaultdict(float)
anonymous_job_semaphore = asyncio.Semaphore(ANONYMOUS_MAX_PARALLEL_JOBS)
admin_pending: dict[int, str] = {}
user_pending_utr: dict[int, str] = {}   # user_id -> invoice_id (UTR input ka wait)
QUOTA_ERROR_HINTS = ("quota", "rate limit", "rate-limit", "429", "too many requests", "exceeded")

DEFAULT_STYLES = [
    {"key": "anime", "label": "Anime", "adapter": "Photo-to-Anime", "prompt": "Transform this image into a polished anime illustration with vibrant colors and detailed anime artwork while preserving the person's exact identity and face.", "preserve_identity": True},
    {"key": "cinematic", "label": "Cinematic", "adapter": "Cinematic-FlatLog", "prompt": "Make this image cinematic with dramatic professional movie lighting, film color grading, and a high-end movie still look.", "preserve_identity": True},
    {"key": "upscale", "label": "4K Upscale", "adapter": "Upscaler", "prompt": "Upscale and enhance this image with sharp realistic details, clean textures, and high-resolution quality.", "preserve_identity": True},
    {"key": "oil", "label": "Oil Paint", "adapter": "Style-Transfer", "prompt": "Convert this image into a classic oil painting with visible artistic brush strokes and rich canvas texture.", "preserve_identity": True},
]


def is_admin(user_id: int | None) -> bool:
    return bool(user_id and user_id in ADMIN_IDS)


def seed_defaults() -> None:
    for style in DEFAULT_STYLES:
        styles_col.update_one({"key": style["key"]}, {"$setOnInsert": style}, upsert=True)


def style_keyboard() -> InlineKeyboardMarkup:
    docs = list(styles_col.find({}, {"key": 1, "label": 1}).sort("label", ASCENDING))
    rows = []
    for i in range(0, len(docs), 2):
        rows.append([
            InlineKeyboardButton(d["label"], callback_data=f"style:{d['key']}")
            for d in docs[i:i + 2]
        ])
    return InlineKeyboardMarkup(rows or [[InlineKeyboardButton("No styles configured", callback_data="noop")]])


GENERATE_IMAGE_LABEL = "🖼 Generate Image"
BALANCE_LABEL = "💳 Balance"
BUY_CREDITS_LABEL = "💰 Buy Credits"


def admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Add new style", callback_data="admin:add_style")],
        [InlineKeyboardButton("🎨 Manage styles", callback_data="style_manage:list")],
        [InlineKeyboardButton("🔑 Add HF token", callback_data="admin:add_token")],
        [InlineKeyboardButton("📋 Token list", callback_data="admin:list_tokens")],
        [InlineKeyboardButton("➕ Give credits", callback_data="admin:give_credits"),
         InlineKeyboardButton("➖ Remove credits", callback_data="admin:remove_credits")],
        [InlineKeyboardButton("📊 Payment logs", callback_data="admin:payment_logs")],
        [InlineKeyboardButton("🕵️ Pending UTRs", callback_data="admin:pending_utrs")],
    ])


def user_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [[GENERATE_IMAGE_LABEL, BALANCE_LABEL], [BUY_CREDITS_LABEL]],
        resize_keyboard=True,
        is_persistent=True,
    )


def amount_keyboard() -> InlineKeyboardMarkup:
    rows = []
    for i in range(0, len(AMOUNT_OPTIONS), 3):
        rows.append([
            InlineKeyboardButton(f"₹{amt} ({amt // CREDIT_PRICE_INR}cr)", callback_data=f"pay_amt:{amt}")
            for amt in AMOUNT_OPTIONS[i:i + 3]
        ])
    rows.append([InlineKeyboardButton("❌ Cancel", callback_data="pay_cancel")])
    return InlineKeyboardMarkup(rows)


def utr_prompt_keyboard(invoice_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ I have paid — Enter UTR", callback_data=f"utr_enter:{invoice_id}")],
        [InlineKeyboardButton("🔄 Check Status", callback_data=f"pay_check:{invoice_id}")],
        [InlineKeyboardButton("❌ Cancel", callback_data=f"pay_cancel_inv:{invoice_id}")],
    ])


def style_manage_list_keyboard() -> InlineKeyboardMarkup | None:
    docs = list(styles_col.find({}, {"key": 1, "label": 1}).sort("label", ASCENDING))
    if not docs:
        return None
    rows = [[InlineKeyboardButton(d["label"], callback_data=f"style_manage:pick:{d['key']}")] for d in docs]
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="admin:panel")])
    return InlineKeyboardMarkup(rows)


def style_manage_detail_keyboard(key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✏️ Rename label", callback_data=f"style_manage:rename:{key}")],
        [InlineKeyboardButton("📝 Edit prompt", callback_data=f"style_manage:prompt:{key}")],
        [InlineKeyboardButton("🗑 Delete style", callback_data=f"style_manage:delete:{key}")],
        [InlineKeyboardButton("⬅️ Back", callback_data="style_manage:list")],
    ])


def is_rate_limited(user_id: int) -> tuple[bool, int]:
    remaining = max(0, int(USER_COOLDOWN_SECONDS - (time.monotonic() - last_request_at[user_id])))
    return remaining > 0, remaining


def ensure_user(user_id: int) -> dict:
    return users_col.find_one_and_update(
        {"_id": user_id},
        {"$setOnInsert": {"credits": 1, "created_at": datetime.now(timezone.utc)}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )


def user_credits(user_id: int) -> int:
    doc = ensure_user(user_id)
    return int(doc.get("credits", 0))


def spend_credit(user_id: int) -> bool:
    result = users_col.update_one(
        {"_id": user_id, "credits": {"$gte": 1}},
        {"$inc": {"credits": -1}},
    )
    return result.modified_count == 1


def refund_credit(user_id: int) -> None:
    users_col.update_one({"_id": user_id}, {"$inc": {"credits": 1}}, upsert=True)


def add_credits(user_id: int, amount: int) -> None:
    ensure_user(user_id)
    users_col.update_one({"_id": user_id}, {"$inc": {"credits": amount}})


def remove_credits(user_id: int, amount: int) -> int:
    ensure_user(user_id)
    doc = users_col.find_one_and_update(
        {"_id": user_id, "credits": {"$gte": amount}},
        {"$inc": {"credits": -amount}},
        return_document=ReturnDocument.AFTER,
    )
    return int(doc.get("credits", 0)) if doc else user_credits(user_id)


# ==================== PAYZY GATEWAY ====================

def create_payment_invoice(amount_inr: int, order_id: str) -> dict | None:
    """Payzy Gateway se naya invoice create karo."""
    url = f"{PAYZY_BASE_URL}/api/deposit/create"
    params = {"token": PAYZY_MERCHANT_TOKEN, "amount": amount_inr, "order_id": order_id}
    try:
        resp = requests.get(url, params=params, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        if data.get("status") == "success":
            return data
        logger.error("Payzy invoice failed: %s", data)
        return None
    except Exception:
        logger.exception("Payzy invoice request error")
        return None


def check_payment_status(invoice_id: str) -> dict | None:
    """Payzy Gateway se invoice status check karo."""
    url = f"{PAYZY_BASE_URL}/api/status/{invoice_id}"
    params = {"token": PAYZY_MERCHANT_TOKEN}
    try:
        resp = requests.get(url, params=params, timeout=15)
        resp.raise_for_status()
        return resp.json()
    except Exception:
        logger.exception("Payzy status check error")
        return None


def build_upi_uri(upi_id: str, payee_name: str, amount: float, note: str) -> str:
    """Standard UPI deep link banao."""
    return (
        f"upi://pay?pa={quote(upi_id)}"
        f"&pn={quote(payee_name)}"
        f"&am={amount:.2f}"
        f"&cu=INR"
        f"&tn={quote(note)}"
    )


def generate_upi_qr(upi_uri: str) -> io.BytesIO:
    """UPI URI se QR code image banao."""
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=2,
    )
    qr.add_data(upi_uri)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


def validate_utr(utr: str) -> bool:
    """UTR 12 digit number hona chahiye (basic validation)."""
    return bool(re.fullmatch(r"\d{12}", utr.strip()))


# ==================== TOKEN / HF ====================

def decrypt_token(doc: dict) -> str:
    return doc["token"]


def token_fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:12]


def tokens_exist() -> bool:
    return tokens_col.count_documents({}) > 0


def _clear_expired_cooldowns() -> None:
    now = datetime.now(timezone.utc)
    tokens_col.update_many(
        {"disabled_until": {"$ne": None, "$lte": now}},
        {"$set": {"disabled_until": None}},
    )


def checkout_token() -> dict | None:
    _clear_expired_cooldowns()
    now = datetime.now(timezone.utc)
    return tokens_col.find_one_and_update(
        {
            "enabled": True,
            "in_use": {"$ne": True},
            "$or": [{"disabled_until": None}, {"disabled_until": {"$lte": now}}],
        },
        {"$set": {"in_use": True, "last_used_at": now}},
        sort=[("last_used_at", ASCENDING)],
        return_document=ReturnDocument.AFTER,
    )


def release_token(token_id) -> None:
    tokens_col.update_one({"_id": token_id}, {"$set": {"in_use": False}})


def resolve_token_id(raw_id: str) -> ObjectId | None:
    raw_id = raw_id.strip()
    if not raw_id:
        return None
    try:
        return ObjectId(raw_id)
    except InvalidId:
        pass
    matches = [doc["_id"] for doc in tokens_col.find({}, {"_id": 1}) if str(doc["_id"]).endswith(raw_id)]
    return matches[0] if len(matches) == 1 else None


def mark_token_exhausted(token_id) -> None:
    cooldown_until = datetime.now(timezone.utc) + timedelta(hours=TOKEN_COOLDOWN_HOURS)
    tokens_col.update_one(
        {"_id": token_id},
        {"$set": {"in_use": False, "disabled_until": cooldown_until}},
    )


def is_quota_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(hint in text for hint in QUOTA_ERROR_HINTS)


def get_style(key: str) -> dict | None:
    return styles_col.find_one({"key": key}, {"_id": 0})


def call_huggingface(image_path: str, style: dict, hf_token: str | None) -> str:
    client = Client(SPACE_ID, token=hf_token) if hf_token else Client(SPACE_ID)
    result_image, seed_used = client.predict(
        image=handle_file(image_path),
        prompt=style["prompt"],
        lora_adapter=style.get("adapter", ""),
        image2=None,
        seed=0,
        randomize_seed=True,
        guidance_scale=2.5,
        steps=6,
        preserve_identity=bool(style.get("preserve_identity", True)),
        identity_strength=80,
        output_size=1280,
        fix_hands=False,
        api_name="/edit",
    )
    if not result_image or not os.path.exists(result_image):
        raise RuntimeError("Hugging Face ने image file return नहीं की")
    logger.info("Image edit complete; seed=%s", seed_used)
    return result_image


# ==================== HANDLERS ====================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    credits = user_credits(user.id) if user else 0
    if user and is_admin(user.id):
        await update.message.reply_text(
            "Photo bhejo aur style choose karo.\n\n"
            f"Credits: {credits}\n"
            "Admin panel kholne ke liye /admin bhejo.",
            reply_markup=ReplyKeyboardRemove(),
        )
    else:
        await update.message.reply_text(
            f"Photo bhejo aur style choose karo.\nCredits: {credits}",
            reply_markup=user_reply_keyboard(),
        )


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id if update.effective_user else None):
        await update.message.reply_text("Admin access required.")
        return
    await update.message.reply_text("Admin panel:", reply_markup=admin_keyboard())


async def add_token_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id if update.effective_user else None):
        await update.message.reply_text("Admin access required.")
        return
    token = " ".join(context.args).strip()
    if not token:
        await update.message.reply_text("Format: /add_token hf_xxxxxxxxx")
        return
    doc = {
        "token": token, "fingerprint": token_fingerprint(token),
        "enabled": True, "in_use": False, "disabled_until": None,
        "last_used_at": None, "created_at": datetime.now(timezone.utc),
    }
    result = tokens_col.insert_one(doc)
    await update.message.reply_text(f"✅ Token stored. ID: {str(result.inserted_id)[-8:]}", reply_markup=admin_keyboard())


async def use_token_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id if update.effective_user else None):
        await update.message.reply_text("Admin access required.")
        return
    oid = resolve_token_id(" ".join(context.args).strip())
    if oid is None:
        await update.message.reply_text("Token ID nahi mila.")
        return
    r = tokens_col.update_one({"_id": oid}, {"$set": {"enabled": True, "disabled_until": None, "in_use": False}})
    await update.message.reply_text("✅ Token enable/reset ho gaya." if r.matched_count else "Token nahi mila.", reply_markup=admin_keyboard())


async def disable_token_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id if update.effective_user else None):
        await update.message.reply_text("Admin access required.")
        return
    oid = resolve_token_id(" ".join(context.args).strip())
    if oid is None:
        await update.message.reply_text("Token ID nahi mila.")
        return
    r = tokens_col.update_one({"_id": oid}, {"$set": {"enabled": False}})
    await update.message.reply_text("✅ Token disable ho gaya." if r.matched_count else "Token nahi mila.", reply_markup=admin_keyboard())


async def add_credit_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id if update.effective_user else None):
        await update.message.reply_text("Admin access required.")
        return
    try:
        user_id, amount = int(context.args[0]), int(context.args[1])
        if amount <= 0:
            raise ValueError
    except (IndexError, ValueError):
        await update.message.reply_text("Format: /add_credit USER_ID AMOUNT")
        return
    add_credits(user_id, amount)
    await update.message.reply_text(f"✅ {amount} credit(s) added. Total: {user_credits(user_id)}", reply_markup=admin_keyboard())


async def remove_credit_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id if update.effective_user else None):
        await update.message.reply_text("Admin access required.")
        return
    try:
        user_id, amount = int(context.args[0]), int(context.args[1])
        if amount <= 0:
            raise ValueError
    except (IndexError, ValueError):
        await update.message.reply_text("Format: /remove_credit USER_ID AMOUNT")
        return
    before = user_credits(user_id)
    remove_credits(user_id, min(amount, before))
    await update.message.reply_text(f"✅ Credits removed. Total: {user_credits(user_id)}", reply_markup=admin_keyboard())


async def credits_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user:
        return
    await update.message.reply_text(f"Your credits: {user_credits(update.effective_user.id)}")


async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user:
        return
    docs = list(payments_col.find({"user_id": user.id, "status": "paid"}).sort("created_at", ASCENDING).limit(10))
    if not docs:
        await update.message.reply_text("Koi payment history nahi hai.")
        return
    lines = ["📜 Last payments:"]
    for d in docs:
        lines.append(f"• ₹{d['amount']:.0f} → {d['credits']}cr | {d['created_at'].strftime('%Y-%m-%d %H:%M')} | UTR {d.get('utr', '—')}")
    await update.message.reply_text("\n".join(lines))


# ==================== BUY CREDITS FLOW ====================

async def buy_credits_start(update: Update, context: ContextTypes.DEFAULT_TYPE, edit: bool = False) -> None:
    text = (
        f"💰 *Buy Credits*\n\n"
        f"1 Credit = ₹{CREDIT_PRICE_INR}\n"
        f"Minimum deposit = ₹{MIN_DEPOSIT_INR}\n\n"
        f"Amount select karo:"
    )
    if edit:
        await update.callback_query.message.edit_text(text, reply_markup=amount_keyboard(), parse_mode="Markdown")
    else:
        await update.message.reply_text(text, reply_markup=amount_keyboard(), parse_mode="Markdown")


async def pay_amount_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    await query.answer()
    if not user:
        return
    try:
        amount = int(query.data.removeprefix("pay_amt:"))
    except ValueError:
        return
    if amount < MIN_DEPOSIT_INR:
        await query.message.reply_text(f"Minimum deposit ₹{MIN_DEPOSIT_INR} hai.")
        return

    credits_to_add = amount // CREDIT_PRICE_INR
    order_id = f"ORD{user.id}{int(time.time())}"
    await query.message.edit_text("⏳ Payment link ban raha hai...")

    data = await asyncio.to_thread(create_payment_invoice, amount, order_id)
    if not data:
        await query.message.edit_text("❌ Payment gateway se connect nahi ho paya. Thodi der baad try karo.")
        return

    invoice_id = data.get("invoice_id")
    payment_url = data.get("payment_url")

    payment_doc = {
        "user_id": user.id,
        "invoice_id": invoice_id,
        "order_id": order_id,
        "amount": amount,
        "credits": credits_to_add,
        "status": "pending",
        "payment_url": payment_url,
        "utr": None,
        "created_at": datetime.now(timezone.utc),
        "paid_at": None,
        "expires_at": datetime.now(timezone.utc) + timedelta(minutes=PAYMENT_EXPIRY_MINUTES),
    }
    try:
        payments_col.insert_one(payment_doc)
    except Exception:
        logger.exception("Payment insert failed")

    # UPI QR banao — payzyxdas@fam + amount prefilled
    upi_uri = build_upi_uri(
        upi_id=PAYZY_UPI_ID,
        payee_name=PAYZY_PAYEE_NAME,
        amount=amount,
        note=f"Credits {user.id}",
    )
    qr_buf = generate_upi_qr(upi_uri)

    caption = (
        f"💰 *Payment Request*\n\n"
        f"Amount: ₹{amount}\n"
        f"Credits: {credits_to_add}\n"
        f"UPI: `{PAYZY_UPI_ID}`\n"
        f"Invoice: `{invoice_id}`\n\n"
        f"📱 QR scan karke ₹{amount} pay karo.\n\n"
        f"💳 Ya checkout link: {payment_url}\n\n"
        f"✅ Payment ke baad *I have paid — Enter UTR* dabao aur 12-digit UTR bhejo.\n\n"
        f"⏳ Valid for {PAYMENT_EXPIRY_MINUTES} minutes."
    )

    await query.message.delete()
    await query.message.chat.send_photo(
        photo=qr_buf,
        caption=caption,
        parse_mode="Markdown",
        reply_markup=utr_prompt_keyboard(invoice_id),
    )


async def utr_enter_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """User 'Enter UTR' dabata hai — bot UTR maangta hai."""
    query = update.callback_query
    user = update.effective_user
    await query.answer()
    if not user:
        return
    invoice_id = query.data.removeprefix("utr_enter:")
    doc = payments_col.find_one({"invoice_id": invoice_id, "user_id": user.id})
    if not doc:
        await query.message.reply_text("Payment record nahi mila.")
        return
    if doc.get("status") == "paid":
        await query.message.reply_text("✅ Ye payment already complete hai.")
        return
    user_pending_utr[user.id] = invoice_id
    await query.message.reply_text(
        f"📝 *UTR bhejo*\n\n"
        f"12-digit UTR/Reference ID bhejo jo aapke UPI app me dikha hai.\n"
        f"Example: `123456789012`\n\n"
        f"❌ Cancel karne ke liye /cancel bhejo.",
        parse_mode="Markdown",
    )


async def pay_check_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    await query.answer("Checking...")
    if not user:
        return
    invoice_id = query.data.removeprefix("pay_check:")
    doc = payments_col.find_one({"invoice_id": invoice_id, "user_id": user.id})
    if not doc:
        await query.message.reply_text("Payment record nahi mila.")
        return
    if doc.get("status") == "paid":
        await query.message.reply_text(f"✅ Ye payment already complete hai. Credits: {doc['credits']}")
        return

    data = await asyncio.to_thread(check_payment_status, invoice_id)
    if not data:
        await query.message.reply_text("⚠️ Status check nahi ho paya. Thodi der baad try karo.")
        return

    if data.get("status") == "success" and data.get("inv_status") == "paid":
        await _complete_payment(doc, data)
        await query.message.reply_text(
            f"✅ *Payment Successful!*\n\n"
            f"₹{doc['amount']:.0f} → {doc['credits']} credits add ho gaye.\n"
            f"Total credits: {user_credits(user.id)}",
            parse_mode="Markdown",
            reply_markup=user_reply_keyboard(),
        )
    else:
        await query.message.reply_text(
            "⏳ Abhi payment pending hai. Payment complete karke thodi der baad check karo."
        )


async def pay_cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    await query.answer()
    if not user:
        return
    data = query.data
    if data.startswith("pay_cancel_inv:"):
        invoice_id = data.removeprefix("pay_cancel_inv:")
        payments_col.update_one(
            {"invoice_id": invoice_id, "user_id": user.id, "status": "pending"},
            {"$set": {"status": "cancelled"}},
        )
        user_pending_utr.pop(user.id, None)
    await query.message.edit_text("❌ Payment cancel kar diya gaya.", reply_markup=None)


async def _complete_payment(doc: dict, status_data: dict) -> None:
    """Payment ko paid mark karo aur credits add karo (idempotent)."""
    result = payments_col.update_one(
        {"invoice_id": doc["invoice_id"], "status": {"$ne": "paid"}},
        {"$set": {
            "status": "paid",
            "paid_at": datetime.now(timezone.utc),
            "payer_mobile": status_data.get("payer_mobile"),
            "gateway_paid_at": status_data.get("paid_at"),
        }},
    )
    if result.modified_count == 1:
        add_credits(doc["user_id"], doc["credits"])
        logger.info("Payment %s completed: %s credits to %s", doc["invoice_id"], doc["credits"], doc["user_id"])


async def payment_verifier_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Background job: pending payments ko verify karta hai."""
    try:
        now = datetime.now(timezone.utc)
        pending = list(payments_col.find({"status": "pending", "expires_at": {"$gt": now}}).limit(20))
        for doc in pending:
            data = await asyncio.to_thread(check_payment_status, doc["invoice_id"])
            if not data:
                continue
            if data.get("status") == "success" and data.get("inv_status") == "paid":
                await _complete_payment(doc, data)
                try:
                    await context.bot.send_message(
                        chat_id=doc["user_id"],
                        text=(
                            f"✅ *Payment Successful!*\n\n"
                            f"₹{doc['amount']:.0f} → {doc['credits']} credits\n"
                            f"Total credits: {user_credits(doc['user_id'])}\n\n"
                            f"Ab aap image generate kar sakte ho."
                        ),
                        parse_mode="Markdown",
                    )
                except Exception:
                    logger.exception("Notify user failed")

        payments_col.update_many(
            {"status": "pending", "expires_at": {"$lte": now}},
            {"$set": {"status": "expired"}},
        )
    except Exception:
        logger.exception("payment_verifier_job error")


# ==================== TEXT HANDLER ====================

async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if user and user.id in user_pending_utr:
        user_pending_utr.pop(user.id, None)
        await update.message.reply_text("❌ UTR entry cancel.", reply_markup=user_reply_keyboard())
    elif user and is_admin(user.id) and user.id in admin_pending:
        admin_pending.pop(user.id, None)
        await update.message.reply_text("❌ Admin action cancel.", reply_markup=admin_keyboard())
    else:
        await update.message.reply_text("Kuch cancel karne ko nahi tha.", reply_markup=user_reply_keyboard())


async def text_admin_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    text = (update.message.text or "").strip()
    if not user:
        return

    # ---------- UTR INPUT (user side) ----------
    if user.id in user_pending_utr:
        invoice_id = user_pending_utr[user.id]
        if not validate_utr(text):
            await update.message.reply_text(
                "❌ UTR 12 digit ka number hona chahiye. Dobara bhejo ya /cancel karo."
            )
            return
        user_pending_utr.pop(user.id, None)

        # UTR save karo
        r = payments_col.update_one(
            {"invoice_id": invoice_id, "user_id": user.id, "status": "pending"},
            {"$set": {"utr": text, "utr_submitted_at": datetime.now(timezone.utc)}},
        )
        if r.matched_count == 0:
            await update.message.reply_text(
                "⚠️ Ye invoice pending nahi hai ya already verify ho chuki hai.",
                reply_markup=user_reply_keyboard(),
            )
            return

        await update.message.reply_text(
            f"✅ UTR `{text}` record ho gaya.\n\n"
            f"Ab bot gateway se payment verify kar raha hai. 10-30 seconds me confirm ho jayega.",
            parse_mode="Markdown",
            reply_markup=user_reply_keyboard(),
        )

        # Turant verify attempt
        data = await asyncio.to_thread(check_payment_status, invoice_id)
        if data and data.get("status") == "success" and data.get("inv_status") == "paid":
            doc = payments_col.find_one({"invoice_id": invoice_id})
            if doc:
                await _complete_payment(doc, data)
            await update.message.reply_text(
                f"✅ *Payment Successful!*\n\n"
                f"Credits: {user_credits(user.id)}\n"
                f"Ab aap image generate kar sakte ho.",
                parse_mode="Markdown",
            )
        else:
            await update.message.reply_text(
                "⏳ Payment abhi confirm nahi hui. Bot background me check karta rahega; "
                "confirm hone par notification aa jayegi."
            )
        return

    # ---------- NORMAL USER BUTTONS ----------
    if not is_admin(user.id):
        if text == GENERATE_IMAGE_LABEL:
            await update.message.reply_text(
                "Image bhejo, phir style select karne ke inline buttons aayenge.",
                reply_markup=user_reply_keyboard(),
            )
        elif text == BALANCE_LABEL:
            await update.message.reply_text(
                f"Aapke credits: {user_credits(user.id)}\n\n"
                f"1 credit = ₹{CREDIT_PRICE_INR}. Kharidne ke liye 💰 Buy Credits dabao.",
                reply_markup=user_reply_keyboard(),
            )
        elif text == BUY_CREDITS_LABEL:
            await buy_credits_start(update, context)
        return

    # ---------- ADMIN INPUTS ----------
    if user.id not in admin_pending:
        return
    action = admin_pending[user.id]

    if action == "add_style":
        if not text:
            await update.message.reply_text("Sirf button ka naam bhejo.\nDobara bhejo:")
            return
        admin_pending.pop(user.id)
        label = text
        key = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_") or f"style_{int(time.time())}"
        doc = {"key": key, "label": label, "adapter": "", "prompt": f"Apply a polished {label} style while preserving the person's identity and face.", "preserve_identity": True, "updated_at": datetime.now(timezone.utc)}
        styles_col.update_one({"key": doc["key"]}, {"$set": doc}, upsert=True)
        await update.message.reply_text(f"✅ Style saved: {doc['label']}", reply_markup=admin_keyboard())

    elif action in {"give_credits", "remove_credits"}:
        parts = text.split()
        if len(parts) != 2:
            await update.message.reply_text("Format: USER_ID AMOUNT\nDobara bhejo:")
            return
        try:
            target_id, amount = int(parts[0]), int(parts[1])
            if amount <= 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("USER_ID aur AMOUNT number hone chahiye. Dobara bhejo:")
            return
        admin_pending.pop(user.id)
        if action == "give_credits":
            add_credits(target_id, amount)
            message = f"✅ {amount} credit(s) added. User {target_id} total: {user_credits(target_id)}"
        else:
            before = user_credits(target_id)
            remove_credits(target_id, min(amount, before))
            message = f"✅ Credits removed. User {target_id} total: {user_credits(target_id)}"
        await update.message.reply_text(message, reply_markup=admin_keyboard())

    elif action.startswith("rename_label:"):
        key = action.split(":", 1)[1]
        if not text:
            await update.message.reply_text("Khali naam nahi chalega.")
            return
        admin_pending.pop(user.id)
        result = styles_col.update_one({"key": key}, {"$set": {"label": text, "updated_at": datetime.now(timezone.utc)}})
        await update.message.reply_text(f"✅ Label update: {text}" if result.matched_count else "Style nahi mila.", reply_markup=admin_keyboard())

    elif action.startswith("edit_prompt:"):
        key = action.split(":", 1)[1]
        if not text:
            await update.message.reply_text("Khali prompt nahi chalega.")
            return
        admin_pending.pop(user.id)
        result = styles_col.update_one({"key": key}, {"$set": {"prompt": text, "updated_at": datetime.now(timezone.utc)}})
        await update.message.reply_text("✅ Prompt update ho gaya." if result.matched_count else "Style nahi mila.", reply_markup=admin_keyboard())

    elif action == "add_token":
        admin_pending.pop(user.id)
        await update.message.reply_text("Token add karne ke liye /add_token command use karo.", reply_markup=admin_keyboard())


# ==================== ADMIN CALLBACKS ====================

async def admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    await query.answer()
    if not user or not is_admin(user.id):
        await query.message.reply_text("Admin access required.")
        return
    action = query.data.removeprefix("admin:")
    if action == "panel":
        await query.message.reply_text("Admin panel:", reply_markup=admin_keyboard())
    elif action == "add_token":
        await query.message.reply_text("Use: /add_token hf_xxxxxxxxx")
    elif action == "list_tokens":
        _clear_expired_cooldowns()
        docs = list(tokens_col.find({}, {"fingerprint": 1, "enabled": 1, "disabled_until": 1, "in_use": 1}).sort("created_at", ASCENDING))
        if not docs:
            await query.message.reply_text("No tokens stored.", reply_markup=admin_keyboard())
        else:
            lines = []
            for d in docs:
                short_id = str(d["_id"])[-8:]
                if not d.get("enabled", True):
                    status = "🔒 disabled"
                elif d.get("disabled_until"):
                    status = f"⏳ cooldown till {d['disabled_until'].strftime('%Y-%m-%d %H:%M')}"
                elif d.get("in_use"):
                    status = "▶️ in use"
                else:
                    status = "✅ available"
                lines.append(f"{short_id} | {d.get('fingerprint')} | {status}")
            await query.message.reply_text("Stored tokens:\n" + "\n".join(lines) + "\n\n/use_token ID\n/disable_token ID", reply_markup=admin_keyboard())
    elif action == "payment_logs":
        docs = list(payments_col.find({"status": "paid"}).sort("created_at", ASCENDING).limit(15))
        if not docs:
            await query.message.reply_text("Koi payment record nahi hai.", reply_markup=admin_keyboard())
            return
        lines = ["📊 Last paid payments:"]
        total = 0
        for d in docs:
            total += d["amount"]
            lines.append(f"• ₹{d['amount']:.0f} → {d['credits']}cr | u{d['user_id']} | {d['invoice_id']} | UTR {d.get('utr', '—')}")
        lines.append(f"\nTotal: ₹{total:.0f}")
        await query.message.reply_text("\n".join(lines), reply_markup=admin_keyboard())
    elif action == "pending_utrs":
        docs = list(payments_col.find({"status": "pending", "utr": {"$ne": None}}).sort("utr_submitted_at", ASCENDING).limit(15))
        if not docs:
            await query.message.reply_text("Koi pending UTR nahi hai.", reply_markup=admin_keyboard())
            return
        lines = ["🕵️ Pending UTRs (manual verify needed):"]
        for d in docs:
            lines.append(f"• ₹{d['amount']:.0f} | u{d['user_id']} | {d['invoice_id']} | UTR {d['utr']}")
        await query.message.reply_text("\n".join(lines), reply_markup=admin_keyboard())
    elif action == "add_style":
        admin_pending[user.id] = action
        await query.message.reply_text("Sirf naya button ka naam bhejo:")
    elif action in {"give_credits", "remove_credits"}:
        admin_pending[user.id] = action
        verb = "USER_ID AMOUNT bhejo credits dene ke liye:" if action == "give_credits" else "USER_ID AMOUNT bhejo credits wapas lene ke liye:"
        await query.message.reply_text(verb)


async def style_manage_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    await query.answer()
    if not user or not is_admin(user.id):
        await query.message.reply_text("Admin access required.")
        return
    data = query.data.removeprefix("style_manage:")
    if data == "list":
        keyboard = style_manage_list_keyboard()
        if keyboard is None:
            await query.message.reply_text("Koi style configured nahi hai.", reply_markup=admin_keyboard())
            return
        await query.message.reply_text("Style chuno:", reply_markup=keyboard)
    elif data.startswith("pick:"):
        key = data.split(":", 1)[1]
        style = get_style(key)
        if not style:
            await query.message.reply_text("Style nahi mila.", reply_markup=admin_keyboard())
            return
        await query.message.reply_text(
            f"🎨 {style['label']}  (key: {key})\nPrompt: {style['prompt']}",
            reply_markup=style_manage_detail_keyboard(key),
        )
    elif data.startswith("rename:"):
        key = data.split(":", 1)[1]
        admin_pending[user.id] = f"rename_label:{key}"
        await query.message.reply_text("Naya button/label naam bhejo:")
    elif data.startswith("prompt:"):
        key = data.split(":", 1)[1]
        admin_pending[user.id] = f"edit_prompt:{key}"
        await query.message.reply_text("Naya prompt text bhejo:")
    elif data.startswith("delete:"):
        key = data.split(":", 1)[1]
        result = styles_col.delete_one({"key": key})
        await query.message.reply_text("✅ Deleted." if result.deleted_count else "Style not found.", reply_markup=admin_keyboard())


# ==================== PHOTO / IMAGE GEN ====================

async def receive_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.message
    if not user or not message or not message.photo:
        return
    photo = message.photo[-1]
    if photo.file_size and photo.file_size > MAX_TELEGRAM_IMAGE_BYTES:
        await message.reply_text("Image 10 MB se chhoti honi chahiye.")
        return
    old = context.user_data.pop("image_path", None)
    if old:
        Path(old).unlink(missing_ok=True)
    f = tempfile.NamedTemporaryFile(prefix="telegram_input_", suffix=".jpg", delete=False)
    f.close()
    try:
        telegram_file = await context.bot.get_file(photo.file_id)
        await telegram_file.download_to_drive(f.name)
        context.user_data["image_path"] = f.name
        await message.reply_text("Photo mil gayi. Ab style select karo:", reply_markup=style_keyboard())
    except Exception:
        logger.exception("Photo download failed")
        Path(f.name).unlink(missing_ok=True)
        await message.reply_text("Photo download nahi ho payi.")


async def style_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    await query.answer()
    if not user:
        return
    ensure_user(user.id)
    style = get_style(query.data.removeprefix("style:"))
    image_path = context.user_data.get("image_path")
    if not style or not image_path or not os.path.exists(image_path):
        await query.message.reply_text("Pehle nayi photo bhejo.")
        return
    limited, remaining = is_rate_limited(user.id)
    if limited:
        await query.message.reply_text(f"{remaining} seconds wait karo.")
        return
    if not spend_credit(user.id):
        await query.message.reply_text(
            f"Aapke paas credits nahi hain.\n\n"
            f"💰 {BUY_CREDITS_LABEL} dabao.\n"
            f"1 credit = ₹{CREDIT_PRICE_INR}, minimum ₹{MIN_DEPOSIT_INR}.",
            reply_markup=user_reply_keyboard(),
        )
        return
    credit_spent = True

    token_doc = None
    hf_token_str = None
    using_anonymous_slot = False
    if tokens_exist():
        token_doc = checkout_token()
        if not token_doc:
            refund_credit(user.id)
            credit_spent = False
            await query.message.reply_text("Abhi saare tokens busy hain. Thodi der baad try karo.")
            return
        hf_token_str = decrypt_token(token_doc)
    else:
        if anonymous_job_semaphore.locked():
            refund_credit(user.id)
            credit_spent = False
            await query.message.reply_text("Abhi ek image process ho rahi hai. Thodi der baad try karo.")
            return
        using_anonymous_slot = True

    last_request_at[user.id] = time.monotonic()
    status = await query.message.reply_text(f"⏳ {style['label']} process ho rahi hai...")
    try:
        await context.bot.send_chat_action(chat_id=query.message.chat_id, action=ChatAction.UPLOAD_PHOTO)
        if using_anonymous_slot:
            async with anonymous_job_semaphore:
                result_path = await asyncio.wait_for(asyncio.to_thread(call_huggingface, image_path, style, None), timeout=600)
        else:
            result_path = await asyncio.wait_for(asyncio.to_thread(call_huggingface, image_path, style, hf_token_str), timeout=600)
        with open(result_path, "rb") as result_file:
            await query.message.reply_photo(photo=result_file, caption=f"✅ Done — {style['label']}", reply_markup=style_keyboard())
        await status.delete()
    except Exception as exc:
        logger.exception("Image edit failed")
        if credit_spent:
            refund_credit(user.id)
            credit_spent = False
        if token_doc and is_quota_error(exc):
            mark_token_exhausted(token_doc["_id"])
            token_doc = None
        await status.edit_text("Server issue hai, please try again.")
    finally:
        if token_doc:
            release_token(token_doc["_id"])


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        f"Photo bhejo aur style choose karo.\n"
        f"1 credit = ₹{CREDIT_PRICE_INR}, minimum ₹{MIN_DEPOSIT_INR}.\n"
        f"Credits kharidne ke liye 💰 Buy Credits dabao.\n"
        f"Payment ke baad UTR bhejo, bot khud verify karega.\n"
        f"Admin: /admin, /add_token, /use_token, /disable_token, /add_credit, /remove_credit."
    )


# ==================== MAIN ====================

def main() -> None:
    seed_defaults()
    application = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .concurrent_updates(64)
        .build()
    )
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("admin", admin_command))
    application.add_handler(CommandHandler("add_token", add_token_command))
    application.add_handler(CommandHandler("use_token", use_token_command))
    application.add_handler(CommandHandler("disable_token", disable_token_command))
    application.add_handler(CommandHandler("add_credit", add_credit_command))
    application.add_handler(CommandHandler("remove_credit", remove_credit_command))
    application.add_handler(CommandHandler("credits", credits_command))
    application.add_handler(CommandHandler("history", history_command))
    application.add_handler(CommandHandler("cancel", cancel_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CallbackQueryHandler(admin_callback, pattern=r"^admin:"))
    application.add_handler(CallbackQueryHandler(style_manage_callback, pattern=r"^style_manage:"))
    application.add_handler(CallbackQueryHandler(pay_amount_callback, pattern=r"^pay_amt:"))
    application.add_handler(CallbackQueryHandler(utr_enter_callback, pattern=r"^utr_enter:"))
    application.add_handler(CallbackQueryHandler(pay_check_callback, pattern=r"^pay_check:"))
    application.add_handler(CallbackQueryHandler(pay_cancel_callback, pattern=r"^pay_cancel"))
    application.add_handler(CallbackQueryHandler(style_callback, pattern=r"^style:"))
    application.add_handler(MessageHandler(filters.PHOTO, receive_photo))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_admin_input))

    job_queue = application.job_queue
    if job_queue:
        job_queue.run_repeating(payment_verifier_job, interval=PAYMENT_VERIFY_INTERVAL, first=15)

    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()