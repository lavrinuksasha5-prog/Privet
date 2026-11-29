import asyncio
import html
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    ChatJoinRequest,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
)


def env_str(name: str, default: str = "") -> str:
    val = os.getenv(name)
    return val.strip() if val is not None and val.strip() else default


def env_int(name: str, default: int) -> int:
    val = os.getenv(name)
    if val is None or not val.strip():
        return default
    try:
        return int(val.strip())
    except ValueError:
        return default


BOT_TOKEN = env_str("BOT_TOKEN")
ADMIN_ID = env_int("ADMIN_ID", 8720671692)
SOURCE_CHANNEL_ID = env_int("SOURCE_CHANNEL_ID", -1004306238403)
INVITE_LINK = env_str("INVITE_LINK", "https://t.me/+x3Ng-8RSvzkyOTM6")
PORT = env_int("PORT", 8080)

DATA_DIR = Path(env_str("DATA_DIR", "/app/data"))
if not DATA_DIR.parent.exists() and str(DATA_DIR).startswith("/app"):
    DATA_DIR = Path("./data")
DATA_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_FILE = DATA_DIR / "config.json"

MAX_ATTEMPTS = 5
RETRY_DELAY_SEC = 1.5


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def default_config() -> dict:
    steps = []
    for i in range(1, 13):
        steps.append(
            {
                "id": i,
                "enabled": True,
                "delay": 0.0 if i == 1 else 10.0,
                "type": "text",
                "text": f"Сообщение #{i} для {{name}} (@{{username}})",
                "media_id": "",
                "media_type": "",
                "album": [],
                "button_text": "Открыть" if i == 1 else "",
                "button_url": INVITE_LINK if i == 1 else "",
                "disable_web_page_preview": True,
            }
        )
    return {
        "source_channel_id": SOURCE_CHANNEL_ID,
        "invite_link": INVITE_LINK,
        "auto_approve": True,
        "messages": steps,
    }


def normalize_config(raw: dict) -> dict:
    base = default_config()
    if not isinstance(raw, dict):
        return base

    cfg = {
        "source_channel_id": env_int(
            "SOURCE_CHANNEL_ID",
            raw.get("source_channel_id", base["source_channel_id"]),
        ),
        "invite_link": env_str(
            "INVITE_LINK",
            raw.get("invite_link", base["invite_link"]),
        )
        or base["invite_link"],
        "auto_approve": bool(raw.get("auto_approve", True)),
        "messages": [],
    }

    raw_msgs = raw.get("messages")
    if not isinstance(raw_msgs, list) or not raw_msgs:
        return cfg

    for idx, item in enumerate(raw_msgs):
        step_id = idx + 1
        d = item if isinstance(item, dict) else {}
        try:
            delay = max(0.0, float(d.get("delay", 0) or 0))
        except (ValueError, TypeError):
            delay = 0.0

        album_clean = []
        raw_album = d.get("album")
        if isinstance(raw_album, list):
            for m in raw_album:
                if isinstance(m, dict) and m.get("file_id"):
                    album_clean.append(
                        {
                            "type": m.get("type", "photo"),
                            "file_id": m["file_id"],
                        }
                    )

        cfg["messages"].append(
            {
                "id": step_id,
                "enabled": bool(d.get("enabled", True)),
                "delay": delay,
                "type": d.get("type", "text"),
                "text": str(d.get("text", "")),
                "media_id": str(d.get("media_id", "")),
                "media_type": str(d.get("media_type", "")),
                "album": album_clean,
                "button_text": str(d.get("button_text", "")),
                "button_url": str(d.get("button_url", "")),
                "disable_web_page_preview": bool(
                    d.get("disable_web_page_preview", True)
                ),
            }
        )

    return cfg


def load_config() -> dict:
    if not CONFIG_FILE.exists():
        cfg = default_config()
        save_config(cfg)
        return cfg
    try:
        with CONFIG_FILE.open("r", encoding="utf-8") as f:
            data = json.load(f)
        return normalize_config(data)
    except Exception as e:
        log(f"Ошибка чтения {CONFIG_FILE}: {e}, используется конфиг по умолчанию")
        return default_config()


