"""Telegram-бот Video Downloader."""
import asyncio
import html
import logging
import secrets
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.types import (BotCommand, CallbackQuery, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

import config
import downloader
from database import Database

log = logging.getLogger("video_downloader")
router = Router()
router.message.filter(F.chat.type == "private")

GREETING = ("Привет! 👋 Отправь мне ссылку на видео из социальной сети, "
            "и я помогу тебе скачать его в нужном качестве")
WAIT = "⏳ Загружаю видео, пожалуйста, подождите..."
HELP = ("<b>Как пользоваться</b>\n"
        "1. Отправьте ссылку на отдельное видео или публикацию.\n"
        "2. Выберите качество.\n"
        "3. Получите видео прямо в чат.\n\n"
        "<b>Поддерживаются:</b> YouTube, TikTok, Instagram, Facebook, X (Twitter), "
        "Pinterest, Reddit.\n\n"
        f"Размер файла — до {config.MAX_FILE_BYTES // 1_000_000} МБ. "
        "Приватные видео не скачиваются. Сайты иногда ограничивают доступ с серверов.\n"
        "Скачивайте только то, на что у вас есть право.")
PENDING_TTL = 900


@dataclass
class Pending:
    user_id: int
    video: downloader.VideoInfo
    created: float


pending: dict[str, Pending] = {}
busy_users: set[int] = set()
last_request: dict[int, float] = {}
slots = asyncio.Semaphore(config.MAX_CONCURRENT)
db: Database


def acquire(user_id: int) -> str | None:
    """Возвращает причину отказа или занимает место за пользователем."""
    if user_id in busy_users:
        return "Я ещё обрабатываю ваш предыдущий запрос. Подождите немного."
    if len(busy_users) >= config.MAX_CONCURRENT + config.MAX_QUEUE:
        return "Сейчас слишком много запросов. Попробуйте через пару минут."
    busy_users.add(user_id)
    return None


@router.message(CommandStart())
async def start(message: Message) -> None:
    db.add_user(message.from_user.id)
    await message.answer(GREETING)


@router.message(Command("help"))
async def help_command(message: Message) -> None:
    await message.answer(HELP, parse_mode="HTML")


@router.message(Command("support"))
async def support(message: Message) -> None:
    if config.SUPPORT_USERNAME:
        await message.answer(f"Поддержка: @{config.SUPPORT_USERNAME}")
    else:
        await message.answer("Контакт поддержки пока не указан.")


@router.message(Command("stats"))
async def stats(message: Message) -> None:
    if not config.ADMIN_ID or message.from_user.id != config.ADMIN_ID:
        await message.answer("Эта команда доступна только администратору.")
        return
    data = db.stats()
    platforms = "\n".join(f"• {name}: {count}" for name, count in data["platforms"])
    await message.answer(f"📊 Статистика\nПользователей: {data['users']}\n"
                         f"Скачано видео: {data['videos']}\n"
                         f"Сегодня (UTC): {data['today']}\n{platforms}".strip())


@router.message(F.text | F.caption)
async def handle_link(message: Message) -> None:
    user_id = message.from_user.id
    db.add_user(user_id)
    url = downloader.extract_url(message.text or message.caption)
    if not url:
        for entity in message.entities or message.caption_entities or []:
            if entity.type == "text_link":
                url = entity.url
                break
    if not url:
        await message.answer("Отправьте ссылку на видео, начинающуюся с https://")
        return
    if not downloader.platform_of(url):
        await message.answer("Эта соцсеть не поддерживается. Список сайтов: /help")
        return
    if time.monotonic() - last_request.get(user_id, -1e9) < config.COOLDOWN:
        await message.answer("Слишком часто. Подождите несколько секунд.")
        return
    refusal = acquire(user_id)
    if refusal:
        await message.answer(refusal)
        return

    last_request[user_id] = time.monotonic()
    status = None
    try:
        status = await message.answer("🔎 Анализирую ссылку...")
        async with slots:
            video = await downloader.analyze(url)
        now = time.monotonic()
        for token, item in list(pending.items()):
            if now - item.created > PENDING_TTL or item.user_id == user_id:
                del pending[token]
        token = secrets.token_urlsafe(8)
        pending[token] = Pending(user_id, video, now)

        buttons = []
        for option in video.options:
            label = option.label
            if option.size:
                mark = "⚠️ " if option.size > config.MAX_FILE_BYTES else ""
                label += f" ({mark}≈{max(option.size / 1_000_000, 0.1):.1f} МБ)"
            buttons.append([InlineKeyboardButton(text=label, callback_data=f"q:{token}:{option.key}")])
        note = "\nВ публикации несколько видео — скачаю первое." if video.multiple else ""
        await status.edit_text(
            f"🎬 <b>{html.escape(video.title)}</b>\n{video.platform}{note}\n\nВыберите качество:",
            parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    except downloader.DownloadError as e:
        await status.edit_text(f"❌ {e}")
    except Exception:
        log.exception("Ошибка анализа")
        if status:
            await status.edit_text("❌ Внутренняя ошибка. Попробуйте позже.")
    finally:
        busy_users.discard(user_id)


@router.callback_query(F.data.startswith("q:"))
async def handle_quality(callback: CallbackQuery, bot: Bot) -> None:
    try:
        _, token, key = callback.data.split(":")
    except ValueError:
        await callback.answer("Неверная кнопка.")
        return
    item = pending.get(token)
    if not item or time.monotonic() - item.created > PENDING_TTL:
        await callback.answer("Кнопка устарела. Отправьте ссылку ещё раз.", show_alert=True)
        return
    if item.user_id != callback.from_user.id:
        await callback.answer("Это не ваш запрос.", show_alert=True)
        return
    option = next((o for o in item.video.options if o.key == key), None)
    if not option:
        await callback.answer("Это качество недоступно.", show_alert=True)
        return
    # если оценка намного выше лимита, не тратим время на скачивание
    if option.size and option.size > config.MAX_FILE_BYTES * 1.15:
        await callback.answer(downloader.too_big_message(option.size)[:200], show_alert=True)
        return
    refusal = acquire(item.user_id)
    if refusal:
        await callback.answer(refusal, show_alert=True)
        return

    chat_id = item.user_id  # бот работает только в личных чатах
    status = None
    try:
        await callback.answer()
        status = await bot.send_message(chat_id, WAIT)
        async with slots:
            config.TEMP_DIR.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=config.TEMP_DIR) as folder:
                path, meta = await downloader.download(item.video.url, option.selector, Path(folder))
                await bot.send_video(
                    chat_id, FSInputFile(path, filename="video.mp4"),
                    caption=item.video.title, duration=meta["duration"],
                    width=meta["width"], height=meta["height"],
                    supports_streaming=True, request_timeout=300)
        db.add_download(item.user_id, item.video.platform, f"{min(meta['width'], meta['height'])}p")
        await status.delete()
        await bot.send_message(chat_id, "✅ Готово! Отправьте ещё одну ссылку, чтобы скачать другое видео.")
    except downloader.DownloadError as e:
        await status.edit_text(f"❌ {e}")
    except TelegramAPIError:
        log.exception("Ошибка Telegram")
        if status:
            await status.edit_text("❌ Telegram не принял файл. Попробуйте качество пониже.")
    except Exception:
        log.exception("Ошибка загрузки")
        if status:
            await status.edit_text("❌ Внутренняя ошибка. Попробуйте позже.")
    finally:
        busy_users.discard(item.user_id)


async def main() -> None:
    global db
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not config.BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN. Добавьте его в переменные окружения или в .env")
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            raise SystemExit(f"Не найден {tool}. Включите «Использовать собственный Dockerfile».")
    if not shutil.which("deno"):
        log.warning("Deno не найден: YouTube может не работать")

    shutil.rmtree(config.TEMP_DIR, ignore_errors=True)  # остатки после аварийной остановки
    db = Database(config.DATA_DIR / "bot.db")
    bot = Bot(config.BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    await bot.delete_webhook()
    await bot.set_my_commands([
        BotCommand(command="start", description="Запустить бота"),
        BotCommand(command="help", description="Инструкция"),
        BotCommand(command="support", description="Поддержка"),
    ])
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
