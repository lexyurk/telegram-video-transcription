"""Calls to the Zoom API."""

import base64
import tempfile
import urllib.parse
from typing import Any

import httpx
from loguru import logger

from telegram_bot.config import Settings

_API = "https://api.zoom.us/v2"

# Seconds without any data, not for the whole download.
DOWNLOAD_TIMEOUT = 60.0

# Long enough for several large files, and as long as the OAuth token itself lives.
DOWNLOAD_TOKEN_SECONDS = 3600


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _with_token(url: str, token: str) -> str:
    return f"{url}{'&' if '?' in url else '?'}access_token={token}"


def _double_encode_uuid(uuid: str) -> str:
    return urllib.parse.quote(urllib.parse.quote(uuid, safe=""), safe="")


async def request_tokens(
    client: httpx.AsyncClient, settings: Settings, grant: dict[str, str]
) -> httpx.Response:
    """Exchange an authorization code or a refresh token for new tokens."""
    basic = base64.b64encode(
        f"{settings.zoom_client_id}:{settings.zoom_client_secret}".encode()
    ).decode()
    return await client.post(
        "https://zoom.us/oauth/token",
        headers={"Authorization": f"Basic {basic}"},
        data=grant,
    )


async def fetch_recording(access_token: str, meeting_uuid: str) -> dict[str, Any]:
    """Fetch a meeting's recording metadata, with a download token."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.get(
            f"{_API}/meetings/{_double_encode_uuid(meeting_uuid)}/recordings",
            headers=_bearer(access_token),
            params={
                "include_fields": "download_access_token",
                "ttl": str(DOWNLOAD_TOKEN_SECONDS),
            },
        )
        response.raise_for_status()
        recording = response.json()
        if not isinstance(recording, dict):
            raise ValueError("Zoom returned no recording metadata")
        return recording


async def fetch_participants(access_token: str, meeting_uuid: str) -> list[str]:
    """List unique participant names in API order, from the first endpoint that has any."""
    uid = _double_encode_uuid(meeting_uuid)
    async with httpx.AsyncClient(timeout=30.0) as client:
        for path in (f"past_meetings/{uid}/participants", f"meetings/{uid}/recordings"):
            try:
                response = await client.get(
                    f"{_API}/{path}", headers=_bearer(access_token)
                )
                if response.status_code != 200:
                    continue
                participants = response.json().get("participants") or []
            except (httpx.HTTPError, ValueError) as e:
                logger.warning("Zoom participants request failed: {}", e)
                continue
            names = [
                (p.get("name") or p.get("user_name") or "").strip()
                for p in participants
            ]
            if any(names):
                return list(dict.fromkeys(name for name in names if name))
    return []


async def download_audio(download_url: str, token: str) -> str:
    """Download a recording to a temporary file, with header then query auth."""
    async with httpx.AsyncClient(timeout=DOWNLOAD_TIMEOUT) as client:
        for url, headers in (
            (download_url, _bearer(token)),
            (_with_token(download_url, token), {}),
        ):
            for _ in range(5):
                response = await client.get(url, headers=headers)
                if response.status_code == 200:
                    with tempfile.NamedTemporaryFile(
                        suffix=".m4a", delete=False
                    ) as file:
                        file.write(response.content)
                    return file.name
                location = response.headers.get("location")
                if response.is_redirect and location:
                    # Do not send the Zoom token to another host.
                    if httpx.URL(url).host != httpx.URL(location).host:
                        headers = {}
                    url = location
                    continue
                if response.is_error and response.status_code not in (401, 403):
                    # raise_for_status() would put the token from the URL in the error.
                    raise RuntimeError(
                        f"Recording download failed with HTTP {response.status_code}"
                    )
                break
    raise RuntimeError(
        "Failed to download recording after redirects and auth strategies"
    )


async def download_text(download_url: str, token: str) -> str | None:
    """Download a small text file such as a VTT transcript, or None if unavailable."""
    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            for url, headers in (
                (download_url, _bearer(token)),
                (_with_token(download_url, token), {}),
            ):
                response = await client.get(url, headers=headers)
                if response.status_code == 200:
                    return response.text
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        logger.warning("Zoom transcript download failed: {}", e)
    return None


def pick_transcript_file(files: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pick the best transcript file: TRANSCRIPT, CC, any .vtt, then TIMELINE."""

    def has_type(wanted: str):
        return lambda f: (
            (f.get("file_type") or f.get("recording_type") or "").upper() == wanted
        )

    def is_vtt(f: dict[str, Any]) -> bool:
        return f.get("download_url", "").lower().endswith(".vtt")

    for matches in (
        has_type("TRANSCRIPT"),
        has_type("CC"),
        is_vtt,
        has_type("TIMELINE"),
    ):
        for file in files:
            if matches(file):
                return file
    return None
