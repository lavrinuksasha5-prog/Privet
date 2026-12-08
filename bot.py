import asyncio
import json
import os
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatAction
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command
from aiogram.types import (
    Message,
    CallbackQuery,
    ChatJoinRequest,
    ChatMemberUpdated,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardRemove,
    InputMediaPhoto,
    InputMediaVideo,
    LinkPreviewOptions,
)

# --- НАСТРОЙКИ ---
TOKEN = os.getenv("WELCOME_BOT_TOKEN")
PORT = int(os.getenv("PORT", 8080))
SOURCE_CHANNEL_ID = -1004306238403
INVITE_LINK = "https://t.me/+x3Ng-8RSvzkyOTM6"
ADMIN_ID = 8720671692

# Часовой пояс для суточного отчёта в 07:00 (UTC+2 — Киев/Одесса)
TZ = timezone(timedelta(hours=2))
DAILY_REPORT_HOUR = 7
DAILY_REPORT_MINUTE = 0

MAX_SEND_ATTEMPTS = 5
RETRY_DELAY_SEC = 1.5
ALERT_COOLDOWN_SEC = 300
VIDEO_NOTE_RECORD_SEC = 4.5

if not TOKEN:
    raise RuntimeError("Не задана переменная окружения WELCOME_BOT_TOKEN")

bot = Bot(token=TOKEN)
dp = Dispatcher()

data_dir = Path("/app/data")
data_dir.mkdir(parents=True, exist_ok=True)
WELCOME_FILE = data_dir / "welcome.json"
PENDING_FILE = data_dir / "pending.json"
STATS_FILE = data_dir / "stats.json"
START_PROMPTS_FILE = data_dir / "start_prompts.json"
DAILY_SUBS_FILE = data_dir / "daily_subs.json"

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

# Состояние ожидания ввода от админа:
# {"mode": "text"|"media"|"delay"|"buttons"|"delete_after"|"move_pos"|"insert_at"|"fomo_text"|"fomo_delay"|"start_prompt"|"approve_delay", "idx": 0}
admin_state: dict | None = None

# Буфер для сборки альбомов от админа
admin_albums_buffer: dict[str, list[Message]] = defaultdict(list)
admin_albums_tasks: dict[str, asyncio.Task] = {}

# Анти-спам по техническим алертам: {key: last_ts}
last_alert_ts: dict[str, float] = {}


def log(msg: str):
    ts = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


async def send_tech_alert(alert_key: str, title: str, details: str):
    now = time.monotonic()
    prev = last_alert_ts.get(alert_key, 0.0)
    if now - prev < ALERT_COOLDOWN_SEC:
        return
    last_alert_ts[alert_key] = now

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🚨 Проверить бота", callback_data="tech_health_check")]
        ]
    )
    text = (
        f"🚨 <b>Технический сбой: {title}</b>\n"
        f"<code>{details[:1200]}</code>"
    )
    try:
        await bot.send_message(
            chat_id=ADMIN_ID,
            text=text,
            reply_markup=kb,
            parse_mode="HTML",
            link_preview_options=NO_PREVIEW,
        )
    except Exception as e:
        log(f"Не удалось отправить тех-алерт админу: {e}")


