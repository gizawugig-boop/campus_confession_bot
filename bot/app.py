"""Telegram campus confession bot, served as a webhook on Render."""

import asyncio
import json
import logging
import os
import secrets
import sqlite3
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from telegram.error import BadRequest, NetworkError
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_CHAT_ID = os.environ["ADMIN_CHAT_ID"]
PUBLIC_CHANNEL_ID = os.environ["PUBLIC_CHANNEL_ID"]
WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"]
ADMIN_USER_IDS = {
    int(part.strip())
    for part in os.getenv("ADMIN_USER_IDS", "").split(",")
    if part.strip()
}
DATABASE_PATH = os.getenv("DATABASE_PATH", "/tmp/campus_confessions.sqlite3")
MIN_LENGTH = 10
MAX_LENGTH = 3900
CATEGORIES = [
    "Relationship", "Family", "Exam", "School", "Friendship", "Religion",
    "Mental health", "Addiction", "Harassment", "Crush", "Health", "Trauma",
    "Sexuality", "Other",
]
PROFILE_EMOJIS = ["\U0001f464", "\U0001f642", "\U0001f331", "\U0001f4da", "\U0001f319", "\u2b50", "\U0001f98b", "\u2615", "\U0001f393"]

Path(DATABASE_PATH).parent.mkdir(parents=True, exist_ok=True)
db = sqlite3.connect(DATABASE_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
db.execute("""CREATE TABLE IF NOT EXISTS confessions (
    id TEXT PRIMARY KEY,
    body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    user_id INTEGER,
    categories TEXT NOT NULL DEFAULT '[]',
    number INTEGER UNIQUE
)""")
db.execute("""CREATE TABLE IF NOT EXISTS profiles (
    user_id INTEGER PRIMARY KEY,
    nickname TEXT NOT NULL DEFAULT '',
    bio TEXT NOT NULL DEFAULT '',
    emoji TEXT NOT NULL DEFAULT '\U0001f464',
    gender TEXT NOT NULL DEFAULT '',
    campus TEXT NOT NULL DEFAULT '',
    year TEXT NOT NULL DEFAULT '',
    show_gender INTEGER NOT NULL DEFAULT 0,
    show_campus INTEGER NOT NULL DEFAULT 0,
    show_year INTEGER NOT NULL DEFAULT 0
)""")
db.execute("""CREATE TABLE IF NOT EXISTS contact_requests (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    username TEXT,
    admin_message_id INTEGER UNIQUE,
    status TEXT NOT NULL DEFAULT 'pending'
)""")
db.execute("""CREATE TABLE IF NOT EXISTS comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    confession_id TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)""")
# Keep existing databases from the first starter version working.
existing_columns = {row[1] for row in db.execute("PRAGMA table_info(confessions)")}
if "user_id" not in existing_columns:
    db.execute("ALTER TABLE confessions ADD COLUMN user_id INTEGER")
if "categories" not in existing_columns:
    db.execute("ALTER TABLE confessions ADD COLUMN categories TEXT NOT NULL DEFAULT '[]'")
if "number" not in existing_columns:
    db.execute("ALTER TABLE confessions ADD COLUMN number INTEGER")
next_number = db.execute("SELECT COALESCE(MAX(number), 0) + 1 FROM confessions").fetchone()[0]
unmarked_confessions = db.execute(
    "SELECT id FROM confessions WHERE number IS NULL ORDER BY rowid"
).fetchall()
for row in unmarked_confessions:
    db.execute("UPDATE confessions SET number = ? WHERE id = ?", (next_number, row["id"]))
    next_number += 1
db.commit()

db_lock = asyncio.Lock()
# Conversation state is intentionally temporary; drafts are not saved until submitted.
user_flows: dict[int, dict] = {}
bot_app = Application.builder().token(BOT_TOKEN).build()


def ensure_profile(user_id: int) -> sqlite3.Row:
    db.execute("INSERT OR IGNORE INTO profiles (user_id) VALUES (?)", (user_id,))
    db.commit()
    return db.execute("SELECT * FROM profiles WHERE user_id = ?", (user_id,)).fetchone()


WELCOME_TEXT = "Welcome to CC Confessions! Use \u270f\ufe0f Confess to submit an anonymous confession."


async def comments_menu(confession_id: str) -> tuple[str, InlineKeyboardMarkup]:
    async with db_lock:
        confession = db.execute(
            "SELECT number, body FROM confessions WHERE id = ? AND status = 'approved'",
            (confession_id,),
        ).fetchone()
        count = db.execute(
            "SELECT COUNT(*) FROM comments WHERE confession_id = ?", (confession_id,)
        ).fetchone()[0]
    if not confession:
        return "That confession could not be found.", back_to_menu_keyboard()
    text = f"Confession #{confession['number']}\n\n{confession['body']}\n\n💬 Comments: {count}"
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("💬 Add Comment", callback_data=f"comments:add:{confession_id}", style="danger")],
        [InlineKeyboardButton(f"📑 Browse Comments ({count})", callback_data=f"comments:browse:{confession_id}:0")],
    ])
    return text, keyboard


