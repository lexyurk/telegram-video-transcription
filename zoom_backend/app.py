import asyncio
import hashlib
import hmac
import json
import re
import sys
import time
import urllib.parse
from typing import Any
from weakref import WeakValueDictionary

import httpx
import jwt
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from loguru import logger

from analytics import analytics, tg_distinct_id, zoom_distinct_id
from telegram_bot.config import get_settings
from telegram_bot.services.file_service import FileService
from telegram_bot.services.speaker_identification_service import (
    SpeakerIdentificationService,
)
from telegram_bot.services.summarization_service import SummarizationService
from telegram_bot.services.transcription_service import TranscriptionService
from telegram_bot.temp_files import temp_files
from zoom_backend.db import (
    delete_connection,
    ensure_db,
    get_bridge_chat_id,
    get_chat_id_for_zoom_user,
    get_conn,
    get_connection_by_zoom_user_id,
    get_sent_audio,
    get_telegram_user_id_for_zoom_user,
    is_delivered,
    mark_audio_sent,
    mark_delivered,
    save_connection,
    update_tokens_by_zoom_user_id,
    upsert_user,
)
from zoom_backend.parts import (
    Part,
    find_part_transcript,
    is_same_recording,
    label_names,
    merge_files,
    parse_zoom_time,
    split_into_parts,
)
from zoom_backend.telegram_sender import (
    send_long_message,
    send_message,
    send_telegram_audio,
    send_telegram_document,
)
from zoom_backend.vtt import match_speaker_names, parse_vtt
from zoom_backend.zoom_client import (
    download_audio,
    download_text,
    fetch_participants,
    fetch_recording,
    pick_transcript_file,
    request_tokens,
)

# Tracebacks must not print variables: request URLs contain tokens.
logger.remove()
logger.add(sys.stderr, diagnose=False)

app = FastAPI(title="Zoom Integration Backend")


# One attempt every 10 s while Zoom is still generating its transcript.
TRANSCRIPT_ATTEMPTS = 6

# One lock per meeting being processed. Unused locks disappear on their own.
_meeting_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

# Files of meetings that are not delivered yet, so that a retry knows every part.
_known_files: dict[str, list[dict[str, Any]]] = {}


@app.on_event("startup")
async def startup_event() -> None:
    settings = get_settings()
    ensure_db(settings.zoom_db_path)


@app.get("/zoom/connect", response_model=None)
async def zoom_connect(
    telegram_chat_id: int, telegram_user_id: int, redirect: bool = False
):
    settings = get_settings()
    if not (
        settings.zoom_client_id and settings.zoom_redirect and settings.state_secret
    ):
        raise HTTPException(status_code=500, detail="Zoom not configured")

    state = jwt.encode(
        {"chat_id": telegram_chat_id, "uid": telegram_user_id, "ts": int(time.time())},
        settings.state_secret,
        algorithm="HS256",
    )
    params = {
        "response_type": "code",
        "client_id": settings.zoom_client_id,
        "redirect_uri": settings.zoom_redirect,
        "state": state,
    }
    url = f"https://zoom.us/oauth/authorize?{urllib.parse.urlencode(params)}"
    if redirect:
        return RedirectResponse(url=url, status_code=307)
    return {"authorize_url": url}


@app.get("/zoom/callback")
async def zoom_callback(code: str, state: str) -> PlainTextResponse:
    settings = get_settings()
    try:
        s = jwt.decode(state, settings.state_secret, algorithms=["HS256"])  # type: ignore[arg-type]
    except Exception:
        raise HTTPException(status_code=400, detail="bad state") from None

    async with httpx.AsyncClient(timeout=20.0) as client:
        tok = await request_tokens(
            client,
            settings,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": settings.zoom_redirect,
            },
        )
        try:
            tok.raise_for_status()
        except httpx.HTTPStatusError as e:
            raise HTTPException(
                status_code=400, detail=f"token exchange failed: {e.response.text}"
            ) from e
        tokens = tok.json()

        me = await client.get(
            "https://api.zoom.us/v2/users/me",
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        )
        me.raise_for_status()
        zoom_user = me.json()

    with get_conn(settings.zoom_db_path) as conn:
        user_id = upsert_user(conn, int(s["uid"]), int(s["chat_id"]))
        save_connection(
            conn, zoom_user["id"], user_id, tokens, email=zoom_user.get("email")
        )
    distinct_id = tg_distinct_id(int(s["uid"]))
    analytics.identify(
        distinct_id,
        {
            "platform": "telegram",
            "zoom_user_id": zoom_user.get("id"),
            "zoom_email": zoom_user.get("email"),
        },
    )
    analytics.capture(
        distinct_id, "zoom_connected", {"zoom_user_id": zoom_user.get("id")}
    )

    return PlainTextResponse("Zoom connected! You can close this window.")