def save_config(cfg: dict) -> None:
    tmp_file = CONFIG_FILE.with_suffix(".tmp")
    with tmp_file.open("w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    tmp_file.replace(CONFIG_FILE)


CONFIG = load_config()


class EditStates(StatesGroup):
    waiting_text = State()
    waiting_delay = State()
    waiting_media = State()
    waiting_button = State()
    waiting_channel = State()
    waiting_invite_link = State()


def format_placeholders(text: str, name: str, username: str) -> str:
    uname = username.lstrip("@") if username else ""
    mention = f"@{uname}" if uname else (name or "друг")
    result = text or ""
    result = result.replace("{name}", name or "друг")
    result = result.replace("{first_name}", name or "друг")
    result = result.replace("{username}", uname)
    result = result.replace("{mention}", mention)
    return result


def build_markup(msg: dict, name: str, username: str) -> InlineKeyboardMarkup | None:
    btn_text = format_placeholders(msg.get("button_text", ""), name, username).strip()
    btn_url = format_placeholders(msg.get("button_url", ""), name, username).strip()
    if not btn_text or not btn_url:
        return None
    if btn_url.startswith("t.me/"):
        btn_url = "https://" + btn_url
    if not (btn_url.startswith("https://") or btn_url.startswith("http://")):
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=btn_text, url=btn_url)]]
    )


def clean_html_if_needed(text: str) -> str:
    # Убираем случайные незакрытые/невалидные теги, если пользователь ввёл сырой текст с < или >
    return re.sub(r"<(?![a-zA-Z/!])", "&lt;", text)


async def send_single_attempt(
    bot: Bot, chat_id: int, msg: dict, name: str, username: str
) -> None:
    msg_type = msg.get("type", "text")
    raw_text = format_placeholders(msg.get("text", ""), name, username)
    caption_or_text = clean_html_if_needed(raw_text) if raw_text else None
    markup = build_markup(msg, name, username)
    disable_preview = bool(msg.get("disable_web_page_preview", True))

    if msg_type == "album":
        album = msg.get("album") or []
        if not album:
            if caption_or_text:
                await bot.send_message(
                    chat_id=chat_id,
                    text=caption_or_text,
                    reply_markup=markup,
                    disable_web_page_preview=disable_preview,
                )
            return
        media_group = []
        for idx, item in enumerate(album[:10]):
            fid = item["file_id"]
            mtype = item.get("type", "photo")
            cap = caption_or_text if idx == 0 and caption_or_text else None
            if mtype == "video":
                media_group.append(InputMediaVideo(media=fid, caption=cap))
            else:
                media_group.append(InputMediaPhoto(media=fid, caption=cap))
        await bot.send_media_group(chat_id=chat_id, media=media_group)
        if markup:
            await bot.send_message(
                chat_id=chat_id,
                text=caption_or_text or "⬇️",
                reply_markup=markup,
                disable_web_page_preview=disable_preview,
            )
        return

    media_id = (msg.get("media_id") or "").strip()
    media_type = (msg.get("media_type") or msg_type).strip()

    if msg_type == "media" and media_id:
        if media_type == "photo":
            await bot.send_photo(
                chat_id=chat_id,
                photo=media_id,
                caption=caption_or_text,
                reply_markup=markup,
            )
            return
        if media_type == "video":
            await bot.send_video(
                chat_id=chat_id,
                video=media_id,
                caption=caption_or_text,
                reply_markup=markup,
            )
            return
        if media_type == "video_note":
            await bot.send_video_note(
                chat_id=chat_id,
                video_note=media_id,
                reply_markup=markup,
            )
            if caption_or_text:
                await bot.send_message(
                    chat_id=chat_id,
                    text=caption_or_text,
                    reply_markup=markup,
                    disable_web_page_preview=disable_preview,
                )
            return
        if media_type == "voice":
            await bot.send_voice(
                chat_id=chat_id,
                voice=media_id,
                caption=caption_or_text,
                reply_markup=markup,
            )
            return
        if media_type == "animation":
            await bot.send_animation(
                chat_id=chat_id,
                animation=media_id,
                caption=caption_or_text,
                reply_markup=markup,
            )
            return
        if media_type == "document":
            await bot.send_document(
                chat_id=chat_id,
                document=media_id,
                caption=caption_or_text,
                reply_markup=markup,
            )
            return

    await bot.send_message(
        chat_id=chat_id,
        text=caption_or_text or " ",
        reply_markup=markup,
        disable_web_page_preview=disable_preview,
    )