async def comments_page(confession_id: str, page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    page_size = 8
    async with db_lock:
        confession = db.execute(
            "SELECT number FROM confessions WHERE id = ? AND status = 'approved'",
            (confession_id,),
        ).fetchone()
        if not confession:
            return "That confession could not be found.", back_to_menu_keyboard()
        total = db.execute(
            "SELECT COUNT(*) FROM comments WHERE confession_id = ?", (confession_id,)
        ).fetchone()[0]
        page = max(0, min(page, max(0, (total - 1) // page_size)))
        rows = db.execute(
            "SELECT body FROM comments WHERE confession_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
            (confession_id, page_size, page * page_size),
        ).fetchall()
    lines = [f"Comments on Confession #{confession['number']} ({total})", ""]
    lines.extend(f"{page * page_size + index}. {row['body']}" for index, row in enumerate(rows, 1))
    if not rows:
        lines.append("No comments yet. Be the first to add one.")
    buttons = [[InlineKeyboardButton("💬 Add Comment", callback_data=f"comments:add:{confession_id}", style="danger")]]
    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton("‹ Newer", callback_data=f"comments:browse:{confession_id}:{page - 1}"))
    if (page + 1) * page_size < total:
        navigation.append(InlineKeyboardButton("Older ›", callback_data=f"comments:browse:{confession_id}:{page + 1}"))
    if navigation:
        buttons.append(navigation)
    buttons.append([InlineKeyboardButton("↩ Back", callback_data=f"comments:menu:{confession_id}")])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def main_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [["\u270f\ufe0f Confess"], ["\U0001f464 Profile", "\u2754 Help"]],
        resize_keyboard=True,
        is_persistent=True,
    )


def back_to_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("Back to Menu", callback_data="menu:home")]])


CONFESSION_PROMPT = (
    "Please send the text of your confession (10 to 3900 characters):\n\n"
    "You will be able to review or edit it next."
)


def cancel_reply_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [["\u274c Cancel"]],
        resize_keyboard=True,
        is_persistent=True,
    )


def profile_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("\U0001f58a Edit Profile", callback_data="profile:edit")],
        [InlineKeyboardButton("\U0001f4dd My Confessions", callback_data="profile:history")],
        [InlineKeyboardButton("\u2b05\ufe0f Back to Menu", callback_data="menu:home")],
    ])


def profile_customize_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("\U0001f4cc Change Profile Emoji", callback_data="profile:emoji")],
        [InlineKeyboardButton("\U0001f58a Change Nickname", callback_data="profile:set:nickname")],
        [InlineKeyboardButton("\U0001f4dd Set/Update Bio", callback_data="profile:set:bio")],
        [InlineKeyboardButton("\u2139\ufe0f Edit Details & Visibility", callback_data="profile:visibility")],
        [InlineKeyboardButton("\u2b05\ufe0f Back to Profile", callback_data="profile:home")],
    ])


def profile_details_keyboard(profile: sqlite3.Row) -> InlineKeyboardMarkup:
    labels = [("gender", "Gender", profile["show_gender"]),
              ("campus", "Campus", profile["show_campus"]),
              ("year", "Year", profile["show_year"])]
    rows = []
    for field, label, visible in labels:
        icon = "\U0001f441\ufe0f" if visible else "\U0001f512"
        state = "Visible" if visible else "Hidden"
        rows.append([InlineKeyboardButton(
            f"{icon} Toggle {label} ({state})", callback_data=f"profile:toggle:{field}"
        )])
    rows.extend([
        [InlineKeyboardButton("\U0001f58a Set Gender", callback_data="profile:set:gender")],
        [InlineKeyboardButton("\U0001f58a Set Campus", callback_data="profile:set:campus")],
        [InlineKeyboardButton("\U0001f58a Set Year", callback_data="profile:set:year")],
        [InlineKeyboardButton("\u2b05\ufe0f Back to Edit Profile", callback_data="profile:customize")],
    ])
    return InlineKeyboardMarkup(rows)


async def profile_text(user_id: int) -> str:
    async with db_lock:
        profile = ensure_profile(user_id)
        count = db.execute(
            "SELECT COUNT(*) FROM confessions WHERE user_id = ? AND status = 'approved'",
            (user_id,),
        ).fetchone()[0]
    nickname = profile["nickname"] or "Campus member"
    bio = profile["bio"] or "No bio set"
    return (
        f"{profile['emoji']} {nickname}'s Profile\n\n"
        f"\U0001f4dd Confessions: {count}\n\n"
        f"\U0001f4ac {bio}\n\n"
        "Your profile is private. Profile details are never attached to public confessions."
    )


async def profile_customize_text(user_id: int) -> str:
    async with db_lock:
        profile = ensure_profile(user_id)
    return (
        "\U0001f4cc Profile Customization\n\n"
        f"Profile Emoji: {profile['emoji']}\n"
        f"Nickname: {profile['nickname'] or 'Not set'}\n"
        f"Bio: {profile['bio'] or 'Not set'}"
    )


async def profile_details_text(user_id: int) -> tuple[str, sqlite3.Row]:
    async with db_lock:
        profile = ensure_profile(user_id)
    def state(name: str, visible: int) -> str:
        mark = "\U0001f441\ufe0f Visible" if visible else "\U0001f512 Hidden"
        return f"{name}: {profile[name] or 'Not set'} ({mark})"
    text = (
        "\u2139\ufe0f Profile Details & Visibility\n\n"
        "Choose which details you prefer to show on your profile:\n\n"
        f"\u2022 {state('gender', profile['show_gender'])}\n"
        f"\u2022 {state('campus', profile['show_campus'])}\n"
        f"\u2022 {state('year', profile['show_year'])}\n\n"
        "Your profile is private in this bot; these preferences do not publish your details."
    )
    return text, profile


