import asyncio
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Union
from urllib.parse import parse_qs, urlparse

import aiohttp

# ---------------------------------------------------------------------------
# FoxyAPI configuration
# ---------------------------------------------------------------------------

API_URL = os.getenv("FOXY_API_URL", "https://disposal-rapids-galleries-producer.trycloudflare.com").rstrip("/")
API_KEY = os.getenv("FOXY_API_KEY", "FoxyApiBWJ7yJe").strip()

# API key is sent using the supported header formats. Query auth is also
# included for deployments whose middleware accepts api_key query parameters.
API_TIMEOUT = 45
DOWNLOAD_TIMEOUT = 600
DOWNLOAD_DIR = "downloads"
AUDIO_DOWNLOAD_PATH = ""
VIDEO_DOWNLOAD_PATH = ""

# Optional local yt-dlp fallback. The module works without yt-dlp installed.
ENABLE_YTDLP_FALLBACK = True

_LOG = logging.getLogger(__name__)
_YTDLP_MISSING = object()


def _headers() -> dict:
    headers = {"Accept": "*/*", "User-Agent": "FoxyAPI-Youtube/1.0"}
    if API_KEY and API_KEY != "YOUR_FOXY_API_KEY":
        headers["X-API-Key"] = API_KEY
        headers["Authorization"] = f"Bearer {API_KEY}"
    return headers


def _auth_params(params: Optional[dict] = None) -> dict:
    # FoxyAPI authenticates with X-API-Key / Bearer headers; never leak keys in URLs.
    return dict(params or {})


def _clean_url(value: Any) -> str:
    value = str(value or "").strip()
    if not value:
        return ""
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
        return f"https://www.youtube.com/watch?v={value}"
    if value.startswith(("http://", "https://")):
        return value
    return value


def _video_id(value: Any) -> str:
    value = str(value or "").strip()
    if not value:
        return ""
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
        return value
    try:
        parsed = urlparse(value)
        host = (parsed.netloc or "").lower()
        if "youtu.be" in host:
            return parsed.path.strip("/").split("/")[0]
        if "youtube.com" in host or "youtube-nocookie.com" in host:
            query_id = parse_qs(parsed.query).get("v")
            if query_id:
                return query_id[0]
            parts = [part for part in parsed.path.split("/") if part]
            if len(parts) >= 2 and parts[0] in ("shorts", "embed", "live"):
                return parts[1]
    except Exception:
        pass
    return value


def _youtube_url(link: str, videoid: Union[bool, str] = None) -> str:
    value = str(link or "").strip()
    if videoid:
        return f"https://www.youtube.com/watch?v={value}"
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", value):
        return f"https://www.youtube.com/watch?v={value}"
    return value


def time_to_seconds(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    try:
        parts = [int(part) for part in str(value).strip().split(":")]
        total = 0
        for part in parts:
            total = total * 60 + part
        return total
    except (TypeError, ValueError):
        return 0


def _seconds_to_time(seconds: Any) -> str:
    try:
        seconds = max(0, int(seconds or 0))
    except (TypeError, ValueError):
        seconds = 0
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _first(data: Any, *keys: str, default=None):
    if isinstance(data, dict):
        for key in keys:
            value = data.get(key)
            if value not in (None, ""):
                return value
    return default


def _unwrap(data: Any) -> Any:
    """Unwrap common API response envelopes without assuming one schema."""
    if not isinstance(data, dict):
        return data
    for key in ("data", "result", "video", "track", "song", "info"):
        value = data.get(key)
        if isinstance(value, (dict, list)):
            return value
    return data


def _normalise_track(item: Any) -> Optional[dict]:
    if not isinstance(item, dict):
        return None
    item = _unwrap(item)
    if isinstance(item, list):
        item = item[0] if item else {}
    if not isinstance(item, dict):
        return None

    vid = _first(item, "id", "video_id", "videoId", "vidid", "youtube_id")
    link = _first(item, "url", "link", "webpage_url", "watch_url")
    if not vid and link:
        vid = _video_id(link)
    if not link and vid:
        link = f"https://www.youtube.com/watch?v={vid}"

    title = _first(item, "title", "name", default="Unknown title")
    duration = _first(item, "duration", "duration_string", "duration_min", default="0:00")
    duration_seconds = _first(item, "duration_seconds", "duration_sec", "seconds")
    if duration_seconds is None:
        duration_seconds = time_to_seconds(duration)
    thumb = _first(item, "thumbnail", "thumb", "image", "thumbnail_url", default="")
    if isinstance(thumb, list):
        thumb = (thumb[0] or {}).get("url", "") if thumb and isinstance(thumb[0], dict) else ""
    if isinstance(thumb, dict):
        thumb = _first(thumb, "url", "src", default="")

    if not vid and not link and title == "Unknown title":
        return None
    return {
        "title": str(title),
        "link": str(link or ""),
        "vidid": str(vid or ""),
        "duration_min": str(duration),
        "duration": int(duration_seconds or 0),
        "thumb": str(thumb or "").split("?")[0],
        "thumbnail": str(thumb or "").split("?")[0],
        "raw": item,
    }


def _extract_items(data: Any) -> list:
    data = _unwrap(data)
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("results", "tracks", "videos", "items", "playlist", "data"):
            value = data.get(key)
            if isinstance(value, list):
                return value
        track = _normalise_track(data)
        return [data] if track else []
    return []


def _find_stream_url(data: Any) -> Optional[str]:
    """Find a playable URL in differently-shaped FoxyAPI JSON responses."""
    preferred = (
        "stream_url", "stream", "audio_url", "direct_url", "download_url",
        "url", "file_url", "source", "link"
    )
    if isinstance(data, str):
        if data.startswith(("http://", "https://")):
            return data
        return None
    if isinstance(data, dict):
        for key in preferred:
            value = data.get(key)
            if isinstance(value, str) and value.startswith(("http://", "https://")):
                return value
        for value in data.values():
            found = _find_stream_url(value)
            if found:
                return found
    elif isinstance(data, list):
        for value in data:
            found = _find_stream_url(value)
            if found:
                return found
    return None


async def _request_json(path: str, params: Optional[dict] = None, timeout: int = API_TIMEOUT):
    url = f"{API_URL.rstrip('/')}/{path.lstrip('/')}"
    timeout_cfg = aiohttp.ClientTimeout(total=timeout)
    async with aiohttp.ClientSession(timeout=timeout_cfg, headers=_headers()) as session:
        async with session.get(url, params=_auth_params(params)) as response:
            text = await response.text()
            if response.status != 200:
                raise RuntimeError(f"FoxyAPI returned HTTP {response.status}: {text[:300]}")
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"raw": text}