def verify_signature(
    headers: dict[str, str], raw_body: bytes, secret: str, tolerance_seconds: int = 300
) -> bool:
    ts = headers.get("x-zm-request-timestamp")
    sig = headers.get("x-zm-signature")  # format: v0=hex
    if not ts or not sig:
        return False
    try:
        if abs(int(time.time()) - int(ts)) > tolerance_seconds:
            return False
    except Exception:
        return False
    msg = f"v0:{ts}:{raw_body.decode()}".encode()
    digest = hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig.encode(), f"v0={digest}".encode())


@app.post("/webhooks/zoom")
async def zoom_webhook(request: Request, background_tasks: BackgroundTasks):
    settings = get_settings()
    raw = await request.body()
    # Log key request details (no secrets)
    logger.info(
        "Zoom webhook POST: ua={}, ts={}, sig={}, content_length={}",
        request.headers.get("user-agent"),
        request.headers.get("x-zm-request-timestamp"),
        (request.headers.get("x-zm-signature") or "")[:16] + "...",
        request.headers.get("content-length"),
    )
    try:
        body = json.loads(raw.decode())
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json") from None

    # CRC validation
    if body.get("event") == "endpoint.url_validation":
        plain = body["payload"]["plainToken"]
        enc_hex = hmac.new(
            settings.zoom_webhook_secret.encode(), plain.encode(), hashlib.sha256
        ).hexdigest()
        logger.info(
            "CRC handled (hex): plainToken_len={}, encryptedToken_prefix={}...",
            len(plain),
            enc_hex[:12],
        )
        return JSONResponse({"plainToken": plain, "encryptedToken": enc_hex})

    if not verify_signature(request.headers, raw, settings.zoom_webhook_secret):
        raise HTTPException(status_code=401, detail="bad signature")

    event = body.get("event")
    if event in ("recording.completed", "recording.transcript_completed"):
        obj = body["payload"]["object"]
        zoom_user_id = obj["host_id"]
        meeting_uuid = obj["uuid"]
        logger.info(
            "{}: host_id={}, uuid_prefix={}...",
            event,
            zoom_user_id,
            str(meeting_uuid)[:10],
        )

        # Look up chat_id and telegram_user_id
        with get_conn(settings.zoom_db_path) as conn:
            chat_id = get_chat_id_for_zoom_user(conn, zoom_user_id)
            telegram_user_id = get_telegram_user_id_for_zoom_user(conn, zoom_user_id)
        if not chat_id:
            _track(
                telegram_user_id,
                zoom_user_id,
                "zoom_recording_event_unlinked",
                {"event": event},
            )
            return JSONResponse({"ok": True})

        # Enqueue background processing to respond fast to Zoom
        background_tasks.add_task(
            deliver_recording,
            meeting_uuid,
            zoom_user_id,
            int(chat_id),
            # This token is only for the links in this event.
            [
                {**file, "download_token": body.get("download_token")}
                for file in obj.get("recording_files") or []
            ],
            obj.get("topic"),
            obj.get("start_time"),
            telegram_user_id,  # Pass telegram_user_id to background task
        )
        _track(
            telegram_user_id,
            zoom_user_id,
            "zoom_recording_event_received",
            {"event": event},
        )
        return JSONResponse({"ok": True})

    return JSONResponse({"ok": True})


