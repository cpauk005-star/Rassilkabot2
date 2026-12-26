import asyncio
from datetime import date, datetime, timezone, timedelta
import io
import logging
from logging.handlers import RotatingFileHandler
import random
import re
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message,
    CallbackQuery,
    BufferedInputFile,
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)

from config import BOT_TOKEN, ADMIN_IDS, API_ID, API_HASH, BASE_DIR
from state import BotState, AccountProfile, DEFAULT_TEMPLATE_COUNT, _parse_hhmm
from telethon_worker import WorkerManager, parse_proxy_string, is_proxy_or_connection_error

LOG_FILE = BASE_DIR / "bot.log"
PROXY_WARN_DAYS = 2
MSK_TZ = timezone(timedelta(hours=3))


def setup_logging() -> logging.Logger:
    logger = logging.getLogger("tg_sender_bot")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    if not logger.handlers:
        formatter = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        file_handler = RotatingFileHandler(
            LOG_FILE,
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)

        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)

        logger.addHandler(file_handler)
        logger.addHandler(stream_handler)

    return logger


logger = setup_logging()

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
state_data = BotState.load()
workers = WorkerManager()

broadcast_tasks: dict[str, asyncio.Task] = {}
qr_tasks: dict[str, asyncio.Task] = {}
proxy_watch_task: asyncio.Task | None = None


class Form(StatesGroup):
    waiting_phone = State()
    waiting_code = State()
    waiting_2fa = State()
    waiting_usernames_replace = State()
    waiting_usernames_append = State()
    waiting_template_messages = State()
    waiting_delays = State()
    waiting_daily_limit = State()
    waiting_active_hours = State()
    waiting_channel_link = State()
    waiting_proxy = State()
    waiting_proxy_expiry = State()
    waiting_profile_name = State()
    waiting_profile_rename = State()


def is_admin_msg(message: Message) -> bool:
    return message.from_user is not None and message.from_user.id in ADMIN_IDS


def is_admin_cb(callback: CallbackQuery) -> bool:
    return callback.from_user is not None and callback.from_user.id in ADMIN_IDS


def active_profile() -> AccountProfile:
    return state_data.get_active()


def is_task_active(profile_name: str) -> bool:
    prof = state_data.profiles.get(profile_name)
    task = broadcast_tasks.get(profile_name)
    return bool((prof and prof.is_running) or (task is not None and not task.done()))


async def extract_usernames_text(message: Message) -> str:
    if message.document:
        doc = message.document
        file_name = (doc.file_name or "").lower()
        if not file_name.endswith(".txt"):
            raise ValueError("Поддерживаются только файлы .txt")
        file_info = await bot.get_file(doc.file_id)
        if not file_info.file_path:
            raise ValueError("Не удалось получить путь к файлу")
        buf = await bot.download_file(file_info.file_path)
        if buf is None:
            raise ValueError("Не удалось скачать файл")
        return buf.read().decode("utf-8", errors="ignore")
    return message.text or ""


def main_menu() -> ReplyKeyboardMarkup:
    prof = active_profile()
    active = is_task_active(prof.name)
    toggle_btn = (
        "⏸ Пауза"
        if (active and not prof.is_paused)
        else ("▶️ Продолжить" if active else "▶️ Начать рассылку")
    )
    row_run = [KeyboardButton(text=toggle_btn)]
    if active or prof.is_paused:
        row_run.append(KeyboardButton(text="⏹ Остановить рассылку"))
    row_run.append(KeyboardButton(text="📊 Статус"))

    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=f"🔄 Профили (сейчас: {prof.name})"), KeyboardButton(text="📊 Все профили")],
            [KeyboardButton(text="📱 Подключить профиль"), KeyboardButton(text="🌐 Прокси")],
            [KeyboardButton(text="👥 Список юзернеймов"), KeyboardButton(text="✉️ Шаблоны (3)")],
            [KeyboardButton(text="⏱ Настроить интервал"), KeyboardButton(text="📈 Лимит/день")],
            [KeyboardButton(text="🕒 Окно (МСК)"), KeyboardButton(text="📢 Канал для пересылки")],
            [KeyboardButton(text="🛡 Спамблок"), KeyboardButton(text="📄 Лог")],
            row_run,
        ],
        resize_keyboard=True,
    )


def connect_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🔢 Вход по коду"), KeyboardButton(text="📷 Вход по QR")],
            [KeyboardButton(text="⬅️ Назад")],
        ],
        resize_keyboard=True,
    )


def profiles_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="➕ Новый профиль"), KeyboardButton(text="⬅️ Назад")],
        ],
        resize_keyboard=True,
    )


def usernames_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🔁 Заменить список"), KeyboardButton(text="➕ Дозагрузить в конец")],
            [KeyboardButton(text="⬅️ Назад")],
        ],
        resize_keyboard=True,
    )


