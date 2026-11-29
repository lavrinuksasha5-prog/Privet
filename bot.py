import asyncio
import json
import os
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, ChatMemberUpdatedFilter, JOIN_TRANSITION
from aiogram.types import (
    Message,
    ChatJoinRequest,
    ChatMemberUpdated,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    MenuButtonWebApp,
    MenuButtonCommands,
    WebAppInfo,
    InputMediaPhoto,
    InputMediaVideo,
)
from aiohttp import web

# --- НАСТРОЙКИ ---
TOKEN = os.getenv("WELCOME_BOT_TOKEN")
PORT = int(os.getenv("PORT", 8080))
SOURCE_CHANNEL_ID = -1004306238403
INVITE_LINK = "https://t.me/+x3Ng-8RSvzkyOTM6"
ADMIN_ID = 8720671692

if not TOKEN:
    raise RuntimeError("Не задана переменная окружения WELCOME_BOT_TOKEN")

bot = Bot(token=TOKEN)
dp = Dispatcher()

data_dir = Path("/app/data")
data_dir.mkdir(parents=True, exist_ok=True)
WELCOME_FILE = data_dir / "welcome.json"
PENDING_FILE = data_dir / "pending.json"

# Буфер для сборки альбомов от админа в личке
admin_albums_buffer: dict[str, list[Message]] = defaultdict(list)
admin_albums_tasks: dict[str, asyncio.Task] = {}