async def show_profile(message, user_id: int) -> None:
    await message.reply_text(await profile_text(user_id), reply_markup=profile_keyboard())


async def edit_profile(query, user_id: int) -> None:
    await query.edit_message_text(await profile_text(user_id), reply_markup=profile_keyboard())


async def edit_flow_message(context: ContextTypes.DEFAULT_TYPE, flow: dict, text: str, reply_markup=None) -> None:
    await context.bot.edit_message_text(
        chat_id=flow["chat_id"],
        message_id=flow["message_id"],
        text=text,
        reply_markup=reply_markup,
    )


async def answer_callback(query, text: str | None = None, show_alert: bool = False) -> None:
    try:
        await query.answer(text=text, show_alert=show_alert)
    except BadRequest as error:
        log.warning("Telegram rejected callback acknowledgement: %s", error)
    except NetworkError as error:
        # A callback acknowledgement can time out on a weak connection; keep processing its action.
        log.warning("Could not acknowledge callback (%s); continuing update handling", type(error).__name__)


def categories_keyboard(selected: list[str]) -> InlineKeyboardMarkup:
    rows = []
    for index in range(0, len(CATEGORIES), 2):
        row = []
        for category in CATEGORIES[index:index + 2]:
            mark = "\u2705 " if category in selected else ""
            row.append(InlineKeyboardButton(
                f"{mark}{category}", callback_data=f"category:{CATEGORIES.index(category)}"
            ))
        rows.append(row)
    rows.append([InlineKeyboardButton(
        f"Done Selecting ({len(selected)})", callback_data="category:done"
    )])
    rows.append([InlineKeyboardButton("Cancel Selection", callback_data="category:clear")])
    return InlineKeyboardMarkup(rows)


def preview_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("\u2705 Submit", callback_data="confess:submit")],
        [InlineKeyboardButton("\u270f\ufe0f Edit", callback_data="confess:edit")],
        [InlineKeyboardButton("\u274c Cancel", callback_data="confess:cancel")],
    ])


def category_hashtags(selected: list[str]) -> str:
    return " ".join(f"#{category.title().replace(' ', '')}" for category in selected)


def category_selection_text(draft: dict) -> str:
    hashtags = category_hashtags(draft["categories"])
    suffix = f"\n\n{hashtags}" if hashtags else ""
    return (
        "Please select 1 to 3 categories for your confession:\n\n"
        f"{draft['body']}{suffix}"
    )