def templates_keyboard(prof: AccountProfile) -> InlineKeyboardMarkup:
    prof.sync_templates()
    rows: list[list[InlineKeyboardButton]] = []
    for idx in range(DEFAULT_TEMPLATE_COUNT):
        cnt = len(prof.templates[idx])
        mark = "✅ " if idx == prof.active_template_index else ""
        rows.append([
            InlineKeyboardButton(
                text=f"{mark}Шаблон {idx + 1} ({cnt} строк) — изменить",
                callback_data=f"tpl_edit:{idx}",
            )
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_profiles_text_and_kb(mode: str = "select") -> tuple[str, InlineKeyboardMarkup]:
    changed = False
    for p in state_data.profiles.values():
        if p.reset_queue_if_completed():
            changed = True
    if changed:
        state_data.save()

    lines = []
    rows: list[list[InlineKeyboardButton]] = []

    for pname, p in state_data.profiles.items():
        mark = " ✅" if pname == state_data.active_profile else ""
        run = " [идёт]" if is_task_active(pname) else ""
        tpl_cnt = len(p.non_empty_templates())
        px = "🌐" if p.proxy else "⚪️"
        lines.append(
            f"• {px} {pname}{mark}{run} — шаблонов: {tpl_cnt}/{DEFAULT_TEMPLATE_COUNT}, юзеров: {len(p.usernames)}"
        )

        if mode == "delete":
            rows.append([
                InlineKeyboardButton(
                    text=f"🗑 Удалить {pname}",
                    callback_data=f"prof_del_ask:{pname}",
                )
            ])
        elif mode == "rename":
            rows.append([
                InlineKeyboardButton(
                    text=f"✏️ Переименовать {pname}",
                    callback_data=f"prof_ren:{pname}",
                )
            ])
        else:
            rows.append([
                InlineKeyboardButton(
                    text=f"{'✅ ' if pname == state_data.active_profile else ''}{pname}{run}",
                    callback_data=f"prof_sel:{pname}",
                )
            ])

    nav_row: list[InlineKeyboardButton] = []
    if mode != "select":
        nav_row.append(InlineKeyboardButton(text="⬅️ К выбору", callback_data="prof_mode:select"))
    if mode != "rename":
        nav_row.append(InlineKeyboardButton(text="✏️ Переименовать", callback_data="prof_mode:rename"))
    if mode != "delete":
        nav_row.append(InlineKeyboardButton(text="🗑 Удаление", callback_data="prof_mode:delete"))
    rows.append(nav_row)

    headers = {
        "select": "Выбери профиль кнопкой (🌐 — есть прокси):",
        "rename": "Режим переименования — выбери профиль:",
        "delete": "Режим удаления — выбери профиль для подтверждения:",
    }
    text = f"{headers.get(mode, headers['select'])}\n" + "\n".join(lines)
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def notify_admin(text: str) -> None:
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text)
        except Exception as e:
            logger.warning("Не удалось отправить уведомление админу %s: %s", admin_id, e)


async def proxy_expiry_watcher() -> None:
    while True:
        try:
            today_str = date.today().isoformat()
            changed = False
            for prof in state_data.profiles.values():
                if not prof.proxy or not prof.proxy_expires_at:
                    continue
                days = prof.proxy_days_left()
                if days is not None and days <= PROXY_WARN_DAYS and prof.proxy_warned_date != today_str:
                    prof.proxy_warned_date = today_str
                    changed = True
                    if days < 0:
                        msg = f"[{prof.name}] 🚨 Прокси истёк {-days} дн. назад (до {prof.proxy_expires_at})!"
                    elif days == 0:
                        msg = f"[{prof.name}] ⚠️ Прокси истекает сегодня ({prof.proxy_expires_at})!"
                    else:
                        msg = f"[{prof.name}] ⚠️ Прокси скоро закончится: осталось {days} дн. (до {prof.proxy_expires_at})."
                    await notify_admin(msg)
            if changed:
                state_data.save()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("Ошибка в proxy_expiry_watcher: %s", e)
        await asyncio.sleep(3600)


async def run_qr_login(profile_name: str, chat_id: int, state: FSMContext) -> None:
    prof = state_data.ensure_profile(profile_name)
    try:
        import qrcode

        worker = await workers.sync_proxy(prof.name, prof.proxy)
        qr_url = await worker.start_qr_login()

        qr_img = qrcode.make(qr_url)
        buf = io.BytesIO()
        qr_img.save(buf, format="PNG")
        buf.seek(0)

        photo = BufferedInputFile(buf.getvalue(), filename=f"qr_{prof.name}.png")
        await bot.send_photo(
            chat_id=chat_id,
            photo=photo,
            caption=(
                f"[{prof.name}] Открой Telegram на телефоне → "
                "<b>Настройки → Устройства → Подключить устройство</b> и сканируй QR.\n"
                "Жду подтверждения 90 сек..."
            ),
            parse_mode="HTML",
        )

        status = await worker.wait_qr_login(timeout=90.0)
        if status == "ok":
            logger.info("[%s] Аккаунт подключён по QR", prof.name)
            await bot.send_message(
                chat_id=chat_id,
                text=f"✅ Профиль <b>{prof.name}</b> подключён по QR-коду!",
                parse_mode="HTML",
                reply_markup=main_menu(),
            )
        elif status == "2fa_required":
            state_data.active_profile = prof.name
            await state.set_state(Form.waiting_2fa)
            await bot.send_message(
                chat_id=chat_id,
                text=f"[{prof.name}] QR подтверждён, но включена 2FA. Введи облачный пароль:",
            )
        else:
            await bot.send_message(
                chat_id=chat_id,
                text=f"[{prof.name}] ⏱ Время сканирования вышло. Открой «📱 Подключить профиль» и попробуй снова.",
                reply_markup=main_menu(),
            )
    except asyncio.CancelledError:
        logger.info("[%s] Ожидание QR-входа отменено", prof.name)
        raise
    except Exception as e:
        logger.error("[%s] Ошибка входа по QR: %s", prof.name, e)
        await bot.send_message(
            chat_id=chat_id,
            text=f"[{prof.name}] ❌ Не удалось войти по QR: {e}",
            reply_markup=main_menu(),
        )
    finally:
        qr_tasks.pop(profile_name, None)


async def run_broadcast(profile_name: str) -> None:
    prof = state_data.ensure_profile(profile_name)
    worker = await workers.sync_proxy(profile_name, prof.proxy)
    prof.is_running = True
    prof.is_paused = False
    prof.sync_daily_counter()
    state_data.save()
    logger.info("[%s] Старт рассылки (юзеров: %d, прокси: %s)", prof.name, len(prof.usernames), prof.proxy_label())

    try:
        if not API_ID or not API_HASH:
            prof.is_running = False
            state_data.save()
            logger.error("[%s] Не заданы API_ID или API_HASH", prof.name)
            await notify_admin(f"[{prof.name}] ❌ Не заданы API_ID или API_HASH в файле .env.")
            return

        if prof.daily_limit > 0 and prof.daily_sent_count >= prof.daily_limit:
            prof.is_running = False
            prof.is_paused = True
            state_data.save()
            await notify_admin(
                f"[{prof.name}] ⛔️ Достигнут суточный лимит ({prof.daily_limit_label()}). "
                "Запуск отложен до завтра или увеличь лимит кнопкой «📈 Лимит/день»."
            )
            return

        try:
            authorized = await worker.is_authorized()
        except Exception as e:
            prof.is_running = False
            prof.last_error = str(e)
            state_data.save()
            if is_proxy_or_connection_error(e):
                logger.error("[%s] Прокси недоступен при старте: %s", prof.name, e)
                await notify_admin(
                    f"[{prof.name}] ❌ Не удалось подключиться через прокси ({prof.proxy_label()}).\n"
                    f"Проверь, не истёк ли срок аренды прокси и верны ли данные.\nДетали: {e}"
                )
            else:
                logger.error("[%s] Ошибка подключения при старте: %s", prof.name, e)
                await notify_admin(f"[{prof.name}] ❌ Ошибка подключения: {e}")
            return

        if not authorized:
            prof.is_running = False
            state_data.save()
            logger.warning("[%s] Аккаунт не авторизован", prof.name)
            await notify_admin(
                f"[{prof.name}] ❌ Аккаунт не авторизован. Нажми «📱 Подключить профиль»."
            )
            return

        if not prof.usernames:
            prof.is_running = False
            state_data.save()
            await notify_admin(f"[{prof.name}] ❌ Список юзернеймов пуст.")
            return

        tpl_pool = prof.non_empty_templates()
        if not tpl_pool and not prof.channel_post_link:
            prof.is_running = False
            state_data.save()
            await notify_admin(f"[{prof.name}] ❌ Не заданы ни шаблоны сообщений, ни ссылка на пост канала.")
            return

        notified_outside_hours = False

        while prof.current_index < len(prof.usernames):
            if not prof.is_running:
                break

            while prof.is_paused and prof.is_running:
                await asyncio.sleep(2)

            if not prof.is_running:
                break

            if not prof.is_within_active_hours():
                if not notified_outside_hours:
                    notified_outside_hours = True
                    now_msk = datetime.now(MSK_TZ).strftime("%H:%M")
                    await notify_admin(
                        f"[{prof.name}] 🕒 Сейчас {now_msk} МСК — вне окна активности ({prof.active_hours_label()}). "
                        "Жду начала разрешённого времени..."
                    )
                await asyncio.sleep(30)
                continue
            elif notified_outside_hours:
                notified_outside_hours = False
                await notify_admin(f"[{prof.name}] 🕒 Окно активности открылось — продолжаю рассылку.")

            prof.sync_daily_counter()
            if prof.daily_limit > 0 and prof.daily_sent_count >= prof.daily_limit:
                prof.is_running = False
                prof.is_paused = True
                state_data.save()
                logger.info("[%s] Достигнут суточный лимит %d", prof.name, prof.daily_limit)
                await notify_admin(
                    f"[{prof.name}] 🛑 Достигнут суточный лимит ({prof.daily_limit_label()}). "
                    "Рассылка поставлена на паузу."
                )
                return

            username = prof.usernames[prof.current_index]
            tpl_pool = prof.non_empty_templates()
            chosen_messages = random.choice(tpl_pool) if tpl_pool else []

            status, detail = await worker.send_to_user(
                username=username,
                messages=chosen_messages,
                channel_post_link=prof.channel_post_link,
                msg_delay_min=prof.msg_delay_min,
                msg_delay_max=prof.msg_delay_max,
                notify=notify_admin,
            )

            if not prof.is_running:
                break

            if status == "sent":
                prof.sent_count += 1
                prof.daily_sent_count += 1
                prof.current_index += 1
                state_data.save()
                logger.info("[%s] %s (лимит: %s)", prof.name, detail, prof.daily_limit_label())
            elif status == "skipped":
                prof.skipped_count += 1
                prof.current_index += 1
                state_data.save()
                logger.warning("[%s] Пропущен: %s", prof.name, detail)
                await notify_admin(f"[{prof.name}] ⏭ Пропущен: {detail}")
            elif status == "proxy_error":
                prof.is_running = False
                prof.is_paused = True
                prof.last_error = detail
                state_data.save()
                logger.error("[%s] Сбой прокси: %s", prof.name, detail)
                await notify_admin(
                    f"[{prof.name}] 🛑 Рассылка остановлена — проблема с прокси ({prof.proxy_label()})!\n"
                    f"Остановился на: {username}\n"
                    f"Возможно, закончилась аренда прокси.\nДетали: {detail}"
                )
                return
            elif status == "spam_stop":
                prof.is_running = False
                prof.is_paused = True
                prof.last_error = detail
                state_data.save()
                logger.error("[%s] Спам-стоп на %s: %s", prof.name, username, detail)
                await notify_admin(
                    f"[{prof.name}] 🛑 Рассылка приостановлена из-за спамблока (после проверок @SpamBot).\n"
                    f"Остановился на: {username}\n\nОтвет @SpamBot:\n{detail[:1000]}"
                )
                return

            if prof.current_index < len(prof.usernames) and prof.is_running:
                delay = random.uniform(prof.user_delay_min, prof.user_delay_max)
                await notify_admin(
                    f"[{prof.name}] ✅ {detail} (сегодня: {prof.daily_limit_label()}). "
                    f"Пауза {int(delay)} сек до следующего..."
                )
                elapsed = 0.0
                while elapsed < delay and prof.is_running:
                    while prof.is_paused and prof.is_running:
                        await asyncio.sleep(2)
                    step = min(2.0, delay - elapsed)
                    await asyncio.sleep(step)
                    elapsed += step

        if prof.is_running:
            final_sent = prof.sent_count
            final_skipped = prof.skipped_count
            prof.is_running = False
            prof.usernames = []
            prof.current_index = 0
            prof.sent_count = 0
            prof.skipped_count = 0
            prof.is_paused = False
            state_data.save()
            logger.info("[%s] Рассылка завершена (sent=%d, skipped=%d)", prof.name, final_sent, final_skipped)
            await notify_admin(
                f"[{prof.name}] 🏁 Рассылка завершена!\n"
                f"Отправлено: {final_sent}\n"
                f"Пропущено: {final_skipped}\n"
                f"Очередь юзернеймов сброшена, шаблоны, прокси и ссылка на пост сохранены."
            )
    except asyncio.CancelledError:
        logger.info("[%s] Задача рассылки отменена", prof.name)
        prof.is_running = False
        prof.is_paused = False
        state_data.save()
        raise
    except Exception as e:
        logger.exception("[%s] Критическая ошибка в run_broadcast: %s", prof.name, e)
        prof.last_error = str(e)
        await notify_admin(f"[{prof.name}] ❌ Ошибка рассылки: {e}")
    finally:
        prof.is_running = False
        state_data.save()


@dp.startup()
async def on_startup() -> None:
    global proxy_watch_task
    proxy_watch_task = asyncio.create_task(proxy_expiry_watcher())
    logger.info(
        "Бот запущен. Профилей: %d, активный: %s",
        len(state_data.profiles),
        state_data.active_profile,
    )


@dp.shutdown()
async def on_shutdown() -> None:
    logger.info("Завершение работы бота, отменяю активные задачи...")
    if proxy_watch_task and not proxy_watch_task.done():
        proxy_watch_task.cancel()

    tasks = [
        t
        for t in list(broadcast_tasks.values()) + list(qr_tasks.values())
        if t and not t.done()
    ]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    broadcast_tasks.clear()
    qr_tasks.clear()

    for prof in state_data.profiles.values():
        prof.is_running = False
        prof.is_paused = False
    state_data.save()

    await workers.disconnect_all()
    await bot.session.close()
    logger.info("Все клиенты Telethon отключены, состояние сохранено.")


@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        uid = message.from_user.id if message.from_user else "неизвестен"
        await message.answer(
            f"Доступ ограничен. Для проверки/работы нужен доступ администратора (ваш ID: <code>{uid}</code>).",
            parse_mode="HTML",
        )
        return
    await state.clear()
    prof = active_profile()
    try:
        worker = await workers.sync_proxy(prof.name, prof.proxy)
        authorized = await worker.is_authorized()
        status_word = "подключён" if authorized else "не авторизован"
    except Exception as e:
        status_word = f"ошибка прокси/сети ({e})"
    await message.answer(
        f"Активный профиль: <b>{prof.name}</b> ({status_word}).\n"
        f"Прокси: <b>{prof.proxy_label()}</b>\n"
        f"Суточный лимит: <b>{prof.daily_limit_label()}</b>\n"
        f"Окно активности: <b>{prof.active_hours_label()}</b>\n"
        "Выбери действие в меню:",
        parse_mode="HTML",
        reply_markup=main_menu(),
    )


@dp.message(F.text == "📊 Все профили")
async def btn_all_profiles_summary(message: Message) -> None:
    if not is_admin_msg(message):
        return
    now_msk = datetime.now(MSK_TZ).strftime("%H:%M")
    blocks: list[str] = [f"<b>Сводка по всем профилям</b> (сейчас {now_msk} МСК):\n"]
    for pname, p in state_data.profiles.items():
        p.sync_daily_counter()
        active_flag = is_task_active(pname)
        if active_flag and not p.is_paused:
            run_icon = "🟢 идёт"
        elif active_flag and p.is_paused:
            run_icon = "🟡 пауза"
        elif p.is_paused:
            run_icon = "⏸ остановлен"
        else:
            run_icon = "⚪️ стоп"

        cur_mark = " ⭐️" if pname == state_data.active_profile else ""
        err_line = f"\n   ⚠️ Ошибка: {p.last_error[:80]}" if p.last_error else ""
        blocks.append(
            f"<b>{pname}</b>{cur_mark} — {run_icon}\n"
            f"   🌐 {p.proxy_label()}\n"
            f"   📈 Лимит: {p.daily_limit_label()} | 🕒 {p.active_hours_label()}\n"
            f"   👥 Прогресс: {p.current_index}/{len(p.usernames)} (отпр: {p.sent_count}, проп: {p.skipped_count})"
            f"{err_line}"
        )

    text = "\n\n".join(blocks)
    if len(text) > 4000:
        for i in range(0, len(text), 4000):
            await message.answer(text[i : i + 4000], parse_mode="HTML", reply_markup=main_menu())
    else:
        await message.answer(text, parse_mode="HTML", reply_markup=main_menu())


@dp.message(F.text.startswith("🔄 Профили"))
async def btn_profiles(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    await state.clear()
    text, kb = build_profiles_text_and_kb(mode="select")
    await message.answer("Управление профилями:", reply_markup=profiles_menu())
    await message.answer(text, reply_markup=kb)


@dp.callback_query(F.data.startswith("prof_sel:"))
async def cb_select_profile(callback: CallbackQuery) -> None:
    if not is_admin_cb(callback) or not callback.message or not callback.data:
        return
    name = callback.data.split(":", 1)[1]
    if name not in state_data.profiles:
        await callback.answer("Профиль не найден", show_alert=True)
        return
    state_data.active_profile = name
    state_data.save()

    text, kb = build_profiles_text_and_kb(mode="select")
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.message.answer(
        f"✅ Переключено на профиль <b>{name}</b>.",
        parse_mode="HTML",
        reply_markup=main_menu(),
    )
    await callback.answer(f"Выбран {name}")


@dp.callback_query(F.data.startswith("prof_mode:"))
async def cb_profile_mode(callback: CallbackQuery) -> None:
    if not is_admin_cb(callback) or not callback.message or not callback.data:
        return
    mode = callback.data.split(":", 1)[1]
    text, kb = build_profiles_text_and_kb(mode=mode)
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data.startswith("prof_ren:"))
async def cb_rename_profile(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin_cb(callback) or not callback.message or not callback.data:
        return
    name = callback.data.split(":", 1)[1]
    if name not in state_data.profiles:
        await callback.answer("Профиль не найден", show_alert=True)
        return
    if is_task_active(name):
        await callback.answer("Сначала останови рассылку для этого профиля", show_alert=True)
        return

    await state.set_state(Form.waiting_profile_rename)
    await state.update_data(rename_target=name)
    await callback.message.answer(
        f"Введи новое название для профиля <b>{name}</b> (латиница, цифры, _, -; до 32 символов):",
        parse_mode="HTML",
    )
    await callback.answer()


@dp.message(Form.waiting_profile_rename)
async def process_rename_profile(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    data = await state.get_data()
    old_name = data.get("rename_target", "")
    new_name = (message.text or "").strip()

    if not re.match(r"^[A-Za-z0-9_-]{1,32}$", new_name):
        await message.answer("Неверный формат. Используй только латиницу, цифры, _ или - (до 32 символов):")
        return
    if old_name not in state_data.profiles:
        await state.clear()
        await message.answer("Исходный профиль больше не существует.", reply_markup=main_menu())
        return
    if old_name != new_name and new_name in state_data.profiles:
        await message.answer(f"Профиль «{new_name}» уже существует. Введи другое имя:")
        return
    if is_task_active(old_name):
        await state.clear()
        await message.answer("Нельзя переименовать профиль во время активной рассылки.", reply_markup=main_menu())
        return

    await workers.rename(old_name, new_name)
    state_data.rename_profile(old_name, new_name)
    state_data.save()

    task = broadcast_tasks.pop(old_name, None)
    if task is not None:
        broadcast_tasks[new_name] = task

    logger.info("Профиль переименован: %s -> %s", old_name, new_name)
    await state.clear()
    await message.answer(
        f"✅ Профиль переименован: <b>{old_name}</b> → <b>{new_name}</b>.",
        parse_mode="HTML",
        reply_markup=main_menu(),
    )


@dp.callback_query(F.data.startswith("prof_del_ask:"))
async def cb_delete_profile_ask(callback: CallbackQuery) -> None:
    if not is_admin_cb(callback) or not callback.message or not callback.data:
        return
    name = callback.data.split(":", 1)[1]
    if name not in state_data.profiles:
        await callback.answer("Профиль не найден", show_alert=True)
        return

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Да, удалить", callback_data=f"prof_del_ok:{name}"),
                InlineKeyboardButton(text="❌ Отмена", callback_data="prof_mode:select"),
            ]
        ]
    )
    await callback.message.edit_text(
        f"Подтверди удаление профиля <b>{name}</b> (очередь, прокси и шаблоны будут удалены):",
        parse_mode="HTML",
        reply_markup=kb,
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("prof_del_ok:"))
async def cb_delete_profile_confirm(callback: CallbackQuery) -> None:
    if not is_admin_cb(callback) or not callback.message or not callback.data:
        return
    name = callback.data.split(":", 1)[1]
    if name not in state_data.profiles:
        await callback.answer("Профиль не найден", show_alert=True)
        return

    task = broadcast_tasks.pop(name, None)
    if task is not None and not task.done():
        task.cancel()
    qr_task = qr_tasks.pop(name, None)
    if qr_task is not None and not qr_task.done():
        qr_task.cancel()

    await workers.remove(name)
    state_data.delete_profile(name)
    state_data.save()
    logger.info("Профиль удалён: %s", name)

    text, kb = build_profiles_text_and_kb(mode="select")
    await callback.message.edit_text(text, reply_markup=kb)
    await callback.message.answer(
        f"🗑 Профиль «{name}» удалён. Активный: <b>{state_data.active_profile}</b>.",
        parse_mode="HTML",
        reply_markup=main_menu(),
    )
    await callback.answer(f"Удалён {name}")