def _track(
    telegram_user_id: int | None, zoom_user_id: str, event: str, properties: dict
) -> None:
    """Capture an event for the Telegram user, or the Zoom user if not linked."""
    distinct_id = (
        tg_distinct_id(telegram_user_id)
        if telegram_user_id
        else zoom_distinct_id(zoom_user_id)
    )
    analytics.capture(distinct_id, event, properties)


async def _get_access_token(zoom_user_id: str) -> str | None:
    """Return the user's access token, refreshed when about to expire."""
    settings = get_settings()
    with get_conn(settings.zoom_db_path) as conn:
        connection = get_connection_by_zoom_user_id(conn, zoom_user_id)
    if not connection:
        return None
    access_token = connection["access_token"]
    expires_at = connection["expires_at"]
    if expires_at and expires_at - time.time() < 30:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await request_tokens(
                client,
                settings,
                {
                    "grant_type": "refresh_token",
                    "refresh_token": connection["refresh_token"],
                },
            )
        if response.status_code == 200:
            tokens = response.json()
            with get_conn(settings.zoom_db_path) as conn:
                update_tokens_by_zoom_user_id(conn, zoom_user_id, tokens)
            access_token = tokens.get("access_token", access_token)
    return access_token


def _offset_hint(
    meeting_start: str | None, audio_start: str | None, cues: list[dict[str, Any]]
) -> float | None:
    """Estimate how many seconds after the VTT's zero the audio starts."""
    meeting, audio = parse_zoom_time(meeting_start), parse_zoom_time(audio_start)
    if meeting and audio:
        return (audio - meeting).total_seconds()
    first_cue = min(cue["start"] for cue in cues)
    return first_cue if first_cue > 60.0 else None


def _merge(recording: dict[str, Any], newer: dict[str, Any]) -> None:
    """Update recording metadata, keeping values and files the newer response lacks."""
    files = merge_files(
        recording.get("recording_files") or [], newer.get("recording_files") or []
    )
    recording.update({k: v for k, v in newer.items() if v})
    recording["recording_files"] = files


def _remember_files(meeting_uuid: str, files: list[dict[str, Any]]) -> list:
    """Add files to those known for a meeting, and return all of them."""
    known = merge_files(_known_files.get(meeting_uuid, []), files)
    _known_files[meeting_uuid] = known
    return known


def _download_tokens(
    recording: dict[str, Any], file: dict[str, Any], access_token: str
) -> list[str]:
    tokens = [
        recording.get("download_access_token"),
        access_token,
        file.get("download_token"),
    ]
    return list(dict.fromkeys(token for token in tokens if token))


async def _download_part(
    recording: dict[str, Any], part: Part, access_token: str
) -> None:
    """Download the first format that works. A known file can be deleted since."""
    error: Exception = RuntimeError("Zoom gave no link to the recording")
    for file in part.formats:
        for token in _download_tokens(recording, file, access_token):
            try:
                part.path = await download_audio(file["download_url"], token)
                part.file = file
                return
            except (RuntimeError, KeyError, httpx.HTTPError, httpx.InvalidURL) as e:
                logger.warning("Zoom file download failed: {}", type(e).__name__)
                error = e
    raise error


async def _match_names(
    recording: dict[str, Any], part: Part, alone: bool, access_token: str
) -> dict[str, str] | None:
    """Map a part's speakers to names, or return None without a Zoom transcript."""
    files, offset = recording.get("recording_files", []), 0.0
    if alone:
        file = pick_transcript_file(files)
    else:
        file, offset = find_part_transcript(part, files)
    text = None
    for token in _download_tokens(recording, file, access_token) if file else []:
        text = text or await download_text(file.get("download_url", ""), token)
    cues = parse_vtt(text) if text else []
    if not cues:
        return None
    hint = None
    if alone:
        hint = _offset_hint(
            recording.get("start_time"), part.file.get("recording_start"), cues
        )
    else:
        cues = part.own_cues(cues, offset)
    names = match_speaker_names(part.segments, cues, hint)
    logger.info("Matched {} speakers to {} VTT cues", len(names), len(cues))
    return names