def load_welcome() -> dict:
    data: dict = {}
    if WELCOME_FILE.exists():
        try:
            with open(WELCOME_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    data = loaded
        except Exception as e:
            log(f"Ошибка чтения welcome.json: {e}")
            asyncio.create_task(send_tech_alert("read_welcome", "Ошибка чтения welcome.json", str(e)))

    data.setdefault("enabled", False)
    data.setdefault("start_prompt_text", "")
    if not isinstance(data.get("messages"), list):
        data["messages"] = []
    if not isinstance(data.get("fomo"), dict):
        data["fomo"] = {"enabled": False, "delay": 0, "text": ""}
    data["fomo"].setdefault("enabled", False)
    data["fomo"].setdefault("delay", 0)
    data["fomo"].setdefault("text", "")

    if not isinstance(data.get("auto_approve"), dict):
        data["auto_approve"] = {"enabled": False, "delay": 0}
    data["auto_approve"].setdefault("enabled", False)
    try:
        data["auto_approve"]["delay"] = max(0, int(data["auto_approve"].get("delay") or 0))
    except (ValueError, TypeError):
        data["auto_approve"]["delay"] = 0

    for m in data["messages"]:
        if isinstance(m, dict):
            m.setdefault("enabled", True)
            m.setdefault("delay", 0)
            m.setdefault("delete_after", 0)
            m.setdefault("media_url", "")
            m.setdefault("buttons", [])
            m.setdefault("text", "")
    return data


def save_welcome(data: dict):
    try:
        tmp = WELCOME_FILE.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        tmp.replace(WELCOME_FILE)
    except Exception as e:
        log(f"Ошибка сохранения welcome.json: {e}")
        asyncio.create_task(send_tech_alert("save_welcome", "Ошибка сохранения welcome.json", str(e)))


def load_json(file: Path) -> dict:
    if file.exists():
        try:
            with open(file, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    return loaded
        except Exception as e:
            log(f"Ошибка чтения {file.name}: {e}")
            asyncio.create_task(send_tech_alert(f"read_{file.name}", f"Ошибка чтения {file.name}", str(e)))
    return {}


def save_json(file: Path, data: dict):
    try:
        tmp = file.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        tmp.replace(file)
    except Exception as e:
        log(f"Ошибка сохранения {file.name}: {e}")
        asyncio.create_task(send_tech_alert(f"save_{file.name}", f"Ошибка сохранения {file.name}", str(e)))


def save_start_prompt_msg(user_id: int, chat_id: int, message_id: int):
    prompts = load_json(START_PROMPTS_FILE)
    prompts[str(user_id)] = {"chat_id": chat_id, "message_id": message_id}
    save_json(START_PROMPTS_FILE, prompts)


def pop_start_prompt_msg(user_id: int) -> dict | None:
    prompts = load_json(START_PROMPTS_FILE)
    entry = prompts.pop(str(user_id), None)
    if entry is not None:
        save_json(START_PROMPTS_FILE, prompts)
    return entry if isinstance(entry, dict) else None


# --- СУТОЧНАЯ СТАТИСТИКА ПОДПИСОК/ОТПИСОК (С 07:00) ---
def get_today_7am(now: datetime | None = None) -> datetime:
    cur = now or datetime.now(TZ)
    anchor = cur.replace(
        hour=DAILY_REPORT_HOUR, minute=DAILY_REPORT_MINUTE, second=0, microsecond=0
    )
    if cur < anchor:
        anchor -= timedelta(days=1)
    return anchor


def load_daily_subs() -> dict:
    raw = load_json(DAILY_SUBS_FILE)
    anchor_ts = get_today_7am().timestamp()
    stored_anchor = raw.get("anchor_ts")

    # Если начались новые сутки (после 07:00) — автоматически начинаем новый период
    if not isinstance(stored_anchor, (int, float)) or stored_anchor < anchor_ts:
        fresh = {
            "anchor_ts": anchor_ts,
            "joined": {},
            "left_from_today": [],
            "all_left_today": [],
        }
        save_json(DAILY_SUBS_FILE, fresh)
        return fresh

    if not isinstance(raw.get("joined"), dict):
        raw["joined"] = {}
    if not isinstance(raw.get("left_from_today"), list):
        raw["left_from_today"] = []
    if not isinstance(raw.get("all_left_today"), list):
        raw["all_left_today"] = []
    return raw


def save_daily_subs(data: dict):
    save_json(DAILY_SUBS_FILE, data)


def record_channel_join(user_id: int):
    now = datetime.now(TZ)
    d = load_daily_subs()
    uid = str(user_id)
    d["joined"][uid] = now.timestamp()
    if uid in d["left_from_today"]:
        d["left_from_today"].remove(uid)
    save_daily_subs(d)


def record_channel_leave(user_id: int):
    d = load_daily_subs()
    uid = str(user_id)
    # Все сегодняшние отписки (включая старых подписчиков)
    if uid not in d["all_left_today"]:
        d["all_left_today"].append(uid)
    # Отписки только среди тех, кто зашёл именно сегодня с 07:00
    if uid in d["joined"] and uid not in d["left_from_today"]:
        d["left_from_today"].append(uid)
    save_daily_subs(d)


def build_today_subs_report() -> str:
    anchor = get_today_7am()
    d = load_daily_subs()

    joined_today = d.get("joined", {})
    left_from_today = [uid for uid in d.get("left_from_today", []) if uid in joined_today]
    all_left_today = d.get("all_left_today", [])

    total_joined = len(joined_today)
    left_today_cnt = len(left_from_today)
    stayed_today = max(0, total_joined - left_today_cnt)
    all_left_cnt = len(all_left_today)
    churn_pct = (left_today_cnt / total_joined * 100) if total_joined > 0 else 0.0

    return (
        f"📅 <b>Подписки и отписки (с {anchor.strftime('%d.%m %H:%M')})</b>\n\n"
        f"➕ Зашло сегодня: <b>{total_joined}</b>\n"
        f"🚪 Вышло из сегодняшних: <b>{left_today_cnt}</b> ({churn_pct:.1f}%)\n"
        f"✅ Осталось из сегодняшних: <b>{stayed_today}</b>\n"
        f"📉 Всего отписок с 07:00: <b>{all_left_cnt}</b>"
    )


async def daily_7am_reporter():
    while True:
        try:
            now = datetime.now(TZ)
            target = now.replace(
                hour=DAILY_REPORT_HOUR, minute=DAILY_REPORT_MINUTE, second=0, microsecond=0
            )
            if now >= target:
                target += timedelta(days=1)

            sleep_sec = max(1.0, (target - now).total_seconds())
            await asyncio.sleep(sleep_sec)

            report_text = build_today_subs_report()
            await safe_send_text(ADMIN_ID, report_text, parse_mode="HTML")

            # Открываем новый суточный период с 07:00
            new_anchor = get_today_7am(datetime.now(TZ) + timedelta(seconds=2))
            save_daily_subs({
                "anchor_ts": new_anchor.timestamp(),
                "joined": {},
                "left_from_today": [],
                "all_left_today": [],
            })
        except asyncio.CancelledError:
            break
        except Exception as e:
            log(f"Ошибка ежедневного отчёта в 07:00: {e}")
            await asyncio.sleep(30)


# --- СТАТИСТИКА ЦЕПОЧКИ ---
def load_stats() -> dict:
    raw = load_json(STATS_FILE)
    if not isinstance(raw.get("users"), dict):
        raw["users"] = {}
    return raw


def save_stats(stats: dict):
    save_json(STATS_FILE, stats)


def record_chain_start(user_id: int):
    stats = load_stats()
    uid = str(user_id)
    u = stats["users"].setdefault(uid, {"steps": [], "blocked": False})
    u.setdefault("steps", [])
    u.setdefault("blocked", False)
    save_stats(stats)


def record_step_delivered(user_id: int, step_num: int):
    stats = load_stats()
    uid = str(user_id)
    u = stats["users"].setdefault(uid, {"steps": [], "blocked": False})
    steps = u.setdefault("steps", [])
    if step_num not in steps:
        steps.append(step_num)
        steps.sort()
    save_stats(stats)


def record_user_blocked(user_id: int):
    stats = load_stats()
    uid = str(user_id)
    u = stats["users"].setdefault(uid, {"steps": [], "blocked": False})
    u["blocked"] = True
    save_stats(stats)


def format_stats_text(welcome_data: dict) -> str:
    stats = load_stats()
    users = stats.get("users", {})
    total_started = len(users)
    if total_started == 0:
        return "📊 <b>Статистика пока пуста</b>\nПользователей в цепочке ещё не было."

    not_blocked_count = sum(1 for u in users.values() if not u.get("blocked", False))
    not_blocked_pct = (not_blocked_count / total_started) * 100

    msg_count = len(welcome_data.get("messages", []))
    max_step_in_stats = 0
    for u in users.values():
        for s in u.get("steps", []):
            if isinstance(s, int) and s > max_step_in_stats:
                max_step_in_stats = s

    total_steps_to_show = max(msg_count, max_step_in_stats)
    lines = [
        "📊 <b>Статистика цепочки</b>",
        f"Всего стартовало: <b>{total_started}</b> (100%)",
        f"Не заблокировали бота: <b>{not_blocked_count}</b> ({not_blocked_pct:.1f}%)",
        "",
    ]

    for step in range(1, total_steps_to_show + 1):
        got_all = sum(1 for u in users.values() if step in (u.get("steps") or []))
        got_active = sum(
            1 for u in users.values()
            if step in (u.get("steps") or []) and not u.get("blocked", False)
        )
        pct_all = (got_all / total_started) * 100
        pct_active = (got_active / total_started) * 100
        lines.append(
            f"• Шаг #{step}: <b>{got_all}</b> ({pct_all:.1f}%) | без блока: <b>{got_active}</b> ({pct_active:.1f}%)"
        )

    return "\n".join(lines)


async def safe_answer_cb(callback: CallbackQuery, text: str | None = None, show_alert: bool = False):
    try:
        await callback.answer(text=text, show_alert=show_alert)
    except Exception:
        pass


async def safe_send_action(chat_id: int, action: ChatAction):
    try:
        await bot.send_chat_action(chat_id=chat_id, action=action)
    except Exception:
        pass


async def safe_send_text(
    chat_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = "HTML",
) -> Message | None:
    clean_text = (text or "").replace("\u200b", "").strip()
    if not clean_text:
        if reply_markup:
            clean_text = "•"
            parse_mode = None
        else:
            return None

    try:
        return await bot.send_message(
            chat_id=chat_id,
            text=clean_text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
            link_preview_options=NO_PREVIEW,
        )
    except TelegramBadRequest as e:
        if parse_mode:
            log(f"HTML fallback для user={chat_id}: {e}")
            return await bot.send_message(
                chat_id=chat_id,
                text=clean_text,
                reply_markup=reply_markup,
                parse_mode=None,
                link_preview_options=NO_PREVIEW,
            )
        raise


def build_main_menu_kb(data: dict) -> InlineKeyboardMarkup:
    status_label = "✅ Приветствие: ВКЛ" if data.get("enabled") else "⛔ Приветствие: ВЫКЛ"
    aa = data.get("auto_approve", {})
    aa_label = (
        f"🤖 Автоприём: ВКЛ ({aa.get('delay', 0)}с)"
        if aa.get("enabled")
        else f"🤖 Автоприём: ВЫКЛ ({aa.get('delay', 0)}с)"
    )
    rows = [
        [InlineKeyboardButton(text=status_label, callback_data="toggle_main")],
        [InlineKeyboardButton(text=aa_label, callback_data="approve_open")],
    ]
    for idx, msg in enumerate(data.get("messages", [])):
        mark = "🟢" if msg.get("enabled", True) else "⚪"
        raw_title = (msg.get("text") or msg.get("media_url") or f"Сообщение #{idx + 1}").replace("\n", " ")
        short_title = raw_title[:28] + ("..." if len(raw_title) > 28 else "")
        rows.append([
            InlineKeyboardButton(
                text=f"{mark} #{idx + 1}: {short_title}",
                callback_data=f"msg_open:{idx}",
            )
        ])
    rows.append([
        InlineKeyboardButton(text="➕ В конец", callback_data="msg_add"),
        InlineKeyboardButton(text="📥 Вставить на позицию", callback_data="msg_insert_prompt"),
    ])
    rows.append([
        InlineKeyboardButton(text="📊 Статистика", callback_data="stats_open"),
        InlineKeyboardButton(text="📅 Подписки за день", callback_data="today_subs_open"),
    ])
    rows.append([
        InlineKeyboardButton(text="🔥 FOMO", callback_data="fomo_open"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_approve_menu_kb(data: dict) -> InlineKeyboardMarkup:
    aa = data.get("auto_approve", {})
    status_txt = "✅ Автоприём: ВКЛ" if aa.get("enabled") else "⛔ Автоприём: ВЫКЛ"
    delay_sec = aa.get("delay", 0)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=status_txt, callback_data="approve_toggle")],
            [InlineKeyboardButton(text=f"⏱ Задержка: {delay_sec} сек", callback_data="approve_edit_delay")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_back")],
        ]
    )


def format_approve_summary(data: dict) -> str:
    aa = data.get("auto_approve", {})
    enabled_str = "<b>ВКЛ</b>" if aa.get("enabled") else "<b>ВЫКЛ</b>"
    delay_sec = aa.get("delay", 0)
    delay_str = f"<b>{delay_sec} сек</b>" if delay_sec > 0 else "<b>сразу (0 сек)</b>"
    return (
        "🤖 <b>Настройки автоприёма заявок</b>\n\n"
        f"<b>Статус:</b> {enabled_str}\n"
        f"<b>Задержка перед приёмом:</b> {delay_str}"
    )


def build_msg_menu_kb(data: dict, idx: int) -> InlineKeyboardMarkup:
    msg = data["messages"][idx]
    total = len(data["messages"])
    active_txt = "🟢 Активно" if msg.get("enabled", True) else "⚪ Выключено"
    delay_val = msg.get("delay", 0)
    del_after = msg.get("delete_after", 0)
    del_label = f"⏳ Авто-удаление: {del_after}с" if del_after > 0 else "⏳ Авто-удаление: ВЫКЛ"

    nav_row = []
    if idx > 0:
        nav_row.append(InlineKeyboardButton(text="⬆️ Выше", callback_data=f"msg_move_up:{idx}"))
    if idx < total - 1:
        nav_row.append(InlineKeyboardButton(text="⬇️ Ниже", callback_data=f"msg_move_down:{idx}"))
    nav_row.append(InlineKeyboardButton(text=f"📍 #{idx + 1}/{total}", callback_data=f"msg_move_pos:{idx}"))

    rows = [
        [InlineKeyboardButton(text=active_txt, callback_data=f"msg_toggle:{idx}")],
        nav_row,
        [
            InlineKeyboardButton(text="✏️ Текст", callback_data=f"msg_edit_text:{idx}"),
            InlineKeyboardButton(text="🎬 Медиа / Кружок / Альбом", callback_data=f"msg_edit_media:{idx}"),
        ],
        [
            InlineKeyboardButton(text=f"⏱ Задержка: {delay_val}с", callback_data=f"msg_edit_delay:{idx}"),
            InlineKeyboardButton(text="🔗 Кнопки", callback_data=f"msg_edit_btns:{idx}"),
        ],
        [InlineKeyboardButton(text=del_label, callback_data=f"msg_edit_del_after:{idx}")],
        [InlineKeyboardButton(text="👁 Протестировать", callback_data=f"msg_test:{idx}")],
        [InlineKeyboardButton(text="🗑 Удалить сообщение", callback_data=f"msg_del:{idx}")],
        [InlineKeyboardButton(text="⬅️ Назад к списку", callback_data="menu_back")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_fomo_menu_kb(data: dict) -> InlineKeyboardMarkup:
    fomo = data.get("fomo", {})
    status_txt = "🔥 FOMO: ВКЛ" if fomo.get("enabled") else "⚪ FOMO: ВЫКЛ"
    delay_min = fomo.get("delay", 0)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=status_txt, callback_data="fomo_toggle")],
            [
                InlineKeyboardButton(text="✏️ Текст FOMO", callback_data="fomo_edit_text"),
                InlineKeyboardButton(text=f"⏱ Задержка: {delay_min} мин", callback_data="fomo_edit_delay"),
            ],
            [InlineKeyboardButton(text="👁 Тест FOMO", callback_data="fomo_test")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_back")],
        ]
    )


def format_msg_summary(msg: dict, idx: int) -> str:
    txt = msg.get("text") or "<i>(без текста)</i>"
    media = msg.get("media_url") or "<i>(без медиа)</i>"
    btns = msg.get("buttons") or []
    btns_str = ", ".join(f"[{b['text']}]" for b in btns) if btns else "<i>нет</i>"
    del_after = msg.get("delete_after", 0)
    del_str = f"{del_after} сек" if del_after > 0 else "выкл (история сохраняется)"
    return (
        f"<b>Сообщение #{idx + 1}</b>\n"
        f"<b>Задержка:</b> {msg.get('delay', 0)} сек\n"
        f"<b>Авто-удаление:</b> {del_str}\n"
        f"<b>Кнопки:</b> {btns_str}\n"
        f"<b>Медиа:</b> <code>{media}</code>\n\n"
        f"<b>Текст:</b>\n{txt}"
    )


def extract_file_id_and_type(msg: Message) -> tuple[str | None, str | None]:
    if msg.video_note:
        return msg.video_note.file_id, "video_note"
    if msg.video:
        return msg.video.file_id, "video"
    if msg.photo:
        return msg.photo[-1].file_id, "photo"
    if msg.animation:
        return msg.animation.file_id, "animation"
    return None, None


def detect_media_type(ref: str) -> str:
    if ref.startswith("DQAC"):
        return "video_note"
    if ref.startswith("AgAC"):
        return "photo"
    return "video"


async def schedule_delete_messages(chat_id: int, message_ids: list[int], delete_after: int):
    if delete_after <= 0 or not message_ids:
        return
    await asyncio.sleep(delete_after)
    for mid in message_ids:
        try:
            await bot.delete_message(chat_id=chat_id, message_id=mid)
        except Exception as e:
            log(f"Авто-удаление пропущено msg_id={mid} user={chat_id}: {e}")


async def apply_album_to_msg_or_reply(chat_id: int, messages: list[Message]):
    global admin_state
    messages.sort(key=lambda m: m.message_id)

    caption_html = ""
    for m in messages:
        if m.html_text:
            caption_html = m.html_text
            break
        if m.caption:
            caption_html = m.caption
            break

    file_ids = []
    items_info = []
    for i, m in enumerate(messages, start=1):
        fid, mtype = extract_file_id_and_type(m)
        if fid:
            file_ids.append(fid)
            items_info.append(f"#{i} ({mtype}): <code>{fid}</code>")

    if not file_ids:
        await safe_send_text(chat_id, "❌ В альбоме нет фото или видео.", parse_mode=None)
        return

    joined_ids = ", ".join(file_ids)

    if admin_state and admin_state.get("mode") == "media":
        idx = admin_state.get("idx", -1)
        data = load_welcome()
        if isinstance(idx, int) and 0 <= idx < len(data["messages"]):
            data["messages"][idx]["media_url"] = joined_ids
            if caption_html and not data["messages"][idx].get("text"):
                data["messages"][idx]["text"] = caption_html
            save_welcome(data)
            admin_state = None
            await safe_send_text(
                chat_id,
                f"✅ Альбом ({len(file_ids)} шт.) привязан к <b>Сообщению #{idx + 1}</b>!",
                reply_markup=build_msg_menu_kb(data, idx),
                parse_mode="HTML",
            )
            return

    await safe_send_text(
        chat_id,
        f"✅ <b>Альбом собран ({len(file_ids)} шт.):</b>\n"
        f"<code>{joined_ids}</code>\n\n" + "\n".join(items_info),
        parse_mode="HTML",
    )
    if caption_html:
        await safe_send_text(
            chat_id,
            f"<b>Текст из альбома (HTML):</b>\n<code>{caption_html}</code>",
            parse_mode="HTML",
        )


async def flush_admin_album(media_group_id: str, chat_id: int):
    await asyncio.sleep(0.1)
    messages = admin_albums_buffer.pop(media_group_id, [])
    admin_albums_tasks.pop(media_group_id, None)
    if messages:
        await apply_album_to_msg_or_reply(chat_id, messages)


def build_buttons_kb(buttons: list[dict] | None) -> InlineKeyboardMarkup | None:
    if not isinstance(buttons, list) or not buttons:
        return None
    inline_buttons = []
    for btn in buttons:
        if not isinstance(btn, dict):
            continue
        b_text = (btn.get("text") or "").strip()
        b_url = (btn.get("url") or "").strip()
        if b_text and b_url.startswith(("http://", "https://", "tg://")):
            inline_buttons.append([InlineKeyboardButton(text=b_text, url=b_url)])
        elif b_text and b_url:
            log(f"Пропущена кнопка с некорректным URL: text={b_text!r}, url={b_url!r}")
    return InlineKeyboardMarkup(inline_keyboard=inline_buttons) if inline_buttons else None


# --- ОТПРАВКА СООБЩЕНИЙ ---
async def send_msg_once(chat_id: int, msg_data: dict, name: str, username: str):
    if not isinstance(msg_data, dict):
        return

    raw_text = (
        (msg_data.get("text") or "")
        .replace("{name}", name or "")
        .replace("{username}", f"@{username}" if username else "")
    )
    text = raw_text.replace("\u200b", "").strip()
    media_str = (msg_data.get("media_url") or "").strip()
    try:
        delete_after = max(0, int(msg_data.get("delete_after") or 0))
    except (ValueError, TypeError):
        delete_after = 0

    sent_ids: list[int] = []
    kb = build_buttons_kb(msg_data.get("buttons"))

    if not media_str:
        if text or kb:
            m = await safe_send_text(
                chat_id,
                text,
                reply_markup=kb,
                parse_mode="HTML" if text else None,
            )
            if m:
                sent_ids.append(m.message_id)
        if delete_after > 0 and sent_ids:
            asyncio.create_task(schedule_delete_messages(chat_id, sent_ids, delete_after))
        return

    media_items = [m.strip() for m in media_str.split(",") if m.strip()]
    resolved_items: list[tuple[str, str]] = []

    if media_items and media_items[0].startswith(("BAAC", "AgAC", "DQAC")):
        for item in media_items:
            resolved_items.append((item, detect_media_type(item)))
    elif media_items and all(item.startswith("https://t.me/") for item in media_items):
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
                    chat_id=ADMIN_ID, from_chat_id=from_chat_id, message_id=msg_id
                )
                if temp_msg.video_note:
                    resolved_items.append((temp_msg.video_note.file_id, "video_note"))
                elif temp_msg.video:
                    resolved_items.append((temp_msg.video.file_id, "video"))
                elif temp_msg.photo:
                    resolved_items.append((temp_msg.photo[-1].file_id, "photo"))
                try:
                    await bot.delete_message(chat_id=ADMIN_ID, message_id=temp_msg.message_id)
                except Exception:
                    pass
            except Exception as e:
                log(f"Ошибка извлечения {item}: {e}")

    if not resolved_items:
        if text or kb:
            m = await safe_send_text(
                chat_id,
                text,
                reply_markup=kb,
                parse_mode="HTML" if text else None,
            )
            if m:
                sent_ids.append(m.message_id)
                if delete_after > 0:
                    asyncio.create_task(schedule_delete_messages(chat_id, sent_ids, delete_after))
        return

    if len(resolved_items) == 1 and resolved_items[0][1] == "video_note":
        note_ref = resolved_items[0][0]
        await safe_send_action(chat_id, ChatAction.RECORD_VIDEO_NOTE)
        await asyncio.sleep(VIDEO_NOTE_RECORD_SEC)
        vn_msg = await bot.send_video_note(
            chat_id=chat_id,
            video_note=note_ref,
            reply_markup=kb if not text else None,
        )
        sent_ids.append(vn_msg.message_id)
        if text:
            extra_msg = await safe_send_text(
                chat_id,
                text,
                reply_markup=kb,
                parse_mode="HTML",
            )
            if extra_msg:
                sent_ids.append(extra_msg.message_id)
        if delete_after > 0 and sent_ids:
            asyncio.create_task(schedule_delete_messages(chat_id, sent_ids, delete_after))
        return

    pv_items = [(ref, mtype) for ref, mtype in resolved_items if mtype in ("photo", "video")][:10]
    if not pv_items:
        return

    caption_fits = bool(text) and len(text) <= 1024

    if len(pv_items) == 1:
        media_ref, mtype = pv_items[0]
        if mtype == "photo":
            m = await bot.send_photo(
                chat_id=chat_id,
                photo=media_ref,
                caption=text if caption_fits else None,
                reply_markup=kb if caption_fits else None,
                parse_mode="HTML" if caption_fits else None,
            )
        else:
            await safe_send_action(chat_id, ChatAction.UPLOAD_VIDEO)
            m = await bot.send_video(
                chat_id=chat_id,
                video=media_ref,
                caption=text if caption_fits else None,
                reply_markup=kb if caption_fits else None,
                parse_mode="HTML" if caption_fits else None,
            )
        sent_ids.append(m.message_id)

        if not caption_fits and (text or kb):
            m2 = await safe_send_text(
                chat_id,
                text,
                reply_markup=kb,
                parse_mode="HTML" if text else None,
            )
            if m2:
                sent_ids.append(m2.message_id)
        if delete_after > 0 and sent_ids:
            asyncio.create_task(schedule_delete_messages(chat_id, sent_ids, delete_after))
        return

    media_group = []
    for idx, (media_ref, mtype) in enumerate(pv_items):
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

    album_msgs = await bot.send_media_group(chat_id=chat_id, media=media_group)
    sent_ids.extend(m.message_id for m in album_msgs)

    if (not caption_fits and text) or kb:
        m2 = await safe_send_text(
            chat_id,
            text if not caption_fits else "",
            reply_markup=kb,
            parse_mode="HTML" if (not caption_fits and text) else None,
        )
        if m2:
            sent_ids.append(m2.message_id)

    if delete_after > 0 and sent_ids:
        asyncio.create_task(schedule_delete_messages(chat_id, sent_ids, delete_after))