def _safe_filename(name: str) -> str:
    name = re.sub(r"[^\w.-]+", "_", str(name or "media")).strip("._")
    return (name[:100] or "media")


def _external_path(video_id: str, is_audio: bool) -> str:
    directory = AUDIO_DOWNLOAD_PATH if is_audio else VIDEO_DOWNLOAD_PATH
    if not directory:
        return ""
    directory = os.path.abspath(os.path.expanduser(directory))
    extensions = ("mp3", "m4a", "webm", "ogg") if is_audio else ("mp4", "mkv", "webm")
    for ext in extensions:
        path = os.path.join(directory, f"{video_id}.{ext}")
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            return path
    return ""


async def _download_media(link: str, kind: str, timeout: int) -> Optional[str]:
    """Download media from FoxyAPI and return a local path."""
    is_audio = kind == "audio"
    vid = _video_id(link)
    if not vid:
        return None

    external = _external_path(vid, is_audio)
    if external:
        return external

    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    ext = "mp3" if is_audio else "mp4"
    target = os.path.abspath(os.path.join(DOWNLOAD_DIR, f"{_safe_filename(vid)}.{ext}"))
    if os.path.isfile(target) and os.path.getsize(target) > 0:
        return target

    # Current FoxyAPI download route accepts query and dl_type.
    url = f"{API_URL.rstrip('/')}/download"
    params = _auth_params({"query": f"https://www.youtube.com/watch?v={vid}", "dl_type": kind})
    timeout_cfg = aiohttp.ClientTimeout(total=timeout, connect=30, sock_read=90)
    temp_path = target + ".part"

    try:
        async with aiohttp.ClientSession(timeout=timeout_cfg, headers=_headers()) as session:
            async with session.get(url, params=params) as response:
                if response.status != 200:
                    body = await response.text()
                    raise RuntimeError(f"FoxyAPI download failed ({response.status}): {body[:250]}")

                content_type = (response.headers.get("Content-Type") or "").lower()
                if "json" in content_type or "text/" in content_type:
                    payload = await response.json(content_type=None)
                    stream = _find_stream_url(payload)
                    if not stream:
                        raise RuntimeError("FoxyAPI did not return a media file or stream URL")
                    async with session.get(stream) as media_response:
                        media_response.raise_for_status()
                        with open(temp_path, "wb") as output:
                            async for chunk in media_response.content.iter_chunked(131072):
                                if chunk:
                                    output.write(chunk)
                else:
                    with open(temp_path, "wb") as output:
                        async for chunk in response.content.iter_chunked(131072):
                            if chunk:
                                output.write(chunk)

        if os.path.isfile(temp_path) and os.path.getsize(temp_path) > 0:
            os.replace(temp_path, target)
            return target
        return None
    except Exception as exc:
        _LOG.warning("FoxyAPI %s download failed: %s", kind, type(exc).__name__)
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass
        return None