async def send_preview(query, draft: dict) -> None:
    await query.edit_message_text(
        f"Here is a preview of your confession:\n\n{draft['body']}\n\n"
        "Please review it and choose an option below:",
        reply_markup=preview_keyboard(),
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_flows.pop(update.effective_user.id, None)
    if context.args:
        payload = context.args[0]
        action, separator, confession_id = payload.partition("_")
        if separator and action == "comments":
            text, keyboard = await comments_menu(confession_id)
            await update.effective_message.reply_text(text, reply_markup=keyboard)
            return
    await update.effective_message.reply_text(
        WELCOME_TEXT,
        reply_markup=main_reply_keyboard(),
    )


async def confess(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    sent = await update.effective_message.reply_text(
        CONFESSION_PROMPT,
        reply_markup=cancel_reply_keyboard(),
    )
    user_flows[user_id] = {
        "type": "confession", "step": "text", "categories": [],
        "chat_id": sent.chat_id, "message_id": sent.message_id,
    }


async def profile(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_flows.pop(update.effective_user.id, None)
    await show_profile(update.effective_message, update.effective_user.id)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_flows.pop(update.effective_user.id, None)
    await update.effective_message.reply_text(help_text(), reply_markup=help_keyboard())


def help_text() -> str:
    return (
        "Welcome to CC Confessions!\n\n"
        "Here's how to use the bot:\n"
        "/confess - Submit an anonymous confession.\n"
        "/profile - View and customize your profile.\n"
        "/start - Show the welcome message and buttons.\n"
        "/help - Display this help message.\n"
        "/rules - View community rules.\n"
        "/privacy - View privacy information.\n"
        "/myconfessions - Check your submission history.\n"
        "/contact - Reach the bot administrators.\n"
        "/cancel - Cancel the current action.\n\n"
        "Every confession is reviewed before posting. Please avoid sharing private or identifying details.\n\n"
        "Need more help? Use the buttons below."
    )


def help_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Rules & Regulations", callback_data="page:rules")],
        [InlineKeyboardButton("Contact Admin", callback_data="page:contact")],
    ])


RULES_TEXT = (
    "Bot Rules & Regulations\n\n"
    "To keep the community safe, respectful, and meaningful, please follow these guidelines when using the bot:\n\n"
    "1. Stay Relevant: Share campus confessions, experiences, and thoughts. Avoid unrelated questions or spam. "
    "Student-related questions may be approved when they benefit the community.\n\n"
    "2. Respectful Communication: Sensitive political, religious, cultural, and personal topics are welcome when "
    "discussed respectfully.\n\n"
    "3. No Harmful Content: Do not post threats, harassment, targeted abuse, or content intended to harm someone. "
    "Moderators may remove names or other content when needed to protect someone.\n\n"
    "4. Names & Responsibility: Do not share identifying information about yourself or others. You are responsible "
    "for the information you choose to submit; moderators review posts before publication.\n\n"
    "5. Anonymity & Privacy: Do not reveal another person's private details, such as contact information or an "
    "address, without their consent. Avoid details that could identify someone.\n\n"
    "6. Constructive Environment: Keep confessions genuine. Avoid trolling and repeated submissions, and respect "
    "moderators' decisions on approval, edits, and removals. Do not knowingly spread misinformation.\n\n"
    "Use this space to connect, share, and learn."
)


async def rules(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_flows.pop(update.effective_user.id, None)
    await update.effective_message.reply_text(RULES_TEXT, reply_markup=rules_keyboard())


def rules_keyboard() -> InlineKeyboardMarkup:
    contact_button = InlineKeyboardButton("Contact Admin", callback_data="page:contact")
    return InlineKeyboardMarkup([
        [contact_button],
        [InlineKeyboardButton("Back to Help", callback_data="page:help")],
    ])


async def privacy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_flows.pop(update.effective_user.id, None)
    await update.effective_message.reply_text(
        "Privacy Information\n\n"
        "\u25aa Your Telegram user ID is stored for your profile, submission history, and moderation. It is not shown in public confession posts.\n\n"
        "\u25aa Moderators can read the confession text you submit. Approved confessions are posted anonymously to the channel.\n\n"
        "\u25aa When you use Contact Admin, your Telegram user ID and username are shared with admins so they can reply to you.\n\n"
        "\u25aa Your profile details are private in this bot. Visibility preferences do not publish them.\n\n"
        "\u25aa Bot admins can access stored user IDs for moderation and support. Avoid sharing identifying or sensitive information in confessions.",
        reply_markup=back_to_menu_keyboard(),
    )


async def contact(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    user_flows.pop(user.id, None)
    await begin_contact(update.effective_message, user.id)


CONTACT_PROMPT = (
    "\U0001f4e4 *Contact the Admin*\n"
    "Send the message you want to deliver to the admin (5\u20132000 characters).\n\n"
    "Your User ID and username are shared with the admin so they can reply to you here.\n\n"
    "*Use /cancel to abort.*"
)


async def begin_contact(message, user_id: int) -> None:
    sent = await message.reply_text(
        CONTACT_PROMPT,
        parse_mode="Markdown",
        reply_markup=cancel_reply_keyboard(),
    )
    user_flows[user_id] = {
        "type": "contact", "step": "text",
        "chat_id": sent.chat_id, "message_id": sent.message_id,
    }


async def my_confessions(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    user_flows.pop(user_id, None)
    async with db_lock:
        rows = db.execute(
            "SELECT number, status, categories FROM confessions WHERE user_id = ? ORDER BY rowid DESC LIMIT 10",
            (user_id,),
        ).fetchall()
    if not rows:
        await update.effective_message.reply_text(
            "You have no submissions yet. Start with /confess.",
            reply_markup=back_to_menu_keyboard(),
        )
        return
    lines = ["Your latest submissions:"]
    for row in rows:
        cats = ", ".join(json.loads(row["categories"] or "[]")) or "Uncategorized"
        lines.append(f"Confession #{row['number']} - {row['status'].replace('_', ' ')} ({cats})")
    await update.effective_message.reply_text("\n".join(lines), reply_markup=back_to_menu_keyboard())


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    flow = user_flows.pop(user_id, None)
    if flow and "message_id" in flow:
        try:
            await context.bot.edit_message_text(
                chat_id=flow["chat_id"],
                message_id=flow["message_id"],
                text="Current draft or profile edit cancelled.",
            )
        except Exception as error:
            log.info("Could not replace cancelled prompt (%s)", type(error).__name__)
        await update.effective_message.reply_text(
            "Current action cancelled.\n\n" + WELCOME_TEXT,
            reply_markup=main_reply_keyboard(),
        )
    else:
        await update.effective_message.reply_text("No active action. Use the menu below.",
                                                 reply_markup=main_reply_keyboard())


async def receive_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return
    flow = user_flows.get(user.id)
    if not flow:
        return
    value = (message.text or "").strip()
    if flow["type"] == "comment":
        if not value:
            await message.reply_text("Please send a text comment, or use /cancel.")
            return
        if len(value) > 1000:
            await message.reply_text("Please keep your comment within 1,000 characters.")
            return
        async with db_lock:
            confession = db.execute(
                "SELECT number FROM confessions WHERE id = ? AND status = 'approved'",
                (flow["confession_id"],),
            ).fetchone()
            if confession:
                db.execute(
                    "INSERT INTO comments (confession_id, user_id, body) VALUES (?, ?, ?)",
                    (flow["confession_id"], user.id, value),
                )
                db.commit()
        user_flows.pop(user.id, None)
        if not confession:
            await message.reply_text("That confession is no longer available for comments.")
            return
        await message.reply_text(f"Your anonymous comment was added to Confession #{confession['number']}.")
        text, keyboard = await comments_menu(flow["confession_id"])
        await message.reply_text(text, reply_markup=keyboard)
        return
    if flow["type"] == "confession" and flow["step"] == "text":
        if not value:
            await message.reply_text("Please send text, or use /cancel.")
            return
        if len(value) < MIN_LENGTH:
            await message.reply_text("Your confession must be at least 10 characters. Please add a little more detail.")
            return
        if len(value) > MAX_LENGTH:
            await message.reply_text(f"That is too long. Keep it within {MAX_LENGTH} characters.")
            return
        flow["body"] = value
        flow["step"] = "preview"
        try:
            await context.bot.delete_message(
                chat_id=flow["chat_id"],
                message_id=flow["message_id"],
            )
        except Exception as error:
            log.info("Could not remove the previous confession prompt (%s)", type(error).__name__)
        preview = await message.reply_text(
            f"Here is a preview of your confession:\n\n{value}\n\n"
            "Please review it and choose an option below:",
            reply_markup=preview_keyboard(),
        )
        flow["chat_id"] = preview.chat_id
        flow["message_id"] = preview.message_id
        return
    if flow["type"] == "contact":
        if len(value) < 5:
            await message.reply_text("Please enter at least 5 characters.")
            return
        if len(value) > 2000:
            await message.reply_text("Please keep your message within 2,000 characters.")
            return
        request_id = uuid.uuid4().hex[:10]
        username = user.username
        display_username = f"@{username}" if username else "Not set"
        async with db_lock:
            db.execute(
                "INSERT INTO contact_requests (id, user_id, username) VALUES (?, ?, ?)",
                (request_id, user.id, username),
            )
            db.commit()
        try:
            admin_message = await context.bot.send_message(
                chat_id=ADMIN_CHAT_ID,
                text=(
                    f"Contact request #{request_id}\n"
                    f"User ID: {user.id}\n"
                    f"Username: {display_username}\n\n"
                    f"Message:\n{value}\n\n"
                    "Reply to this message to respond to the user."
                ),
            )
        except Exception:
            log.exception("Could not deliver contact request %s", request_id)
            async with db_lock:
                db.execute("UPDATE contact_requests SET status = 'delivery_failed' WHERE id = ?", (request_id,))
                db.commit()
            user_flows.pop(user.id, None)
            await message.reply_text(
                "Sorry, your message could not be delivered to the Admin. Please try again later.",
                reply_markup=main_reply_keyboard(),
            )
            return
        async with db_lock:
            db.execute(
                "UPDATE contact_requests SET admin_message_id = ?, status = 'open' WHERE id = ?",
                (admin_message.message_id, request_id),
            )
            db.commit()
        user_flows.pop(user.id, None)
        await message.reply_text(
            "\u2705 Your message was successfully delivered to the Admin. They can reply to you here.",
            reply_markup=main_reply_keyboard(),
        )
        return
    if flow["type"] == "profile":
        field = flow["field"]
        max_lengths = {"nickname": 40, "bio": 160, "campus": 80, "year": 30, "gender": 40}
        if len(value) > max_lengths[field]:
            await message.reply_text(f"Please keep that under {max_lengths[field]} characters.")
            return
        async with db_lock:
            ensure_profile(user.id)
            db.execute(f"UPDATE profiles SET {field} = ? WHERE user_id = ?", (value, user.id))
            db.commit()
        user_flows.pop(user.id, None)
        if flow.get("return_screen") == "details":
            text, profile = await profile_details_text(user.id)
            markup = profile_details_keyboard(profile)
        else:
            text = await profile_customize_text(user.id)
            markup = profile_customize_keyboard()
        await edit_flow_message(context, flow, text, reply_markup=markup)


async def handle_admin_contact_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    admin = update.effective_user
    if (
        message is None
        or admin is None
        or str(message.chat_id) != str(ADMIN_CHAT_ID)
        or admin.id not in ADMIN_USER_IDS
        or message.reply_to_message is None
        or not message.text
    ):
        return
    async with db_lock:
        request = db.execute(
            "SELECT user_id FROM contact_requests WHERE admin_message_id = ? AND status = 'open'",
            (message.reply_to_message.message_id,),
        ).fetchone()
    if request is None:
        return
    try:
        await context.bot.send_message(
            chat_id=request["user_id"],
            text=f"Reply from the admin:\n\n{message.text}",
        )
        await message.reply_text("Your reply was sent to the user.")
    except Exception:
        log.exception("Could not send admin reply to contact request")
        await message.reply_text("Could not deliver the reply. The user may need to start a private chat with the bot.")


async def submit_for_review(query, context: ContextTypes.DEFAULT_TYPE, user_id: int, draft: dict) -> None:
    confession_id = uuid.uuid4().hex[:10]
    category_data = json.dumps(draft["categories"], ensure_ascii=True)
    async with db_lock:
        confession_number = db.execute(
            "SELECT COALESCE(MAX(number), 0) + 1 FROM confessions"
        ).fetchone()[0]
        db.execute(
            "INSERT INTO confessions (id, body, user_id, categories, number) VALUES (?, ?, ?, ?, ?)",
            (confession_id, draft["body"], user_id, category_data, confession_number),
        )
        db.commit()
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("Approve and post", callback_data=f"approve:{confession_id}"),
        InlineKeyboardButton("Reject", callback_data=f"reject:{confession_id}"),
    ]])
    try:
        await context.bot.send_message(
            chat_id=ADMIN_CHAT_ID,
            text=(
                f"Confession #{confession_number} - review before posting\n\n{draft['body']}\n\n"
                f"{category_hashtags(draft['categories'])}"
            ),
            reply_markup=keyboard,
        )
    except Exception:
        log.exception("Could not deliver confession %s to moderators", confession_id)
        async with db_lock:
            db.execute("UPDATE confessions SET status = 'delivery_failed' WHERE id = ?", (confession_id,))
            db.commit()
        await query.edit_message_text(
            "Sorry, we couldn't send this for review. Please try again later.",
        )
        await query.message.reply_text(WELCOME_TEXT, reply_markup=main_reply_keyboard())
        return
    user_flows.pop(user_id, None)
    await query.edit_message_text(
        f"\u2705 Confession #{confession_number} submitted successfully. It is now waiting for moderator review."
    )
    await query.message.reply_text(WELCOME_TEXT, reply_markup=main_reply_keyboard())


async def handle_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    data = query.data or ""
    user_id = query.from_user.id

    if data.startswith("comments:add:"):
        confession_id = data.split(":", 2)[2]
        confession = db.execute(
            "SELECT number FROM confessions WHERE id = ? AND status = 'approved'", (confession_id,)
        ).fetchone()
        if not confession:
            await answer_callback(query, "This confession is no longer available.", show_alert=True)
            return
        user_flows.pop(user_id, None)
        sent = await query.message.reply_text(
            f"Add an anonymous comment to Confession #{confession['number']} (up to 1,000 characters).\n"
            "Send /cancel to stop."
        )
        user_flows[user_id] = {
            "type": "comment", "confession_id": confession_id,
            "chat_id": sent.chat_id, "message_id": sent.message_id,
        }
        await answer_callback(query)
        return
    if data.startswith("comments:browse:"):
        _, _, confession_id, page_text = data.split(":", 3)
        text, keyboard = await comments_page(confession_id, int(page_text))
        await answer_callback(query)
        await query.edit_message_text(text, reply_markup=keyboard)
        return
    if data.startswith("comments:menu:"):
        confession_id = data.split(":", 2)[2]
        text, keyboard = await comments_menu(confession_id)
        await answer_callback(query)
        await query.edit_message_text(text, reply_markup=keyboard)
        return

    if data.startswith("approve:") or data.startswith("reject:"):
        if user_id not in ADMIN_USER_IDS:
            await answer_callback(query, "You are not authorized to review submissions.", show_alert=True)
            return
        action, confession_id = data.split(":", 1)
        async with db_lock:
            row = db.execute(
                "SELECT body, status, number FROM confessions WHERE id = ?", (confession_id,)
            ).fetchone()
            if row is None or row["status"] != "pending":
                await answer_callback(query, "This submission has already been handled.", show_alert=True)
                return
            db.execute("UPDATE confessions SET status = ? WHERE id = ?",
                       ("approved" if action == "approve" else "rejected", confession_id))
            db.commit()
        if action == "approve":
            cats = db.execute("SELECT categories FROM confessions WHERE id = ?", (confession_id,)).fetchone()
            categories = json.loads(cats["categories"] or "[]")
            try:
                tags = category_hashtags(categories)
                suffix = f"\n\n{tags}" if tags else ""
                bot_username = (await context.bot.get_me()).username
                posted_message = await context.bot.send_message(
                    chat_id=PUBLIC_CHANNEL_ID,
                    text=f"Campus confession #{row['number']}\n\n{row['body']}{suffix}",
                )
                comments_button = InlineKeyboardMarkup([[
                    InlineKeyboardButton(
                        "💬 View/Add Comments",
                        url=f"https://t.me/{bot_username}?start=comments_{confession_id}",
                        style="danger",
                    )
                ]])
                try:
                    await context.bot.edit_message_reply_markup(
                        chat_id=PUBLIC_CHANNEL_ID,
                        message_id=posted_message.message_id,
                        reply_markup=comments_button,
                    )
                except Exception:
                    # The post is already live; don't restore it to pending and
                    # risk posting a duplicate if only the button edit failed.
                    log.exception("Could not attach comments button to confession %s", confession_id)
            except Exception:
                log.exception("Could not publish confession %s", confession_id)
                async with db_lock:
                    db.execute("UPDATE confessions SET status = 'pending' WHERE id = ?", (confession_id,))
                    db.commit()
                await answer_callback(query, "Couldn't post it. Check the bot's channel permissions and try again.", show_alert=True)
                return
            await answer_callback(query, "Posted.")
            await query.edit_message_reply_markup(reply_markup=None)
            await query.message.reply_text(f"Confession #{row['number']} approved and posted.")
        else:
            await answer_callback(query, "Rejected.")
            await query.edit_message_reply_markup(reply_markup=None)
            await query.message.reply_text(f"Confession #{row['number']} rejected.")
        return

    await answer_callback(query)
    if data == "menu:home":
        user_flows.pop(user_id, None)
        await query.edit_message_text("Main menu is ready.")
        await query.message.reply_text(WELCOME_TEXT, reply_markup=main_reply_keyboard())
    elif data == "menu:confess":
        await query.edit_message_reply_markup(reply_markup=None)
        sent = await query.message.reply_text(CONFESSION_PROMPT, reply_markup=cancel_reply_keyboard())
        flow = {
            "type": "confession", "step": "text", "categories": [],
            "chat_id": sent.chat_id, "message_id": sent.message_id,
        }
        user_flows[user_id] = flow
    elif data == "menu:profile":
        user_flows.pop(user_id, None)
        await edit_profile(query, user_id)
    elif data == "menu:help":
        user_flows.pop(user_id, None)
        await query.edit_message_text(help_text(), reply_markup=help_keyboard())
    elif data == "confess:cancel":
        user_flows.pop(user_id, None)
        await query.edit_message_text("Confession cancelled.")
        await query.message.reply_text(WELCOME_TEXT, reply_markup=main_reply_keyboard())
    elif data == "confess:edit":
        draft = user_flows.get(user_id)
        if not draft or draft.get("type") != "confession" or draft.get("step") != "preview":
            await query.edit_message_text("Draft expired.")
            await query.message.reply_text(WELCOME_TEXT, reply_markup=main_reply_keyboard())
            return
        draft["step"] = "text"
        try:
            await query.message.delete()
        except Exception as error:
            log.info("Could not remove the previous confession preview (%s)", type(error).__name__)
        prompt = await context.bot.send_message(
            chat_id=query.message.chat_id,
            text=CONFESSION_PROMPT,
            reply_markup=cancel_reply_keyboard(),
        )
        draft["chat_id"] = prompt.chat_id
        draft["message_id"] = prompt.message_id
    elif data == "confess:categories":
        draft = user_flows.get(user_id)
        if not draft or draft.get("type") != "confession":
            await query.edit_message_text("Draft expired.")
            await query.message.reply_text(WELCOME_TEXT, reply_markup=main_reply_keyboard())
            return
        draft["step"] = "categories"
        await query.edit_message_text(category_selection_text(draft),
                                      reply_markup=categories_keyboard(draft["categories"]))
    elif data == "confess:submit":
        draft = user_flows.get(user_id)
        if (
            not draft
            or draft.get("type") != "confession"
            or draft.get("step") != "preview"
            or not draft.get("body")
        ):
            await query.edit_message_text("Draft expired.")
            await query.message.reply_text(WELCOME_TEXT, reply_markup=main_reply_keyboard())
            return
        draft["step"] = "categories"
        await query.edit_message_text(
            category_selection_text(draft),
            reply_markup=categories_keyboard(draft["categories"]),
        )
    elif data.startswith("category:"):
        draft = user_flows.get(user_id)
        if not draft or draft.get("type") != "confession" or draft.get("step") != "categories":
            await query.edit_message_text("Draft expired.")
            await query.message.reply_text(WELCOME_TEXT, reply_markup=main_reply_keyboard())
            return
        choice = data.split(":", 1)[1]
        if choice == "done":
            if not draft["categories"]:
                await answer_callback(query, "Please select at least one category.", show_alert=True)
                return
            await submit_for_review(query, context, user_id, draft)
            return
        if choice == "clear":
            draft["categories"].clear()
            await query.edit_message_text(
                category_selection_text(draft),
                reply_markup=categories_keyboard(draft["categories"]),
            )
            return
        category = CATEGORIES[int(choice)]
        if category in draft["categories"]:
            draft["categories"].remove(category)
        elif len(draft["categories"]) < 3:
            draft["categories"].append(category)
        else:
            await query.message.reply_text("Choose up to three categories.")
            return
        await query.edit_message_text(
            category_selection_text(draft),
            reply_markup=categories_keyboard(draft["categories"]),
        )
    elif data == "profile:history":
        async with db_lock:
            rows = db.execute(
                "SELECT number, status, categories FROM confessions WHERE user_id = ? ORDER BY rowid DESC LIMIT 10",
                (user_id,),
            ).fetchall()
        lines = ["Your latest submissions:"]
        if rows:
            for row in rows:
                cats = ", ".join(json.loads(row["categories"] or "[]")) or "Uncategorized"
                lines.append(f"Confession #{row['number']} - {row['status'].replace('_', ' ')} ({cats})")
        else:
            lines.append("No submissions yet. Start with /confess.")
        await query.edit_message_text(
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("\u2b05\ufe0f Back to Profile", callback_data="profile:home")],
            ]),
        )
    elif data == "profile:edit":
        user_flows.pop(user_id, None)
        await query.edit_message_text(
            await profile_customize_text(user_id),
            reply_markup=profile_customize_keyboard(),
        )
    elif data == "profile:customize":
        user_flows.pop(user_id, None)
        await query.edit_message_text(
            await profile_customize_text(user_id),
            reply_markup=profile_customize_keyboard(),
        )
    elif data == "profile:emoji":
        keyboard = [[InlineKeyboardButton(emoji, callback_data=f"profile:emoji:{index}")
                     for index, emoji in enumerate(PROFILE_EMOJIS[index:index + 4], start=index)]
                    for index in range(0, len(PROFILE_EMOJIS), 4)]
        keyboard.append([InlineKeyboardButton("\u2b05\ufe0f Back to Edit Profile", callback_data="profile:customize")])
        await query.edit_message_text(
            "\U0001f4cc Choose a profile emoji:", reply_markup=InlineKeyboardMarkup(keyboard)
        )
    elif data.startswith("profile:emoji:"):
        emoji = PROFILE_EMOJIS[int(data.rsplit(":", 1)[1])]
        async with db_lock:
            ensure_profile(user_id)
            db.execute("UPDATE profiles SET emoji = ? WHERE user_id = ?", (emoji, user_id))
            db.commit()
        await query.edit_message_text(
            await profile_customize_text(user_id),
            reply_markup=profile_customize_keyboard(),
        )
    elif data.startswith("profile:set:"):
        field = data.rsplit(":", 1)[1]
        if field not in {"nickname", "bio", "gender", "campus", "year"}:
            return
        return_screen = "details" if field in {"gender", "campus", "year"} else "customize"
        flow = {
            "type": "profile", "field": field,
            "return_screen": return_screen,
            "chat_id": query.message.chat_id, "message_id": query.message.message_id,
        }
        user_flows[user_id] = flow
        await query.edit_message_text(
            f"Send your new {field}. Use /cancel to stop.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "\u2b05\ufe0f Back to Edit Profile" if return_screen == "customize" else "\u2b05\ufe0f Back to Details",
                    callback_data="profile:customize" if return_screen == "customize" else "profile:visibility",
                )],
            ]),
        )
    elif data == "profile:visibility":
        user_flows.pop(user_id, None)
        text, p = await profile_details_text(user_id)
        await query.edit_message_text(text, reply_markup=profile_details_keyboard(p))
    elif data.startswith("profile:toggle:"):
        field = data.rsplit(":", 1)[1]
        if field not in {"gender", "campus", "year"}:
            return
        column = f"show_{field}"
        async with db_lock:
            p = ensure_profile(user_id)
            db.execute(f"UPDATE profiles SET {column} = ? WHERE user_id = ?", (0 if p[column] else 1, user_id))
            db.commit()
            p = ensure_profile(user_id)
        text, p = await profile_details_text(user_id)
        await query.edit_message_text(text, reply_markup=profile_details_keyboard(p))
    elif data == "profile:home":
        user_flows.pop(user_id, None)
        await edit_profile(query, user_id)
    elif data == "page:rules":
        await query.edit_message_text(RULES_TEXT, reply_markup=rules_keyboard())
    elif data == "page:contact":
        user_flows.pop(user_id, None)
        await query.edit_message_text("Starting a contact request.")
        await begin_contact(query.message, user_id)
    elif data == "page:help":
        await query.edit_message_text(help_text(), reply_markup=help_keyboard())