async def send_msg(
    chat_id: int,
    msg_data: dict,
    name: str,
    username: str,
    step_label: str | None = None,
    track_stats: bool = False,
    step_num: int | None = None,
) -> bool:
    tag = f"user={chat_id}" + (f" {step_label}" if step_label else "")
    last_err: Exception | None = None

    for attempt in range(1, MAX_SEND_ATTEMPTS + 1):
        try:
            log(f"{tag}: отправка (попытка {attempt}/{MAX_SEND_ATTEMPTS})")
            await send_msg_once(chat_id, msg_data, name, username)
            log(f"{tag}: отправлено")
            if track_stats and step_num is not None:
                record_step_delivered(chat_id, step_num)
            return True
        except TelegramForbiddenError as e:
            log(f"{tag}: личка закрыта ({e}), пропускаем шаг")
            if track_stats:
                record_user_blocked(chat_id)
            return False
        except TelegramRetryAfter as e:
            last_err = e
            wait_sec = max(float(e.retry_after), RETRY_DELAY_SEC)
            log(f"{tag}: flood wait {wait_sec} сек (попытка {attempt}/{MAX_SEND_ATTEMPTS})")
            if attempt < MAX_SEND_ATTEMPTS:
                await asyncio.sleep(wait_sec)
        except Exception as e:
            last_err = e
            log(f"ОШИБКА {tag} (попытка {attempt}/{MAX_SEND_ATTEMPTS}): {e}")
            if attempt < MAX_SEND_ATTEMPTS:
                await asyncio.sleep(RETRY_DELAY_SEC)

    log(f"{tag}: не отправлено после {MAX_SEND_ATTEMPTS} попыток, идём дальше")
    if track_stats and last_err is not None:
        asyncio.create_task(
            send_tech_alert(
                f"send_fail_{step_num or 0}",
                f"Провал отправки ({tag})",
                f"{type(last_err).__name__}: {last_err}",
            )
        )
    return False


