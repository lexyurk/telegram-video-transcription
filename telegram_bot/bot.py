"""Main Telegram bot implementation with MTProto support for large files."""

import asyncio
import os
import tempfile
from datetime import datetime

from loguru import logger
from telegram import Document, Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from telegram_bot.config import get_settings
from telegram_bot.services import (
    FileService,
    TranscriptionService,
    SummarizationService,
    SpeakerIdentificationService,
    DiagramService,
    QuestionAnsweringService,
    MediaInfoService,
    RAGStorageService,
)
from telegram_bot.mtproto_downloader import MTProtoDownloader
from analytics import analytics, tg_distinct_id
from zoom_backend.db import (
    get_conn,
    upsert_user,
    get_connection_by_telegram_user_id,
    set_bridge_chat_id,
    get_bridge_chat_id,
)


class TelegramTranscriptionBot:
    """Main bot class for handling Telegram interactions with large file support."""

    def __init__(self) -> None:
        """Initialize the bot with services."""
        self.transcription_service = TranscriptionService()
        self.summarization_service = SummarizationService()
        self.speaker_identification_service = SpeakerIdentificationService()
        self.file_service = FileService()
        self.diagram_service = DiagramService()
        self.question_answering_service = QuestionAnsweringService()
        self.media_info_service = MediaInfoService()
        self.rag_storage_service = RAGStorageService()
        self.mtproto_downloader = MTProtoDownloader()

    async def initialize(self) -> None:
        """Initialize the bot services."""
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
        settings = get_settings()

        # Determine which AI model is being used
        ai_provider = (
            "Claude Sonnet 4.5" if settings.anthropic_api_key else "Gemini 2.5 Flash"
        )

        welcome_message = f"""
🎥 **Video/Audio Transcription Bot** 🎙️

Welcome! I'm your AI-powered transcription assistant. I can help you transcribe videos, create summaries, answer questions, and visualize meeting content using **{ai_provider}** and **Deepgram Nova-2**.

**✨ Core Capabilities:**

🎬 **Transcription & Summarization**
• Transcribe video/audio files up to **2GB** in size
• Automatic speaker diarization (identifies who spoke)
• Smart speaker name detection from conversation
• AI-generated summaries with action points
• Extracts recording date and duration metadata

💬 **Transcript Q&A**
• Reply to any transcript file with your question
• Get AI-powered answers using {ai_provider}
• Examples: "What were the action items?", "Who participated?", "Summarize key decisions"

📊 **Diagram Generation**
• Create visual diagrams from transcripts
• Reply to transcript with `/diagram` command
• Custom prompts: `/diagram show decision flow`
• Auto-generates flowcharts, sequences, graphs, etc.

🔗 **Zoom Integration**
• Connect your Zoom account to auto-process recordings
• Receive transcripts in Telegram when meetings end
• Use `/connect` to link your account

**📋 Available Commands:**
/start - Show this welcome message
/help - Show detailed help and features
/diagram - Create diagram from transcript (reply to .txt file)
/memory - Toggle meeting memory for semantic search
/connect - Connect Zoom account
/status - Check Zoom connection status
/disconnect - Disconnect Zoom account

**🎯 Supported Formats:**
• **Video:** MP4, AVI, MOV, MKV, WMV, FLV, WebM
• **Audio:** MP3, WAV, AAC, FLAC, OGG, M4A, WMA

**🚀 Quick Start:**
Just send me any video or audio file and I'll transcribe it for you!
        """

        await update.message.reply_text(welcome_message, parse_mode="Markdown")
        logger.info(f"User {update.effective_user.id} started the bot")

        # Analytics: identify and capture command usage
        try:
            user = update.effective_user
            distinct_id = tg_distinct_id(user.id)
            self._identify_telegram_user(user)
            analytics.capture(
                distinct_id,
                "command_start",
                {
                    "ai_provider": ai_provider,
                },
            )
        except Exception:
            pass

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
        import urllib.parse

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
        try:
            user = update.effective_user
            self._identify_telegram_user(user)
            analytics.capture(
                tg_distinct_id(user.id),
                "command_connect_zoom",
                {"backend_base_url_configured": bool(base)},
            )
        except Exception:
            pass

    async def status_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Check Zoom connection status (best-effort)."""
        settings = get_settings()
        base = settings.backend_base_url or ""
        if not base:
            await update.message.reply_text("Backend not configured (BACKEND_BASE_URL)")
            try:
                user = update.effective_user
                self._identify_telegram_user(user)
                analytics.capture(
                    tg_distinct_id(user.id),
                    "command_status",
                    {"backend_configured": False},
                )
            except Exception:
                pass
            return
        # Minimal status endpoint, for now just say it's running
        await update.message.reply_text(
            "Backend reachable. If connected, you'll receive recordings here after meetings."
        )
        try:
            user = update.effective_user
            self._identify_telegram_user(user)
            analytics.capture(
                tg_distinct_id(user.id), "command_status", {"backend_configured": True}
            )
        except Exception:
            pass

    async def disconnect_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Explain how to disconnect (through Zoom app uninstall)."""
        await update.message.reply_text(
            "To disconnect: open your Zoom Marketplace, uninstall the app. We'll remove your tokens automatically."
        )
        try:
            user = update.effective_user
            self._identify_telegram_user(user)
            analytics.capture(tg_distinct_id(user.id), "command_disconnect_zoom")
        except Exception:
            pass

    async def bridge_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle /bridge command — show status, enable or disable bridge forwarding."""
        settings = get_settings()
        user = update.effective_user
        chat_id = update.effective_chat.id
        distinct_id = tg_distinct_id(user.id)

        try:
            self._identify_telegram_user(user)
        except Exception:
            pass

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
            try:
                analytics.capture(
                    distinct_id, "bridge_enabled", {"bridge_chat_id": chat_id}
                )
            except Exception:
                pass

        elif arg == "off":
            with get_conn(settings.zoom_db_path) as conn:
                set_bridge_chat_id(conn, zoom_user_id, None)
            await update.message.reply_text(
                "❌ *Bridge disabled*\n\n"
                "Zoom transcripts will no longer be forwarded.\n"
                "Use `/bridge on` to re-enable.",
                parse_mode="Markdown",
            )
            try:
                analytics.capture(distinct_id, "bridge_disabled")
            except Exception:
                pass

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
            try:
                analytics.capture(
                    distinct_id,
                    "bridge_status_checked",
                    {"bridge_active": bool(current_bridge)},
                )
            except Exception:
                pass

    async def memory_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Toggle RAG indexing (semantic memory) for this user."""
        user_id = update.effective_user.id
        chat_id = update.effective_chat.id
        distinct_id = tg_distinct_id(user_id)

        try:
            self._identify_telegram_user(update.effective_user)
        except Exception:
            pass

        # Check current status
        current_status = self.rag_storage_service.is_indexing_enabled(user_id, chat_id)

        # If command has arguments, treat as enable/disable
        if context.args:
            arg = context.args[0].lower()
            if arg in ["on", "enable", "enabled", "true", "1", "yes"]:
                self.rag_storage_service.set_indexing_enabled(user_id, chat_id, True)
                await update.message.reply_text(
                    "✅ **Meeting Memory Enabled**\n\n"
                    "Your transcripts will now be automatically indexed for semantic search. "
                    "You can search across all your meetings and ask questions that span multiple conversations.\n\n"
                    "Use `/memory off` to disable."
                )
                try:
                    analytics.capture(distinct_id, "command_rag_enable")
                except Exception:
                    pass
                return
            elif arg in ["off", "disable", "disabled", "false", "0", "no"]:
                self.rag_storage_service.set_indexing_enabled(user_id, chat_id, False)
                await update.message.reply_text(
                    "❌ **Meeting Memory Disabled**\n\n"
                    "Your future transcripts will not be indexed. "
                    "Existing indexed data remains available.\n\n"
                    "Use `/memory on` to enable."
                )
                try:
                    analytics.capture(distinct_id, "command_rag_disable")
                except Exception:
                    pass
                return

        # No valid argument, show status and toggle
        new_status = not current_status
        self.rag_storage_service.set_indexing_enabled(user_id, chat_id, new_status)

        if new_status:
            status_message = """
✅ **Meeting Memory Enabled**

Your transcripts will now be automatically indexed for semantic search across all your meetings.

**What this means:**
• All future transcripts are indexed into ChromaDB
• Search across multiple meetings semantically
• Ask questions that span conversations
• Find information even if exact words don't match

**Usage:**
Use `/memory off` to disable indexing
            """
            try:
                analytics.capture(distinct_id, "command_rag_toggle_on")
            except Exception:
                pass
        else:
            status_message = """
❌ **Meeting Memory Disabled**

Your future transcripts will not be indexed for search.

**What this means:**
• New transcripts won't be added to search index
• Existing indexed data remains available
• You can still use transcript Q&A by replying to files

**Usage:**
Use `/memory on` to enable indexing
            """
            try:
                analytics.capture(distinct_id, "command_rag_toggle_off")
            except Exception:
                pass

        await update.message.reply_text(status_message.strip(), parse_mode="Markdown")

    async def help_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle the /help command."""
        settings = get_settings()
        ai_provider = (
            "Claude Sonnet 4.5" if settings.anthropic_api_key else "Gemini 2.5 Flash"
        )

        help_message = f"""
