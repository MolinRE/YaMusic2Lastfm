"""Telegram-бот: уведомления о сбоях и команды управления.

Задачи:
  * сообщать о проблемах (потеря сессии Яндекса, ошибки Last.fm, тишина в эфире);
  * перевыпускать сессию Яндекса по команде /reauth (Device Flow прямо в чате);
  * отдавать статус (/status) и включать/выключать скробблинг (/pause, /resume);
  * управлять словарём правок метаданных (/fix, /fixes, /unfix).

Взаимодействие с демоном — через колбэки, которые передаёт `BotService`.
"""

from __future__ import annotations

import io
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from telegram import ForceReply, InputFile, Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from ..trackers.corrections import (
    MATCH_TITLE_ARTIST,
    MATCH_TITLE_ARTIST_ALBUM,
    CorrectionRule,
    CorrectionsStore,
)
from ..util.logging import get_logger

log = get_logger(__name__)

# Колбэки, которые должен предоставить демон.
StatusProvider = Callable[[], str]
ReauthHandler = Callable[[], Awaitable[str]]

# Шаги интерактивного добавления правки (порядок важен).
_FIX_STEPS: tuple[tuple[str, str], ...] = (
    ("artist", "Шаг 1/6. Артист, как его отдаёт Яндекс.Музыка (точно):"),
    ("title", "Шаг 2/6. Название трека в Яндексе:"),
    ("album", "Шаг 3/6. Альбом (или «-», чтобы искать только по названию + артисту):"),
    ("new_artist", "Шаг 4/6. Новый исполнитель в Last.fm (или «-», чтобы не менять):"),
    ("new_title", "Шаг 5/6. Новое название в Last.fm (или «-», чтобы не менять):"),
    ("new_album", "Шаг 6/6. Новый альбом в Last.fm (или «-», чтобы не менять):"),
)

_FIX_KEYS = {"artist", "title", "album", "new_artist", "new_title", "new_album"}


@dataclass
class _FixDraft:
    """Незавершённый диалог /fix для одного чата."""

    step: int = 0
    values: dict[str, str | None] = field(default_factory=dict)

    def current_key(self) -> str:
        return _FIX_STEPS[self.step][0]

    def prompt(self) -> str:
        return _FIX_STEPS[self.step][1]