async def _names_from_zoom_transcripts(
    recording: dict[str, Any],
    parts: list[Part],
    alone: bool,
    access_token: str,
    meeting_uuid: str,
) -> None:
    """Set each part's speaker names from Zoom's own transcripts.

    Zoom can publish a transcript after the audio, so wait up to ~50 s for all of
    them together. Newer metadata is merged into `recording`.
    """
    for attempt in range(1, TRANSCRIPT_ATTEMPTS + 1):
        for part in parts:
            if part.names is None:
                part.names = await _match_names(recording, part, alone, access_token)
        if all(part.names is not None for part in parts):
            return
        if attempt < TRANSCRIPT_ATTEMPTS:
            logger.info(
                "Zoom transcript not ready ({}/{})", attempt, TRANSCRIPT_ATTEMPTS
            )
            await asyncio.sleep(10)
            try:
                _merge(recording, await fetch_recording(access_token, meeting_uuid))
            except (httpx.HTTPError, ValueError) as e:
                logger.warning("Re-fetch recording files failed: {}", e)


async def _apply_speaker_names(
    recording: dict[str, Any],
    parts: list[Part],
    access_token: str,
    meeting_uuid: str,
) -> list[str]:
    """Label speakers from Zoom's transcripts, else from the participant list."""
    speakers = SpeakerIdentificationService()
    spoken = [part for part in parts if part.transcript]
    await _names_from_zoom_transcripts(
        recording, spoken, len(parts) == 1, access_token, meeting_uuid
    )
    labels = label_names(spoken)
    for part in spoken:
        if part.names:
            part.transcript = speakers.replace_speaker_labels(part.transcript, labels)
    if any(part.names for part in parts):
        return list(dict.fromkeys(labels.values()))
    participants = await fetch_participants(access_token, meeting_uuid)
    # The list is in joining order. In a restarted recording that says too little
    # about who speaks, so those speakers keep their numbers.
    if participants and len(parts) == 1:
        [part] = parts
        part.transcript = await speakers.process_transcript_with_speaker_names(
            part.transcript, external_candidate_names=participants
        )
    return participants


def _media_files(recording: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        file
        for file in recording.get("recording_files", [])
        if file.get("file_type") in ("M4A", "MP4", None)
    ]


async def _transcribe(parts: list[Part]) -> bool:
    """Transcribe all parts. Return False if one failed or nobody speaks in any."""
    service, next_speaker = TranscriptionService(), 0
    for part in parts:
        text, part.segments = await service.transcribe_with_segments(part.path)
        if text is None:
            # Do not deliver a transcript with a hole. A later event tries again.
            return False
        part.transcript = text
        next_speaker = part.renumber_speakers(next_speaker)
    return any(part.transcript for part in parts)


async def _load_recording(
    access_token: str, meeting_uuid: str, fallback: dict[str, Any]
) -> dict[str, Any]:
    """Fetch the recording, filling gaps from the webhook's copy."""
    recording = dict(fallback)
    for _ in range(2):
        try:
            _merge(recording, await fetch_recording(access_token, meeting_uuid))
            return recording
        except (httpx.HTTPError, ValueError) as e:
            body = e.response.text if isinstance(e, httpx.HTTPStatusError) else ""
            logger.error("Fetching recording failed: {} body={}", e, body)
            if _media_files(recording):
                return recording
            await asyncio.sleep(5)
    return recording


async def deliver_recording(
    meeting_uuid: str,
    zoom_user_id: str,
    chat_id: int,
    recording_files_from_event: list[dict[str, Any]],
    *args: Any,
) -> None:
    """Process a recording unless its transcript was already delivered.

    Zoom sends two events for one meeting, and repeats events it thinks were lost.
    A later event waits for the running one, and takes over if that one failed.
    """
    # The running event can still include a part that only this one names.
    _remember_files(meeting_uuid, recording_files_from_event)
    lock = _meeting_locks.setdefault(meeting_uuid, asyncio.Lock())
    async with lock:
        with get_conn(get_settings().zoom_db_path) as conn:
            if is_delivered(conn, meeting_uuid):
                logger.info("Meeting {}... is already delivered", meeting_uuid[:10])
                _known_files.pop(meeting_uuid, None)
                return
        await process_recording(
            meeting_uuid, zoom_user_id, chat_id, recording_files_from_event, *args
        )


