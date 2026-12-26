# ─────「 𝐅ᴏxʏ 」─────
#    Official Project Source
# ────────────────────────

from pyrogram import filters
from pyrogram.enums import ButtonStyle
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

import random
from FoxyMusic import app, YouTube
from FoxyMusic.core.call import Alone
from FoxyMusic.utils.database import (autoplay_off, autoplay_on,
                                       is_autoplay_on, get_lang)
from FoxyMusic.utils.decorators import language, AdminRightsCheck
from config import BANNED_USERS
from strings import get_string


@app.on_message(filters.command(["autoplay"]) & filters.group & ~BANNED_USERS)
@language
async def autoplay_command(client, message: Message, _):
    if len(message.command) < 2:
        playmode = await is_autoplay_on(message.chat.id)
        # ── Autoplay confirmation menu ────────────────────────────────────────
        # The toggle button dynamically shows "ENABLE" (when autoplay is off)
        # or "DISABLE" (when autoplay is on). Per the project-wide button
        # color spec, both the ENABLE and DISABLE confirmation buttons are
        # Blue (PRIMARY), and the CLOSE button is Red (DANGER).
        # Only `style=` is set here — the button text and callback_data
        # remain 100% identical to the previous behaviour.
        buttons = [
            [
                InlineKeyboardButton(
                    text="⌯ єɴʌʙʟє ⌯" if not playmode else "⌯ ᴅɪsʌʙʟє ⌯",
                    callback_data=f"AUTOPLAYCHANGE",
                    style=ButtonStyle.PRIMARY,
                ),
            ],
            [
                InlineKeyboardButton(
                    text="⌯ ᴄʟᴏsє ⌯",
                    callback_data="close",
                    style=ButtonStyle.DANGER,
                ),
            ],
        ]
        return await message.reply_text(
            _["autoplay_1"],
            reply_markup=InlineKeyboardMarkup(buttons),
        )
    state = message.text.split(None, 1)[1].strip().lower()
    if state == "on":
        await autoplay_on(message.chat.id)
        await message.reply_text("» ʌᴜᴛᴏᴘʟʌʏ єɴʌʙʟєᴅ sᴜᴄᴄєssғᴜʟʟʏ.")
    elif state == "off":
        await autoplay_off(message.chat.id)
        await message.reply_text("» ʌᴜᴛᴏᴘʟʌʏ ᴅɪsʌʙʟєᴅ sᴜᴄᴄєssғᴜʟʟʏ.")
    else:
        await message.reply_text("» ɪɴᴠʌʟɪᴅ ʌʀɢᴜϻєɴᴛ. ᴜsє ᴏɴ/ᴏғғ.")

@app.on_message(filters.command(["askip"]) & filters.group & ~BANNED_USERS)
@AdminRightsCheck
async def askip_command(client, message: Message, _, chat_id):
    from FoxyMusic.misc import db
    from FoxyMusic.utils.stream.stream import stream

    if not await is_autoplay_on(chat_id):
        return await message.reply_text("» ɴᴏᴛ ᴏɴ ʌᴜᴛᴏ ᴘʟʌʏ ᴘʟєʌsє ᴏɴ ʌᴜᴛᴏ ᴘʟʌʏ ʌɴᴅ ᴛʀʏ ʌɢʌɪɴ.")

    check = db.get(chat_id)
    if not check:
        return

    old_mystic = check[0].get("mystic")
    if old_mystic:
        try:
            await old_mystic.delete()
        except:
            pass

    popped = check.pop(0)
    try:
        vidid = popped.get("vidid")
        if not vidid:
            return await message.reply_text("» ᴛʜɪs ᴛʀᴀᴄᴋ ᴄᴀɴɴᴏᴛ ʙᴇ sᴋɪᴘᴘᴇᴅ ᴡɪᴛʜ ᴀᴜᴛᴏᴘʟᴀʏ.")

        related = await YouTube.get_autoplay(vidid, retries=3, limit=10)
        if not related:
            return await message.reply_text("» ɴᴏ ᴀᴜᴛᴏᴘʟᴀʏ ʀᴇᴄᴏᴍᴍᴇɴᴅᴀᴛɪᴏɴs ғᴏᴜɴᴅ.")

        candidates = list(related)
        random.shuffle(candidates)
        details = None
        for candidate in candidates:
            video_id = (
                candidate.get("vidid")
                or candidate.get("video_id")
                or candidate.get("id")
            )
            if not video_id:
                continue
            try:
                details, track_id = await YouTube.track(video_id, True)
                if details and details.get("title"):
                    break
            except Exception:
                details = None
        if not details:
            return await message.reply_text("» ᴜɴᴀʙʟᴇ ᴛᴏ ғᴇᴛᴄʜ ᴀ ɴᴇxᴛ sᴏɴɢ.")

        await stream(
            _,
            old_mystic,
            popped["user_id"],
            details,
            chat_id,
            popped["by"],
            popped["chat_id"],
            video=True if popped["streamtype"] == "video" else False,
            streamtype="youtube",
            forceplay=True,
        )
    except Exception as e:
        await message.reply_text(f"» ᴀᴜᴛᴏᴘʟᴀʏ sᴋɪᴘ ғᴀɪʟᴇᴅ: {type(e).__name__}")
