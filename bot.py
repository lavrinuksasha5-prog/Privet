import asyncio
import os
import json
import re
from pathlib import Path
from datetime import datetime
from aiogram import Bot, Dispatcher, F
from aiogram.types import (
    Message, ChatJoinRequest, ChatMemberUpdated, 
    InlineKeyboardMarkup, InlineKeyboardButton, 
    MenuButtonWebApp, MenuButtonCommands, WebAppInfo,
    InputMediaPhoto, InputMediaVideo
)
from aiogram.filters import Command, ChatMemberUpdatedFilter, JOIN_TRANSITION
from aiohttp import web

# --- НАСТРОЙКИ ---
TOKEN = os.getenv("WELCOME_BOT_TOKEN")  # Токен бота-приветствователя
PORT = int(os.getenv("PORT", 8080))
SOURCE_CHANNEL_ID = -1004306238403  # ID канала, откуда берем заявки
INVITE_LINK = "https://t.me/+x3Ng-8RSvzkyOTM6" # Ссылка на канал для FOMO

# ТВОЙ ID (только ты видишь кнопку настроек)
ADMIN_ID = 8720671692

bot = Bot(token=TOKEN)
dp = Dispatcher()

data_dir = Path("/app/data")
data_dir.mkdir(parents=True, exist_ok=True)
WELCOME_FILE = data_dir / "welcome.json"
PENDING_FILE = data_dir / "pending.json"