def load_json(file: Path):
    if file.exists():
        with open(file, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_json(file: Path, data):
    with open(file, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def extract_file_id_and_type(msg: Message) -> tuple[str | None, str | None]:
    if msg.video:
        return msg.video.file_id, "video"
    if msg.photo:
        return msg.photo[-1].file_id, "photo"
    if msg.animation:
        return msg.animation.file_id, "animation"
    return None, None


async def flush_admin_album(media_group_id: str, chat_id: int):
    await asyncio.sleep(1.0)
    messages = admin_albums_buffer.pop(media_group_id, [])
    admin_albums_tasks.pop(media_group_id, None)

    if not messages:
        return

    messages.sort(key=lambda m: m.message_id)

    caption = ""
    for m in messages:
        if m.caption:
            caption = m.caption
            break

    items_info = []
    file_ids = []

    for idx, msg in enumerate(messages, start=1):
        fid, mtype = extract_file_id_and_type(msg)
        if fid:
            file_ids.append(fid)
            items_info.append(f"#{idx} ({mtype}): <code>{fid}</code>")

    if not file_ids:
        await bot.send_message(chat_id, "❌ В альбоме не найдено поддерживаемых фото/видео.")
        return

    joined_ids = ", ".join(file_ids)
    length_note = (
        f"\n⚠️ Текст {len(caption)} симв. (>1024) — при отправке альбом уйдёт целым паком, а текст придёт следом отдельным сообщением."
        if len(caption) > 1024
        else ""
    )

    reply = (
        f"✅ <b>Альбом собран ({len(file_ids)} шт.)!</b>\n\n"
        f"<b>Вставь в поле медиа (через запятую):</b>\n"
        f"<code>{joined_ids}</code>\n\n"
        f"<b>Позиции:</b>\n" + "\n".join(items_info) + length_note
    )

    await bot.send_message(chat_id, reply, parse_mode="HTML")

    if caption:
        await bot.send_message(
            chat_id,
            f"<b>Текст из альбома (скопируй в поле текста):</b>\n\n<code>{caption}</code>",
            parse_mode="HTML",
        )


# --- ПОЛУЧЕНИЕ ID ОТ АДМИНА (ОДИНОЧНЫЕ МЕДИА И АЛЬБОМЫ) ---
@dp.message(F.video | F.photo | F.animation)
async def handle_admin_media(message: Message):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    if message.media_group_id:
        mg_id = message.media_group_id
        admin_albums_buffer[mg_id].append(message)
        if mg_id in admin_albums_tasks and not admin_albums_tasks[mg_id].done():
            admin_albums_tasks[mg_id].cancel()
        admin_albums_tasks[mg_id] = asyncio.create_task(
            flush_admin_album(mg_id, message.chat.id)
        )
        return

    file_id, mtype = extract_file_id_and_type(message)
    labels = {"video": "Видео", "photo": "Фото", "animation": "Гифка"}
    media_label = labels.get(mtype or "", "Медиа")

    if file_id:
        extra = ""
        if mtype == "animation":
            extra = "\n⚠️ Гифки не добавляются в альбомы <code>send_media_group</code> (только фото/видео)."
        await message.reply(
            f"✅ <b>{media_label} получено!</b>\n\n"
            f"Скопируй этот код:\n\n"
            f"<code>{file_id}</code>{extra}",
            parse_mode="HTML",
        )


# --- ОТПРАВКА СООБЩЕНИЙ ---
async def send_msg(chat_id, msg_data, name, username):
    text = (
        (msg_data.get("text") or "")
        .replace("{name}", name or "")
        .replace("{username}", f"@{username}" if username else "")
    )
    media_str = (msg_data.get("media_url") or "").strip()

    kb = None
    buttons = msg_data.get("buttons") or []
    if buttons:
        inline_buttons = [
            [InlineKeyboardButton(text=btn["text"], url=btn["url"])]
            for btn in buttons
            if btn.get("text") and btn.get("url")
        ]
        if inline_buttons:
            kb = InlineKeyboardMarkup(inline_keyboard=inline_buttons)

    # Только текст / кнопки без медиа
    if not media_str:
        if text:
            await bot.send_message(
                chat_id,
                text,
                reply_markup=kb,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        elif kb:
            await bot.send_message(chat_id, "👇", reply_markup=kb)
        return

    media_items = [m.strip() for m in media_str.split(",") if m.strip()]
    print(f"ПОЛУЧЕНЫ МЕДИА: {media_items}")

    resolved_items: list[tuple[str, str]] = []  # (file_id, "photo" | "video")

    # 1. Логика для file_id
    if media_items and media_items[0].startswith(("BAAC", "AgAC")):
        print("ОПРЕДЕЛЕНО КАК FILE_ID.")
        for item in media_items:
            mtype = "photo" if item.startswith("AgAC") else "video"
            resolved_items.append((item, mtype))

    # 2. Логика для ссылок https://t.me/...
    elif media_items and all(item.startswith("https://t.me/") for item in media_items):
        print("ОПРЕДЕЛЕНО КАК ССЫЛКИ.")
        for item in media_items:
            try:
                clean_url = item.split("?")[0].rstrip("/")
                parts = clean_url.split("/")
                msg_id = int(parts[-1])

                if "/c/" in clean_url:
                    c_idx = parts.index("c")
                    from_chat_id = int(f"-100{parts[c_idx + 1]}")
                else:
                    from_chat_id = f"@{parts[3]}"

                temp_msg = await bot.copy_message(
                    chat_id=ADMIN_ID,
                    from_chat_id=from_chat_id,
                    message_id=msg_id,
                )

                if temp_msg.video:
                    resolved_items.append((temp_msg.video.file_id, "video"))
                elif temp_msg.photo:
                    resolved_items.append((temp_msg.photo[-1].file_id, "photo"))

                try:
                    await bot.delete_message(chat_id=ADMIN_ID, message_id=temp_msg.message_id)
                except Exception:
                    pass

                await asyncio.sleep(0.25)
            except Exception as e:
                print(f"Ошибка извлечения {item}: {e}")

    if not resolved_items:
        if text:
            await bot.send_message(
                chat_id,
                text,
                reply_markup=kb,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        return

    resolved_items = resolved_items[:10]
    caption_fits = bool(text) and len(text) <= 1024

    # Одиночное медиа
    if len(resolved_items) == 1:
        media_ref, mtype = resolved_items[0]
        try:
            if mtype == "photo":
                await bot.send_photo(
                    chat_id=chat_id,
                    photo=media_ref,
                    caption=text if caption_fits else None,
                    reply_markup=kb if caption_fits else None,
                    parse_mode="HTML" if caption_fits else None,
                )
            else:
                await bot.send_video(
                    chat_id=chat_id,
                    video=media_ref,
                    caption=text if caption_fits else None,
                    reply_markup=kb if caption_fits else None,
                    parse_mode="HTML" if caption_fits else None,
                )

            if not caption_fits and (text or kb):
                await bot.send_message(
                    chat_id=chat_id,
                    text=text or "👇",
                    reply_markup=kb,
                    parse_mode="HTML" if text else None,
                    disable_web_page_preview=True,
                )
        except Exception as e:
            print(f"ОШИБКА ОТПРАВКИ ОДИНОЧНОГО МЕДИА: {e}")
        return

    # Альбом (от 2 до 10 элементов)
    media_group = []
    for idx, (media_ref, mtype) in enumerate(resolved_items):
        item_caption = text if (idx == 0 and caption_fits) else None
        item_parse_mode = "HTML" if item_caption else None
        if mtype == "photo":
            media_group.append(
                InputMediaPhoto(media=media_ref, caption=item_caption, parse_mode=item_parse_mode)
            )
        else:
            media_group.append(
                InputMediaVideo(media=media_ref, caption=item_caption, parse_mode=item_parse_mode)
            )

    try:
        await bot.send_media_group(chat_id=chat_id, media=media_group)
        print("АЛЬБОМ УСПЕШНО ОТПРАВЛЕН!")

        if not caption_fits and text:
            await bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=kb,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        elif kb:
            await bot.send_message(chat_id=chat_id, text="👇", reply_markup=kb)
    except Exception as e:
        print(f"ОШИБКА АЛЬБОМА: {e}")


# --- ЛОГИКА ПРИВЕТСТВИЙ ---
@dp.chat_join_request()
async def handle_join_request(update: ChatJoinRequest):
    if update.chat.id != SOURCE_CHANNEL_ID:
        return
    settings = load_json(WELCOME_FILE)
    if not settings.get("enabled", False):
        return

    user = update.from_user
    name = user.first_name or ""
    username = user.username or ""

    asyncio.create_task(run_chain(user.id, name, username, settings.get("messages", [])))

    fomo = settings.get("fomo", {})
    if fomo.get("enabled") and fomo.get("delay", 0) > 0:
        pending = load_json(PENDING_FILE)
        pending[str(user.id)] = {
            "name": name,
            "username": username,
            "time": datetime.now().timestamp(),
        }
        save_json(PENDING_FILE, pending)
        asyncio.create_task(
            run_fomo(user.id, name, username, float(fomo["delay"]) * 60, fomo.get("text", ""))
        )


@dp.chat_member(ChatMemberUpdatedFilter(JOIN_TRANSITION))
async def handle_user_join(update: ChatMemberUpdated):
    if update.chat.id != SOURCE_CHANNEL_ID:
        return
    user_id = str(update.new_chat_member.user.id)
    pending = load_json(PENDING_FILE)
    if user_id in pending:
        del pending[user_id]
        save_json(PENDING_FILE, pending)


async def run_chain(user_id, name, username, messages):
    for msg in messages:
        if not msg.get("enabled", True):
            continue
        delay = float(msg.get("delay", 0) or 0)
        if delay > 0:
            await asyncio.sleep(delay)
        await send_msg(user_id, msg, name, username)


async def run_fomo(user_id, name, username, delay, text):
    await asyncio.sleep(delay)
    pending = load_json(PENDING_FILE)
    if str(user_id) in pending:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🔥 Занять место", url=INVITE_LINK)]]
        )
        try:
            await bot.send_message(
                user_id,
                (text or "").replace("{name}", name),
                reply_markup=kb,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception as e:
            print(f"Ошибка FOMO: {e}")
        del pending[str(user_id)]
        save_json(PENDING_FILE, pending)


@dp.message(Command("start"))
async def cmd_start(message: Message):
    if message.from_user and message.from_user.id == ADMIN_ID:
        web_app = WebAppInfo(url="https://lavrinuksasha5-prog.github.io/Privet/")
        menu_btn = MenuButtonWebApp(text="⚙️ Настройки", web_app=web_app)
        await bot.set_chat_menu_button(chat_id=ADMIN_ID, menu_button=menu_btn)
        await message.answer(
            "Привет, Админ! Кнопка управления внизу 👇\n"
            "Также можешь кинуть сюда альбом с текстом — я соберу ID и текст."
        )
    else:
        await message.answer("Привет! Твоя заявка скоро будет рассмотрена.")


async def handle_get_welcome(request):
    return web.json_response(load_json(WELCOME_FILE), headers={"Access-Control-Allow-Origin": "*"})


async def handle_save_welcome(request):
    if request.method == "OPTIONS":
        return web.Response(
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type",
            }
        )
    try:
        data = await request.json()
        save_json(WELCOME_FILE, data)
        return web.json_response({"status": "ok"}, headers={"Access-Control-Allow-Origin": "*"})
    except Exception as e:
        return web.json_response(
            {"status": "error", "message": str(e)},
            status=500,
            headers={"Access-Control-Allow-Origin": "*"},
        )


async def handle_test_welcome(request):
    if request.method == "OPTIONS":
        return web.Response(
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type",
            }
        )
    try:
        data = await request.json()
        user_id = data.get("user_id")
        msg_data = data.get("message")
        if int(user_id) != ADMIN_ID:
            return web.json_response(
                {"status": "error"},
                status=403,
                headers={"Access-Control-Allow-Origin": "*"},
            )
        await send_msg(user_id, msg_data, "Тест", "test")
        return web.json_response({"status": "ok"}, headers={"Access-Control-Allow-Origin": "*"})
    except Exception as e:
        return web.json_response(
            {"status": "error", "message": str(e)},
            status=500,
            headers={"Access-Control-Allow-Origin": "*"},
        )


async def main():
    app = web.Application()
    app.router.add_get("/api/welcome", handle_get_welcome)
    app.router.add_post("/api/welcome", handle_save_welcome)
    app.router.add_options("/api/welcome", handle_save_welcome)
    app.router.add_post("/api/test", handle_test_welcome)
    app.router.add_options("/api/test", handle_test_welcome)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    await bot.delete_webhook(drop_pending_updates=True)
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