async def send_with_retries(
    bot: Bot, user_id: int, step_num: int, total: int, msg: dict, name: str, username: str
) -> bool:
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            log(
                f"user={user_id} шаг #{step_num}/{total}: отправка "
                f"(попытка {attempt}/{MAX_ATTEMPTS})"
            )
            await send_single_attempt(bot, user_id, msg, name, username)
            log(f"user={user_id} шаг #{step_num}/{total}: отправлено")
            return True
        except TelegramForbiddenError:
            log(
                f"user={user_id} шаг #{step_num}/{total}: "
                f"личка закрыта / заблокирован — пропускаем шаг и идём дальше"
            )
            return False
        except TelegramRetryAfter as e:
            wait_sec = max(float(e.retry_after), RETRY_DELAY_SEC)
            log(
                f"user={user_id} шаг #{step_num}/{total}: flood wait {wait_sec} сек "
                f"(попытка {attempt}/{MAX_ATTEMPTS})"
            )
            if attempt < MAX_ATTEMPTS:
                await asyncio.sleep(wait_sec)
        except TelegramBadRequest as e:
            log(
                f"user={user_id} шаг #{step_num}/{total}: TelegramBadRequest "
                f"(попытка {attempt}/{MAX_ATTEMPTS}): {e}"
            )
            if attempt < MAX_ATTEMPTS:
                await asyncio.sleep(RETRY_DELAY_SEC)
        except Exception as e:
            log(
                f"ОШИБКА user={user_id} шаг #{step_num}/{total} "
                f"(попытка {attempt}/{MAX_ATTEMPTS}): {type(e).__name__}: {e}"
            )
            if attempt < MAX_ATTEMPTS:
                await asyncio.sleep(RETRY_DELAY_SEC)

    log(
        f"user={user_id} шаг #{step_num}/{total}: не удалось отправить после "
        f"{MAX_ATTEMPTS} попыток, идём к следующему шагу"
    )
    return False


async def run_chain(
    bot: Bot, user_id: int, name: str, username: str, messages: list[dict]
) -> None:
    total = len(messages)
    sent_count = 0

    for idx, msg in enumerate(messages):
        step_num = idx + 1
        if not isinstance(msg, dict) or not msg.get("enabled", True):
            log(f"user={user_id} шаг #{step_num}/{total}: пропущен (выключен)")
            continue

        try:
            delay = max(0.0, float(msg.get("delay", 0) or 0))
        except (ValueError, TypeError):
            delay = 0.0

        if delay > 0:
            log(f"user={user_id} шаг #{step_num}/{total}: ждём {delay} сек")
            await asyncio.sleep(delay)

        ok = await send_with_retries(bot, user_id, step_num, total, msg, name, username)
        if ok:
            sent_count += 1

    log(
        f"user={user_id}: цепочка завершена "
        f"(доставлено шагов: {sent_count}/{total})"
    )


def is_admin(user_id: int | None) -> bool:
    return user_id is not None and user_id == ADMIN_ID


def main_menu_keyboard() -> InlineKeyboardMarkup:
    auto_label = "Автоприём: ВКЛ ✅" if CONFIG.get("auto_approve") else "Автоприём: ВЫКЛ ❌"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📋 Шаги цепочки", callback_data="menu:steps")],
            [
                InlineKeyboardButton(text=auto_label, callback_data="toggle:auto_approve"),
                InlineKeyboardButton(text="⚙️ Настройки", callback_data="menu:settings"),
            ],
            [InlineKeyboardButton(text="🧪 Тест цепочки на мне", callback_data="test:chain")],
        ]
    )