async def register_commands() -> None:
    await bot_app.bot.set_my_commands([
        BotCommand("start", "Welcome and quick start"),
        BotCommand("confess", "Submit an anonymous confession"),
        BotCommand("profile", "View and edit your profile"),
        BotCommand("myconfessions", "Check your submission history"),
        BotCommand("help", "Show commands and help"),
        BotCommand("rules", "Read community rules"),
        BotCommand("privacy", "Read privacy information"),
        BotCommand("contact", "Contact the bot administrators"),
        BotCommand("cancel", "Cancel the current action"),
    ])


async def log_application_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    error = context.error
    if isinstance(error, BadRequest):
        log.warning("Telegram rejected a request: %s", error)
    elif isinstance(error, NetworkError):
        log.warning("Telegram network request failed (%s)", type(error).__name__)
    else:
        log.error("Unhandled bot update error (%s)", type(error).__name__ if error else "unknown")


bot_app.add_handler(CommandHandler("start", start))
bot_app.add_handler(CommandHandler("confess", confess))
bot_app.add_handler(CommandHandler("submit", confess))  # Backwards-compatible alias.
bot_app.add_handler(CommandHandler("profile", profile))
bot_app.add_handler(CommandHandler("myconfessions", my_confessions))
bot_app.add_handler(CommandHandler("help", help_command))
bot_app.add_handler(CommandHandler("rules", rules))
bot_app.add_handler(CommandHandler("privacy", privacy))
bot_app.add_handler(CommandHandler("contact", contact))
bot_app.add_handler(CommandHandler("cancel", cancel))
bot_app.add_handler(CallbackQueryHandler(handle_buttons))
bot_app.add_handler(MessageHandler(filters.Regex(r"^\u270f\ufe0f Confess$"), confess))
bot_app.add_handler(MessageHandler(filters.Regex(r"^\U0001f464 Profile$"), profile))
bot_app.add_handler(MessageHandler(filters.Regex(r"^\u2754 Help$"), help_command))
bot_app.add_handler(MessageHandler(filters.Regex(r"^\u274c Cancel$"), cancel))
bot_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, receive_text))
bot_app.add_handler(
    MessageHandler(filters.REPLY & filters.TEXT, handle_admin_contact_reply),
    group=1,
)
bot_app.add_error_handler(log_application_error)