async def process_recording(
    meeting_uuid: str,
    zoom_user_id: str,
    chat_id: int,
    recording_files_from_event: list | None = None,
    topic: str | None = None,
    start_time: str | None = None,
    telegram_user_id: int | None = None,
) -> None:
    """Send a Zoom recording to Telegram with its transcript and summary."""

    def track(event: str, properties: dict | None = None) -> None:
        _track(telegram_user_id, zoom_user_id, event, properties or {})

    access_token = await _get_access_token(zoom_user_id)
    if not access_token:
        return
    recording = await _load_recording(
        access_token,
        meeting_uuid,
        {
            "recording_files": _remember_files(
                meeting_uuid, recording_files_from_event or []
            ),
            "topic": topic or "",
            "start_time": start_time or "",
        },
    )
    files = _remember_files(meeting_uuid, recording["recording_files"])
    if not files:
        logger.error("No recording files found for meeting {}", meeting_uuid)
        return
    media = _media_files(recording)
    if not media:
        logger.error("No audio or video found for meeting {}", meeting_uuid)
        return
    parts = split_into_parts(media)
    topic, start_time = recording.get("topic", ""), recording.get("start_time", "")

    with temp_files() as paths:
        try:
            # Download everything first: without one part, nothing is sent.
            for part in parts:
                await _download_part(recording, part, access_token)
                paths.append(part.path)
            track("zoom_recording_audio_downloaded", {"meeting_uuid": meeting_uuid})
            caption = (
                f"✅ Zoom recording processed\nTopic: {topic}\nStart: {start_time}"
            )
            with get_conn(get_settings().zoom_db_path) as conn:
                sent = get_sent_audio(conn, meeting_uuid)
            unsent = []
            for number, part in enumerate(parts, 1):
                if any(is_same_recording(part.file, file) for file in sent):
                    continue
                position = f"\nPart {number} of {len(parts)}" if len(parts) > 1 else ""
                try:
                    await send_telegram_audio(chat_id, part.path, caption + position)
                except Exception as e:
                    # Bots cannot upload files over 50 MB. The transcript matters more.
                    logger.warning("Failed to send Zoom audio: {}", e)
                    unsent.append(str(number))
                    continue
                with get_conn(get_settings().zoom_db_path) as conn:
                    mark_audio_sent(conn, meeting_uuid, part.file)
            audio_note = ""
            if unsent:
                which = f" (part {', '.join(unsent)})" if len(parts) > 1 else ""
                audio_note = f"\n⚠️ The audio file{which} could not be sent."

            if not await _transcribe(parts):
                await send_message(
                    chat_id, "⚠️ Could not create transcript from Zoom recording."
                )
                track("zoom_transcription_failed")
                return
            chars = sum(len(part.transcript) for part in parts)
            track("zoom_recording_transcribed", {"chars": chars})
            participants: list[str] = []
            try:
                participants = await _apply_speaker_names(
                    recording, parts, access_token, meeting_uuid
                )
            except Exception as e:
                # Names are optional. Still deliver the transcript.
                logger.warning("Failed to apply Zoom speaker names: {}", e)
            files = _remember_files(meeting_uuid, recording["recording_files"])
            known = _media_files({"recording_files": files})
            if len(split_into_parts(known)) > len(parts):
                logger.info("Zoom published another part of {}", meeting_uuid)
                await process_recording(
                    meeting_uuid,
                    zoom_user_id,
                    chat_id,
                    files,
                    topic,
                    start_time,
                    telegram_user_id,
                )
                return
            transcript = "\n\n".join(
                part.transcript for part in parts if part.transcript
            )

            # The metadata may have been completed while waiting for the names.
            topic = recording.get("topic", "")
            started_at = parse_zoom_time(recording.get("start_time"))
            recording_date = started_at and started_at.strftime("%B %d, %Y at %H:%M")
            dated_transcript = (
                f"Recording Date: {recording_date}\n\n{transcript}"
                if recording_date
                else transcript
            )
            timestamp = time.strftime("%Y%m%d_%H%M%S", time.gmtime())
            filename = f"transcript_{timestamp}.txt"
            transcript_path = await FileService().create_text_file(
                dated_transcript, filename
            )
            paths.append(transcript_path)
            await send_telegram_document(
                chat_id,
                transcript_path,
                f"📄 Transcript from Zoom: {topic}{audio_note}",
                filename,
            )
            with get_conn(get_settings().zoom_db_path) as conn:
                mark_delivered(conn, meeting_uuid)
            _known_files.pop(meeting_uuid, None)

            summary = await SummarizationService().create_summary_with_action_points(
                transcript, recording_date=recording_date
            )
            if summary:
                await send_long_message(
                    chat_id, f"📋 *Summary & Action Points*\n\n{summary}"
                )
                track("zoom_summary_succeeded", {"chars": len(summary)})

            await forward_to_bridge(
                zoom_user_id=zoom_user_id,
                topic=recording.get("topic", "Unknown"),
                transcript_with_date=dated_transcript,
                summary=summary,
                recording_date=recording_date,
                meeting_uuid=meeting_uuid,
                participants=participants,
            )
        except Exception as e:
            logger.exception("Processing Zoom recording {} failed", meeting_uuid)
            await send_message(chat_id, f"⚠️ Post-processing error: {e}")
            track("zoom_processing_error", {"error": str(e)[:200]})