def parse_fix_args(text: str) -> dict[str, str]:
    """Разобрать ``/fix`` с аргументами вида ``artist: X | title: Y | new_title: Z``.

    Строки можно разделять переносом строки или ``|``.
    """
    parts = [part.strip() for part in re.split(r"[\n|]+", text) if part.strip()]
    if not parts:
        raise ValueError("Пустое описание правки.")
    result: dict[str, str] = {}
    for part in parts:
        if ":" not in part:
            raise ValueError(
                f"Не понял «{part}». Формат: artist: X | title: Y | album: Z | "
                "new_artist: A | new_title: B | new_album: C"
            )
        key, value = part.split(":", 1)
        normalized = key.strip().lower().replace(" ", "_").replace("-", "_")
        if normalized not in _FIX_KEYS:
            raise ValueError(f"Неизвестное поле «{key.strip()}». Допустимы: {', '.join(sorted(_FIX_KEYS))}")
        result[normalized] = value.strip()
    if not result.get("artist") or not result.get("title"):
        raise ValueError("Нужны поля artist и title.")
    if not (result.get("new_artist") or result.get("new_title") or result.get("new_album")):
        raise ValueError("Нужно хотя бы одно новое значение: new_artist, new_title или new_album.")
    return result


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
        corrections: CorrectionsStore | None = None,
    ) -> None:
        self.token = token
        self.chat_id = chat_id
        self.status_provider = status_provider
        self.reauth_handler = reauth_handler
        self.on_pause = on_pause
        self.on_resume = on_resume
        self.corrections = corrections
        self._fix_drafts: dict[int, _FixDraft] = {}
        self._app: Application | None = None

    # ── внешний API ────────────────────────────────────────────────────────
    async def start(self) -> None:
        app = Application.builder().token(self.token).build()
        app.add_handler(CommandHandler("start", self._cmd_start))
        app.add_handler(CommandHandler("status", self._cmd_status))
        app.add_handler(CommandHandler("reauth", self._cmd_reauth))
        app.add_handler(CommandHandler("pause", self._cmd_pause))
        app.add_handler(CommandHandler("resume", self._cmd_resume))
        app.add_handler(CommandHandler("fix", self._cmd_fix))
        app.add_handler(CommandHandler("fixes", self._cmd_fixes))
        app.add_handler(CommandHandler("unfix", self._cmd_unfix))
        app.add_handler(CommandHandler("cancel", self._cmd_cancel))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self._msg_fix_step))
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
            "Команды: /status, /reauth, /pause, /resume\n"
            "Правки метаданных: /fix, /fixes, /unfix, /cancel",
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

    # ── словарь правок ──────────────────────────────────────────────────────
    async def _cmd_fix(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_owner(update):
            await self._reject(update)
            return
        message = update.effective_message
        if self.corrections is None:
            await message.reply_text("Словарь правок недоступен.")
            return
        raw = _message_text(update).strip()
        parts = raw.split(None, 1)
        raw_args = parts[1].strip() if len(parts) > 1 else ""
        if not raw_args:
            # Интерактивный диалог по шагам.
            self._fix_drafts[update.effective_chat.id] = _FixDraft()
            draft = self._fix_drafts[update.effective_chat.id]
            await message.reply_text(
                "Добавляю правку. Отвечай на вопросы (можно отменить командой /cancel).\n\n"
                + draft.prompt(),
                reply_markup=ForceReply(selective=True),
            )
            return
        # Одним сообщением: /fix artist: X | title: Y | new_title: Z
        try:
            fields = parse_fix_args(raw_args)
            rule, replaced = self._save_fix(fields)
        except ValueError as exc:
            await message.reply_text(f"❌ {exc}")
            return
        prefix = "♻️ Правило заменено" if replaced else "✅ Правило добавлено"
        await message.reply_text(f"{prefix}:\n{rule.describe()}")

    async def _msg_fix_step(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        """Продолжение интерактивного диалога /fix (обычные текстовые сообщения)."""
        if not self._is_owner(update) or not update.effective_chat or not update.effective_message:
            return
        draft = self._fix_drafts.get(update.effective_chat.id)
        if draft is None:
            return  # нет активного диалога — игнорируем обычные сообщения
        text = (update.effective_message.text or "").strip()
        key = draft.current_key()
        value: str | None = None if text == "-" else (text or None)
        if key in ("artist", "title") and not value:
            await update.effective_message.reply_text(
                f"Нужно значение. {draft.prompt()}", reply_markup=ForceReply(selective=True)
            )
            return
        draft.values[key] = value
        draft.step += 1
        if draft.step < len(_FIX_STEPS):
            await update.effective_message.reply_text(
                draft.prompt(), reply_markup=ForceReply(selective=True)
            )
            return
        self._fix_drafts.pop(update.effective_chat.id, None)
        values = draft.values
        if not (values.get("new_artist") or values.get("new_title") or values.get("new_album")):
            await update.effective_message.reply_text(
                "❌ Нужно указать хотя бы одно исправление. Начни заново: /fix"
            )
            return
        try:
            rule, replaced = self._save_fix({k: v for k, v in values.items() if v})
        except ValueError as exc:
            await update.effective_message.reply_text(f"❌ {exc}")
            return
        prefix = "♻️ Правило заменено" if replaced else "✅ Правило добавлено"
        await update.effective_message.reply_text(f"{prefix}:\n{rule.describe()}")

    def _save_fix(self, fields: dict[str, str | None]) -> tuple[CorrectionRule, bool]:
        assert self.corrections is not None
        album = fields.get("album")
        match = MATCH_TITLE_ARTIST_ALBUM if album else MATCH_TITLE_ARTIST
        return self.corrections.add(
            match=match,
            title=fields.get("title") or "",
            artist=fields.get("artist") or "",
            album=album,
            new_title=fields.get("new_title"),
            new_artist=fields.get("new_artist"),
            new_album=fields.get("new_album"),
        )

    async def _cmd_cancel(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_owner(update):
            await self._reject(update)
            return
        chat_id = update.effective_chat.id if update.effective_chat else None
        if chat_id is not None and self._fix_drafts.pop(chat_id, None) is not None:
            await update.effective_message.reply_text("Добавление правки отменено.")
        else:
            await update.effective_message.reply_text("Нечего отменять.")

    async def _cmd_fixes(self, update: Update, _: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_owner(update):
            await self._reject(update)
            return
        message = update.effective_message
        if self.corrections is None:
            await message.reply_text("Словарь правок недоступен.")
            return
        rules = self.corrections.rules()
        if not rules:
            await message.reply_text("Словарь правок пуст. Добавить: /fix")
            return
        caption = (
            f"Словарь правок: {len(rules)} правил(о/а).\n"
            "Удалить правило: /unfix &lt;id&gt;"
        )
        document = InputFile(
            io.BytesIO(self.corrections.to_json_bytes()),
            filename="corrections.json",
        )
        await message.reply_document(document=document, caption=caption, parse_mode=ParseMode.HTML)

    async def _cmd_unfix(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_owner(update):
            await self._reject(update)
            return
        message = update.effective_message
        if self.corrections is None:
            await message.reply_text("Словарь правок недоступен.")
            return
        args = context.args or []
        if not args:
            rules = self.corrections.rules()
            if not rules:
                await message.reply_text("Словарь правок пуст.")
                return
            lines = [rule.describe() for rule in rules[:30]]
            if len(rules) > 30:
                lines.append(f"… и ещё {len(rules) - 30} (полный список — /fixes)")
            lines.append("\nУдалить: /unfix <id>")
            await message.reply_text("\n".join(lines))
            return
        try:
            rule_id = int(args[0].lstrip("#"))
        except ValueError:
            await message.reply_text("Укажи числовой id: /unfix 3")
            return
        rule = self.corrections.delete(rule_id)
        if rule is None:
            await message.reply_text(f"Правило #{rule_id} не найдено.")
            return
        await message.reply_text(f"🗑 Удалено:\n{rule.describe()}")


def _message_text(update: Update) -> str:
    return (update.effective_message.text or "") if update.effective_message else ""


async def smoke_send(token: str, chat_id: int, text: str) -> None:
    """Утилита для проверки доставки (используется в CLI-настройке)."""
    from telegram import Bot

    bot = Bot(token=token)
    async with bot:
        await bot.send_message(chat_id=chat_id, text=text)


__all__ = ["BotService", "parse_fix_args", "smoke_send"]