@asynccontextmanager
async def lifespan(_: FastAPI):
    await bot_app.initialize()
    await bot_app.start()
    await register_commands()
    render_url = os.getenv("RENDER_EXTERNAL_URL")
    polling = False
    if render_url:
        await bot_app.bot.set_webhook(
            url=f"{render_url.rstrip('/')}/telegram/{WEBHOOK_SECRET}",
            secret_token=WEBHOOK_SECRET,
        )
        log.info("Telegram webhook configured")
    else:
        # Local development has no public HTTPS endpoint, so receive updates by polling.
        await bot_app.bot.delete_webhook(drop_pending_updates=True)
        if bot_app.updater is None:
            raise RuntimeError("Telegram polling is unavailable")
        await bot_app.updater.start_polling()
        polling = True
        log.info("Local polling enabled")
    yield
    if polling and bot_app.updater is not None:
        await bot_app.updater.stop()
    await bot_app.stop()
    await bot_app.shutdown()
    db.close()


api = FastAPI(title="Campus Confession Bot", lifespan=lifespan)


@api.get("/")
async def health():
    return {"status": "ok"}


@api.post("/telegram/{path_secret}")
async def telegram_webhook(
    path_secret: str,
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
):
    if not secrets.compare_digest(path_secret, WEBHOOK_SECRET):
        raise HTTPException(status_code=404)
    if not x_telegram_bot_api_secret_token or not secrets.compare_digest(
        x_telegram_bot_api_secret_token, WEBHOOK_SECRET
    ):
        raise HTTPException(status_code=403, detail="Invalid webhook secret")
    try:
        payload = await request.json()
        update = Update.de_json(payload, bot_app.bot)
        await bot_app.process_update(update)
    except Exception:
        log.exception("Failed to process Telegram update")
        raise HTTPException(status_code=400, detail="Invalid update")
    return {"ok": True}