# --- КОМАНДЫ И КНОПКИ АДМИНА ---
@dp.message(Command("today_stats"))
async def cmd_today_stats(message: Message):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return
    await safe_send_text(message.chat.id, build_today_subs_report(), parse_mode="HTML")


@dp.message(Command("start_prompt"))
async def cmd_start_prompt(message: Message):
    global admin_state
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return
    admin_state = {"mode": "start_prompt"}
    await safe_send_text(
        message.chat.id,
        "✏️ Отправь текст подсказки/приглашения (который меняется на <code>✅ Готово</code> при нажатии /start) или <code>-</code>, чтобы очистить.",
        parse_mode="HTML",
    )


@dp.message(Command("start"))
@dp.message(Command("menu"))
async def cmd_start(message: Message):
    if not message.from_user or message.from_user.id != ADMIN_ID:
        uid = message.from_user.id if message.from_user else message.chat.id
        prompt_entry = pop_start_prompt_msg(uid)
        updated_existing = False
        if prompt_entry and prompt_entry.get("chat_id") and prompt_entry.get("message_id"):
            try:
                await bot.edit_message_text(
                    chat_id=prompt_entry["chat_id"],
                    message_id=prompt_entry["message_id"],
                    text="✅ Готово",
                    parse_mode=None,
                    link_preview_options=NO_PREVIEW,
                )
                updated_existing = True
            except Exception as e:
                log(f"Не удалось изменить стартовое сообщение user={uid}: {e}")

        if not updated_existing:
            await safe_send_text(message.chat.id, "✅ Готово", parse_mode=None)
        return

    data = load_welcome()
    try:
        await bot.send_message(
            chat_id=message.chat.id,
            text="⚙️ <b>Управление приветствием</b>",
            parse_mode="HTML",
            reply_markup=ReplyKeyboardRemove(),
            link_preview_options=NO_PREVIEW,
        )
    except Exception:
        pass
    await safe_send_text(
        message.chat.id,
        "Список сообщений цепочки:",
        reply_markup=build_main_menu_kb(data),
        parse_mode=None,
    )