@dp.message(F.text == "⬅️ Назад")
async def btn_back(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    await state.clear()
    await message.answer("Главное меню:", reply_markup=main_menu())


@dp.message(F.text == "➕ Новый профиль")
async def btn_new_profile(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    await state.set_state(Form.waiting_profile_name)
    await message.answer("Введи название нового профиля (латиница, цифры, _, -), например: acc2")


@dp.message(Form.waiting_profile_name)
async def process_new_profile(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    raw = (message.text or "").strip()
    if not re.match(r"^[A-Za-z0-9_-]{1,32}$", raw):
        await message.answer("Неверный формат. Используй только латиницу, цифры, _ или - (до 32 символов):")
        return
    state_data.ensure_profile(raw)
    state_data.active_profile = raw
    state_data.save()
    logger.info("Создан профиль: %s", raw)
    await state.clear()
    await message.answer(
        f"✅ Создан и выбран профиль <b>{raw}</b>.\n"
        "Сначала добавь ему прокси через «🌐 Прокси», потом подключи аккаунт через «📱 Подключить профиль».",
        parse_mode="HTML",
        reply_markup=main_menu(),
    )


@dp.message(F.text == "🌐 Прокси")
async def btn_proxy(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    prof = active_profile()
    if is_task_active(prof.name):
        await message.answer(f"[{prof.name}] Сначала останови рассылку, чтобы сменить прокси.")
        return
    await state.set_state(Form.waiting_proxy)
    await message.answer(
        f"[{prof.name}] Текущий прокси: <b>{prof.proxy_label()}</b>\n\n"
        "Отправь SOCKS5-прокси в одном из форматов:\n"
        "• <code>host:port:login:password</code>\n"
        "• <code>socks5://login:password@host:port</code>\n"
        "• отправь <code>-</code> чтобы удалить прокси (работать напрямую)",
        parse_mode="HTML",
    )


@dp.message(Form.waiting_proxy)
async def process_proxy(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    prof = active_profile()
    raw = (message.text or "").strip()

    if raw == "-":
        prof.proxy = ""
        prof.proxy_expires_at = ""
        prof.proxy_warned_date = ""
        state_data.save()
        await workers.sync_proxy(prof.name, "")
        await state.clear()
        await message.answer(
            f"[{prof.name}] ⚪️ Прокси удалён. Профиль будет работать напрямую.",
            reply_markup=main_menu(),
        )
        return

    try:
        parse_proxy_string(raw)
    except Exception as e:
        await message.answer(
            f"❌ Ошибка формата прокси: {e}\nПопробуй ещё раз (или отправь <code>-</code> для удаления):",
            parse_mode="HTML",
        )
        return

    prof.proxy = raw
    prof.proxy_warned_date = ""
    state_data.save()
    await message.answer(f"[{prof.name}] Проверяю подключение через прокси...")

    try:
        worker = await workers.sync_proxy(prof.name, raw)
        await worker.ensure_connected()
        logger.info("[%s] Прокси обновлён и проверен: %s", prof.name, prof.proxy_label())
        status_note = f"✅ Прокси работает: <b>{prof.proxy_label()}</b>"
    except Exception as e:
        logger.warning("[%s] Прокси сохранён, но не ответил при проверке: %s", prof.name, e)
        status_note = f"⚠️ Прокси сохранён (<b>{prof.proxy_label()}</b>), но проверка не прошла:\n{e}"

    await state.set_state(Form.waiting_proxy_expiry)
    await message.answer(
        f"[{prof.name}] {status_note}\n\n"
        "До какой даты оплачен прокси? Введи в формате <code>ГГГГ-ММ-ДД</code> (например, <code>2027-01-25</code>) "
        "или отправь <code>-</code> чтобы пропустить:",
        parse_mode="HTML",
    )


@dp.message(Form.waiting_proxy_expiry)
async def process_proxy_expiry(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    prof = active_profile()
    raw = (message.text or "").strip()

    if raw == "-":
        prof.proxy_expires_at = ""
        prof.proxy_warned_date = ""
        state_data.save()
        await state.clear()
        await message.answer(
            f"[{prof.name}] Готово. Прокси: <b>{prof.proxy_label()}</b>",
            parse_mode="HTML",
            reply_markup=main_menu(),
        )
        return

    try:
        date.fromisoformat(raw)
    except ValueError:
        await message.answer(
            "Неверный формат. Введи дату как <code>2027-01-25</code> или отправь <code>-</code>:",
            parse_mode="HTML",
        )
        return

    prof.proxy_expires_at = raw
    prof.proxy_warned_date = ""
    state_data.save()
    await state.clear()
    await message.answer(
        f"[{prof.name}] ✅ Дата окончания сохранена. Прокси: <b>{prof.proxy_label()}</b>",
        parse_mode="HTML",
        reply_markup=main_menu(),
    )


@dp.message(F.text == "📱 Подключить профиль")
async def btn_connect(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    prof = active_profile()
    if is_task_active(prof.name):
        await message.answer(f"[{prof.name}] Сначала останови рассылку для этого профиля.")
        return
    await state.clear()
    await message.answer(
        f"[{prof.name}] Выбери способ входа в аккаунт:",
        reply_markup=connect_menu(),
    )


@dp.message(F.text == "🔢 Вход по коду")
async def btn_connect_code(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    prof = active_profile()
    await state.set_state(Form.waiting_phone)
    await message.answer(f"[{prof.name}] Введи номер телефона в формате +79991234567:")


@dp.message(F.text == "📷 Вход по QR")
async def btn_qr_login(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message) or not message.chat:
        return
    prof = active_profile()
    if is_task_active(prof.name):
        await message.answer(f"[{prof.name}] Сначала останови рассылку для этого профиля.")
        return

    existing_qr = qr_tasks.get(prof.name)
    if existing_qr is not None and not existing_qr.done():
        await message.answer(f"[{prof.name}] QR-вход уже запущен, подожди завершения.")
        return

    await state.clear()
    await message.answer(
        f"[{prof.name}] Генерирую QR-код (прокси: {prof.proxy_label()})...",
        reply_markup=main_menu(),
    )
    qr_tasks[prof.name] = asyncio.create_task(run_qr_login(prof.name, message.chat.id, state))


@dp.message(Form.waiting_phone)
async def process_phone(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    phone = (message.text or "").strip()
    if not re.match(r"^\+\d{7,15}$", phone):
        await message.answer("Неверный формат. Введи номер в формате +79991234567:")
        return
    prof = active_profile()
    try:
        worker = await workers.sync_proxy(prof.name, prof.proxy)
        await worker.send_login_code(phone)
        await state.set_state(Form.waiting_code)
        await message.answer(f"[{prof.name}] Код отправлен. Введи код через пробел, например: 1 2 3 4 5")
    except Exception as e:
        logger.error("[%s] Ошибка отправки кода: %s", prof.name, e)
        await message.answer(f"Ошибка отправки кода: {e}")


@dp.message(Form.waiting_code)
async def process_code(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    code = (message.text or "").strip()
    prof = active_profile()
    try:
        worker = await workers.sync_proxy(prof.name, prof.proxy)
        res = await worker.sign_in_code(code)
        if res == "2fa_required":
            await state.set_state(Form.waiting_2fa)
            await message.answer(f"[{prof.name}] На аккаунте включена 2FA. Введи облачный пароль:")
        else:
            await state.clear()
            logger.info("[%s] Аккаунт подключён", prof.name)
            await message.answer(f"✅ Аккаунт для профиля {prof.name} успешно подключён!", reply_markup=main_menu())
    except Exception as e:
        logger.error("[%s] Ошибка входа по коду: %s", prof.name, e)
        await message.answer(f"Ошибка входа по коду: {e}\nПопробуй ещё раз (формат: 1 2 3 4 5):")


@dp.message(Form.waiting_2fa)
async def process_2fa(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    password = (message.text or "").strip()
    prof = active_profile()
    try:
        worker = await workers.sync_proxy(prof.name, prof.proxy)
        await worker.sign_in_2fa(password)
        await state.clear()
        logger.info("[%s] Аккаунт подключён с 2FA", prof.name)
        await message.answer(f"✅ Аккаунт для профиля {prof.name} успешно подключён с 2FA!", reply_markup=main_menu())
    except Exception as e:
        logger.error("[%s] Ошибка 2FA: %s", prof.name, e)
        await message.answer(f"Ошибка 2FA: {e}\nПопробуй ещё раз:")


@dp.message(F.text == "👥 Список юзернеймов")
async def btn_usernames(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    await state.clear()
    prof = active_profile()
    prof.reset_queue_if_completed()
    state_data.save()
    await message.answer(
        f"[{prof.name}] Сейчас в очереди: {len(prof.usernames)} (прогресс {prof.current_index}/{len(prof.usernames)}).\n"
        "Выбери действие (можно отправлять текстом или `.txt`-файлом):",
        reply_markup=usernames_menu(),
    )


@dp.message(F.text == "🔁 Заменить список")
async def btn_usernames_replace(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    prof = active_profile()
    await state.set_state(Form.waiting_usernames_replace)
    await message.answer(
        f"[{prof.name}] Отправь НОВЫЙ список юзернеймов через @ текстом или файлом .txt "
        "(заменит текущий и сбросит прогресс):\n@user1\n@user2"
    )


@dp.message(Form.waiting_usernames_replace)
async def process_usernames_replace(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    try:
        raw_text = await extract_usernames_text(message)
    except Exception as e:
        await message.answer(f"❌ {e}\nОтправь список текстом или файлом `.txt`.")
        return

    prof = active_profile()
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    users = list(dict.fromkeys(u.lower() for u in lines if re.match(r"^@[A-Za-z0-9_]{5,}$", u)))
    prof.usernames = users
    prof.current_index = 0
    prof.sent_count = 0
    prof.skipped_count = 0
    state_data.save()
    await state.clear()
    await message.answer(f"[{prof.name}] ✅ Список заменён, юзернеймов: {len(users)}", reply_markup=main_menu())


@dp.message(F.text == "➕ Дозагрузить в конец")
async def btn_usernames_append(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    prof = active_profile()
    await state.set_state(Form.waiting_usernames_append)
    await message.answer(
        f"[{prof.name}] Отправь юзернеймы текстом или файлом .txt для дозагрузки в конец очереди "
        "(дубли пропустятся, прогресс сохранится):\n@user3"
    )


@dp.message(Form.waiting_usernames_append)
async def process_usernames_append(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    try:
        raw_text = await extract_usernames_text(message)
    except Exception as e:
        await message.answer(f"❌ {e}\nОтправь список текстом или файлом `.txt`.")
        return

    prof = active_profile()
    prof.reset_queue_if_completed()
    existing = {u.lower() for u in prof.usernames}
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    added = 0
    for u in lines:
        low = u.lower()
        if re.match(r"^@[A-Za-z0-9_]{5,}$", u) and low not in existing:
            prof.usernames.append(low)
            existing.add(low)
            added += 1
    state_data.save()
    await state.clear()
    await message.answer(
        f"[{prof.name}] ✅ Добавлено новых: {added}. Всего в очереди: {len(prof.usernames)}",
        reply_markup=main_menu(),
    )


@dp.message(F.text == "✉️ Шаблоны (3)")
async def btn_templates(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    await state.clear()
    prof = active_profile()
    prof.sync_templates()
    preview = []
    for i, tpl in enumerate(prof.templates):
        mark = " ✅" if i == prof.active_template_index else ""
        first = tpl[0][:50] + ("…" if len(tpl[0]) > 50 else "") if tpl else "пусто"
        preview.append(f"{i + 1}{mark}: {first}")
    await message.answer(
        f"[{prof.name}] При отправке случайно выбирается 1 из шаблонов.\n"
        "Поддерживается рандомизация: <code>{Привет|Здравствуйте|Добрый день}</code>\n\n"
        + "\n".join(preview),
        parse_mode="HTML",
        reply_markup=templates_keyboard(prof),
    )


@dp.callback_query(F.data.startswith("tpl_edit:"))
async def cb_template_edit(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin_cb(callback) or not callback.message or not callback.data:
        return
    slot_idx = int(callback.data.split(":", 1)[1])
    prof = active_profile()
    await state.set_state(Form.waiting_template_messages)
    await state.update_data(template_slot=slot_idx)
    await callback.message.answer(
        f"[{prof.name}] Отправь строки для <b>Шаблона {slot_idx + 1}</b> "
        "(каждая новая строка — отдельное сообщение; можно использовать <code>{вариант1|вариант2}</code>):",
        parse_mode="HTML",
    )
    await callback.answer()


@dp.message(Form.waiting_template_messages)
async def process_template_messages(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    data = await state.get_data()
    slot_idx = int(data.get("template_slot", 0))
    prof = active_profile()
    lines = [line.strip() for line in (message.text or "").splitlines() if line.strip()]
    prof.set_template(slot_idx, lines)
    state_data.save()
    await state.clear()
    await message.answer(
        f"[{prof.name}] ✅ Шаблон {slot_idx + 1} сохранён ({len(lines)} строк).",
        reply_markup=main_menu(),
    )


@dp.message(F.text == "⏱ Настроить интервал")
async def btn_delays(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    prof = active_profile()
    await state.set_state(Form.waiting_delays)
    await message.answer(
        f"[{prof.name}] Введи 4 числа через пробел: мин_сообщ макс_сообщ мин_юзер макс_юзер\n"
        f"Сейчас: {prof.msg_delay_min} {prof.msg_delay_max} {prof.user_delay_min} {prof.user_delay_max}"
    )


@dp.message(Form.waiting_delays)
async def process_delays(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    parts = (message.text or "").split()
    if len(parts) != 4 or not all(p.isdigit() for p in parts):
        await message.answer("Нужно 4 целых числа через пробел, например: 3 7 120 150")
        return
    m_min, m_max, u_min, u_max = map(int, parts)
    if m_min > m_max or u_min > u_max:
        await message.answer("Минимум не может быть больше максимума.")
        return
    prof = active_profile()
    prof.msg_delay_min = m_min
    prof.msg_delay_max = m_max
    prof.user_delay_min = u_min
    prof.user_delay_max = u_max
    state_data.save()
    await state.clear()
    await message.answer(f"[{prof.name}] ✅ Интервалы обновлены.", reply_markup=main_menu())


@dp.message(F.text == "📈 Лимит/день")
async def btn_daily_limit(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    prof = active_profile()
    await state.set_state(Form.waiting_daily_limit)
    await message.answer(
        f"[{prof.name}] Текущий лимит: <b>{prof.daily_limit_label()}</b>\n\n"
        "Введи максимум успешных отправок в сутки (например, <code>25</code>) "
        "или <code>0</code> — без лимита:",
        parse_mode="HTML",
    )


@dp.message(Form.waiting_daily_limit)
async def process_daily_limit(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    raw = (message.text or "").strip()
    if not raw.isdigit():
        await message.answer("Нужно целое число >= 0 (например, 25 или 0):")
        return
    prof = active_profile()
    prof.daily_limit = int(raw)
    prof.sync_daily_counter()
    state_data.save()
    await state.clear()
    await message.answer(
        f"[{prof.name}] ✅ Суточный лимит обновлён: <b>{prof.daily_limit_label()}</b>",
        parse_mode="HTML",
        reply_markup=main_menu(),
    )


@dp.message(F.text == "🕒 Окно (МСК)")
async def btn_active_hours(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    prof = active_profile()
    now_msk = datetime.now(MSK_TZ).strftime("%H:%M")
    await state.set_state(Form.waiting_active_hours)
    await message.answer(
        f"[{prof.name}] Текущее окно: <b>{prof.active_hours_label()}</b>\n"
        f"Сейчас по МСК: <b>{now_msk}</b>\n\n"
        "Введи разрешённое время отправки по МСК в формате <code>HH:MM-HH:MM</code>\n"
        "Например: <code>09:00-21:00</code> (или <code>22:00-06:00</code> для ночи)\n"
        "Либо отправь <code>-</code> чтобы работать 24/7:",
        parse_mode="HTML",
    )


@dp.message(Form.waiting_active_hours)
async def process_active_hours(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    prof = active_profile()
    raw = (message.text or "").strip()

    if raw == "-":
        prof.active_hours_start = ""
        prof.active_hours_end = ""
        state_data.save()
        await state.clear()
        await message.answer(
            f"[{prof.name}] ✅ Окно активности отключено (24/7).",
            reply_markup=main_menu(),
        )
        return

    parts = raw.replace("–", "-").split("-")
    if len(parts) != 2 or _parse_hhmm(parts[0]) is None or _parse_hhmm(parts[1]) is None:
        await message.answer(
            "Неверный формат. Введи как <code>09:00-21:00</code> или <code>-</code> для 24/7:",
            parse_mode="HTML",
        )
        return

    start_s, end_s = parts[0].strip(), parts[1].strip()
    if _parse_hhmm(start_s) == _parse_hhmm(end_s):
        await message.answer("Время начала и конца не должно совпадать. Для круглосуточной работы отправь <code>-</code>:", parse_mode="HTML")
        return

    prof.active_hours_start = start_s
    prof.active_hours_end = end_s
    state_data.save()
    await state.clear()
    await message.answer(
        f"[{prof.name}] ✅ Окно активности обновлено: <b>{prof.active_hours_label()}</b>",
        parse_mode="HTML",
        reply_markup=main_menu(),
    )


@dp.message(F.text == "📢 Канал для пересылки")
async def btn_channel(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    prof = active_profile()
    await state.set_state(Form.waiting_channel_link)
    await message.answer(
        f"[{prof.name}] Отправь ссылку на пост в публичном канале, например: https://t.me/my_channel/12"
    )


@dp.message(Form.waiting_channel_link)
async def process_channel(message: Message, state: FSMContext) -> None:
    if not is_admin_msg(message):
        return
    prof = active_profile()
    prof.channel_post_link = (message.text or "").strip()
    state_data.save()
    await state.clear()
    await message.answer(f"[{prof.name}] ✅ Ссылка на пост сохранена.", reply_markup=main_menu())


@dp.message(F.text == "🛡 Спамблок")
async def btn_check_spam(message: Message) -> None:
    if not is_admin_msg(message):
        return
    prof = active_profile()
    await message.answer(f"[{prof.name}] Проверяю @SpamBot...")
    try:
        worker = await workers.sync_proxy(prof.name, prof.proxy)
        if not await worker.is_authorized():
            await message.answer(f"[{prof.name}] ❌ Аккаунт не авторизован.")
            return
        blocked, reply_text = await worker.check_spam_block()
        header = "🔴 Есть ограничения" if blocked else "🟢 Ограничений нет"
        await message.answer(
            f"[{prof.name}] {header}\n\nОтвет @SpamBot:\n{reply_text[:3000]}",
            reply_markup=main_menu(),
        )
    except Exception as e:
        logger.warning("[%s] Ошибка проверки @SpamBot: %s", prof.name, e)
        await message.answer(f"[{prof.name}] ❌ Не удалось проверить @SpamBot: {e}", reply_markup=main_menu())


@dp.message(F.text == "📄 Лог")
async def btn_log(message: Message) -> None:
    if not is_admin_msg(message):
        return
    if not LOG_FILE.exists():
        await message.answer("Файл bot.log пока пуст или не создан.", reply_markup=main_menu())
        return
    try:
        lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        tail = "\n".join(lines[-50:]) or "(пусто)"
        if len(tail) > 3800:
            tail = tail[-3800:]
        await message.answer(f"<pre>{tail}</pre>", parse_mode="HTML", reply_markup=main_menu())
    except Exception as e:
        await message.answer(f"Ошибка чтения лога: {e}", reply_markup=main_menu())


@dp.message(F.text.in_({"▶️ Начать рассылку", "▶️ Продолжить", "⏸ Пауза"}))
async def btn_toggle_broadcast(message: Message) -> None:
    if not is_admin_msg(message):
        return
    prof = active_profile()
    prof.reset_queue_if_completed()

    if is_task_active(prof.name):
        prof.is_paused = not prof.is_paused
        state_data.save()
        status_txt = (
            f"[{prof.name}] ⏸ Рассылка на паузе."
            if prof.is_paused
            else f"[{prof.name}] ▶️ Рассылка возобновлена."
        )
        await message.answer(status_txt, reply_markup=main_menu())
        return

    task = broadcast_tasks.get(prof.name)
    if task is None or task.done():
        broadcast_tasks[prof.name] = asyncio.create_task(run_broadcast(prof.name))
        await message.answer(f"[{prof.name}] ▶️ Запускаю рассылку (проверяю прокси и аккаунт)...", reply_markup=main_menu())


@dp.message(F.text == "⏹ Остановить рассылку")
async def btn_stop_broadcast(message: Message) -> None:
    if not is_admin_msg(message):
        return
    prof = active_profile()
    prof.is_running = False
    prof.is_paused = False
    state_data.save()

    task = broadcast_tasks.pop(prof.name, None)
    if task is not None and not task.done():
        task.cancel()

    logger.info("[%s] Рассылка остановлена вручную", prof.name)
    await message.answer(
        f"[{prof.name}] ⏹ Рассылка остановлена. Прогресс сохранён ({prof.current_index}/{len(prof.usernames)}).",
        reply_markup=main_menu(),
    )


@dp.message(F.text == "📊 Статус")
async def btn_status(message: Message) -> None:
    if not is_admin_msg(message):
        return
    prof = active_profile()
    if prof.reset_queue_if_completed():
        state_data.save()
    try:
        worker = await workers.sync_proxy(prof.name, prof.proxy)
        auth = await worker.is_authorized()
        auth_txt = "да" if auth else "нет"
    except Exception as e:
        auth_txt = f"ошибка прокси/сети ({e})"
    tpl_non_empty = len(prof.non_empty_templates())
    await message.answer(
        f"Профиль: {prof.name}\n"
        f"Прокси: {prof.proxy_label()}\n"
        f"Авторизован: {auth_txt}\n"
        f"Активна: {'да' if is_task_active(prof.name) else 'нет'} | Пауза: {'да' if prof.is_paused else 'нет'}\n"
        f"Суточный лимит: {prof.daily_limit_label()}\n"
        f"Окно активности: {prof.active_hours_label()}\n"
        f"Прогресс: {prof.current_index}/{len(prof.usernames)}\n"
        f"Отправлено: {prof.sent_count}, пропущено: {prof.skipped_count}\n"
        f"Заполнено шаблонов: {tpl_non_empty}/{DEFAULT_TEMPLATE_COUNT}\n"
        f"Пост канала: {prof.channel_post_link or 'не задан'}\n"
        f"Задержки: сообщ {prof.msg_delay_min}-{prof.msg_delay_max}с, "
        f"юзеры {prof.user_delay_min}-{prof.user_delay_max}с",
        reply_markup=main_menu(),
    )


async def main() -> None:
    if not API_ID or not API_HASH:
        logger.warning("API_ID / API_HASH не заданы в .env — вход в личный аккаунт Telethon не сработает.")
    try:
        await dp.start_polling(bot)
    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.info("Получен сигнал остановки polling")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Процесс остановлен пользователем (Ctrl+C)")