# --- ФАЙЛЫ ---
def load_json(file):
    if file.exists():
        with open(file, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def save_json(file, data):
    with open(file, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

# --- ОТПРАВКА СООБЩЕНИЙ ---
async def send_msg(chat_id, msg_data, name, username):
    text = msg_data.get("text", "").replace("{name}", name).replace("{username}", f"@{username}" if username else "")
    media_str = msg_data.get("media_url", "").strip()
    
    # Собираем кнопки
    kb = None
    buttons = msg_data.get("buttons", [])
    if buttons:
        inline_buttons = []
        for btn in buttons:
            if btn.get("text") and btn.get("url"):
                inline_buttons.append([InlineKeyboardButton(text=btn["text"], url=btn["url"])])
        if inline_buttons:
            kb = InlineKeyboardMarkup(inline_keyboard=inline_buttons)

    if not media_str:
        try:
            await bot.send_message(chat_id, text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
        except Exception as e:
            print(f"Ошибка отправки текста {chat_id}: {e}")
        return

    # Поддержка нескольких медиа (через запятую)
    media_items = [m.strip() for m in media_str.split(',') if m.strip()]

    # Если один элемент - отправляем как обычно
    if len(media_items) == 1:
        item = media_items[0]
        try:
            # Если это ссылка на пост в ТГ (пересылка)
            if item.startswith("https://t.me/") and not item.endswith(('.jpg', '.png', '.mp4', '.jpeg')):
                parts = item.split('/')
                msg_id = int(parts[-1])
                chat_from = "/".join(parts[:-1]).replace("https://t.me/c/", "-100").replace("https://t.me/", "@")
                await bot.copy_message(
                    chat_id=chat_id, from_chat_id=chat_from, message_id=msg_id, 
                    caption=text, reply_markup=kb, parse_mode="HTML"
                )
                return
            # Если обычная картинка
            await bot.send_photo(chat_id=chat_id, photo=item, caption=text, reply_markup=kb, parse_mode="HTML")
            return
        except Exception as e:
            print(f"Ошибка отправки одного медиа: {e}. Пробуем как альбом.")

    # --- ЛОГИКА АЛЬБОМА (Если несколько элементов) ---
    media_group = []
    video_item = None

    for item in media_items:
        if item.startswith("https://t.me/"):
            try:
                parts = item.split('/')
                msg_id = int(parts[-1])
                chat_from = "/".join(parts[:-1]).replace("https://t.me/c/", "-100").replace("https://t.me/", "@")
                await bot.copy_message(chat_id, chat_from, msg_id)
            except Exception as e:
                print(f"Ошибка копирования поста из альбома: {e}")
            continue

        if item.endswith(('.mp4', '.mov')) or 'video' in item:
            video_item = item
        else:
            media_group.append(InputMediaPhoto(media=item))

    if video_item:
        try:
            await bot.send_video(chat_id=chat_id, video=video_item, caption=text, reply_markup=kb, parse_mode="HTML")
        except Exception as e:
            print(f"Ошибка отправки видео: {e}")
    
    if media_group:
        if len(media_group) == 1:
            await bot.send_photo(chat_id=chat_id, photo=media_group[0].media, reply_markup=kb if not video_item else None, parse_mode="HTML")
        else:
            if not video_item and text:
                media_group[0].caption = text
                media_group[0].parse_mode = "HTML"
            try:
                await bot.send_media_group(chat_id=chat_id, media=media_group)
                if video_item and kb:
                    await bot.send_message(chat_id, "👇", reply_markup=kb)
            except Exception as e:
                print(f"Ошибка отправки альбома: {e}")

# --- ЛОГИКА ПРИВЕТСТВИЙ ---
@dp.chat_join_request()
async def handle_join_request(update: ChatJoinRequest):
    if update.chat.id != SOURCE_CHANNEL_ID: 
        return
    
    settings = load_json(WELCOME_FILE)
    if not settings.get("enabled", False): 
        return

    user = update.from_user
    name = user.first_name
    username = user.username if user.username else ""
    
    # 1. Отправляем цепочку приветствий
    asyncio.create_task(run_chain(user.id, name, username, settings.get("messages", [])))

    # 2. Запускаем "повторку" (FOMO)
    fomo = settings.get("fomo", {})
    if fomo.get("enabled") and fomo.get("delay", 0) > 0:
        pending = load_json(PENDING_FILE)
        pending[str(user.id)] = {
            "name": name, 
            "username": username,
            "time": datetime.now().timestamp()
        }
        save_json(PENDING_FILE, pending)
        asyncio.create_task(run_fomo(user.id, name, username, fomo["delay"] * 60, fomo.get("text", "")))

@dp.chat_member(ChatMemberUpdatedFilter(JOIN_TRANSITION))
async def handle_user_join(update: ChatMemberUpdated):
    if update.chat.id != SOURCE_CHANNEL_ID: 
        return
    # Если человек зашел - удаляем его из "ожидающих", чтобы повторка не пришла
    user_id = str(update.new_chat_member.user.id)
    pending = load_json(PENDING_FILE)
    if user_id in pending:
        del pending[user_id]
        save_json(PENDING_FILE, pending)

async def run_chain(user_id, name, username, messages):
    for msg in messages:
        if not msg.get("enabled", True): 
            continue
        delay = msg.get("delay", 0)
        if delay > 0: 
            await asyncio.sleep(delay)
        await send_msg(user_id, msg, name, username)

async def run_fomo(user_id, name, username, delay, text):
    await asyncio.sleep(delay)
    pending = load_json(PENDING_FILE)
    if str(user_id) in pending:
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔥 Занять место", url=INVITE_LINK)]])
        try:
            await bot.send_message(
                user_id, text.replace("{name}", name), reply_markup=kb, 
                parse_mode="HTML", disable_web_page_preview=True
            )
        except Exception as e:
            print(f"Ошибка FOMO: {e}")
        del pending[str(user_id)]
        save_json(PENDING_FILE, pending)

# --- КОМАНДА /start ---
@dp.message(Command("start"))
async def cmd_start(message: Message):
    if message.from_user.id == ADMIN_ID:
        web_app = WebAppInfo(url="https://lavrinuksasha5-prog.github.io/Privet/")
        menu_btn = MenuButtonWebApp(text="⚙️ Настройки", web_app=web_app)
        await bot.set_chat_menu_button(chat_id=ADMIN_ID, menu_button=menu_btn)
        await message.answer("Привет, Админ! Кнопка управления внизу 👇")
    else:
        await message.answer("Привет! Твоя заявка скоро будет рассмотрена.")

# --- API ДЛЯ АДМИНКИ ---
async def handle_get_welcome(request):
    return web.json_response(load_json(WELCOME_FILE), headers={"Access-Control-Allow-Origin": "*"})

async def handle_save_welcome(request):
    if request.method == 'OPTIONS': 
        return web.Response(headers={"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "POST, OPTIONS", "Access-Control-Allow-Headers": "Content-Type"})
    try:
        data = await request.json()
        save_json(WELCOME_FILE, data)
        return web.json_response({"status": "ok"}, headers={"Access-Control-Allow-Origin": "*"})
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500, headers={"Access-Control-Allow-Origin": "*"})

async def handle_test_welcome(request):
    if request.method == 'OPTIONS': 
        return web.Response(headers={"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "POST, OPTIONS", "Access-Control-Allow-Headers": "Content-Type"})
    try:
        data = await request.json()
        user_id = data.get("user_id")
        msg_data = data.get("message")
        if int(user_id) != ADMIN_ID: 
            return web.json_response({"status": "error"}, status=403, headers={"Access-Control-Allow-Origin": "*"})
        await send_msg(user_id, msg_data, "Тест", "test")
        return web.json_response({"status": "ok"}, headers={"Access-Control-Allow-Origin": "*"})
    except Exception as e:
        return web.json_response({"status": "error", "message": str(e)}, status=500, headers={"Access-Control-Allow-Origin": "*"})

async def main():
    app = web.Application()
    app.router.add_get('/api/welcome', handle_get_welcome)
    app.router.add_post('/api/welcome', handle_save_welcome)
    app.router.add_options('/api/welcome', handle_save_welcome)
    app.router.add_post('/api/test', handle_test_welcome)
    app.router.add_options('/api/test', handle_test_welcome)
    
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', PORT)
    await site.start()
    
    await bot.delete_webhook(drop_pending_updates=True)
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