📖 **Help & Features Guide**

**🎯 What I Can Do:**

**1️⃣ Transcribe Audio & Video**
Send me any media file (up to 2GB) and I'll:
• Extract audio and transcribe it using Deepgram Nova-2
• Identify different speakers automatically
• Detect actual speaker names from conversation
• Add timestamps and professional formatting
• Extract recording date from file metadata

**2️⃣ Generate Smart Summaries**
After transcription, I'll create:
• Concise summary of main topics
• Action items and decisions
• Key discussion points
• All in the original language using {ai_provider}

**3️⃣ Answer Questions About Transcripts**
Reply to any transcript file with your question:
• "What were the main action items?"
• "Who were the participants?"
• "What was discussed about X?"
• "Summarize the key decisions"
Powered by {ai_provider} for accurate answers.

**4️⃣ Create Visual Diagrams**
Reply to a transcript with `/diagram`:
• `/diagram` - Auto-generate relevant diagram
• `/diagram show decision flow` - Custom focus
• `/diagram map relationships` - Relationship view
Creates flowcharts, sequences, graphs, etc.

**5️⃣ Meeting Memory (RAG Search)**
Enable semantic search across all your meetings:
• Toggle with `/memory` or `/memory on/off`
• Search across multiple transcripts
• Find information even if exact words don't match
• Ask questions that span conversations
When enabled, all transcripts are indexed automatically.