@dp.callback_query()
async def handle_callbacks(callback: CallbackQuery):
    global admin_state
    if not callback.from_user or callback.from_user.id != ADMIN_ID:
        await safe_answer_cb(callback, "Нет доступа", show_alert=True)
        return
    if not callback.message:
        await safe_answer_cb(callback)
        return

    cb_data = callback.data or ""
    data = load_welcome()

    try:
        if cb_data == "tech_health_check":
            me = await bot.get_me()
            files_ok = WELCOME_FILE.exists() and data_dir.exists()
            status_msg = (
                f"✅ <b>Бот жив и отвечает</b>\n"
                f"Bot: @{me.username} (<code>{me.id}</code>)\n"
                f"Data dir: <code>{data_dir}</code> ({'OK' if files_ok else 'CHECK'})"
            )
            await safe_send_text(callback.message.chat.id, status_msg, parse_mode="HTML")
            await safe_answer_cb(callback, "Проверка выполнена")
            return

        # --- СУТОЧНАЯ СТАТИСТИКА ПОДПИСОК/ОТПИСОК ---
        if cb_data == "today_subs_open":
            txt = build_today_subs_report()
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🔄 Обновить", callback_data="today_subs_open")],
                    [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_back")],
                ]
            )
            try:
                await callback.message.edit_text(
                    txt,
                    parse_mode="HTML",
                    reply_markup=kb,
                    link_preview_options=NO_PREVIEW,
                )
            except TelegramBadRequest as e:
                if "message is not modified" not in str(e).lower():
                    raise
            await safe_answer_cb(callback, "Обновлено")
            return

        # --- АВТОПРИЁМ CALLBACKS ---
        if cb_data == "approve_open":
            try:
                await callback.message.edit_text(
                    format_approve_summary(data),
                    parse_mode="HTML",
                    reply_markup=build_approve_menu_kb(data),
                    link_preview_options=NO_PREVIEW,
                )
            except TelegramBadRequest as e:
                if "message is not modified" not in str(e).lower():
                    raise
            await safe_answer_cb(callback)
            return

        if cb_data == "approve_toggle":
            data["auto_approve"]["enabled"] = not data["auto_approve"].get("enabled", False)
            save_welcome(data)
            try:
                await callback.message.edit_text(
                    format_approve_summary(data),
                    parse_mode="HTML",
                    reply_markup=build_approve_menu_kb(data),
                    link_preview_options=NO_PREVIEW,
                )
            except TelegramBadRequest as e:
                if "message is not modified" not in str(e).lower():
                    raise
            await safe_answer_cb(callback, "Обновлено")
            return

        if cb_data == "approve_edit_delay":
            admin_state = {"mode": "approve_delay"}
            await safe_send_text(
                callback.message.chat.id,
                "⏱ Введи задержку автоприёма в секундах (целое число, например: <code>0</code>, <code>1</code> или <code>20</code>):",
                parse_mode="HTML",
            )
            await safe_answer_cb(callback)
            return

        if cb_data == "stats_open":
            txt = format_stats_text(data)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(text="🔄 Обновить", callback_data="stats_open"),
                        InlineKeyboardButton(text="🗑 Сбросить", callback_data="stats_reset"),
                    ],
                    [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_back")],
                ]
            )
            try:
                await callback.message.edit_text(
                    txt,
                    parse_mode="HTML",
                    reply_markup=kb,
                    link_preview_options=NO_PREVIEW,
                )
            except TelegramBadRequest as e:
                if "message is not modified" not in str(e).lower():
                    raise
            await safe_answer_cb(callback, "Обновлено")
            return

        if cb_data == "stats_reset":
            save_stats({"users": {}})
            txt = format_stats_text(data)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_back")]]
            )
            try:
                await callback.message.edit_text(
                    txt,
                    parse_mode="HTML",
                    reply_markup=kb,
                    link_preview_options=NO_PREVIEW,
                )
            except TelegramBadRequest as e:
                if "message is not modified" not in str(e).lower():
                    raise
            await safe_answer_cb(callback, "Статистика сброшена")
            return

        if cb_data == "menu_back":
            admin_state = None
            try:
                await callback.message.edit_text(
                    "Список сообщений цепочки:",
                    reply_markup=build_main_menu_kb(data),
                    link_preview_options=NO_PREVIEW,
                )
            except TelegramBadRequest as e:
                if "message is not modified" not in str(e).lower():
                    raise
            await safe_answer_cb(callback)
            return

        if cb_data == "toggle_main":
            data["enabled"] = not data.get("enabled", False)
            save_welcome(data)
            await callback.message.edit_reply_markup(reply_markup=build_main_menu_kb(data))
            await safe_answer_cb(callback, "Обновлено")
            return

        if cb_data == "msg_add":
            data["messages"].append({
                "text": "Привет, {name}!",
                "delay": 0,
                "delete_after": 0,
                "media_url": "",
                "buttons": [],
                "enabled": True,
            })
            save_welcome(data)
            new_idx = len(data["messages"]) - 1
            await callback.message.edit_text(
                format_msg_summary(data["messages"][new_idx], new_idx),
                parse_mode="HTML",
                reply_markup=build_msg_menu_kb(data, new_idx),
                link_preview_options=NO_PREVIEW,
            )
            await safe_answer_cb(callback, "Добавлено в конец")
            return

        if cb_data == "msg_insert_prompt":
            total = len(data["messages"])
            admin_state = {"mode": "insert_at", "idx": total}
            await safe_send_text(
                callback.message.chat.id,
                f"📥 На какой номер вставить новое сообщение (от <code>1</code> до <code>{total + 1}</code>)?\n"
                f"Например: <code>6</code> — новое сообщение встанет на 6-е место, а текущие 6+ сдвинутся вниз.",
                parse_mode="HTML",
            )
            await safe_answer_cb(callback)
            return

        if cb_data.startswith("msg_open:"):
            idx = int(cb_data.split(":")[1])
            if 0 <= idx < len(data["messages"]):
                await callback.message.edit_text(
                    format_msg_summary(data["messages"][idx], idx),
                    parse_mode="HTML",
                    reply_markup=build_msg_menu_kb(data, idx),
                    link_preview_options=NO_PREVIEW,
                )
            await safe_answer_cb(callback)
            return

        if cb_data.startswith("msg_move_up:"):
            idx = int(cb_data.split(":")[1])
            if 0 < idx < len(data["messages"]):
                msgs = data["messages"]
                msgs[idx - 1], msgs[idx] = msgs[idx], msgs[idx - 1]
                save_welcome(data)
                new_idx = idx - 1
                await callback.message.edit_text(
                    format_msg_summary(msgs[new_idx], new_idx),
                    parse_mode="HTML",
                    reply_markup=build_msg_menu_kb(data, new_idx),
                    link_preview_options=NO_PREVIEW,
                )
                await safe_answer_cb(callback, f"Перемещено на #{new_idx + 1}")
            else:
                await safe_answer_cb(callback, "Уже в самом начале")
            return

        if cb_data.startswith("msg_move_down:"):
            idx = int(cb_data.split(":")[1])
            msgs = data["messages"]
            if 0 <= idx < len(msgs) - 1:
                msgs[idx + 1], msgs[idx] = msgs[idx], msgs[idx + 1]
                save_welcome(data)
                new_idx = idx + 1
                await callback.message.edit_text(
                    format_msg_summary(msgs[new_idx], new_idx),
                    parse_mode="HTML",
                    reply_markup=build_msg_menu_kb(data, new_idx),
                    link_preview_options=NO_PREVIEW,
                )
                await safe_answer_cb(callback, f"Перемещено на #{new_idx + 1}")
            else:
                await safe_answer_cb(callback, "Уже в самом конце")
            return

        if cb_data.startswith("msg_move_pos:"):
            idx = int(cb_data.split(":")[1])
            total = len(data["messages"])
            admin_state = {"mode": "move_pos", "idx": idx}
            await safe_send_text(
                callback.message.chat.id,
                f"📍 Введи новый порядковый номер для <b>Сообщения #{idx + 1}</b> (от <code>1</code> до <code>{total}</code>):",
                parse_mode="HTML",
            )
            await safe_answer_cb(callback)
            return

        if cb_data.startswith("msg_toggle:"):
            idx = int(cb_data.split(":")[1])
            if 0 <= idx < len(data["messages"]):
                cur = data["messages"][idx].get("enabled", True)
                data["messages"][idx]["enabled"] = not cur
                save_welcome(data)
                await callback.message.edit_reply_markup(reply_markup=build_msg_menu_kb(data, idx))
            await safe_answer_cb(callback, "Статус изменён")
            return

        if cb_data.startswith("msg_edit_text:"):
            idx = int(cb_data.split(":")[1])
            admin_state = {"mode": "text", "idx": idx}
            await safe_send_text(
                callback.message.chat.id,
                f"✏️ Отправь новый текст для <b>Сообщения #{idx + 1}</b>.\n"
                "Можно прислать отформатированное сообщение или HTML (<code>&lt;b&gt;</code>, <code>&lt;i&gt;</code>, <code>&lt;blockquote&gt;</code>). Переменные: <code>{name}</code>, <code>{username}</code>.\n"
                "Чтобы удалить текст — отправь <code>-</code>.",
                parse_mode="HTML",
            )
            await safe_answer_cb(callback)
            return

        if cb_data.startswith("msg_edit_media:"):
            idx = int(cb_data.split(":")[1])
            admin_state = {"mode": "media", "idx": idx}
            await safe_send_text(
                callback.message.chat.id,
                f"🎬 Отправь <b>кружок</b>, <b>альбом (2–10 фото/видео)</b>, одно видео/фото или строку <code>file_id</code> через запятую для <b>Сообщения #{idx + 1}</b>.",
                parse_mode="HTML",
            )
            await safe_answer_cb(callback)
            return

        if cb_data.startswith("msg_edit_delay:"):
            idx = int(cb_data.split(":")[1])
            admin_state = {"mode": "delay", "idx": idx}
            await safe_send_text(
                callback.message.chat.id,
                f"⏱ Введи задержку в секундах (число) для <b>Сообщения #{idx + 1}</b>:",
                parse_mode="HTML",
            )
            await safe_answer_cb(callback)
            return

        if cb_data.startswith("msg_edit_del_after:"):
            idx = int(cb_data.split(":")[1])
            admin_state = {"mode": "delete_after", "idx": idx}
            await safe_send_text(
                callback.message.chat.id,
                f"⏳ Через сколько секунд удалить <b>Сообщение #{idx + 1}</b> после отправки?\n"
                "Введи число секунд (например: <code>60</code>) или <code>0</code>, чтобы история не удалялась.",
                parse_mode="HTML",
            )
            await safe_answer_cb(callback)
            return

        if cb_data.startswith("msg_edit_btns:"):
            idx = int(cb_data.split(":")[1])
            admin_state = {"mode": "buttons", "idx": idx}
            await safe_send_text(
                callback.message.chat.id,
                "🔗 Введи кнопки, каждая с новой строки в формате:\n<code>Текст кнопки | https://ссылка</code>\n\nЧтобы очистить кнопки — отправь <code>-</code>.",
                parse_mode="HTML",
            )
            await safe_answer_cb(callback)
            return

        if cb_data.startswith("msg_test:"):
            idx = int(cb_data.split(":")[1])
            if 0 <= idx < len(data["messages"]):
                ok = await send_msg(
                    ADMIN_ID,
                    data["messages"][idx],
                    "Тест",
                    "test",
                    step_label=f"тест #{idx + 1}",
                )
                await safe_answer_cb(
                    callback,
                    "Тест отправлен" if ok else "Ошибка отправки (смотри логи)",
                    show_alert=not ok,
                )
                return
            await safe_answer_cb(callback)
            return

        if cb_data.startswith("msg_del:"):
            idx = int(cb_data.split(":")[1])
            if 0 <= idx < len(data["messages"]):
                data["messages"].pop(idx)
                save_welcome(data)
            await callback.message.edit_text(
                "Список сообщений цепочки:",
                reply_markup=build_main_menu_kb(data),
                link_preview_options=NO_PREVIEW,
            )
            await safe_answer_cb(callback, "Удалено")
            return

        # --- FOMO CALLBACKS ---
        if cb_data == "fomo_open":
            await callback.message.edit_text(
                "🔥 <b>Настройки повторки (FOMO)</b>",
                parse_mode="HTML",
                reply_markup=build_fomo_menu_kb(data),
                link_preview_options=NO_PREVIEW,
            )
            await safe_answer_cb(callback)
            return

        if cb_data == "fomo_toggle":
            data["fomo"]["enabled"] = not data["fomo"].get("enabled", False)
            save_welcome(data)
            await callback.message.edit_reply_markup(reply_markup=build_fomo_menu_kb(data))
            await safe_answer_cb(callback, "Обновлено")
            return

        if cb_data == "fomo_edit_text":
            admin_state = {"mode": "fomo_text"}
            await safe_send_text(
                callback.message.chat.id,
                "✏️ Отправь новый текст для FOMO (поддерживается HTML и <code>{name}</code>):",
                parse_mode="HTML",
            )
            await safe_answer_cb(callback)
            return

        if cb_data == "fomo_edit_delay":
            admin_state = {"mode": "fomo_delay"}
            await safe_send_text(
                callback.message.chat.id,
                "⏱ Введи задержку FOMO в минутах (число):",
                parse_mode=None,
            )
            await safe_answer_cb(callback)
            return

        if cb_data == "fomo_test":
            kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔥 Занять место", url=INVITE_LINK)]])
            txt = (data["fomo"].get("text") or "Последний шанс!").replace("{name}", "Тест")
            await safe_send_text(ADMIN_ID, txt, reply_markup=kb, parse_mode="HTML")
            await safe_answer_cb(callback, "Тест FOMO отправлен")
            return

        await safe_answer_cb(callback)
    except Exception as e:
        if "message is not modified" in str(e).lower():
            await safe_answer_cb(callback)
            return
        log(f"Ошибка обработки callback {cb_data!r}: {e}")
        await safe_answer_cb(callback)
        asyncio.create_task(send_tech_alert("callback_err", "Ошибка callback в админке", f"{cb_data}: {e}"))


