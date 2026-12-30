"""Long user-facing messages."""


def welcome_message(ai_provider: str) -> str:
    return f"""
🎥 **Video/Audio Transcription Bot** 🎙️

Welcome! I'm your AI-powered transcription assistant. I can help you transcribe videos, create summaries and answer questions about them using **{ai_provider}** and **Deepgram Nova-2**.

**✨ Core Capabilities:**

🎬 **Transcription & Summarization**
• Transcribe video/audio files up to **2GB** in size
• Speaker labels that show who spoke (turn them off in /settings)
• Smart speaker name detection from conversation
• Optional AI summaries with action points
• Adds the date of your message to the transcript

💬 **Transcript Q&A**
• Reply to any transcript file with your question
• Get AI-powered answers using {ai_provider}
• Examples: "What were the action items?", "Who participated?", "Summarize key decisions"

🔗 **Zoom Integration**
• Connect your Zoom account to auto-process recordings
• Receive transcripts in Telegram when meetings end
• Use `/connect` to link your account

**📋 Available Commands:**
/start - Show this welcome message
/help - Show detailed help and features
/settings - Turn speaker labels on or off
/connect - Connect Zoom account
/status - Check that the Zoom integration is set up
/disconnect - How to disconnect Zoom

**🎯 Supported Formats:**
• **Video:** MP4, AVI, MOV, MKV, WMV, FLV, WebM
• **Audio:** MP3, WAV, AAC, FLAC, OGG, M4A, WMA

**🚀 Quick Start:**
Just send me any video or audio file and choose: transcript only, or transcript + summary.
        """


def help_message(ai_provider: str) -> str:
    return f"""
📖 **Help & Features Guide**

**🎯 What I Can Do:**

**1️⃣ Transcribe Audio & Video**
Send me any media file (up to 2GB) and I'll:
• Extract audio and transcribe it using Deepgram Nova-2
• Identify different speakers (turn this off in /settings)
• Detect actual speaker names from conversation
• Add timestamps and professional formatting
• Add the date of your message to the transcript

**2️⃣ Generate Smart Summaries**
If you choose "Transcript + summary", I'll also create:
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

**4️⃣ Zoom Integration**
Connect your Zoom account:
• Auto-process cloud recordings
• Get transcripts in Telegram when meetings end
• Use `/connect` to set up

**📋 All Commands:**

/start - Welcome message with quick overview
/help - This detailed help guide
/settings - Turn speaker labels on or off
/connect - Link Zoom account
/status - Check that the Zoom integration is set up
/disconnect - How to disconnect Zoom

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
✅ Speaker labels are on by default. Without them you get plain text
✅ Progress updates during processing

**🚀 Getting Started:**

1. Send any video/audio file
2. Choose transcript only, or transcript + summary
3. Wait for the result (I'll show progress)
4. Ask questions by replying to transcript

**❓ Questions?**
Just send me a file and I'll handle everything automatically!
        """