**6️⃣ Zoom Integration**
Connect your Zoom account:
• Auto-process cloud recordings
• Get transcripts in Telegram when meetings end
• Use `/connect` to set up

**📋 All Commands:**

/start - Welcome message with quick overview
/help - This detailed help guide
/diagram - Create diagram (reply to transcript)
/memory - Toggle meeting memory (on/off/toggle)
/connect - Link Zoom account
/status - Check Zoom connection
/disconnect - Unlink Zoom account

**🎯 Supported Formats:**

**Video Files:**
MP4, AVI, MOV, MKV, WMV, FLV, WebM

**Audio Files:**
MP3, WAV, AAC, FLAC, OGG, M4A, WMA

**Voice Messages:**
Telegram voice messages and video notes

**💡 Pro Tips:**

✅ Files up to 2GB are supported
✅ Automatic language detection (no setup needed)
✅ Speaker diarization enabled by default
✅ Recording date automatically extracted
✅ Progress updates during processing

**🚀 Getting Started:**

1. Send any video/audio file
2. Wait for transcription (I'll show progress)
3. Receive transcript file + summary
4. Ask questions by replying to transcript
5. Create diagrams with `/diagram` command

**❓ Questions?**
Just send me a file and I'll handle everything automatically!
        """

        await update.message.reply_text(help_message, parse_mode="Markdown")
        logger.info(f"User {update.effective_user.id} requested help")

        try:
            user = update.effective_user
            self._identify_telegram_user(user)
            analytics.capture(tg_distinct_id(user.id), "command_help")
        except Exception:
            pass

    async def diagram_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle the /diagram command."""
        user_id = update.effective_user.id
        distinct_id = tg_distinct_id(user_id)
        # Identify user even if they didn't run /start
        try:
            self._identify_telegram_user(update.effective_user)
        except Exception:
            pass

        # Check if this is a reply to a message
        if not update.message.reply_to_message:
            await update.message.reply_text(
                "📊 **Diagram Command Usage**\n\n"
                "To create a diagram from a transcript:\n"
                "1. Reply to a transcript file with `/diagram`\n"
                "2. Or reply with `/diagram <custom prompt>`\n\n"
                "**Examples:**\n"
                "• `/diagram` - Creates a generic diagram\n"
                "• `/diagram show the decision flow` - Creates a diagram focused on decisions\n"
                "• `/diagram map the relationships between people` - Creates a relationship diagram\n\n"
                "The diagram will be generated based on the transcript content! 🎨",
                parse_mode="Markdown",
            )
            try:
                analytics.capture(distinct_id, "diagram_usage_help_shown")
            except Exception:
                pass
            return

        replied_message = update.message.reply_to_message

        # Check if the replied message has a document (transcript file)
        if not replied_message.document:
            await update.message.reply_text(
                "❌ **Please reply to a transcript file**\n\n"
                "The `/diagram` command works with transcript files (.txt) that I generated earlier.\n"
                "Reply to a transcript file with `/diagram` to create a diagram!",
                parse_mode="Markdown",
            )
            try:
                analytics.capture(distinct_id, "diagram_error_no_document")
            except Exception:
                pass
            return

        # Check if it's a .txt file (transcript)
        if not replied_message.document.file_name.endswith(".txt"):
            await update.message.reply_text(
                "❌ **Please reply to a transcript file**\n\n"
                "The `/diagram` command works with transcript files (.txt) that I generated earlier.\n"
                "Reply to a transcript file with `/diagram` to create a diagram!",
                parse_mode="Markdown",
            )
            try:
                analytics.capture(
                    distinct_id,
                    "diagram_error_not_txt",
                    {"file_name": replied_message.document.file_name},
                )
            except Exception:
                pass
            return

        # Extract custom prompt if provided
        custom_prompt = None
        if context.args:
            custom_prompt = " ".join(context.args)
        try:
            analytics.capture(
                distinct_id,
                "diagram_requested",
                {"has_custom_prompt": bool(custom_prompt)},
            )
        except Exception:
            pass

        # Send processing message
        processing_msg = await update.message.reply_text(
            "📊 **Creating diagram from transcript...**\n\n"
            "🔄 This will take a moment...",
            parse_mode="Markdown",
        )

        temp_files_to_cleanup = []

        try:
            # Download the transcript file
            transcript_file = await replied_message.document.get_file()

            # Create a temporary file to store the transcript
            with tempfile.NamedTemporaryFile(
                mode="w+", suffix=".txt", delete=False
            ) as temp_file:
                temp_file_path = temp_file.name

            temp_files_to_cleanup.append(temp_file_path)

            # Download the transcript content
            await transcript_file.download_to_drive(temp_file_path)

            # Read the transcript content
            with open(temp_file_path, "r", encoding="utf-8") as f:
                transcript_content = f.read()

            if not transcript_content.strip():
                await processing_msg.edit_text(
                    "❌ **Empty transcript file**\n\n"
                    "The transcript file appears to be empty. Please try with a different file.",
                    parse_mode="Markdown",
                )
                try:
                    analytics.capture(distinct_id, "diagram_error_empty_transcript")
                except Exception:
                    pass
                return

            # Update processing message
            prompt_text = (
                f" with custom prompt: '{custom_prompt}'" if custom_prompt else ""
            )
            await processing_msg.edit_text(
                f"📊 **Creating diagram from transcript{prompt_text}...**\n\n"
                "🎨 Generating diagram...",
                parse_mode="Markdown",
            )

            # Generate diagram
            diagram_path = await self.diagram_service.create_diagram_from_transcript(
                transcript_content, custom_prompt
            )

            if not diagram_path:
                await processing_msg.edit_text(
                    "❌ **Failed to generate diagram**\n\n"
                    "Could not create a diagram from the transcript. This might be due to:\n"
                    "• Complex transcript content\n"
                    "• AI model limitations\n"
                    "• Technical issues\n\n"
                    "Please try again or use a different transcript.",
                    parse_mode="Markdown",
                )
                try:
                    analytics.capture(distinct_id, "diagram_failed")
                except Exception:
                    pass
                return

            temp_files_to_cleanup.append(diagram_path)

            # Send the diagram
            with open(diagram_path, "rb") as diagram_file:
                caption = "📊 **Diagram Generated!**\n\n"
                if custom_prompt:
                    caption += f"Based on: {custom_prompt}\n"
                caption += f"From: {replied_message.document.file_name}"

                await context.bot.send_photo(
                    chat_id=update.effective_chat.id,
                    photo=diagram_file,
                    caption=caption,
                    parse_mode="Markdown",
                )

            # Update processing message with success
            await processing_msg.edit_text(
                "✅ **Diagram created successfully!**\n\n📊 Check the diagram above!",
                parse_mode="Markdown",
            )

            logger.info(f"Successfully created diagram for user {user_id}")
            try:
                analytics.capture(distinct_id, "diagram_succeeded")
            except Exception:
                pass

        except Exception as e:
            logger.error(
                f"Error creating diagram for user {user_id}: {e}", exc_info=True
            )
            await processing_msg.edit_text(
                f"❌ **Error creating diagram**\n\n"
                f"Error: {str(e)}\n\n"
                f"Please try again with a different transcript.",
                parse_mode="Markdown",
            )
            try:
                analytics.capture(distinct_id, "diagram_error", {"error": str(e)[:200]})
            except Exception:
                pass
        finally:
            # Cleanup all temporary files
            for temp_file in temp_files_to_cleanup:
                try:
                    if os.path.exists(temp_file):
                        os.remove(temp_file)
                        logger.debug(f"Cleaned up temp file: {temp_file}")
                except Exception as e:
                    logger.warning(f"Failed to cleanup temp file {temp_file}: {e}")

    async def handle_transcript_question(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle questions about transcript files when user replies to a transcript."""
        user_id = update.effective_user.id
        distinct_id = tg_distinct_id(user_id)
        question = update.message.text

        # Check if this is a reply to a message
        if not update.message.reply_to_message:
            return  # This handler should only be called for replies

        replied_message = update.message.reply_to_message

        # Check if the replied message has a document
        if not replied_message.document:
            return  # Not a document reply

        # Check if it's a transcript file (by filename pattern)
        file_name = replied_message.document.file_name
        if (
            not file_name
            or not file_name.startswith("transcript_")
            or not file_name.endswith(".txt")
        ):
            return  # Not a transcript file

        logger.info(f"User {user_id} asked question about transcript: {question[:100]}")
        try:
            self._identify_telegram_user(update.effective_user)
            analytics.capture(
                distinct_id,
                "transcript_question_received",
                {"question_len": len(question or "")},
            )
        except Exception:
            pass

        # Send processing message
        processing_msg = await update.message.reply_text(
            f"🤔 **Analyzing transcript to answer your question...**\n\n"
            f"❓ Question: {question[:200]}{'...' if len(question) > 200 else ''}\n\n"
            f"🔄 Processing...",
            parse_mode="Markdown",
        )

        temp_files_to_cleanup = []

        try:
            # Download the transcript file
            transcript_file = await replied_message.document.get_file()

            # Create a temporary file to store the transcript
            with tempfile.NamedTemporaryFile(
                mode="w+", suffix=".txt", delete=False
            ) as temp_file:
                temp_file_path = temp_file.name

            temp_files_to_cleanup.append(temp_file_path)

            # Download the transcript content
            await transcript_file.download_to_drive(temp_file_path)

            # Read the transcript content
            transcript_content = (
                await self.question_answering_service.read_transcript_file(
                    temp_file_path
                )
            )

            if not transcript_content:
                await processing_msg.edit_text(
                    "❌ **Could not read transcript file**\n\n"
                    "The transcript file appears to be empty or corrupted. Please try with a different file.",
                    parse_mode="Markdown",
                )
                return

            # Update processing message
            await processing_msg.edit_text(
                f"🤔 **Analyzing transcript to answer your question...**\n\n"
                f"❓ Question: {question[:200]}{'...' if len(question) > 200 else ''}\n\n"
                f"🧠 Generating answer with Claude Sonnet 4...",
                parse_mode="Markdown",
            )

            # Get answer from Claude Sonnet 4
            answer = (
                await self.question_answering_service.answer_question_about_transcript(
                    transcript_content, question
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
                try:
                    analytics.capture(distinct_id, "transcript_question_failed")
                except Exception:
                    pass
                return

            # Prepare the answer message
            answer_message = f"🤖 **Answer about transcript:**\n\n"
            answer_message += f"❓ **Question:** {question}\n\n"
            answer_message += f"💡 **Answer:**\n{answer}"

            # Send the answer, splitting if too long
            if len(answer_message) <= 4096:
                try:
                    await processing_msg.edit_text(
                        answer_message,
                        parse_mode="Markdown",
                    )
                except Exception as e:
                    logger.warning(
                        f"Failed to send answer with Markdown, trying without formatting: {e}"
                    )
                    # Fallback to plain text if markdown fails
                    await processing_msg.edit_text(answer_message)
            else:
                # Split long answers
                chunks = self._split_message(answer_message, 4000)

                # Edit the first message
                try:
                    await processing_msg.edit_text(
                        chunks[0],
                        parse_mode="Markdown",
                    )
                except Exception as e:
                    logger.warning(f"Failed to send first chunk with Markdown: {e}")
                    await processing_msg.edit_text(chunks[0])

                # Send remaining chunks as new messages
                for i, chunk in enumerate(chunks[1:], 2):
                    try:
                        await context.bot.send_message(
                            chat_id=update.effective_chat.id,
                            text=f"🤖 **Answer (Part {i}):**\n\n{chunk}",
                            parse_mode="Markdown",
                        )
                    except Exception as e:
                        logger.warning(f"Failed to send chunk {i} with Markdown: {e}")
                        await context.bot.send_message(
                            chat_id=update.effective_chat.id,
                            text=f"🤖 Answer (Part {i}):\n\n{chunk}",
                        )

            logger.info(f"Successfully answered question for user {user_id}")
            try:
                analytics.capture(
                    distinct_id,
                    "transcript_question_answered",
                    {"answer_len": len(answer or "")},
                )
            except Exception:
                pass

        except Exception as e:
            logger.error(
                f"Error answering transcript question for user {user_id}: {e}",
                exc_info=True,
            )
            await processing_msg.edit_text(
                f"❌ **Error processing your question**\n\n"
                f"Error: {str(e)}\n\n"
                f"Please try again or rephrase your question.",
                parse_mode="Markdown",
            )
            try:
                analytics.capture(
                    distinct_id, "transcript_question_error", {"error": str(e)[:200]}
                )
            except Exception:
                pass
        finally:
            # Cleanup all temporary files
            for temp_file in temp_files_to_cleanup:
                try:
                    if os.path.exists(temp_file):
                        os.remove(temp_file)
                        logger.debug(f"Cleaned up temp file: {temp_file}")
                except Exception as e:
                    logger.warning(f"Failed to cleanup temp file {temp_file}: {e}")

    async def handle_file(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle file uploads (documents, audio, video) with large file support up to 2GB."""
        user_id = update.effective_user.id
        distinct_id = tg_distinct_id(user_id)
        # Identify user even if they didn't run /start
        try:
            self._identify_telegram_user(update.effective_user)
        except Exception:
            pass
        chat_id = update.effective_chat.id
        message_id = update.message.message_id

        # Get the message date for transcription metadata
        message_date = update.message.date

        # Get file info from different message types
        file_obj = None
        file_name = None
        file_size = None
        file_id = None

        if update.message.document:
            file_obj = update.message.document
            file_name = file_obj.file_name
            file_size = file_obj.file_size
            file_id = file_obj.file_id
        elif update.message.audio:
            file_obj = update.message.audio
            file_name = (
                file_obj.file_name
                or f"audio_{file_obj.file_id[:8]}.{file_obj.mime_type.split('/')[-1] if file_obj.mime_type else 'mp3'}"
            )
            file_size = file_obj.file_size
            file_id = file_obj.file_id
        elif update.message.video:
            file_obj = update.message.video
            file_name = file_obj.file_name or f"video_{file_obj.file_id[:8]}.mp4"
            file_size = file_obj.file_size
            file_id = file_obj.file_id
        elif update.message.voice:
            file_obj = update.message.voice
            file_name = f"voice_{file_obj.file_id[:8]}.ogg"
            file_size = file_obj.file_size
            file_id = file_obj.file_id
        elif update.message.video_note:
            file_obj = update.message.video_note
            file_name = f"video_note_{file_obj.file_id[:8]}.mp4"
            file_size = file_obj.file_size
            file_id = file_obj.file_id
        else:
            await update.message.reply_text(
                "❌ No supported file found! Please send a video or audio file.",
                parse_mode="Markdown",
            )
            try:
                analytics.capture(distinct_id, "file_not_found_in_message")
            except Exception:
                pass
            return

        logger.info(f"User {user_id} uploaded file: {file_name}")
        logger.debug(
            f"File details - Name: {file_name}, Size: {file_size}, ID: {file_id}"
        )
        try:
            analytics.capture(
                distinct_id,
                "file_received",
                {
                    "file_name": file_name,
                    "file_size": int(file_size or 0),
                    "message_kind": (
                        "document"
                        if update.message.document
                        else "audio"
                        if update.message.audio
                        else "video"
                        if update.message.video
                        else "voice"
                        if update.message.voice
                        else "video_note"
                        if update.message.video_note
                        else "unknown"
                    ),
                },
            )
        except Exception:
            pass

        # Check file type first
        if not self._is_supported_file_type(file_name):
            await update.message.reply_text(
                "❌ Unsupported file format! Please send a video or audio file.\n\n"
                "**Supported formats:**\n"
                "• Video: MP4, AVI, MOV, MKV, WMV, WebM\n"
                "• Audio: MP3, WAV, AAC, FLAC, OGG, M4A\n"
                "• Voice messages and video notes are also supported!",
                parse_mode="Markdown",
            )
            try:
                analytics.capture(
                    distinct_id, "file_unsupported", {"file_name": file_name}
                )
            except Exception:
                pass
            return

        # Check file size
        if file_size is None or file_size == 0:
            logger.warning(f"File size is None or 0 for file: {file_name}")
            await update.message.reply_text(
                f"⚠️ **Cannot determine file size**\n\n"
                f"Unable to get file size information. This might be a temporary issue.\n"
                f"Please try uploading the file again.",
                parse_mode="Markdown",
            )
            try:
                analytics.capture(
                    distinct_id, "file_size_unknown", {"file_name": file_name}
                )
            except Exception:
                pass
            return

        file_size_mb = file_size / (1024 * 1024)
        settings = get_settings()

        # Check if file is too large (over 2GB)
        if file_size_mb > settings.max_file_size_mb:
            await update.message.reply_text(
                f"📁 **File too large ({file_size_mb:.1f}MB)**\n\n"
                f"Maximum supported file size is {settings.max_file_size_mb}MB (2GB).\n\n"
                f"**Solutions:**\n"
                f"• Compress your file to reduce size\n"
                f"• For videos: extract audio only (much smaller)\n"
                f"• Split long recordings into shorter segments\n\n"
                f"Then send the smaller file and I'll transcribe it! 🚀",
                parse_mode="Markdown",
            )
            try:
                analytics.capture(
                    distinct_id, "file_too_large", {"file_size_mb": float(file_size_mb)}
                )
            except Exception:
                pass
            return

        # Send processing message
        escaped_file_name = self._escape_markdown(file_name)
        processing_msg = await update.message.reply_text(
            f"🔄 **Processing {escaped_file_name}**\n\n"
            f"📁 Size: {file_size_mb:.1f}MB\n"
            f"⏳ This will take a few minutes...",
            parse_mode="Markdown",
        )

        temp_files_to_cleanup = []

        try:
            # Use MTProto for all file downloads (supports files up to 2GB)
            await processing_msg.edit_text(
                f"🔄 **Processing {escaped_file_name}**\n\n"
                f"📁 Size: {file_size_mb:.1f}MB\n"
                f"📥 Downloading...",
                parse_mode="Markdown",
            )

            # Progress callback for downloads
            last_progress = 0

            async def progress_callback(current: int, total: int):
                nonlocal last_progress
                progress = int((current / total) * 100)

                # Update every 10% to avoid rate limits
                if progress >= last_progress + 10:
                    last_progress = progress
                    try:
                        await processing_msg.edit_text(
                            f"🔄 **Processing {escaped_file_name}**\n\n"
                            f"📁 Size: {file_size_mb:.1f}MB\n"
                            f"📥 Downloading... {progress}%",
                            parse_mode="Markdown",
                        )
                    except Exception:
                        # Ignore rate limit errors during progress updates
                        pass

            temp_file_path = await self.mtproto_downloader.download_file_by_message(
                chat_id, message_id, progress_callback
            )

            if not temp_file_path:
                await processing_msg.edit_text(
                    f"❌ **Failed to download {escaped_file_name}**\n\n"
                    f"Could not download the file. Please try again.",
                    parse_mode="Markdown",
                )
                return

            temp_files_to_cleanup.append(temp_file_path)
            logger.info(f"Downloaded {file_size_mb:.1f}MB file via MTProto")

            # Extract media duration
            media_duration_seconds = None
            media_duration_minutes = None
            try:
                media_info = await self.media_info_service.get_media_info(
                    temp_file_path
                )
                media_duration_seconds = media_info.get("duration_seconds")
                media_duration_minutes = media_info.get("duration_minutes")

                if media_duration_seconds:
                    logger.info(
                        f"Media duration: {media_duration_minutes:.2f} minutes ({media_duration_seconds:.0f} seconds)"
                    )
                else:
                    logger.warning("Could not extract media duration")
            except Exception as e:
                logger.warning(f"Failed to extract media info: {e}")

            try:
                analytics.capture(
                    distinct_id,
                    "download_succeeded",
                    {
                        "file_size_mb": float(file_size_mb),
                        "duration_seconds": float(media_duration_seconds)
                        if media_duration_seconds
                        else None,
                        "duration_minutes": float(media_duration_minutes)
                        if media_duration_minutes
                        else None,
                    },
                )
            except Exception:
                pass

            # Start transcription
            await processing_msg.edit_text(
                f"🔄 **Processing {escaped_file_name}**\n\n"
                f"📁 Size: {file_size_mb:.1f}MB\n"
                f"🎙️ Transcribing...",
                parse_mode="Markdown",
            )
            try:
                analytics.capture(
                    distinct_id,
                    "transcription_started",
                    {
                        "file_size_mb": float(file_size_mb),
                        "duration_seconds": float(media_duration_seconds)
                        if media_duration_seconds
                        else None,
                        "duration_minutes": float(media_duration_minutes)
                        if media_duration_minutes
                        else None,
                    },
                )
            except Exception:
                pass

            # Transcribe the file
            transcript = await self.transcription_service.transcribe_file(
                temp_file_path
            )

            if not transcript:
                await processing_msg.edit_text(
                    f"❌ **Could not transcribe {escaped_file_name}**\n\n"
                    f"This might be due to audio quality or format issues.\n"
                    f"Please try with a different file.",
                    parse_mode="Markdown",
                )
                try:
                    analytics.capture(distinct_id, "transcription_failed")
                except Exception:
                    pass
                return

            # Update progress for speaker identification
            await processing_msg.edit_text(
                f"🔄 **Processing {escaped_file_name}**\n\n"
                f"📁 Size: {file_size_mb:.1f}MB\n"
                f"👥 Identifying speakers...",
                parse_mode="Markdown",
            )

            # Identify and replace speaker names using existing AI-based method
            transcript = await self.speaker_identification_service.process_transcript_with_speaker_names(
                transcript
            )

            # Add date header to transcript
            formatted_date = message_date.strftime("%B %d, %Y at %H:%M")
            transcript_with_date = f"Recording Date: {formatted_date}\n\n{transcript}"

            # Create transcript file
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            transcript_filename = f"transcript_{timestamp}.txt"
            transcript_file_path = await self.file_service.create_text_file(
                transcript_with_date, transcript_filename
            )
            temp_files_to_cleanup.append(transcript_file_path)

            # Update progress
            await processing_msg.edit_text(
                f"🔄 **Processing {escaped_file_name}**\n\n"
                f"📁 Size: {file_size_mb:.1f}MB\n"
                f"📝 Creating summary...",
                parse_mode="Markdown",
            )

            # Send transcript file
            with open(transcript_file_path, "rb") as transcript_file:
                await context.bot.send_document(
                    chat_id=update.effective_chat.id,
                    document=transcript_file,
                    filename=transcript_filename,
                    caption=f"📄 **Transcript ready!**\n\nFrom: {escaped_file_name}",
                    parse_mode="Markdown",
                )
            try:
                analytics.capture(
                    distinct_id,
                    "transcription_succeeded",
                    {
                        "transcript_chars": len(transcript or ""),
                        "duration_seconds": float(media_duration_seconds)
                        if media_duration_seconds
                        else None,
                        "duration_minutes": float(media_duration_minutes)
                        if media_duration_minutes
                        else None,
                    },
                )
            except Exception:
                pass

            # Create summary with date
            summary = (
                await self.summarization_service.create_summary_with_action_points(
                    transcript, recording_date=formatted_date
                )
            )

            if summary:
                # Send summary as formatted message (Telegram classic Markdown uses single * for bold)
                summary_message = f"📋 *Summary & Action Points*\n\n{summary}"

                # Split long messages if needed
                if len(summary_message) <= 4096:
                    try:
                        await context.bot.send_message(
                            chat_id=update.effective_chat.id,
                            text=summary_message,
                            parse_mode="Markdown",
                        )
                    except Exception as e:
                        logger.warning(
                            f"Failed to send with Markdown, trying without formatting: {e}"
                        )
                        # Fallback to plain text if markdown fails
                        await context.bot.send_message(
                            chat_id=update.effective_chat.id,
                            text=summary_message,
                        )
                else:
                    chunks = self._split_message(summary_message, 4000)
                    for i, chunk in enumerate(chunks):
                        try:
                            if i == 0:
                                await context.bot.send_message(
                                    chat_id=update.effective_chat.id,
                                    text=chunk,
                                    parse_mode="Markdown",
                                )
                            else:
                                await context.bot.send_message(
                                    chat_id=update.effective_chat.id,
                                    text=f"📋 *Summary & Action Points (Part {i + 1})*\n\n{chunk}",
                                    parse_mode="Markdown",
                                )
                        except Exception as e:
                            logger.warning(
                                f"Failed to send chunk {i + 1} with Markdown, trying without formatting: {e}"
                            )
                            # Fallback to plain text if markdown fails
                            if i == 0:
                                await context.bot.send_message(
                                    chat_id=update.effective_chat.id,
                                    text=chunk,
                                )
                            else:
                                await context.bot.send_message(
                                    chat_id=update.effective_chat.id,
                                    text=f"📋 Summary & Action Points (Part {i + 1})\n\n{chunk}",
                                )

                try:
                    await processing_msg.edit_text(
                        f"✅ **{escaped_file_name} processed successfully!**\n\n"
                        f"📄 Transcript and summary are ready above.",
                        parse_mode="Markdown",
                    )
                except Exception as e:
                    logger.warning(f"Failed to send success message with Markdown: {e}")
                    await processing_msg.edit_text(
                        f"✅ {escaped_file_name} processed successfully!\n\n"
                        f"📄 Transcript and summary are ready above.",
                    )
                try:
                    analytics.capture(
                        distinct_id,
                        "summary_succeeded",
                        {"summary_chars": len(summary or "")},
                    )
                except Exception:
                    pass
            else:
                await processing_msg.edit_text(
                    f"✅ **{escaped_file_name} transcribed!**\n\n"
                    f"📄 Transcript is ready above.\n"
                    f"⚠️ Summary generation failed, but you have the full transcript.",
                    parse_mode="Markdown",
                )
                try:
                    analytics.capture(distinct_id, "summary_failed")
                except Exception:
                    pass

            duration_str = (
                f" ({media_duration_minutes:.2f} min)" if media_duration_minutes else ""
            )
            logger.info(
                f"Successfully processed {file_size_mb:.1f}MB file{duration_str} for user {user_id}"
            )

        except Exception as e:
            logger.error(
                f"Error processing file for user {user_id}: {e}", exc_info=True
            )
            await processing_msg.edit_text(
                f"❌ **Error processing {escaped_file_name}**\n\n"
                f"Error: {str(e)}\n\n"
                f"Please try again with a different file.",
                parse_mode="Markdown",
            )
            try:
                analytics.capture(
                    distinct_id, "processing_error", {"error": str(e)[:200]}
                )
            except Exception:
                pass
        finally:
            # Cleanup all temporary files
            for temp_file in temp_files_to_cleanup:
                try:
                    if os.path.exists(temp_file):
                        os.remove(temp_file)
                        logger.debug(f"Cleaned up temp file: {temp_file}")
                except Exception as e:
                    logger.warning(f"Failed to cleanup temp file {temp_file}: {e}")

    async def handle_text_message(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle text messages - check if it's a transcript question first."""
        # Check if this is a reply to a transcript file
        if (
            update.message.reply_to_message
            and update.message.reply_to_message.document
            and update.message.reply_to_message.document.file_name
            and update.message.reply_to_message.document.file_name.startswith(
                "transcript_"
            )
            and update.message.reply_to_message.document.file_name.endswith(".txt")
        ):
            # This is a question about a transcript
            await self.handle_transcript_question(update, context)
        else:
            # Regular unsupported message
            await update.message.reply_text(
                "📎 Please send me a video or audio file to transcribe!\n\n"
                "💡 **New feature:** You can also reply to any transcript file with a question and I'll answer it using Claude Sonnet 4!\n\n"
                "Use /help to see supported formats and usage instructions.",
                parse_mode="Markdown",
            )

    def _is_supported_file_type(self, filename: str | None) -> bool:
        """Check if the file type is supported."""
        if not filename:
            return False

        # Voice messages and video notes are always supported (Telegram handles format)
        if filename.startswith("voice_") or filename.startswith("video_note_"):
            return True

        extension = os.path.splitext(filename)[1].lower()

        supported_extensions = {
            # Video formats
            ".mp4",
            ".avi",
            ".mov",
            ".mkv",
            ".wmv",
            ".flv",
            ".webm",
            # Audio formats
            ".mp3",
            ".wav",
            ".aac",
            ".flac",
            ".ogg",
            ".m4a",
            ".wma",
            ".opus",
        }

        return extension in supported_extensions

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

    def _split_message(self, message: str, max_length: int) -> list[str]:
        """Split a long message into chunks."""
        if len(message) <= max_length:
            return [message]

        chunks = []
        current_chunk = ""

        for line in message.split("\n"):
            if len(current_chunk) + len(line) + 1 <= max_length:
                current_chunk += line + "\n"
            else:
                if current_chunk:
                    chunks.append(current_chunk.rstrip())
                current_chunk = line + "\n"

        if current_chunk:
            chunks.append(current_chunk.rstrip())

        return chunks

    def _identify_telegram_user(self, user) -> None:
        """Send user identity and metadata to analytics (PostHog)."""
        try:
            distinct_id = tg_distinct_id(user.id)
            analytics.identify(
                distinct_id,
                {
                    "platform": "telegram",
                    "telegram_id": user.id,
                    "username": getattr(user, "username", None),
                    "first_name": getattr(user, "first_name", None),
                    "last_name": getattr(user, "last_name", None),
                    "language_code": getattr(user, "language_code", None),
                    "is_bot": getattr(user, "is_bot", None),
                    "is_premium": getattr(user, "is_premium", None),
                },
            )
        except Exception:
            pass

    def setup_handlers(self, application: Application) -> None:
        """Set up all command and message handlers."""
        # Command handlers
        application.add_handler(CommandHandler("start", self.start_command))
        application.add_handler(CommandHandler("help", self.help_command))
        application.add_handler(CommandHandler("diagram", self.diagram_command))
        application.add_handler(CommandHandler("memory", self.memory_command))
        application.add_handler(CommandHandler("connect", self.connect_command))
        application.add_handler(CommandHandler("status", self.status_command))
        application.add_handler(CommandHandler("disconnect", self.disconnect_command))
        application.add_handler(CommandHandler("bridge", self.bridge_command))

        # File handlers (documents, audio, video, voice, video notes)
        application.add_handler(MessageHandler(filters.Document.ALL, self.handle_file))
        application.add_handler(MessageHandler(filters.AUDIO, self.handle_file))
        application.add_handler(MessageHandler(filters.VIDEO, self.handle_file))
        application.add_handler(MessageHandler(filters.VOICE, self.handle_file))
        application.add_handler(MessageHandler(filters.VIDEO_NOTE, self.handle_file))

        # Handle text messages (including transcript questions)
        application.add_handler(
            MessageHandler(filters.TEXT & ~filters.COMMAND, self.handle_text_message)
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
