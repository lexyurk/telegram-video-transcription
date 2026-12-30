"""Transcription service for handling Deepgram transcription."""

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO

from deepgram import DeepgramClient
from loguru import logger

from telegram_bot.config import get_settings


class _ReplayableFileBody:
    """A bounded iterable that restarts when the SDK retries the HTTP request."""

    def __init__(self, file: BinaryIO) -> None:
        self.file = file

    def fileno(self) -> int:
        # Let HTTPX retain Content-Length rather than switch to chunked encoding.
        return self.file.fileno()

    def __iter__(self) -> Iterator[bytes]:
        self.file.seek(0)
        while chunk := self.file.read(65_536):
            yield chunk


class TranscriptionService:
    """Service for handling Deepgram transcription with advanced features."""

    def __init__(self) -> None:
        """Initialize the transcription service."""
        settings = get_settings()

        # Initialize Deepgram client
        self.client = DeepgramClient(api_key=settings.deepgram_api_key)
        self.timeout_seconds = settings.deepgram_timeout_seconds

        logger.info(f"Initialized Deepgram client with {self.timeout_seconds}s timeout")

    def _transcribe_file_stream(self, file_path: str, **options: Any) -> Any:
        """Keep file ownership in the worker until the synchronous upload finishes.

        The SDK passes a replayable chunk iterable to HTTPX, so its existing
        HTTP retries resend the whole file without buffering it in memory.
        Opening here also avoids closing the file prematurely if the async caller
        is cancelled while its worker is still sending the request.
        """
        with open(file_path, "rb") as audio_file:
            return self.client.listen.v1.media.transcribe_file(
                request=_ReplayableFileBody(audio_file), **options
            )

    async def _transcribe(self, file_path: str, diarize: bool) -> dict[str, Any]:
        """Transcribe a file and return the first channel of the Deepgram results."""
        settings = get_settings()
        file_size_mb = Path(file_path).stat().st_size / (1024 * 1024)
        timeout = min(300 + max(0, int(file_size_mb * 120)), self.timeout_seconds)
        logger.info(
            "Transcribing {} ({:.1f}MB, timeout {}s)", file_path, file_size_mb, timeout
        )
        response = await asyncio.to_thread(
            self._transcribe_file_stream,
            file_path,
            model=settings.deepgram_model,
            detect_language=True,
            smart_format=settings.enable_smart_format,
            punctuate=settings.enable_punctuation,
            paragraphs=settings.enable_paragraphs,
            diarize=diarize,
            filler_words=settings.enable_filler_words,
            profanity_filter=settings.enable_profanity_filter,
            request_options={"timeout_in_seconds": timeout},
        )
        if not isinstance(response, dict):
            response = response.model_dump()
        channel = response["results"]["channels"][0]
        logger.info("Detected language: {}", channel.get("detected_language"))
        return channel["alternatives"][0]

    async def transcribe_audio(
        self, file_path: str, diarize: bool = True
    ) -> str | None:
        """Return the transcript, or None if there is none.

        `diarize` separates the speakers and labels them.
        """
        transcript, _ = await self.transcribe_with_segments(file_path, diarize)
        return transcript or None

    async def transcribe_with_segments(
        self, file_path: str, diarize: bool = True
    ) -> tuple[str | None, list[dict[str, Any]]]:
        """Return the transcript and its {start, end, speaker, text} segments.

        The transcript is None after a failure and empty without speech.
        """
        try:
            alternative = await self._transcribe(file_path, diarize)
            transcript = _format_transcript(alternative, diarize)
            if alternative.get("words") and not transcript:
                raise ValueError("Deepgram returned speech without a transcript")
            return transcript, _extract_segments(alternative)
        except Exception:
            logger.exception("Transcription failed")
            return None, []


def _paragraphs(alternative: dict[str, Any]) -> list[tuple[Any, list[dict[str, Any]]]]:
    """Return (speaker, sentences) pairs, without sentences that have no text."""
    paragraphs = (alternative.get("paragraphs") or {}).get("paragraphs") or []
    return [
        (
            paragraph.get("speaker"),
            [
                sentence
                for sentence in paragraph.get("sentences") or []
                if (sentence.get("text") or "").strip()
            ],
        )
        for paragraph in paragraphs
    ]


def _is_timed(item: dict[str, Any]) -> bool:
    return item.get("start") is not None and item.get("end") is not None


def _format_transcript(alternative: dict[str, Any], label_speakers: bool) -> str:
    """Join paragraphs as "Speaker N: text", or return the plain transcript."""
    sections = []
    for speaker, sentences in _paragraphs(alternative):
        text = " ".join(sentence["text"].strip() for sentence in sentences)
        if text and label_speakers and speaker is not None:
            text = f"Speaker {int(speaker)}: {text}"
        if text:
            sections.append(text)
    return "\n\n".join(sections) or (alternative.get("transcript") or "").strip()


def _extract_segments(alternative: dict[str, Any]) -> list[dict[str, Any]]:
    """Return diarized sentences, or runs of words when there are no paragraphs."""
    segments = [
        {
            "start": sentence["start"],
            "end": sentence["end"],
            "speaker": int(speaker),
            "text": sentence["text"],
        }
        for speaker, sentences in _paragraphs(alternative)
        if speaker is not None
        for sentence in sentences
        if _is_timed(sentence)
    ]
    if segments:
        return segments
    for word in alternative.get("words") or []:
        if word.get("speaker") is None or not word.get("word") or not _is_timed(word):
            continue
        speaker = int(word["speaker"])
        last = segments[-1] if segments else None
        if last and last["speaker"] == speaker and word["start"] - last["end"] <= 0.5:
            last["end"] = word["end"]
            last["text"] += f" {word['word']}"
        else:
            segments.append(
                {
                    "start": word["start"],
                    "end": word["end"],
                    "speaker": speaker,
                    "text": word["word"],
                }
            )
    return segments