async def download_song(link: str) -> Optional[str]:
    return await _download_media(link, "audio", DOWNLOAD_TIMEOUT)


async def download_video(link: str) -> Optional[str]:
    return await _download_media(link, "video", DOWNLOAD_TIMEOUT)


@dataclass
class Track:
    title: str
    link: str
    vidid: str
    duration_min: str = "0:00"
    duration: int = 0
    thumb: str = ""


class YouTubeAPI:
    def __init__(self):
        self.base = "https://www.youtube.com/watch?v="
        self.regex = r"(?:youtube\.com|youtu\.be)"
        self.status = "https://www.youtube.com/oembed?url="
        self.listbase = "https://www.youtube.com/playlist?list="
        self.reg = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")

    def __call__(self, *args, **kwargs):
        # Allows both `YouTube.method()` and legacy `YouTube().method()` usage.
        if args or kwargs:
            return YouTubeAPI(*args, **kwargs)
        return self

    async def exists(self, link: str, videoid: Union[bool, str] = None):
        value = self.base + str(link) if videoid else str(link or "")
        return bool(re.search(self.regex, value, re.I) or re.fullmatch(r"[A-Za-z0-9_-]{11}", value))

    async def url(self, message_1) -> Optional[str]:
        """Extract a URL from Pyrogram/Kurigram-like messages without importing them."""
        messages = [message_1]
        reply = getattr(message_1, "reply_to_message", None)
        if reply:
            messages.append(reply)
        for message in messages:
            text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
            entities = list(getattr(message, "entities", None) or [])
            entities += list(getattr(message, "caption_entities", None) or [])
            for entity in entities:
                kind = str(getattr(entity, "type", "")).lower()
                offset = getattr(entity, "offset", None)
                length = getattr(entity, "length", None)
                if offset is not None and length is not None and ("url" in kind or "text_link" in kind):
                    custom = getattr(entity, "url", None)
                    return custom or text[offset:offset + length]
            match = re.search(r"https?://(?:www\.)?(?:youtube\.com|youtu\.be)/\S+", text)
            if match:
                return match.group(0).rstrip(".,)")
        return None

    async def search(self, query: str, limit: int = 10) -> list:
        payload = await _request_json("search", {"query": query})
        items = _extract_items(payload)
        output = []
        for item in items[:max(1, int(limit))]:
            track = _normalise_track(item)
            if track:
                output.append(track)
        return output

    async def details(self, link: str, videoid: Union[bool, str] = None):
        url = _youtube_url(link, videoid)
        payload = await _request_json("details", {"link": url})
        item = _normalise_track(payload)
        if not item:
            results = await self.search(url, limit=1)
            item = results[0] if results else None
        if not item:
            raise ValueError("FoxyAPI returned no YouTube video details")
        return (
            item["title"],
            item["duration_min"],
            item["duration"],
            item["thumb"],
            item["vidid"] or _video_id(url),
        )

    async def title(self, link: str, videoid: Union[bool, str] = None):
        return (await self.details(link, videoid))[0]

    async def duration(self, link: str, videoid: Union[bool, str] = None):
        return (await self.details(link, videoid))[1]

    async def thumbnail(self, link: str, videoid: Union[bool, str] = None):
        return (await self.details(link, videoid))[3]

    async def video(self, link: str, videoid: Union[bool, str] = None):
        url = _youtube_url(link, videoid)
        path = await download_video(url)
        return (1, path) if path else (0, "Video download failed")

    async def playlist(self, link, limit=50, user_id=None, videoid: Union[bool, str] = None):
        value = self.listbase + str(link) if videoid else str(link)
        payload = await _request_json("playlist", {"link": value})
        items = _extract_items(payload)
        ids = []
        for item in items[:max(0, int(limit))]:
            track = _normalise_track(item)
            if track and track["vidid"]:
                ids.append(track["vidid"])
            elif isinstance(item, str) and item:
                ids.append(_video_id(item))
        return ids

    async def track(self, link: str, videoid: Union[bool, str] = None):
        url = _youtube_url(link, videoid)
        payload = await _request_json("details", {"link": url})
        item = _normalise_track(payload)
        if not item:
            results = await self.search(url, limit=1)
            item = results[0] if results else None
        if not item:
            raise ValueError("Unable to fetch YouTube track details")
        result = {
            "title": item["title"],
            "link": item["link"] or url,
            "vidid": item["vidid"] or _video_id(url),
            "duration_min": item["duration_min"],
            "thumb": item["thumb"],
        }
        return result, result["vidid"]

    async def formats(self, link: str, videoid: Union[bool, str] = None):
        """Return format metadata if the API provides it; otherwise an empty list."""
        url = _youtube_url(link, videoid)
        try:
            payload = await _request_json(f"info/{_video_id(url)}")
            raw = _unwrap(payload)
            formats = raw.get("formats", []) if isinstance(raw, dict) else []
            return formats if isinstance(formats, list) else [], url
        except Exception as exc:
            _LOG.debug("FoxyAPI formats unavailable: %s", type(exc).__name__)
            return [], url

    async def slider(self, link: str, query_type: int, videoid: Union[bool, str] = None):
        url = _youtube_url(link, videoid)
        results = await self.search(url, limit=10)
        if not results:
            raise ValueError("No YouTube search results found")
        index = int(query_type)
        if index < 0 or index >= len(results):
            raise IndexError("Slider result index is out of range")
        item = results[index]
        return item["title"], item["duration_min"], item["thumb"], item["vidid"]

    async def stream_url(self, link: str, videoid: Union[bool, str] = None):
        """Resolve a direct stream URL using FoxyAPI, then optional yt-dlp fallback."""
        url = _youtube_url(link, videoid)
        vid = _video_id(url)
        for endpoint, params in (
            ("song", {"q": url}),
            ("info/" + vid, None),
        ):
            try:
                payload = await _request_json(endpoint, params)
                stream = _find_stream_url(payload)
                if stream:
                    return stream
            except Exception as exc:
                _LOG.debug("Stream endpoint %s unavailable: %s", endpoint, type(exc).__name__)

        if ENABLE_YTDLP_FALLBACK:
            try:
                import yt_dlp
                options = {
                    "quiet": True,
                    "no_warnings": True,
                    "noplaylist": True,
                    "skip_download": True,
                    "format": "bestaudio/best",
                    "socket_timeout": 20,
                    "retries": 2,
                }
                def extract():
                    with yt_dlp.YoutubeDL(options) as ydl:
                        return ydl.extract_info(url, download=False)
                info = await asyncio.to_thread(extract)
                direct = _find_stream_url(info)
                if direct:
                    return direct
            except ImportError:
                pass
            except Exception as exc:
                _LOG.warning("yt-dlp stream fallback failed: %s", type(exc).__name__)
        return None

    async def get_autoplay(
        self,
        video_id: str,
        timeout: int = 20,
        retries: int = 3,
        seed_id: str = None,
        limit: int = 10,
    ) -> list:
        """Fetch YouTube recommendations from FoxyAPI's live /autoplay route.

        Returns normalized track dictionaries compatible with this module's
        search()/track() helpers and common Telegram music-bot callers.
        """
        seed = _video_id(seed_id or video_id)
        if not seed:
            return []

        try:
            count = max(1, min(int(limit), 20))
        except (TypeError, ValueError):
            count = 10
        try:
            attempts = max(1, min(int(retries), 5))
        except (TypeError, ValueError):
            attempts = 3

        for attempt in range(attempts):
            try:
                payload = await _request_json(
                    "autoplay",
                    {"video_id": seed, "limit": count},
                    timeout=max(1, int(timeout)),
                )
                items = _extract_items(payload)
                recommendations = []
                seen = {seed}
                for raw in items:
                    track = _normalise_track(raw)
                    if not track:
                        continue
                    track_id = track.get("vidid") or _video_id(track.get("link"))
                    if not track_id or track_id in seen:
                        continue
                    seen.add(track_id)
                    track["id"] = track_id
                    track["video_id"] = track_id
                    track["url"] = track.get("link") or f"https://www.youtube.com/watch?v={track_id}"
                    recommendations.append(track)
                    if len(recommendations) >= count:
                        break
                return recommendations
            except Exception as exc:
                if attempt + 1 >= attempts:
                    _LOG.warning("FoxyAPI autoplay request failed: %s", type(exc).__name__)
                    return []
                await asyncio.sleep(min(0.5 * (attempt + 1), 2.0))
        return []

    async def download(
        self,
        link: str,
        mystic=None,
        video: Union[bool, str] = None,
        videoid: Union[bool, str] = None,
        songaudio: Union[bool, str] = None,
        songvideo: Union[bool, str] = None,
        format_id: Union[bool, str] = None,
        title: Union[bool, str] = None,
    ):
        url = _youtube_url(link, videoid)
        path = await (download_video(url) if video else download_song(url))
        return (path, True) if path else (None, False)

    async def info(self, link: str):
        return await _request_json(f"info/{_video_id(link)}")

    async def close(self):
        """Compatibility method; requests use short-lived sessions."""
        return None

    async def cleanup(self, max_age_hours: int = 24):
        """Remove old files from the module download directory."""
        directory = Path(DOWNLOAD_DIR)
        if not directory.exists():
            return 0
        import time
        cutoff = time.time() - max(1, int(max_age_hours)) * 3600
        removed = 0
        for path in directory.iterdir():
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        return removed


# Shared YouTube API instance.
YouTube = YouTubeAPI()