@dp.message(F.video_note | F.video | F.photo | F.animation)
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
    if not file_id:
        return

    global admin_state
    labels = {"video_note": "Кружок", "video": "Видео", "photo": "Фото", "animation": "Гифка"}
    label = labels.get(mtype or "", "Медиа")

    if admin_state and admin_state.get("mode") == "media":
        idx = admin_state.get("idx", -1)
        data = load_welcome()
        if isinstance(idx, int) and 0 <= idx < len(data["messages"]):
            data["messages"][idx]["media_url"] = file_id
            save_welcome(data)
            admin_state = None
            await safe_send_text(
                message.chat.id,
                f"✅ {label} привязан к <b>Сообщению #{idx + 1}</b>.",
                reply_markup=build_msg_menu_kb(data, idx),
                parse_mode="HTML",
            )
            return

    await safe_send_text(
        message.chat.id,
        f"✅ <b>{label} получено!</b>\n<code>{file_id}</code>",
        parse_mode="HTML",
    )


@dp.message(F.text)
async def handle_admin_text_input(message: Message):
    global admin_state
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return
    if not message.text or message.text.startswith("/"):
        return
    if not admin_state:
        return

    mode = admin_state.get("mode")
    data = load_welcome()
    idx = admin_state.get("idx", -1)

    if mode == "approve_delay":
        try:
            sec = max(0, int(message.text.strip()))
        except ValueError:
            await safe_send_text(message.chat.id, "❌ Введи целое число секунд, например: 1 или 20", parse_mode=None)
            return
        data["auto_approve"]["delay"] = sec
        save_welcome(data)
        admin_state = None
        await safe_send_text(
            message.chat.id,
            f"✅ Задержка автоприёма: <b>{sec} сек</b>.",
            reply_markup=build_approve_menu_kb(data),
            parse_mode="HTML",
        )
        return

    if mode == "start_prompt":
        raw = (message.text or "").strip()
        if raw == "-":
            data["start_prompt_text"] = ""
            save_welcome(data)
            admin_state = None
            await safe_send_text(message.chat.id, "🗑 Текст перед /start очищен.", parse_mode=None)
            return
        data["start_prompt_text"] = message.html_text or message.text
        save_welcome(data)
        admin_state = None
        await safe_send_text(message.chat.id, "✅ Текст перед /start сохранён.", parse_mode=None)
        return

    if mode == "insert_at":
        try:
            target_pos = int(message.text.strip())
        except ValueError:
            await safe_send_text(message.chat.id, "❌ Введи целое число позиции, например: 6", parse_mode=None)
            return
        msgs = data["messages"]
        insert_idx = max(0, min(target_pos - 1, len(msgs)))
        new_msg = {
            "text": "Привет, {name}!",
            "delay": 0,
            "delete_after": 0,
            "media_url": "",
            "buttons": [],
            "enabled": True,
        }
        msgs.insert(insert_idx, new_msg)
        save_welcome(data)
        admin_state = None
        await safe_send_text(
            message.chat.id,
            f"✅ Новое сообщение добавлено на позицию <b>#{insert_idx + 1}</b>.",
            reply_markup=build_msg_menu_kb(data, insert_idx),
            parse_mode="HTML",
        )
        return

    if mode == "move_pos":
        try:
            target_pos = int(message.text.strip())
        except ValueError:
            await safe_send_text(message.chat.id, "❌ Введи целое число позиции, например: 6", parse_mode=None)
            return
        msgs = data["messages"]
        if isinstance(idx, int) and 0 <= idx < len(msgs):
            item = msgs.pop(idx)
            new_idx = max(0, min(target_pos - 1, len(msgs)))
            msgs.insert(new_idx, item)
            save_welcome(data)
            admin_state = None
            await safe_send_text(
                message.chat.id,
                f"✅ Сообщение перемещено на позицию <b>#{new_idx + 1}</b>.",
                reply_markup=build_msg_menu_kb(data, new_idx),
                parse_mode="HTML",
            )
        return

    if mode == "text":
        if isinstance(idx, int) and 0 <= idx < len(data["messages"]):
            raw = (message.text or "").strip()
            if raw == "-":
                data["messages"][idx]["text"] = ""
                save_welcome(data)
                admin_state = None
                await safe_send_text(
                    message.chat.id,
                    f"🗑 Текст для <b>Сообщения #{idx + 1}</b> удалён.",
                    reply_markup=build_msg_menu_kb(data, idx),
                    parse_mode="HTML",
                )
                return

            data["messages"][idx]["text"] = message.html_text or message.text
            save_welcome(data)
            admin_state = None
            await safe_send_text(
                message.chat.id,
                f"✅ Текст для <b>Сообщения #{idx + 1}</b> сохранён.",
                reply_markup=build_msg_menu_kb(data, idx),
                parse_mode="HTML",
            )
        return

    if mode == "media":
        if isinstance(idx, int) and 0 <= idx < len(data["messages"]):
            data["messages"][idx]["media_url"] = message.text.strip()
            save_welcome(data)
            admin_state = None
            await safe_send_text(
                message.chat.id,
                f"✅ Медиа для <b>Сообщения #{idx + 1}</b> сохранено.",
                reply_markup=build_msg_menu_kb(data, idx),
                parse_mode="HTML",
            )
        return

    if mode == "delay":
        try:
            sec = max(0, int(message.text.strip()))
        except ValueError:
            await safe_send_text(message.chat.id, "❌ Введи целое число секунд, например: 15", parse_mode=None)
            return
        if isinstance(idx, int) and 0 <= idx < len(data["messages"]):
            data["messages"][idx]["delay"] = sec
            save_welcome(data)
            admin_state = None
            await safe_send_text(
                message.chat.id,
                f"✅ Задержка <b>{sec} сек</b> сохранена.",
                reply_markup=build_msg_menu_kb(data, idx),
                parse_mode="HTML",
            )
        return

    if mode == "delete_after":
        try:
            sec = max(0, int(message.text.strip()))
        except ValueError:
            await safe_send_text(message.chat.id, "❌ Введи целое число секунд, например: 60 или 0", parse_mode=None)
            return
        if isinstance(idx, int) and 0 <= idx < len(data["messages"]):
            data["messages"][idx]["delete_after"] = sec
            save_welcome(data)
            admin_state = None
            info = f"<b>{sec} сек</b>" if sec > 0 else "<b>выключено (история сохраняется)</b>"
            await safe_send_text(
                message.chat.id,
                f"✅ Авто-удаление: {info}.",
                reply_markup=build_msg_menu_kb(data, idx),
                parse_mode="HTML",
            )
        return

    if mode == "buttons":
        raw = message.text.strip()
        buttons = []
        if raw != "-":
            for line in raw.split("\n"):
                if "|" in line:
                    b_text, b_url = line.split("|", 1)
                    if b_text.strip() and b_url.strip():
                        buttons.append({"text": b_text.strip(), "url": b_url.strip()})
        if isinstance(idx, int) and 0 <= idx < len(data["messages"]):
            data["messages"][idx]["buttons"] = buttons
            save_welcome(data)
            admin_state = None
            await safe_send_text(
                message.chat.id,
                f"✅ Кнопок сохранено: <b>{len(buttons)}</b>.",
                reply_markup=build_msg_menu_kb(data, idx),
                parse_mode="HTML",
            )
        return

    if mode == "fomo_text":
        data["fomo"]["text"] = message.html_text or message.text
        save_welcome(data)
        admin_state = None
        await safe_send_text(
            message.chat.id,
            "✅ Текст FOMO сохранён.",
            reply_markup=build_fomo_menu_kb(data),
            parse_mode=None,
        )
        return

    if mode == "fomo_delay":
        try:
            mins = max(0, int(message.text.strip()))
        except ValueError:
            await safe_send_text(message.chat.id, "❌ Введи целое число минут, например: 30", parse_mode=None)
            return
        data["fomo"]["delay"] = mins
        save_welcome(data)
        admin_state = None
        await safe_send_text(
            message.chat.id,
            f"✅ Задержка FOMO: <b>{mins} мин</b>.",
            reply_markup=build_fomo_menu_kb(data),
            parse_mode="HTML",
        )
        return