def steps_keyboard() -> InlineKeyboardMarkup:
    rows = []
    msgs = CONFIG.get("messages", [])
    for idx, m in enumerate(msgs):
        status = "✅" if m.get("enabled", True) else "⏸"
        delay = m.get("delay", 0)
        mtype = m.get("type", "text")
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{status} #{idx + 1} | {delay}с | {mtype}",
                    callback_data=f"step:open:{idx}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="menu:main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def step_detail_keyboard(idx: int) -> InlineKeyboardMarkup:
    msg = CONFIG["messages"][idx]
    en_label = "Выключить ⏸" if msg.get("enabled", True) else "Включить ✅"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=en_label, callback_data=f"step:toggle:{idx}"),
                InlineKeyboardButton(text="⏱ Задержка", callback_data=f"step:delay:{idx}"),
            ],
            [
                InlineKeyboardButton(text="✏️ Текст", callback_data=f"step:text:{idx}"),
                InlineKeyboardButton(text="🖼 Медиа", callback_data=f"step:media:{idx}"),
            ],
            [
                InlineKeyboardButton(text="🔗 Кнопка", callback_data=f"step:btn:{idx}"),
                InlineKeyboardButton(text="👁 Превью", callback_data=f"step:preview:{idx}"),
            ],
            [InlineKeyboardButton(text="⬅️ К списку шагов", callback_data="menu:steps")],
        ]
    )


def settings_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📢 Канал-источник", callback_data="set:channel")],
            [InlineKeyboardButton(text="🔗 Ссылка-приглашение", callback_data="set:invite")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu:main")],
        ]
    )


def format_step_info(idx: int) -> str:
    msg = CONFIG["messages"][idx]
    status = "Включён ✅" if msg.get("enabled", True) else "Выключен ⏸"
    preview_txt = (msg.get("text") or "").strip()
    if len(preview_txt) > 120:
        preview_txt = preview_txt[:120] + "..."
    album_len = len(msg.get("album") or [])
    media_info = (
        f"альбом ({album_len} шт.)"
        if msg.get("type") == "album"
        else (msg.get("media_type") or "нет")
    )
    btn_info = (
        f"{msg.get('button_text')} -> {msg.get('button_url')}"
        if msg.get("button_text") and msg.get("button_url")
        else "нет"
    )
    return (
        f"<b>Шаг #{idx + 1}/{len(CONFIG['messages'])}</b>\n"
        f"Статус: {status}\n"
        f"Задержка после предыдущего: <b>{msg.get('delay', 0)} сек</b>\n"
        f"Тип: <code>{msg.get('type', 'text')}</code> | Медиа: <code>{media_info}</code>\n"
        f"Кнопка: <code>{html.escape(btn_info)}</code>\n"
        f"Текст: {html.escape(preview_txt) if preview_txt else '<i>пусто</i>'}"
    )


