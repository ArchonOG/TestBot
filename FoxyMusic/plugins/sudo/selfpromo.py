# ─────「 𝐆ɪʏᴜ 」─────
# Self Promotion System
# ────────────────────────

import asyncio
import logging
from datetime import datetime, timedelta

from pyrogram import filters
from pyrogram.errors import FloodWait
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from FoxyMusic import app
from FoxyMusic.misc import SUDOERS
from FoxyMusic.core.mongo import mongodb
from FoxyMusic.utils.database import get_served_chats

LOGGER = logging.getLogger(__name__)

# Customize Giyu's promotion here.
PROMO_TEXT = (
    "<b>🎧 Giyu Music</b>\n\n"
    "Enjoy your favorite songs with smooth playback and great music "
    "on Telegram.\n\n"
    "Add Giyu Music to your group and enjoy the music. ♡"
)
PROMO_IMAGE_URL = "https://graph.org/file/8dc4e776513e0a62cbb8e-2f3d01289d5e74912f.jpg"  # Optional public image URL; empty means text-only.
PROMO_BUTTON_TEXT = "⊙ 𝐀ᴅᴅ 𝐌ᴇ 𝐈ɴ 𝐘ᴏᴜʀ 𝐆ʀᴏᴜᴘ ⊙"
PROMO_INTERVAL_HOURS = 24
PROMO_DELETE_AFTER_HOURS = 48

settings_db = mongodb.giyu_selfpromo_settings
messages_db = mongodb.giyu_selfpromo_messages
promo_lock = asyncio.Lock()


async def _promo_keyboard():
    try:
        me = await app.get_me()
        if not me.username:
            return None
        return InlineKeyboardMarkup([[InlineKeyboardButton(
            PROMO_BUTTON_TEXT,
            url=f"https://t.me/{me.username}?startgroup=true",
        )]])
    except Exception:
        LOGGER.exception("Could not build self-promo button")
        return None


async def _send_promo(chat_id: int, delete_at: datetime):
    keyboard = await _promo_keyboard()
    if PROMO_IMAGE_URL.strip():
        sent = await app.send_photo(
            chat_id, photo=PROMO_IMAGE_URL, caption=PROMO_TEXT,
            reply_markup=keyboard,
        )
    else:
        sent = await app.send_message(
            chat_id, text=PROMO_TEXT, reply_markup=keyboard,
            disable_web_page_preview=True,
        )
    await messages_db.update_one(
        {"chat_id": chat_id, "message_id": sent.id},
        {"$set": {"chat_id": chat_id, "message_id": sent.id,
                  "delete_at": delete_at}},
        upsert=True,
    )


async def _cleanup_expired():
    now = datetime.utcnow()
    async for item in messages_db.find({"delete_at": {"$lte": now}}):
        try:
            await app.delete_messages(item["chat_id"], item["message_id"])
        except Exception:
            pass
        finally:
            await messages_db.delete_one({
                "chat_id": item["chat_id"], "message_id": item["message_id"]
            })


async def _run_promo(trigger: str):
    if promo_lock.locked():
        return {"busy": True, "total": 0, "success": 0, "failed": 0}

    async with promo_lock:
        now = datetime.utcnow()
        delete_at = now + timedelta(hours=PROMO_DELETE_AFTER_HOURS)
        # Only groups where Giyu is already installed are targeted.
        chats = await get_served_chats()
        chat_ids = list(dict.fromkeys(
            item["chat_id"] for item in chats if item.get("chat_id")
        ))
        success = failed = 0

        for chat_id in chat_ids:
            try:
                await _send_promo(chat_id, delete_at)
                success += 1
                await asyncio.sleep(0.25)
            except FloodWait as exc:
                await asyncio.sleep(exc.value)
                try:
                    await _send_promo(chat_id, delete_at)
                    success += 1
                except Exception as err:
                    failed += 1
                    LOGGER.warning("Self-promo retry failed in %s: %s", chat_id, err)
            except Exception as err:
                failed += 1
                LOGGER.debug("Self-promo failed in %s: %s", chat_id, err)

        await settings_db.update_one(
            {"_id": "global"},
            {"$set": {"last_run": now, "last_trigger": trigger}},
            upsert=True,
        )
        try:
            import config
            logger_id = getattr(config, "LOGGER_ID", 0)
            if logger_id:
                await app.send_message(
                    logger_id,
                    "<b>[GIYU SELF PROMO]</b>\n\n"
                    f"<b>Trigger:</b> {trigger}\n"
                    f"<b>Groups:</b> {len(chat_ids)}\n"
                    f"<b>Sent:</b> {success}\n<b>Failed:</b> {failed}",
                )
        except Exception:
            LOGGER.debug("Could not send self-promo report", exc_info=True)

        return {"busy": False, "total": len(chat_ids),
                "success": success, "failed": failed}


async def _scheduler():
    while True:
        try:
            await _cleanup_expired()
            settings = await settings_db.find_one({"_id": "global"}) or {}
            if settings.get("enabled", False):
                last_run = settings.get("last_run")
                now = datetime.utcnow()
                if last_run is None or (now - last_run).total_seconds() >= PROMO_INTERVAL_HOURS * 3600:
                    await _run_promo("automatic")
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("Giyu self-promo scheduler error")
        await asyncio.sleep(60)


# Plugins load after app.start(), while the bot event loop is running.
_scheduler_task = asyncio.create_task(_scheduler())


@app.on_message(filters.command("selfpromo") & filters.private & SUDOERS)
async def selfpromo_command(_, message: Message):
    args = message.text.split(maxsplit=1)
    action = args[1].strip().lower() if len(args) > 1 else "status"

    if action in ("on", "enable"):
        await settings_db.update_one(
            {"_id": "global"}, {"$set": {"enabled": True}}, upsert=True
        )
        return await message.reply_text(
            "✅ <b>Giyu Self Promo enabled.</b>\n"
            "Promotion will run every 24 hours in groups where Giyu is installed."
        )

    if action in ("off", "disable"):
        await settings_db.update_one(
            {"_id": "global"}, {"$set": {"enabled": False}}, upsert=True
        )
        return await message.reply_text("✅ <b>Giyu Self Promo disabled.</b>")

    if action in ("run", "now"):
        status = await message.reply_text("📢 <b>Starting Giyu self promotion...</b>")
        result = await _run_promo("manual")
        if result["busy"]:
            return await status.edit_text("⚠️ Another self-promo run is already active.")
        return await status.edit_text(
            "✅ <b>Self Promo completed.</b>\n\n"
            f"<b>Groups:</b> {result['total']}\n"
            f"<b>Sent:</b> {result['success']}\n"
            f"<b>Failed:</b> {result['failed']}\n\n"
            "Promotion messages are scheduled for deletion after 48 hours."
        )

    settings = await settings_db.find_one({"_id": "global"}) or {}
    enabled = "ON" if settings.get("enabled", False) else "OFF"
    last_run = settings.get("last_run")
    last_text = last_run.strftime("%Y-%m-%d %H:%M UTC") if last_run else "Never"
    await message.reply_text(
        "<b>Giyu Self Promo</b>\n\n"
        f"<b>Automatic:</b> {enabled}\n"
        "<b>Interval:</b> 24 hours\n<b>Delete after:</b> 48 hours\n"
        f"<b>Last run:</b> {last_text}\n\n"
        "<code>/selfpromo on</code> — Enable automatic promo\n"
        "<code>/selfpromo off</code> — Disable automatic promo\n"
        "<code>/selfpromo run</code> — Send promo now"
    )