# --- ЛОГИКА ПРИВЕТСТВИЙ, АВТОПРИЁМА И ПОДПИСОК ---
async def run_auto_approve(update: ChatJoinRequest, delay_sec: int):
    user_id = update.from_user.id
    username = update.from_user.username or ""
    try:
        if delay_sec > 0:
            log(f"user={user_id} (@{username}): автоприём через {delay_sec} сек")
            await asyncio.sleep(delay_sec)
        await update.approve()
        log(f"user={user_id} (@{username}): заявка одобрена автоматически")
    except TelegramBadRequest as e:
        log(f"Не удалось одобрить заявку user={user_id}: {e}")
    except Exception as e:
        log(f"Ошибка автоприёма user={user_id}: {e}")
        asyncio.create_task(send_tech_alert("approve_err", "Ошибка автоприёма заявки", f"user={user_id}: {e}"))


@dp.chat_join_request()
async def handle_join_request(update: ChatJoinRequest):
    if update.chat.id != SOURCE_CHANNEL_ID:
        return

    settings = load_welcome()
    user = update.from_user
    name = user.first_name or ""
    username = user.username or ""

    aa = settings.get("auto_approve", {})
    if aa.get("enabled"):
        try:
            aa_delay = max(0, int(aa.get("delay") or 0))
        except (ValueError, TypeError):
            aa_delay = 0
        asyncio.create_task(run_auto_approve(update, aa_delay))

    if not settings.get("enabled", False):
        log(f"Заявка от user={user.id}, но приветствие выключено.")
        return

    messages = settings.get("messages", [])
    log(f"Новая заявка от user={user.id} (@{username}), шагов в цепочке: {len(messages)}")

    prompt_tpl = (settings.get("start_prompt_text") or "").strip()
    if prompt_tpl:
        try:
            prompt_msg = await safe_send_text(
                user.id,
                prompt_tpl.replace("{name}", name).replace("{username}", f"@{username}" if username else ""),
                parse_mode="HTML",
            )
            if prompt_msg:
                save_start_prompt_msg(user.id, prompt_msg.chat.id, prompt_msg.message_id)
        except Exception as e:
            log(f"Не удалось отправить стартовую подсказку user={user.id}: {e}")

    record_chain_start(user.id)
    asyncio.create_task(run_chain(user.id, name, username, messages))

    fomo = settings.get("fomo", {})
    if fomo.get("enabled") and fomo.get("delay", 0) > 0:
        pending = load_json(PENDING_FILE)
        pending[str(user.id)] = {
            "name": name,
            "username": username,
            "time": datetime.now(TZ).timestamp(),
        }
        save_json(PENDING_FILE, pending)
        asyncio.create_task(
            run_fomo(user.id, name, username, float(fomo["delay"]) * 60, fomo.get("text", ""))
        )