def register_handlers(dp: Dispatcher) -> None:
    @dp.message(CommandStart())
    async def cmd_start(message: Message) -> None:
        if message.from_user and is_admin(message.from_user.id):
            await message.answer(
                "Админ-панель готова к работе.",
                reply_markup=main_menu_keyboard(),
            )
            return
        if message.from_user:
            name = message.from_user.first_name or ""
            username = message.from_user.username or ""
            log(f"user={message.from_user.id} нажал /start — запускаем цепочку")
            asyncio.create_task(
                run_chain(
                    message.bot,
                    message.from_user.id,
                    name,
                    username,
                    list(CONFIG.get("messages", [])),
                )
            )

    @dp.message(Command("menu"))
    async def cmd_menu(message: Message) -> None:
        if not message.from_user or not is_admin(message.from_user.id):
            return
        await message.answer("Управление цепочкой:", reply_markup=main_menu_keyboard())

    @dp.chat_join_request()
    async def on_join_request(event: ChatJoinRequest) -> None:
        src_id = CONFIG.get("source_channel_id")
        if src_id and event.chat.id != src_id:
            return
        user = event.from_user
        name = user.first_name or ""
        username = user.username or ""
        log(
            f"Новая заявка от user={user.id} (@{username or 'без_username'}) "
            f"в канале {event.chat.id}, шагов в цепочке: {len(CONFIG.get('messages', []))}"
        )
        if CONFIG.get("auto_approve", True):
            try:
                await event.approve()
            except Exception as e:
                log(f"Не удалось одобрить заявку user={user.id}: {e}")

        asyncio.create_task(
            run_chain(
                event.bot,
                user.id,
                name,
                username,
                list(CONFIG.get("messages", [])),
            )
        )

    @dp.callback_query(F.data == "menu:main")
    async def cb_main(call: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(call.from_user.id):
            await call.answer("Нет доступа", show_alert=True)
            return
        await state.clear()
        await call.message.edit_text(
            "Управление цепочкой:", reply_markup=main_menu_keyboard()
        )
        await call.answer()

    @dp.callback_query(F.data == "menu:steps")
    async def cb_steps(call: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(call.from_user.id):
            await call.answer("Нет доступа", show_alert=True)
            return
        await state.clear()
        await call.message.edit_text("Выберите шаг:", reply_markup=steps_keyboard())
        await call.answer()

    @dp.callback_query(F.data == "menu:settings")
    async def cb_settings(call: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(call.from_user.id):
            await call.answer("Нет доступа", show_alert=True)
            return
        await state.clear()
        txt = (
            f"<b>Настройки</b>\n"
            f"Канал-источник: <code>{CONFIG.get('source_channel_id')}</code>\n"
            f"Ссылка-приглашение: <code>{html.escape(CONFIG.get('invite_link', ''))}</code>\n"
            f"Автоприём заявок: <b>{'ВКЛ' if CONFIG.get('auto_approve') else 'ВЫКЛ'}</b>"
        )
        await call.message.edit_text(txt, reply_markup=settings_keyboard())
        await call.answer()

    @dp.callback_query(F.data == "toggle:auto_approve")
    async def cb_toggle_auto(call: CallbackQuery) -> None:
        if not is_admin(call.from_user.id):
            await call.answer("Нет доступа", show_alert=True)
            return
        CONFIG["auto_approve"] = not CONFIG.get("auto_approve", True)
        save_config(CONFIG)
        await call.message.edit_text(
            "Управление цепочкой:", reply_markup=main_menu_keyboard()
        )
        await call.answer("Сохранено")

    @dp.callback_query(F.data == "test:chain")
    async def cb_test_chain(call: CallbackQuery) -> None:
        if not is_admin(call.from_user.id):
            await call.answer("Нет доступа", show_alert=True)
            return
        u = call.from_user
        log(f"Запуск тестовой цепочки для админа user={u.id}")
        asyncio.create_task(
            run_chain(
                call.bot,
                u.id,
                u.first_name or "Админ",
                u.username or "",
                list(CONFIG.get("messages", [])),
            )
        )
        await call.answer("Тестовая цепочка запущена, смотри логи", show_alert=False)

    @dp.callback_query(F.data.startswith("step:open:"))
    async def cb_step_open(call: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(call.from_user.id):
            await call.answer("Нет доступа", show_alert=True)
            return
        await state.clear()
        idx = int(call.data.split(":")[2])
        await call.message.edit_text(
            format_step_info(idx), reply_markup=step_detail_keyboard(idx)
        )
        await call.answer()

    @dp.callback_query(F.data.startswith("step:toggle:"))
    async def cb_step_toggle(call: CallbackQuery) -> None:
        if not is_admin(call.from_user.id):
            await call.answer("Нет доступа", show_alert=True)
            return
        idx = int(call.data.split(":")[2])
        msg = CONFIG["messages"][idx]
        msg["enabled"] = not msg.get("enabled", True)
        save_config(CONFIG)
        await call.message.edit_text(
            format_step_info(idx), reply_markup=step_detail_keyboard(idx)
        )
        await call.answer("Статус обновлён")

    @dp.callback_query(F.data.startswith("step:delay:"))
    async def cb_step_delay(call: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(call.from_user.id):
            await call.answer("Нет доступа", show_alert=True)
            return
        idx = int(call.data.split(":")[2])
        await state.set_state(EditStates.waiting_delay)
        await state.update_data(step_idx=idx)
        await call.message.answer(
            f"Введите задержку в секундах для шага #{idx + 1} (например, <code>0</code>, <code>15</code> или <code>45.5</code>):"
        )
        await call.answer()

    @dp.message(EditStates.waiting_delay)
    async def process_delay(message: Message, state: FSMContext) -> None:
        if not message.from_user or not is_admin(message.from_user.id):
            return
        raw = (message.text or "").strip().replace(",", ".")
        try:
            val = max(0.0, float(raw))
        except ValueError:
            await message.answer("Нужно ввести число, например <code>15</code> или <code>0</code>.")
            return
        data = await state.get_data()
        idx = data["step_idx"]
        CONFIG["messages"][idx]["delay"] = val
        save_config(CONFIG)
        await state.clear()
        await message.answer(
            f"Задержка шага #{idx + 1} установлена: <b>{val} сек</b>.",
            reply_markup=step_detail_keyboard(idx),
        )

    @dp.callback_query(F.data.startswith("step:text:"))
    async def cb_step_text(call: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(call.from_user.id):
            await call.answer("Нет доступа", show_alert=True)
            return
        idx = int(call.data.split(":")[2])
        await state.set_state(EditStates.waiting_text)
        await state.update_data(step_idx=idx)
        await call.message.answer(
            f"Отправьте новый текст для шага #{idx + 1}.\n"
            f"Доступны переменные: <code>{{name}}</code>, <code>{{username}}</code>, <code>{{mention}}</code>.\n"
            f"Чтобы очистить текст, отправьте <code>-</code>."
        )
        await call.answer()

    @dp.message(EditStates.waiting_text)
    async def process_text(message: Message, state: FSMContext) -> None:
        if not message.from_user or not is_admin(message.from_user.id):
            return
        data = await state.get_data()
        idx = data["step_idx"]
        txt = message.html_text if message.html_text is not None else (message.text or "")
        if (message.text or "").strip() == "-":
            txt = ""
        CONFIG["messages"][idx]["text"] = txt
        if CONFIG["messages"][idx].get("type") not in ("media", "album"):
            CONFIG["messages"][idx]["type"] = "text"
        save_config(CONFIG)
        await state.clear()
        await message.answer(
            f"Текст шага #{idx + 1} сохранён.",
            reply_markup=step_detail_keyboard(idx),
        )

    @dp.callback_query(F.data.startswith("step:media:"))
    async def cb_step_media(call: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(call.from_user.id):
            await call.answer("Нет доступа", show_alert=True)
            return
        idx = int(call.data.split(":")[2])
        await state.set_state(EditStates.waiting_media)
        await state.update_data(step_idx=idx)
        await call.message.answer(
            f"Отправьте фото, видео, кружок, голосовое или документ для шага #{idx + 1}.\n"
            f"Чтобы убрать медиа и оставить только текст, отправьте <code>-</code>."
        )
        await call.answer()

    @dp.message(EditStates.waiting_media)
    async def process_media(message: Message, state: FSMContext) -> None:
        if not message.from_user or not is_admin(message.from_user.id):
            return
        data = await state.get_data()
        idx = data["step_idx"]
        msg = CONFIG["messages"][idx]

        if (message.text or "").strip() == "-":
            msg["media_id"] = ""
            msg["media_type"] = ""
            msg["album"] = []
            msg["type"] = "text"
            save_config(CONFIG)
            await state.clear()
            await message.answer(
                f"Медиа удалено, шаг #{idx + 1} переведён в текст.",
                reply_markup=step_detail_keyboard(idx),
            )
            return

        file_id = ""
        mtype = ""
        if message.photo:
            file_id = message.photo[-1].file_id
            mtype = "photo"
        elif message.video:
            file_id = message.video.file_id
            mtype = "video"
        elif message.video_note:
            file_id = message.video_note.file_id
            mtype = "video_note"
        elif message.voice:
            file_id = message.voice.file_id
            mtype = "voice"
        elif message.animation:
            file_id = message.animation.file_id
            mtype = "animation"
        elif message.document:
            file_id = message.document.file_id
            mtype = "document"

        if not file_id:
            await message.answer(
                "Не удалось распознать медиа. Отправьте фото/видео/кружок/файл или <code>-</code>."
            )
            return

        msg["type"] = "media"
        msg["media_type"] = mtype
        msg["media_id"] = file_id
        msg["album"] = []
        if message.html_text:
            msg["text"] = message.html_text
        save_config(CONFIG)
        await state.clear()
        await message.answer(
            f"Медиа ({mtype}) сохранено для шага #{idx + 1}.",
            reply_markup=step_detail_keyboard(idx),
        )

    @dp.callback_query(F.data.startswith("step:btn:"))
    async def cb_step_btn(call: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(call.from_user.id):
            await call.answer("Нет доступа", show_alert=True)
            return
        idx = int(call.data.split(":")[2])
        await state.set_state(EditStates.waiting_button)
        await state.update_data(step_idx=idx)
        await call.message.answer(
            f"Введите текст и ссылку кнопки через знак <code>|</code> для шага #{idx + 1}:\n"
            f"<code>Получить доступ | https://t.me/example</code>\n"
            f"Чтобы удалить кнопку, отправьте <code>-</code>."
        )
        await call.answer()

    @dp.message(EditStates.waiting_button)
    async def process_button(message: Message, state: FSMContext) -> None:
        if not message.from_user or not is_admin(message.from_user.id):
            return
        data = await state.get_data()
        idx = data["step_idx"]
        raw = (message.text or "").strip()
        msg = CONFIG["messages"][idx]

        if raw == "-":
            msg["button_text"] = ""
            msg["button_url"] = ""
            save_config(CONFIG)
            await state.clear()
            await message.answer(
                f"Кнопка шага #{idx + 1} удалена.",
                reply_markup=step_detail_keyboard(idx),
            )
            return

        if "|" not in raw:
            await message.answer(
                "Формат: <code>Текст кнопки | https://...</code> или <code>-</code>."
            )
            return

        b_text, b_url = [part.strip() for part in raw.split("|", 1)]
        if not b_text or not b_url:
            await message.answer("Нужны и текст кнопки, и ссылка.")
            return

        msg["button_text"] = b_text
        msg["button_url"] = b_url
        save_config(CONFIG)
        await state.clear()
        await message.answer(
            f"Кнопка для шага #{idx + 1} сохранена.",
            reply_markup=step_detail_keyboard(idx),
        )

    @dp.callback_query(F.data.startswith("step:preview:"))
    async def cb_step_preview(call: CallbackQuery) -> None:
        if not is_admin(call.from_user.id):
            await call.answer("Нет доступа", show_alert=True)
            return
        idx = int(call.data.split(":")[2])
        msg = CONFIG["messages"][idx]
        u = call.from_user
        ok = await send_with_retries(
            call.bot, u.id, idx + 1, len(CONFIG["messages"]), msg, u.first_name or "Админ", u.username or ""
        )
        await call.answer("Превью отправлено" if ok else "Ошибка отправки", show_alert=not ok)

    @dp.callback_query(F.data == "set:channel")
    async def cb_set_channel(call: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(call.from_user.id):
            await call.answer("Нет доступа", show_alert=True)
            return
        await state.set_state(EditStates.waiting_channel)
        await call.message.answer(
            "Введите числовой ID канала-источника (например, <code>-1004306238403</code>) или <code>0</code> для любого канала:"
        )
        await call.answer()

    @dp.message(EditStates.waiting_channel)
    async def process_channel(message: Message, state: FSMContext) -> None:
        if not message.from_user or not is_admin(message.from_user.id):
            return
        try:
            cid = int((message.text or "").strip())
        except ValueError:
            await message.answer("Введите целое число, например <code>-1004306238403</code>.")
            return
        CONFIG["source_channel_id"] = cid
        save_config(CONFIG)
        await state.clear()
        await message.answer(
            f"Канал-источник сохранён: <code>{cid}</code>",
            reply_markup=settings_keyboard(),
        )

    @dp.callback_query(F.data == "set:invite")
    async def cb_set_invite(call: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(call.from_user.id):
            await call.answer("Нет доступа", show_alert=True)
            return
        await state.set_state(EditStates.waiting_invite_link)
        await call.message.answer("Введите новую ссылку-приглашение:")
        await call.answer()

    @dp.message(EditStates.waiting_invite_link)
    async def process_invite(message: Message, state: FSMContext) -> None:
        if not message.from_user or not is_admin(message.from_user.id):
            return
        link = (message.text or "").strip()
        if not link:
            await message.answer("Ссылка не может быть пустой.")
            return
        CONFIG["invite_link"] = link
        save_config(CONFIG)
        await state.clear()
        await message.answer(
            f"Ссылка сохранена: <code>{html.escape(link)}</code>",
            reply_markup=settings_keyboard(),
        )


async def start_health_server() -> web.AppRunner:
    app = web.Application()

    async def health(_request: web.Request) -> web.Response:
        return web.Response(text="ok")

    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log(f"HTTP health-сервер запущен на порту {PORT}")
    return runner


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    register_handlers(dp)

    runner = await start_health_server()
    log("Бот запущен и готов к работе")

    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
