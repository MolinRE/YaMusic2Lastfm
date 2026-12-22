"""Telegram-бот: уведомления о сбоях и команды управления.

Задачи:
  * сообщать о проблемах (потеря сессии Яндекса, ошибки Last.fm, тишина в эфире);
  * перевыпускать сессию Яндекса по команде /reauth (Device Flow прямо в чате);
  * отдавать статус (/status) и включать/выключать скробблинг (/pause, /resume).

Взаимодействие с демоном — через колбэки, которые передаёт `BotService`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes

from ..util.logging import get_logger

log = get_logger(__name__)

# Колбэки, которые должен предоставить демон.
StatusProvider = Callable[[], str]
ReauthHandler = Callable[[], Awaitable[str]]


class BotService:
    """Обёртка над python-telegram-bot с авторизацией по chat_id."""

    def __init__(
        self,
        token: str,
        chat_id: int,
        *,
        status_provider: StatusProvider,
        reauth_handler: ReauthHandler,
        on_pause: Callable[[], None] | None = None,
        on_resume: Callable[[], None] | None = None,
    ) -> None:
        self.token = token
        self.chat_id = chat_id
        self.status_provider = status_provider
        self.reauth_handler = reauth_handler
        self.on_pause = on_pause
        self.on_resume = on_resume
        self._app: Application | None = None

    # ── внешний API ────────────────────────────────────────────────────────
    async def start(self) -> None:
        app = Application.builder().token(self.token).build()
        app.add_handler(CommandHandler("start", self._cmd_start))
        app.add_handler(CommandHandler("status", self._cmd_status))
        app.add_handler(CommandHandler("reauth", self._cmd_reauth))
        app.add_handler(CommandHandler("pause", self._cmd_pause))
        app.add_handler(CommandHandler("resume", self._cmd_resume))
        self._app = app
        await app.initialize()
        await app.start()
        await app.updater.start_polling()  # type: ignore[union-attr]
        log.info("Telegram-бот запущен")

    async def stop(self) -> None:
        if self._app is None:
            return
        await self._app.updater.stop()  # type: ignore[union-attr]
        await self._app.stop()
        await self._app.shutdown()

    async def notify(self, text: str) -> None:
        """Отправить уведомление в разрешённый чат.

        Текст трактуется как HTML; если разметка не парсится (например, в тексте
        ошибки встретился «<»), пересылаем как обычный текст.
        """
        if self._app is None:
            log.warning("Бот ещё не запущен, уведомление потеряно: %s", text)
            return
        from telegram.error import BadRequest

        try:
            await self._app.bot.send_message(chat_id=self.chat_id, text=text, parse_mode=ParseMode.HTML)
        except BadRequest as exc:
            log.warning("HTML-уведомление не разобрано (%s), шлю как текст", exc)
            await self._app.bot.send_message(chat_id=self.chat_id, text=text)

    # ── защита: только владелец ─────────────────────────────────────────────
    def _is_owner(self, update: Update) -> bool:
        return bool(update.effective_chat) and update.effective_chat.id == self.chat_id

    async def _reject(self, update: Update) -> None:
        if update.effective_message:
            await update.effective_message.reply_text("Не авторизовано.")

    # ── хэндлеры ────────────────────────────────────────────────────────────
    async def _cmd_start(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_owner(update):
            await self._reject(update)
            return
        await update.effective_message.reply_text(
            "Ynison Scrobbler на связи.\n"
            "Команды: /status, /reauth, /pause, /resume",
        )

    async def _cmd_status(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_owner(update):
            await self._reject(update)
            return
        await update.effective_message.reply_text(self.status_provider())

    async def _cmd_reauth(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_owner(update):
            await self._reject(update)
            return
        await update.effective_message.reply_text("Запускаю переавторизацию Яндекса, подождите…")
        try:
            result = await self.reauth_handler()
        except Exception as exc:
            await update.effective_message.reply_text(f"Ошибка переавторизации: {exc}")
            return
        await update.effective_message.reply_text(result)

    async def _cmd_pause(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_owner(update):
            await self._reject(update)
            return
        if self.on_pause:
            self.on_pause()
        await update.effective_message.reply_text("Скробблинг приостановлен.")

    async def _cmd_resume(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_owner(update):
            await self._reject(update)
            return
        if self.on_resume:
            self.on_resume()
        await update.effective_message.reply_text("Скробблинг возобновлён.")


async def smoke_send(token: str, chat_id: int, text: str) -> None:
    """Утилита для проверки доставки (используется в CLI-настройке)."""
    from telegram import Bot

    bot = Bot(token=token)
    async with bot:
        await bot.send_message(chat_id=chat_id, text=text)


__all__ = ["BotService", "smoke_send"]