@dp.chat_member()
async def handle_chat_member_changes(update: ChatMemberUpdated):
    if update.chat.id != SOURCE_CHANNEL_ID:
        return

    old_status = update.old_chat_member.status
    new_status = update.new_chat_member.status
    user = update.new_chat_member.user

    active_statuses = {"member", "restricted"}
    left_statuses = {"left", "kicked"}

    if old_status not in active_statuses and new_status in active_statuses:
        record_channel_join(user.id)
        log(f"Канал: зашёл user={user.id}")
        uid_str = str(user.id)
        pending = load_json(PENDING_FILE)
        if uid_str in pending:
            del pending[uid_str]
            save_json(PENDING_FILE, pending)
    elif old_status in active_statuses and new_status in left_statuses:
        record_channel_leave(user.id)
        log(f"Канал: вышел user={user.id}")


async def run_chain(user_id: int, name: str, username: str, messages: list):
    total = len(messages)
    sent_ok = 0
    try:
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

            ok = await send_msg(
                user_id,
                msg,
                name,
                username,
                step_label=f"шаг #{step_num}/{total}",
                track_stats=True,
                step_num=step_num,
            )
            if ok:
                sent_ok += 1

        log(f"user={user_id}: цепочка завершена (доставлено шагов: {sent_ok}/{total})")
    except Exception as e:
        log(f"КРИТИЧЕСКАЯ ОШИБКА цепочки user={user_id}: {e}")
        asyncio.create_task(send_tech_alert(f"chain_crash_{user_id}", "Упала цепочка отправки", f"user={user_id}: {e}"))


async def run_fomo(user_id: int, name: str, username: str, delay: float, text: str):
    await asyncio.sleep(max(0.0, delay))
    pending = load_json(PENDING_FILE)
    if str(user_id) in pending:
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🔥 Занять место", url=INVITE_LINK)]]
        )
        try:
            await safe_send_text(user_id, (text or "").replace("{name}", name), reply_markup=kb, parse_mode="HTML")
            log(f"user={user_id}: FOMO отправлено")
        except TelegramForbiddenError:
            log(f"user={user_id}: FOMO пропущено, личка закрыта")
            record_user_blocked(user_id)
        except Exception as e:
            log(f"Ошибка FOMO user={user_id}: {e}")
            asyncio.create_task(send_tech_alert("fomo_err", "Ошибка отправки FOMO", f"user={user_id}: {e}"))
        pending.pop(str(user_id), None)
        save_json(PENDING_FILE, pending)


# --- HTTP API ---
async def handle_get_welcome(request):
    return web.json_response(load_welcome(), headers={"Access-Control-Allow-Origin": "*"})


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
        if not isinstance(data, dict):
            return web.json_response(
                {"status": "error", "message": "Invalid JSON object"},
                status=400,
                headers={"Access-Control-Allow-Origin": "*"},
            )
        save_welcome(data)
        return web.json_response({"status": "ok"}, headers={"Access-Control-Allow-Origin": "*"})
    except Exception as e:
        log(f"Ошибка API /api/welcome: {e}")
        asyncio.create_task(send_tech_alert("api_save_welcome", "Ошибка API POST /api/welcome", str(e)))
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
        if user_id is None or int(user_id) != ADMIN_ID:
            return web.json_response(
                {"status": "error"},
                status=403,
                headers={"Access-Control-Allow-Origin": "*"},
            )
        ok = await send_msg(ADMIN_ID, msg_data, "Тест", "test", step_label="api_test")
        if not ok:
            return web.json_response(
                {"status": "error", "message": "Не удалось отправить сообщение"},
                status=500,
                headers={"Access-Control-Allow-Origin": "*"},
            )
        return web.json_response({"status": "ok"}, headers={"Access-Control-Allow-Origin": "*"})
    except Exception as e:
        log(f"Ошибка API /api/test: {e}")
        asyncio.create_task(send_tech_alert("api_test", "Ошибка API POST /api/test", str(e)))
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

    report_task = asyncio.create_task(daily_7am_reporter())

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        log("Бот запущен и готов к работе")
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    except Exception as e:
        log(f"КРИТИЧЕСКИЙ СБОЙ POLLING: {e}")
        await send_tech_alert("polling_crash", "Сбой основного цикла бота", str(e))
        raise
    finally:
        report_task.cancel()
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
