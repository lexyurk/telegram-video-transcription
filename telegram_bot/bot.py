"""Main Telegram bot implementation with MTProto support for large files."""

import asyncio
import os
from collections.abc import Awaitable, Callable
from datetime import datetime
from functools import partial
from typing import NamedTuple

from loguru import logger
from telegram import (
    BotCommand,
    CallbackQuery,
    Document,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from analytics import analytics, tg_distinct_id
from telegram_bot.config import get_settings
from telegram_bot.messages import help_message, welcome_message
from telegram_bot.mtproto_downloader import MTProtoDownloader
from telegram_bot.services import (
    FileService,
    MediaInfoService,
    QuestionAnsweringService,
    SpeakerIdentificationService,
    SummarizationService,
    TranscriptionService,
)
from telegram_bot.temp_files import temp_files
from telegram_bot.text import split_message
from zoom_backend.db import (
    ensure_db,
    get_bridge_chat_id,
    get_conn,
    get_connection_by_telegram_user_id,
    get_speaker_labels,
    set_bridge_chat_id,
    set_speaker_labels,
    upsert_user,
)

SUPPORTED_EXTENSIONS = {
    # Video
    ".mp4",
    ".avi",
    ".mov",
    ".mkv",
    ".wmv",
    ".flv",
    ".webm",
    # Audio
    ".mp3",
    ".wav",
    ".aac",
    ".flac",
    ".ogg",
    ".m4a",
    ".wma",
    ".opus",
}

TELEGRAM_MESSAGE_LIMIT = 4096

# What Telegram shows in the command menu.
COMMANDS = [
    BotCommand("start", "What this bot does"),
    BotCommand("help", "Detailed help"),
    BotCommand("settings", "Turn speaker labels on or off"),
    BotCommand("connect", "Connect your Zoom account"),
    BotCommand("status", "Check the Zoom integration"),
    BotCommand("disconnect", "How to disconnect Zoom"),
    BotCommand("bridge", "Forward Zoom transcripts to this chat"),
]

# Data of the buttons under an uploaded file.
TRANSCRIPT_ONLY = "file:transcript"
TRANSCRIPT_AND_SUMMARY = "file:summary"
FILE_CHOICES = InlineKeyboardMarkup(
    [
        [InlineKeyboardButton("📄 Transcript only", callback_data=TRANSCRIPT_ONLY)],
        [
            InlineKeyboardButton(
                "📋 Transcript + summary", callback_data=TRANSCRIPT_AND_SUMMARY
            )
        ],
    ]
)


class IncomingMedia(NamedTuple):
    """A media file attached to a Telegram message."""

    kind: str
    file_name: str | None
    file_size: int | None


def _incoming_media(message: Message) -> IncomingMedia | None:
    """Describe the attached media, naming files that arrive without a name."""
    if file := message.document:
        return IncomingMedia("document", file.file_name, file.file_size)
    if file := message.audio:
        extension = f".{(file.mime_type or '').split('/')[-1]}"
        if extension not in SUPPORTED_EXTENSIONS:
            # For example "mpeg", which is an MP3.
            extension = ".mp3"
        name = file.file_name or f"audio_{file.file_id[:8]}{extension}"
        return IncomingMedia("audio", name, file.file_size)
    if file := message.video:
        name = file.file_name or f"video_{file.file_id[:8]}.mp4"
        return IncomingMedia("video", name, file.file_size)
    if file := message.voice:
        return IncomingMedia("voice", f"voice_{file.file_id[:8]}.ogg", file.file_size)
    if file := message.video_note:
        name = f"video_note_{file.file_id[:8]}.mp4"
        return IncomingMedia("video_note", name, file.file_size)
    return None


def _is_transcript(document: Document | None) -> bool:
    """Tell whether a document is a transcript this bot sent."""
    name = (document and document.file_name) or ""
    return name.startswith("transcript_") and name.endswith(".txt")


async def _read_document(document: Document) -> str:
    file = await document.get_file()
    return bytes(await file.download_as_bytearray()).decode("utf-8")


async def _send_markdown(
    send: Callable[..., Awaitable], text: str, plain_text: str | None = None
) -> None:
    """Send Markdown, or plain text if Telegram rejects the markup."""
    try:
        await send(text=text, parse_mode="Markdown")
    except Exception as e:
        logger.warning(f"Failed to send Markdown, trying plain text: {e}")
        await send(text=plain_text or text)


async def _send_long_markdown(
    send_first: Callable[..., Awaitable],
    send_next: Callable[..., Awaitable],
    text: str,
    part_header: str,
) -> None:
    """Send text in as many messages as it needs; {part} in the header is the number."""
    if len(text) <= TELEGRAM_MESSAGE_LIMIT:
        chunks = [text]
    else:
        chunks = split_message(text)
    await _send_markdown(send_first, chunks[0])
    for part, chunk in enumerate(chunks[1:], 2):
        header = part_header.format(part=part)
        await _send_markdown(
            send_next, f"{header}\n\n{chunk}", f"{header.replace('*', '')}\n\n{chunk}"
        )


async def _report(
    context: ContextTypes.DEFAULT_TYPE, message: Message, text: str
) -> None:
    """Show the outcome in the status message, or in a new one if that fails.

    Never raises: by now the work is done or has failed, and this must not change it.
    """
    chat_id = message.chat.id
    try:
        await context.bot.edit_message_text(
            text, chat_id, message.message_id, parse_mode="Markdown"
        )
        return
    except TelegramError as e:
        logger.warning(f"Failed to update the status message: {e}")
    in_topic = getattr(message, "is_topic_message", False)
    try:
        await context.bot.send_message(
            chat_id,
            text.replace("*", "").replace("\\", ""),
            message_thread_id=message.message_thread_id if in_topic else None,
        )
    except TelegramError as e:
        logger.error(f"Failed to report the outcome: {e}")


class TelegramTranscriptionBot:
    """Main bot class for handling Telegram interactions with large file support."""

    def __init__(self) -> None:
        """Initialize the bot with services."""
        self.transcription_service = TranscriptionService()
        self.summarization_service = SummarizationService()
        self.speaker_identification_service = SpeakerIdentificationService()
        self.file_service = FileService()
        self.question_answering_service = QuestionAnsweringService()
        self.media_info_service = MediaInfoService()
        self.mtproto_downloader = MTProtoDownloader()
        # Files are processed one at a time: the server is small.
        self._file_lock = asyncio.Lock()
        # Messages whose button was pressed, so that a double tap starts one job.
        self._started: set[tuple[int, int]] = set()

    async def initialize(self) -> None:
        """Initialize the bot services."""
        ensure_db(get_settings().zoom_db_path)
        await self.mtproto_downloader.initialize()
        logger.info("Bot services initialized")

    async def cleanup(self) -> None:
        """Cleanup bot services."""
        await self.mtproto_downloader.close()
        logger.info("Bot services cleaned up")

    async def start_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle the /start command."""
        ai_provider = self.question_answering_service.ai_model.provider_name
        await update.message.reply_text(
            welcome_message(ai_provider), parse_mode="Markdown"
        )
        user = update.effective_user
        logger.info(f"User {user.id} started the bot")
        self._identify_telegram_user(user)
        analytics.capture(
            tg_distinct_id(user.id), "command_start", {"ai_provider": ai_provider}
        )

    async def connect_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Provide Zoom OAuth link to connect account."""
        settings = get_settings()
        base = settings.backend_base_url or ""
        if not base:
            await update.message.reply_text(
                "Zoom backend not configured. Ask admin to set BACKEND_BASE_URL.",
            )
            return

        url = (
            f"{base.rstrip('/')}/zoom/connect?telegram_chat_id={update.effective_chat.id}"
            f"&telegram_user_id={update.effective_user.id}&redirect=true"
        )
        keyboard = [[InlineKeyboardButton(text="Connect Zoom", url=url)]]
        await update.message.reply_text(
            "🔗 Connect your Zoom account:",
            reply_markup=InlineKeyboardMarkup(keyboard),
            disable_web_page_preview=True,
        )
        user = update.effective_user
        self._identify_telegram_user(user)
        analytics.capture(
            tg_distinct_id(user.id),
            "command_connect_zoom",
            {"backend_base_url_configured": bool(base)},
        )

    async def status_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Check Zoom connection status (best-effort)."""
        settings = get_settings()
        base = settings.backend_base_url or ""
        if not base:
            await update.message.reply_text("Backend not configured (BACKEND_BASE_URL)")
            user = update.effective_user
            self._identify_telegram_user(user)
            analytics.capture(
                tg_distinct_id(user.id),
                "command_status",
                {"backend_configured": False},
            )
            return
        # Minimal status endpoint, for now just say it's running
        await update.message.reply_text(
            "Backend reachable. If connected, you'll receive recordings here after meetings."
        )
        user = update.effective_user
        self._identify_telegram_user(user)
        analytics.capture(
            tg_distinct_id(user.id), "command_status", {"backend_configured": True}
        )

    async def disconnect_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Explain how to disconnect (through Zoom app uninstall)."""
        await update.message.reply_text(
            "To disconnect: open your Zoom Marketplace, uninstall the app. We'll remove your tokens automatically."
        )
        user = update.effective_user
        self._identify_telegram_user(user)
        analytics.capture(tg_distinct_id(user.id), "command_disconnect_zoom")

    async def bridge_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /bridge command — show status, enable or disable bridge forwarding."""
        settings = get_settings()
        user = update.effective_user
        chat_id = update.effective_chat.id
        distinct_id = tg_distinct_id(user.id)

        self._identify_telegram_user(user)

        # Look up the user's zoom connection
        with get_conn(settings.zoom_db_path) as conn:
            upsert_user(conn, user.id, chat_id)
            zc = get_connection_by_telegram_user_id(conn, user.id)

        if not zc:
            await update.message.reply_text(
                "❌ No Zoom account connected.\n\n"
                "Use /connect to link your Zoom account first, then you can enable bridge forwarding.",
            )
            return

        zoom_user_id = zc["zoom_user_id"]
        arg = context.args[0].lower() if context.args else None

        if arg == "on":
            with get_conn(settings.zoom_db_path) as conn:
                set_bridge_chat_id(conn, zoom_user_id, chat_id)
            await update.message.reply_text(
                f"✅ *Bridge enabled*\n\n"
                f"Zoom transcripts will be forwarded to this chat (`{chat_id}`).\n"
                f"Use `/bridge off` to disable.",
                parse_mode="Markdown",
            )
            analytics.capture(
                distinct_id, "bridge_enabled", {"bridge_chat_id": chat_id}
            )

        elif arg == "off":
            with get_conn(settings.zoom_db_path) as conn:
                set_bridge_chat_id(conn, zoom_user_id, None)
            await update.message.reply_text(
                "❌ *Bridge disabled*\n\n"
                "Zoom transcripts will no longer be forwarded.\n"
                "Use `/bridge on` to re-enable.",
                parse_mode="Markdown",
            )
            analytics.capture(distinct_id, "bridge_disabled")

        else:
            # Show status
            with get_conn(settings.zoom_db_path) as conn:
                current_bridge = get_bridge_chat_id(conn, zoom_user_id)

            # Legacy Markdown: escape dynamic values so emails like a_b@x.com don't break parsing.
            account_label = self._escape_legacy_markdown(zc["email"] or zoom_user_id)

            if current_bridge:
                status_text = (
                    f"🔗 *Bridge Status: ON*\n\n"
                    f"Forwarding to chat: `{current_bridge}`\n"
                    f"Zoom account: {account_label}\n\n"
                    f"Commands:\n"
                    f"• `/bridge off` — disable forwarding\n"
                    f"• `/bridge on` — re-enable (updates to current chat)"
                )
            else:
                status_text = (
                    f"🔗 *Bridge Status: OFF*\n\n"
                    f"Zoom account: {account_label}\n\n"
                    f"Commands:\n"
                    f"• `/bridge on` — enable forwarding to this chat\n"
                    f"• `/bridge off` — disable forwarding"
                )
            await update.message.reply_text(status_text, parse_mode="Markdown")
            analytics.capture(
                distinct_id,
                "bridge_status_checked",
                {"bridge_active": bool(current_bridge)},
            )

    async def settings_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Show this person's settings."""
        user = update.effective_user
        self._identify_telegram_user(user)
        text, keyboard = self._settings_view(
            user.id, self._wants_speaker_labels(user.id)
        )
        await update.message.reply_text(
            text, parse_mode="Markdown", reply_markup=keyboard
        )
        analytics.capture(tg_distinct_id(user.id), "command_settings")

    async def handle_settings_button(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Save the setting that the pressed button names."""
        query = update.callback_query
        user_id = update.effective_user.id
        _, choice, owner = query.data.split(":")
        if owner != str(user_id):
            await self._answer(query, "Send /settings to change your own settings.")
            return
        enabled = choice == "on"
        with get_conn(get_settings().zoom_db_path) as conn:
            set_speaker_labels(conn, user_id, enabled)
        analytics.capture(
            tg_distinct_id(user_id), "speaker_labels_changed", {"enabled": enabled}
        )
        await self._answer(query, f"Speaker labels are {choice}.")
        text, keyboard = self._settings_view(user_id, enabled)
        try:
            await query.edit_message_text(
                text, parse_mode="Markdown", reply_markup=keyboard
            )
        except TelegramError as e:
            # A double tap changes nothing, which Telegram reports as an error.
            logger.debug(f"Settings message not updated: {e}")

    @staticmethod
    def _settings_view(
        user_id: int, speaker_labels: bool
    ) -> tuple[str, InlineKeyboardMarkup]:
        if speaker_labels:
            state, effect = "on", "Transcripts show who said what."
            button = InlineKeyboardButton(
                "Turn speaker labels off", callback_data=f"speaker_labels:off:{user_id}"
            )
        else:
            state, effect = "off", "Transcripts are plain text without speakers."
            button = InlineKeyboardButton(
                "Turn speaker labels on", callback_data=f"speaker_labels:on:{user_id}"
            )
        text = (
            f"⚙️ **Settings**\n\n"
            f"👥 Speaker labels (diarization): **{state}**\n{effect}\n\n"
            f"This applies to your next files and Zoom recordings."
        )
        return text, InlineKeyboardMarkup([[button]])

    @staticmethod
    def _wants_speaker_labels(user_id: int) -> bool:
        settings = get_settings()
        with get_conn(settings.zoom_db_path) as conn:
            return get_speaker_labels(conn, user_id, settings.enable_diarization)

    @staticmethod
    async def _answer(query: CallbackQuery, text: str | None = None) -> None:
        """Stop the button's loading animation, and show a short notice."""
        try:
            await query.answer(text)
        except TelegramError as e:
            # Telegram refuses answers to old taps, for example after a restart.
            logger.debug(f"Button tap not answered: {e}")

    async def help_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle the /help command."""
        await update.message.reply_text(
            help_message(self.question_answering_service.ai_model.provider_name),
            parse_mode="Markdown",
        )
        user = update.effective_user
        logger.info(f"User {user.id} requested help")
        self._identify_telegram_user(user)
        analytics.capture(tg_distinct_id(user.id), "command_help")

    async def handle_transcript_question(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Answer a question asked as a reply to a transcript file."""
        user_id = update.effective_user.id
        distinct_id = tg_distinct_id(user_id)
        question = update.message.text
        logger.info(f"User {user_id} asked question about transcript: {question[:100]}")
        self._identify_telegram_user(update.effective_user)
        analytics.capture(
            distinct_id, "transcript_question_received", {"question_len": len(question)}
        )

        status_header = (
            f"🤔 **Analyzing transcript to answer your question...**\n\n"
            f"❓ Question: {question[:200]}{'...' if len(question) > 200 else ''}\n\n"
        )
        processing_msg = await update.message.reply_text(
            f"{status_header}🔄 Processing...", parse_mode="Markdown"
        )

        try:
            document = update.message.reply_to_message.document
            transcript = (await _read_document(document)).strip()
            if not transcript:
                await processing_msg.edit_text(
                    "❌ **Could not read transcript file**\n\n"
                    "The transcript file appears to be empty or corrupted. Please try with a different file.",
                    parse_mode="Markdown",
                )
                return

            await processing_msg.edit_text(
                f"{status_header}🧠 Generating answer...",
                parse_mode="Markdown",
            )
            answer = (
                await self.question_answering_service.answer_question_about_transcript(
                    transcript, question
                )
            )
            if not answer:
                await processing_msg.edit_text(
                    "❌ **Could not generate answer**\n\n"
                    "Sorry, I couldn't process your question about the transcript. This might be due to:\n"
                    "• AI model unavailability\n"
                    "• Complex question\n"
                    "• Technical issues\n\n"
                    "Please try rephrasing your question or try again later.",
                    parse_mode="Markdown",
                )
                analytics.capture(distinct_id, "transcript_question_failed")
                return

            await _send_long_markdown(
                processing_msg.edit_text,
                partial(processing_msg.reply_text, do_quote=False),
                f"🤖 **Answer about transcript:**\n\n"
                f"❓ **Question:** {question}\n\n"
                f"💡 **Answer:**\n{answer}",
                "🤖 **Answer (Part {part}):**",
            )
            logger.info(f"Successfully answered question for user {user_id}")
            analytics.capture(
                distinct_id, "transcript_question_answered", {"answer_len": len(answer)}
            )
        except Exception as e:
            logger.exception(f"Error answering transcript question for user {user_id}")
            await processing_msg.edit_text(
                f"❌ **Error processing your question**\n\n"
                f"Error: {str(e)}\n\n"
                f"Please try again or rephrase your question.",
                parse_mode="Markdown",
            )
            analytics.capture(
                distinct_id, "transcript_question_error", {"error": str(e)[:200]}
            )

    async def handle_file(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Validate an uploaded file, then ask what to make from it."""
        user_id = update.effective_user.id
        distinct_id = tg_distinct_id(user_id)
        # Identify user even if they didn't run /start
        self._identify_telegram_user(update.effective_user)

        media = _incoming_media(update.message)
        if not media:
            await update.message.reply_text(
                "❌ No supported file found! Please send a video or audio file.",
                parse_mode="Markdown",
            )
            analytics.capture(distinct_id, "file_not_found_in_message")
            return

        logger.info(f"User {user_id} uploaded {media}")
        analytics.capture(
            distinct_id,
            "file_received",
            {
                "file_name": media.file_name,
                "file_size": int(media.file_size or 0),
                "message_kind": media.kind,
            },
        )

        if not self._is_supported_file_type(media.file_name):
            await update.message.reply_text(
                "❌ Unsupported file format! Please send a video or audio file.\n\n"
                "**Supported formats:**\n"
                "• Video: MP4, AVI, MOV, MKV, WMV, WebM\n"
                "• Audio: MP3, WAV, AAC, FLAC, OGG, M4A\n"
                "• Voice messages and video notes are also supported!",
                parse_mode="Markdown",
            )
            analytics.capture(
                distinct_id, "file_unsupported", {"file_name": media.file_name}
            )
            return

        if not media.file_size:
            logger.warning(f"File size is None or 0 for file: {media.file_name}")
            await update.message.reply_text(
                "⚠️ **Cannot determine file size**\n\n"
                "Unable to get file size information. This might be a temporary issue.\n"
                "Please try uploading the file again.",
                parse_mode="Markdown",
            )
            analytics.capture(
                distinct_id, "file_size_unknown", {"file_name": media.file_name}
            )
            return

        file_size_mb = media.file_size / (1024 * 1024)
        max_file_size_mb = get_settings().max_file_size_mb
        if file_size_mb > max_file_size_mb:
            await update.message.reply_text(
                f"📁 **File too large ({file_size_mb:.1f}MB)**\n\n"
                f"Maximum supported file size is {max_file_size_mb}MB (2GB).\n\n"
                f"**Solutions:**\n"
                f"• Compress your file to reduce size\n"
                f"• For videos: extract audio only (much smaller)\n"
                f"• Split long recordings into shorter segments\n\n"
                f"Then send the smaller file and I'll transcribe it! 🚀",
                parse_mode="Markdown",
            )
            analytics.capture(
                distinct_id, "file_too_large", {"file_size_mb": file_size_mb}
            )
            return

        # The button handler finds the file through this reply.
        await update.message.reply_text(
            f"🎬 **{self._escape_markdown(media.file_name)}**\n\n"
            f"📁 Size: {file_size_mb:.1f}MB\n"
            f"What do you need?",
            parse_mode="Markdown",
            do_quote=True,
            reply_markup=FILE_CHOICES,
        )

    async def handle_file_choice(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Process the file above the pressed button."""
        query = update.callback_query
        processing_msg = query.message
        key = (processing_msg.chat.id, processing_msg.message_id)
        if key in self._started:
            await self._answer(query)
            return
        self._started.add(key)
        await self._answer(query)

        # Telegram leaves the file out if it was deleted, or if the message is old.
        file_message = getattr(processing_msg, "reply_to_message", None)
        media = file_message and _incoming_media(file_message)
        if not media:
            await _report(
                context,
                processing_msg,
                "❌ I can no longer find this file. Please send it again.",
            )
            return

        user_id = update.effective_user.id
        distinct_id = tg_distinct_id(user_id)
        file_size_mb = (media.file_size or 0) / (1024 * 1024)
        escaped_file_name = self._escape_markdown(media.file_name)
        status_header = (
            f"🔄 **Processing {escaped_file_name}**\n\n📁 Size: {file_size_mb:.1f}MB\n"
        )
        step = "This will take a few minutes..."
        if self._file_lock.locked():
            step = "Waiting for another file to finish..."
        try:
            await processing_msg.edit_text(
                f"{status_header}⏳ {step}", parse_mode="Markdown"
            )
        except TelegramError as e:
            logger.warning(f"Failed to show that a file was accepted: {e}")

        async with self._file_lock:
            with temp_files() as paths:
                try:
                    await self._process_media(
                        file_message,
                        context,
                        user_id,
                        processing_msg,
                        status_header,
                        escaped_file_name,
                        file_size_mb,
                        paths,
                        with_summary=query.data == TRANSCRIPT_AND_SUMMARY,
                    )
                except Exception as e:
                    logger.exception(f"Error processing file for user {user_id}")
                    await _report(
                        context,
                        processing_msg,
                        f"❌ **Error processing {escaped_file_name}**\n\n"
                        f"Error: {str(e)}\n\n"
                        f"Please try again with a different file.",
                    )
                    analytics.capture(
                        distinct_id, "processing_error", {"error": str(e)[:200]}
                    )

    async def _process_media(
        self,
        file_message: Message,
        context: ContextTypes.DEFAULT_TYPE,
        user_id: int,
        processing_msg: Message,
        status_header: str,
        escaped_file_name: str,
        file_size_mb: float,
        paths: list[str],
        with_summary: bool,
    ) -> None:
        """Download a file, then send its transcript and, if asked, a summary."""
        chat_id = file_message.chat.id
        distinct_id = tg_distinct_id(user_id)
        speaker_labels = self._wants_speaker_labels(user_id)

        async def show_status(step: str) -> None:
            try:
                await processing_msg.edit_text(
                    f"{status_header}{step}", parse_mode="Markdown"
                )
            except TelegramError as e:
                # Progress is not worth losing the work for.
                logger.debug(f"Progress update failed: {e}")

        last_progress = 0

        async def show_download_progress(current: int, total: int) -> None:
            nonlocal last_progress
            progress = int((current / total) * 100)
            # Update every 10% to avoid rate limits
            if progress >= last_progress + 10:
                last_progress = progress
                await show_status(f"📥 Downloading... {progress}%")

        await show_status("📥 Downloading...")
        media_path = await self.mtproto_downloader.download_file_by_message(
            chat_id, file_message.message_id, show_download_progress
        )
        if not media_path:
            await _report(
                context,
                processing_msg,
                f"❌ **Failed to download {escaped_file_name}**\n\n"
                f"Could not download the file. Please try again.",
            )
            return
        paths.append(media_path)
        logger.info(f"Downloaded {file_size_mb:.1f}MB file via MTProto")

        duration = await self._media_duration(media_path)
        file_stats = {"file_size_mb": file_size_mb, **duration}
        analytics.capture(distinct_id, "download_succeeded", file_stats)

        await show_status("🎙️ Transcribing...")
        analytics.capture(
            distinct_id,
            "transcription_started",
            {**file_stats, "summary": with_summary, "speaker_labels": speaker_labels},
        )
        transcript = await self.transcription_service.transcribe_audio(
            media_path, speaker_labels
        )
        if not transcript:
            await _report(
                context,
                processing_msg,
                f"❌ **Could not transcribe {escaped_file_name}**\n\n"
                f"This might be due to audio quality or format issues.\n"
                f"Please try with a different file.",
            )
            analytics.capture(distinct_id, "transcription_failed")
            return

        if speaker_labels:
            await show_status("👥 Identifying speakers...")
            transcript = await self.speaker_identification_service.process_transcript_with_speaker_names(
                transcript
            )

        recording_date = file_message.date.strftime("%B %d, %Y at %H:%M")
        transcript_filename = f"transcript_{datetime.now():%Y%m%d_%H%M%S}.txt"
        transcript_path = await self.file_service.create_text_file(
            f"Recording Date: {recording_date}\n\n{transcript}", transcript_filename
        )
        paths.append(transcript_path)

        if with_summary:
            await show_status("📝 Creating summary...")
        with open(transcript_path, "rb") as transcript_file:
            # Replying keeps the result in its forum topic.
            await processing_msg.reply_document(
                document=transcript_file,
                do_quote=False,
                filename=transcript_filename,
                caption=f"📄 **Transcript ready!**\n\nFrom: {escaped_file_name}",
                parse_mode="Markdown",
            )
        analytics.capture(
            distinct_id,
            "transcription_succeeded",
            {"transcript_chars": len(transcript), **duration},
        )

        if not with_summary:
            await _report(
                context,
                processing_msg,
                f"✅ **{escaped_file_name} transcribed!**\n\n"
                f"📄 Transcript is ready above.",
            )
            return

        summary = await self.summarization_service.create_summary_with_action_points(
            transcript, recording_date=recording_date
        )
        if not summary:
            await _report(
                context,
                processing_msg,
                f"✅ **{escaped_file_name} transcribed!**\n\n"
                f"📄 Transcript is ready above.\n"
                f"⚠️ Summary generation failed, but you have the full transcript.",
            )
            analytics.capture(distinct_id, "summary_failed")
            return

        send_message = partial(processing_msg.reply_text, do_quote=False)
        # Telegram classic Markdown uses single * for bold
        await _send_long_markdown(
            send_message,
            send_message,
            f"📋 *Summary & Action Points*\n\n{summary}",
            "📋 *Summary & Action Points (Part {part})*",
        )
        await _report(
            context,
            processing_msg,
            f"✅ **{escaped_file_name} processed successfully!**\n\n"
            f"📄 Transcript and summary are ready above.",
        )
        analytics.capture(
            distinct_id, "summary_succeeded", {"summary_chars": len(summary)}
        )
        logger.info(
            f"Processed {file_size_mb:.1f}MB file ({duration['duration_minutes']} min)"
        )

    async def _media_duration(self, path: str) -> dict[str, float | None]:
        """Read the media duration for analytics; both values are None if unknown."""
        try:
            info = await self.media_info_service.get_media_info(path)
        except Exception as e:
            logger.warning(f"Failed to extract media info: {e}")
            info = {}
        return {
            "duration_seconds": info.get("duration_seconds") or None,
            "duration_minutes": info.get("duration_minutes") or None,
        }

    async def handle_text_message(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Answer replies to transcripts; otherwise explain what to send."""
        replied_message = update.message.reply_to_message
        if replied_message and _is_transcript(replied_message.document):
            await self.handle_transcript_question(update, context)
            return
        await update.message.reply_text(
            "📎 Please send me a video or audio file to transcribe!\n\n"
            "💡 **New feature:** You can also reply to any transcript file with a question and I'll answer it!\n\n"
            "Use /help to see supported formats and usage instructions.",
            parse_mode="Markdown",
        )

    def _is_supported_file_type(self, filename: str | None) -> bool:
        """Check if the file type is supported."""
        if not filename:
            return False
        # Voice messages and video notes are always supported (Telegram handles format)
        if filename.startswith(("voice_", "video_note_")):
            return True
        return os.path.splitext(filename)[1].lower() in SUPPORTED_EXTENSIONS

    def _identify_telegram_user(self, user: User) -> None:
        """Send user identity and metadata to analytics (PostHog)."""
        analytics.identify(
            tg_distinct_id(user.id),
            {
                "platform": "telegram",
                "telegram_id": user.id,
                "username": user.username,
                "first_name": user.first_name,
                "last_name": user.last_name,
                "language_code": user.language_code,
                "is_bot": user.is_bot,
                "is_premium": user.is_premium,
            },
        )

    def _escape_markdown(self, text: str) -> str:
        """
        Escape special markdown characters in text to prevent parsing errors.

        Args:
            text: Text that might contain markdown special characters

        Returns:
            Text with markdown special characters escaped
        """
        if not text:
            return text

        # Escape markdown special characters
        special_chars = [
            "_",
            "*",
            "[",
            "]",
            "(",
            ")",
            "~",
            ">",
            "#",
            "+",
            "-",
            "=",
            "|",
            "{",
            "}",
            ".",
            "!",
        ]
        for char in special_chars:
            text = text.replace(char, f"\\{char}")
        return text

    def _escape_legacy_markdown(self, text: str) -> str:
        """Escape characters that break Telegram legacy Markdown (parse_mode=Markdown)."""
        if not text:
            return text
        # Backslash first so later escapes aren't double-processed incorrectly.
        for char in ("\\", "_", "*", "`", "["):
            text = text.replace(char, f"\\{char}")
        return text

    def setup_handlers(self, application: Application) -> None:
        """Set up all command and message handlers."""
        # Command handlers
        application.add_handler(CommandHandler("start", self.start_command))
        application.add_handler(CommandHandler("help", self.help_command))
        application.add_handler(CommandHandler("settings", self.settings_command))
        application.add_handler(CommandHandler("connect", self.connect_command))
        application.add_handler(CommandHandler("status", self.status_command))
        application.add_handler(CommandHandler("disconnect", self.disconnect_command))
        application.add_handler(CommandHandler("bridge", self.bridge_command))

        application.add_handler(
            CallbackQueryHandler(self.handle_settings_button, r"^speaker_labels:")
        )
        # Files and answers take long. Do not block other messages meanwhile.
        application.add_handler(
            CallbackQueryHandler(self.handle_file_choice, r"^file:", block=False)
        )

        # File handlers (documents, audio, video, voice, video notes)
        application.add_handler(MessageHandler(filters.Document.ALL, self.handle_file))
        application.add_handler(MessageHandler(filters.AUDIO, self.handle_file))
        application.add_handler(MessageHandler(filters.VIDEO, self.handle_file))
        application.add_handler(MessageHandler(filters.VOICE, self.handle_file))
        application.add_handler(MessageHandler(filters.VIDEO_NOTE, self.handle_file))

        # Handle text messages (including transcript questions)
        application.add_handler(
            MessageHandler(
                filters.TEXT & ~filters.COMMAND, self.handle_text_message, block=False
            )
        )

    async def run(self) -> None:
        """Run the bot."""
        logger.info("Starting Telegram bot with large file support...")

        # Initialize services
        await self.initialize()

        try:
            # Create application
            settings = get_settings()
            application = (
                Application.builder().token(settings.telegram_bot_token).build()
            )

            # Setup handlers
            self.setup_handlers(application)

            # Initialize and start the bot
            await application.initialize()
            try:
                await application.bot.set_my_commands(COMMANDS)
            except TelegramError as e:
                logger.warning(f"Failed to update the command menu: {e}")
            await application.start()

            # Start polling
            await application.updater.start_polling(allowed_updates=Update.ALL_TYPES)

            # Keep running until interrupted
            logger.info("Bot is running. Press Ctrl+C to stop.")

            # Wait indefinitely
            try:
                while True:
                    await asyncio.sleep(1)
            except KeyboardInterrupt:
                logger.info("Received interrupt signal")

        finally:
            # Cleanup
            try:
                if application.updater.running:
                    await application.updater.stop()
                await application.stop()
                await application.shutdown()
            except Exception as e:
                logger.warning(f"Error during application shutdown: {e}")

            await self.cleanup()