async def forward_to_bridge(
    zoom_user_id: str,
    topic: str,
    transcript_with_date: str,
    summary: str | None,
    recording_date: str | None,
    meeting_uuid: str,
    participants: list[str],
) -> None:
    """Forward transcript + summary to bridge chat if configured for this zoom user."""
    try:
        settings = get_settings()

        with get_conn(settings.zoom_db_path) as conn:
            bridge_chat_id = get_bridge_chat_id(conn, zoom_user_id)

        if not bridge_chat_id:
            return

        logger.info(
            "Forwarding to bridge chat {} for zoom_user {}",
            bridge_chat_id,
            zoom_user_id,
        )

        # 1. Structured header message
        header = "🎙 *Zoom Meeting Transcript*\n"
        header += f"*Topic:* {topic}\n"
        if recording_date:
            header += f"*Date:* {recording_date}\n"
        if participants:
            header += f"*Participants:* {', '.join(participants)}\n"
        header += f"*Meeting ID:* `{meeting_uuid[:12]}…`"

        await send_message(bridge_chat_id, header)

        # 2. Transcript as .txt file
        file_service = FileService()
        timestamp = time.strftime("%Y%m%d_%H%M%S", time.gmtime())
        safe_topic = re.sub(r"[^\w\s-]", "", topic).strip().replace(" ", "_")[:30]
        filename = f"meeting_{timestamp}_{safe_topic}.txt"
        transcript_path = await file_service.create_text_file(
            transcript_with_date, filename
        )
        with temp_files() as paths:
            paths.append(transcript_path)
            await send_telegram_document(
                bridge_chat_id, transcript_path, f"📄 Transcript: {topic}", filename
            )

        # 3. Summary as text message
        if summary:
            await send_long_message(bridge_chat_id, f"📋 *Summary*\n\n{summary}")

        logger.info("Successfully forwarded to bridge chat {}", bridge_chat_id)
    except Exception as e:
        logger.warning(
            "Failed to forward to bridge for zoom_user {}: {}", zoom_user_id, e
        )


@app.post("/webhooks/zoom/deauth")
async def zoom_deauth(request: Request) -> JSONResponse:
    settings = get_settings()
    raw = await request.body()
    if not verify_signature(request.headers, raw, settings.zoom_webhook_secret):
        raise HTTPException(status_code=401, detail="bad signature")
    body = await request.json()
    zoom_user_id = body.get("payload", {}).get("user_id")
    if zoom_user_id:
        with get_conn(settings.zoom_db_path) as conn:
            delete_connection(conn, zoom_user_id)
    return JSONResponse({"ok": True})


@app.get("/status")
async def status() -> dict[str, Any]:
    return {"ok": True}


@app.get("/webhooks/zoom")
async def zoom_webhook_get() -> JSONResponse:
    # Some validators probe with GET
    logger.info("Zoom webhook GET probe received")
    return JSONResponse({"ok": True})
