"""Arabic Telegram video downloader bot (X, TikTok, Instagram, YouTube) - webhook mode for Render."""
from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("tg-video-bot")
# httpx logs full request URLs, which contain the bot token. Keep them quiet.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "").strip()
API_BASE = "https://api.telegram.org"

MB = 1024 * 1024
TARGET_BYTES = 48 * MB          # aim for files at or under this
HARD_LIMIT_BYTES = 49 * MB      # Telegram Bot API upload cap is 50 MB; stay safely under it
MAX_DURATION_SEC = 30 * 60      # refuse very long videos early (saves RAM/CPU on free tier)
DOWNLOAD_TIMEOUT_SEC = 240

download_slots = asyncio.Semaphore(2)
_background_tasks: set[asyncio.Task] = set()

# ---------------------------------------------------------------- Arabic texts
WELCOME = (
    "أهلاً وسهلاً بك 👋\n\n"
    "أنا بوت تحميل الفيديوهات 🎬\n\n"
    "أقدر أحمّل لك الفيديوهات من:\n"
    "• X (تويتر)\n"
    "• تيك توك (بدون علامة مائية)\n"
    "• إنستغرام\n"
    "• ثريدز (Threads)\n"
    "• يوتيوب\n\n"
    "طريقة الاستخدام سهلة جداً: فقط أرسل لي رابط أي فيديو وأنا أرجّعه لك هنا ✨"
)
HELP = WELCOME
ASK_LINK = "أرسل لي رابط فيديو من فضلك 🙏\nمثال: https://x.com/... أو رابط تيك توك أو إنستغرام أو ثريدز أو يوتيوب."
BAD_LINK = "عذراً، هذا الرابط غير مدعوم أو غير صالح 😕\nأرسل رابط فيديو من X أو تيك توك أو إنستغرام أو ثريدز أو يوتيوب."
STATUS = "⏳ جاري تحميل الفيديو..."
TOO_BIG = (
    "عذراً، حجم هذا الفيديو أكبر من حد تيليجرام للبوتات (50 ميغابايت) حتى بعد محاولة ضغطه 😕\n"
    "جرّب فيديو أقصر أو أرسل رابطاً آخر."
)
TOO_LONG = "عذراً، هذا الفيديو طويل جداً 😕 أرسل فيديو أقصر من 30 دقيقة من فضلك."
FAILED = (
    "تعذّر تحميل هذا الفيديو 😕\n"
    "تأكد أن الرابط صحيح وأن الفيديو عام (غير خاص)، ثم حاول مرة أخرى."
)
BUSY_TIMEOUT = "التحميل أخذ وقتاً طويلاً وتم إيقافه 😕 حاول مرة أخرى بعد قليل."
UPLOAD_FAILED = "تم تحميل الفيديو لكن فشل إرساله في تيليجرام 😕 حاول مرة أخرى بعد قليل."

# ---------------------------------------------------------------- URL handling
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

ALLOWED_DOMAINS = (
    "x.com", "twitter.com", "t.co",
    "tiktok.com",
    "instagram.com", "instagr.am",
    "threads.net", "threads.com",
    "youtube.com", "youtu.be", "youtube-nocookie.com",
    "facebook.com", "fb.watch", "fb.com",
    "reddit.com", "redd.it",
)


def extract_url(text: str | None) -> str | None:
    if not text:
        return None
    m = URL_RE.search(text)
    if not m:
        return None
    return m.group(0).rstrip(").,،؛!؟]}>\"'")


def _host_allowed(host: str) -> bool:
    return any(host == d or host.endswith("." + d) for d in ALLOWED_DOMAINS)


def _is_public_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    # 198.18.0.0/15 is reserved for network benchmarking and is used as the egress
    # range by some sandboxed hosts; Python flags it as private, but it is not an
    # internal service range, so allow it.
    if addr.version == 4 and addr in _BENCHMARK_NET:
        return True
    cgnat = addr.version == 4 and addr in _CGNAT_NET
    return not (
        addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast
        or addr.is_reserved or addr.is_unspecified or cgnat
    )


_BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def validate_url(url: str) -> bool:
    """Allow only http(s) links on supported platforms whose host resolves to public IPs (SSRF guard)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme.lower() not in ("http", "https"):
        return False
    if parts.username or parts.password:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    if not host or "." not in host:
        return False
    try:
        port = parts.port
    except ValueError:
        return False
    if port not in (None, 80, 443):
        return False
    try:
        ipaddress.ip_address(host)
        return False  # raw IP links are not accepted
    except ValueError:
        pass
    if host == "localhost" or host.endswith((".local", ".internal", ".localhost")):
        return False
    if not _host_allowed(host):
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    ips = {info[4][0] for info in infos}
    return bool(ips) and all(_is_public_ip(ip) for ip in ips)


# ---------------------------------------------------------------- Telegram API
def _api(method: str) -> str:
    return f"{API_BASE}/bot{BOT_TOKEN}/{method}"


async def tg_call(client: httpx.AsyncClient, method: str, data: dict[str, Any],
                  files: dict | None = None, timeout: float = 30) -> dict | None:
    try:
        if files:
            resp = await client.post(_api(method), data=data, files=files, timeout=timeout)
        else:
            resp = await client.post(_api(method), json=data, timeout=timeout)
        body = resp.json()
        if not body.get("ok"):
            log.warning("Telegram %s failed: %s %s", method, resp.status_code,
                        str(body.get("description", ""))[:200])
            return None
        return body.get("result")
    except Exception as exc:  # never include the URL (token) in logs
        log.warning("Telegram %s error: %s", method, type(exc).__name__)
        return None


async def send_text(client: httpx.AsyncClient, chat_id: int, text: str,
                    reply_to: int | None = None) -> dict | None:
    data: dict[str, Any] = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if reply_to:
        data["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    return await tg_call(client, "sendMessage", data)


async def delete_message(client: httpx.AsyncClient, chat_id: int, message_id: int | None) -> None:
    if message_id:
        await tg_call(client, "deleteMessage", {"chat_id": chat_id, "message_id": message_id})


# ---------------------------------------------------------------- Downloading
class DownloadError(Exception):
    def __init__(self, user_message: str):
        super().__init__(user_message)
        self.user_message = user_message


def _find_media(tmpdir: str) -> str | None:
    best, best_size = None, -1
    for name in os.listdir(tmpdir):
        path = os.path.join(tmpdir, name)
        if not os.path.isfile(path) or name.endswith((".part", ".ytdl", ".json", ".jpg", ".webp", ".png")):
            continue
        size = os.path.getsize(path)
        if size > best_size:
            best, best_size = path, size
    return best


def _probe(path: str) -> dict[str, Any]:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=codec_type,codec_name,width,height:format=duration",
             "-of", "json", path],
            capture_output=True, text=True, timeout=30,
        ).stdout
        info = json.loads(out or "{}")
    except Exception:
        return {}
    res: dict[str, Any] = {}
    for s in info.get("streams", []):
        if s.get("codec_type") == "video" and "vcodec" not in res:
            res["vcodec"] = s.get("codec_name")
            res["width"] = s.get("width")
            res["height"] = s.get("height")
        if s.get("codec_type") == "audio" and "acodec" not in res:
            res["acodec"] = s.get("codec_name")
    try:
        res["duration"] = float(info.get("format", {}).get("duration") or 0)
    except (TypeError, ValueError):
        res["duration"] = 0
    return res


def _run_ffmpeg(args: list[str], timeout: int = 600) -> bool:
    try:
        p = subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args],
                           capture_output=True, timeout=timeout)
        return p.returncode == 0
    except Exception:
        return False


def _make_telegram_ready(path: str, tmpdir: str) -> str:
    """Ensure MP4 container, H.264/AAC codecs and faststart so Telegram plays it inline."""
    info = _probe(path)
    is_mp4 = path.lower().endswith(".mp4")
    v_ok = info.get("vcodec") in ("h264", None)
    a_ok = info.get("acodec") in ("aac", None)
    out = os.path.join(tmpdir, "telegram_ready.mp4")
    if is_mp4 and v_ok and a_ok:
        if _run_ffmpeg(["-i", path, "-c", "copy", "-movflags", "+faststart", out]) and os.path.getsize(out) > 0:
            return out
        return path
    # Re-encode to H.264/AAC (only when the source is not already compatible)
    ok = _run_ffmpeg([
        "-i", path, "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart", out,
    ])
    if ok and os.path.exists(out) and os.path.getsize(out) > 0:
        return out
    return path


def _compress_to_limit(path: str, tmpdir: str) -> str | None:
    """Re-encode with a bitrate computed to fit under TARGET_BYTES."""
    info = _probe(path)
    duration = info.get("duration") or 0
    if duration <= 0:
        return None
    audio_kbps = 96
    total_kbps = (TARGET_BYTES * 8 * 0.92) / duration / 1000
    video_kbps = int(total_kbps - audio_kbps)
    if video_kbps < 150:
        return None  # would look terrible / still too big
    scale = []
    if (info.get("height") or 0) > 720 or (info.get("width") or 0) > 1280:
        scale = ["-vf", "scale='min(1280,iw)':'min(720,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2"]
    out = os.path.join(tmpdir, "compressed.mp4")
    ok = _run_ffmpeg([
        "-i", path, *scale,
        "-c:v", "libx264", "-preset", "veryfast",
        "-b:v", f"{video_kbps}k", "-maxrate", f"{int(video_kbps * 1.3)}k", "-bufsize", f"{video_kbps * 2}k",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", f"{audio_kbps}k",
        "-movflags", "+faststart", out,
    ], timeout=900)
    if ok and os.path.exists(out) and 0 < os.path.getsize(out) <= HARD_LIMIT_BYTES:
        return out
    return None


def _tiktok_fallback(url: str, tmpdir: str) -> str | None:
    """Fallback when TikTok blocks yt-dlp (HTTP 403 from datacenter IPs).

    Uses the public tikwm API, whose "play"/"hdplay" links are watermark-free.
    Only used for TikTok links that already passed validate_url().
    """
    import urllib.parse
    import urllib.request

    try:
        api = "https://www.tikwm.com/api/?" + urllib.parse.urlencode({"url": url, "hd": "1"})
        req = urllib.request.Request(api, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        if data.get("code") != 0 or not isinstance(data.get("data"), dict):
            return None
        d = data["data"]
        if d.get("images"):
            return None  # photo slideshow, not a video
        candidates = [d.get("play"), d.get("hdplay")]  # play is normally H.264; hdplay is often HEVC
        for link in candidates:
            if not link:
                continue
            if link.startswith("/"):
                link = "https://www.tikwm.com" + link
            host = (urlsplit(link).hostname or "").lower()
            if not host or not (host.endswith(".tiktok.com") or "tiktokcdn" in host
                                or host == "tikwm.com" or host.endswith(".tikwm.com")):
                continue
            try:
                infos = socket.getaddrinfo(host, None)
                if not all(_is_public_ip(i[4][0]) for i in infos):
                    continue
            except socket.gaierror:
                continue
            out = os.path.join(tmpdir, "tiktok_fallback.mp4")
            try:
                req = urllib.request.Request(link, headers={"User-Agent": "Mozilla/5.0",
                                                            "Referer": "https://www.tiktok.com/"})
                with urllib.request.urlopen(req, timeout=90) as resp, open(out, "wb") as fh:
                    total = 0
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > 200 * MB:
                            raise OSError("too large")
                        fh.write(chunk)
                if os.path.getsize(out) > 10 * 1024:
                    log.info("tiktok fallback succeeded")
                    return out
            except Exception as exc:
                log.info("tiktok fallback download failed: %s", type(exc).__name__)
        return None
    except Exception as exc:
        log.info("tiktok fallback error: %s", type(exc).__name__)
        return None


def _threads_download(url: str, tmpdir: str) -> str | None:
    """Download a public Threads video by extracting video_versions from Threads SSR JSON."""
    import html as html_mod
    import urllib.request

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Sec-Fetch-Mode": "navigate",
    }
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=25) as resp:
            final_url = resp.geturl()
            final_host = (urlsplit(final_url).hostname or "").lower()
            if not (
                final_host == "threads.net" or final_host.endswith(".threads.net")
                or final_host == "threads.com" or final_host.endswith(".threads.com")
            ):
                return None
            page = resp.read(5 * MB).decode("utf-8", "replace")
    except Exception as exc:
        log.info("threads page fetch failed: %s", type(exc).__name__)
        return None

    m = re.search(r"/(?:post|t)/([A-Za-z0-9_-]+)", final_url) or re.search(r"/(?:post|t)/([A-Za-z0-9_-]+)", url)
    target_code = m.group(1) if m else None

    matched_versions: list[dict[str, Any]] = []
    any_versions: list[dict[str, Any]] = []

    def walk(obj: Any, code: str | None = None) -> None:
        if isinstance(obj, dict):
            cur_code = obj.get("code") if isinstance(obj.get("code"), str) else code
            vv = obj.get("video_versions")
            if isinstance(vv, list) and vv:
                items = [x for x in vv if isinstance(x, dict) and isinstance(x.get("url"), str)]
                if items:
                    if target_code and cur_code == target_code:
                        matched_versions.extend(items)
                    elif not target_code:
                        any_versions.extend(items)
            for v in obj.values():
                walk(v, cur_code)
        elif isinstance(obj, list):
            for item in obj:
                walk(item, code)

    for script in re.findall(r'<script[^>]*type="application/json"[^>]*>(.*?)</script>', page, re.S):
        if "video_versions" not in script:
            continue
        try:
            walk(json.loads(script))
        except Exception:
            continue

    candidates_objs = matched_versions or any_versions
    # Deduplicate while preferring higher resolution (width*height) then original order.
    seen_urls: set[str] = set()
    candidate_urls: list[str] = []
    for item in sorted(
        candidates_objs,
        key=lambda x: ((x.get("width") or 0) * (x.get("height") or 0)),
        reverse=True,
    ):
        u = item.get("url")
        if u and u not in seen_urls:
            seen_urls.add(u)
            candidate_urls.append(u)

    # Secondary fallback: og:video meta tag (always refers to the main post)
    for meta in re.findall(r'<meta[^>]+property="og:video(?::secure_url)?"[^>]+content="([^"]+)"', page, re.I):
        u = html_mod.unescape(meta)
        if u and u not in seen_urls:
            seen_urls.add(u)
            candidate_urls.append(u)

    for link in candidate_urls:
        host = (urlsplit(link).hostname or "").lower()
        if not host or not (
            host == "cdninstagram.com" or host.endswith(".cdninstagram.com")
            or host == "fbcdn.net" or host.endswith(".fbcdn.net")
            or host == "threads.net" or host.endswith(".threads.net")
            or host == "threads.com" or host.endswith(".threads.com")
        ):
            continue
        try:
            infos = socket.getaddrinfo(host, None)
            if not infos or not all(_is_public_ip(i[4][0]) for i in infos):
                continue
        except socket.gaierror:
            continue
        out = os.path.join(tmpdir, "threads.mp4")
        try:
            req = urllib.request.Request(link, headers={"User-Agent": headers["User-Agent"],
                                                        "Referer": "https://www.threads.com/"})
            with urllib.request.urlopen(req, timeout=90) as resp, open(out, "wb") as fh:
                total = 0
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > 200 * MB:
                        raise OSError("too large")
                    fh.write(chunk)
            if os.path.getsize(out) > 10 * 1024:
                log.info("threads download succeeded")
                return out
        except Exception as exc:
            log.info("threads video download failed: %s", type(exc).__name__)
    return None


def download_video(url: str, tmpdir: str) -> str:
    """Blocking download via yt-dlp. Returns path to a Telegram-ready MP4."""
    import yt_dlp

    host = (urlsplit(url).hostname or "").lower()
    is_tiktok = host == "tiktok.com" or host.endswith(".tiktok.com")
    is_threads = (
        host == "threads.net" or host.endswith(".threads.net")
        or host == "threads.com" or host.endswith(".threads.com")
    )

    if is_threads:
        path = _threads_download(url, tmpdir)
        if not path:
            raise DownloadError(FAILED)
        ready = _make_telegram_ready(path, tmpdir)
        if os.path.getsize(ready) > HARD_LIMIT_BYTES:
            smaller = _compress_to_limit(ready, tmpdir)
            if not smaller:
                raise DownloadError(TOO_BIG)
            ready = smaller
        return ready

    base_opts: dict[str, Any] = {
        "outtmpl": os.path.join(tmpdir, "%(id).80s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "restrictfilenames": True,
        "socket_timeout": 30,
        "retries": 3,
        "concurrent_fragment_downloads": 2,
        "merge_output_format": "mp4",
        # Prefer H.264 MP4 + AAC so Telegram streams it without re-encoding.
        "format_sort": ["vcodec:h264", "ext:mp4:m4a", "acodec:aac"],
        "postprocessor_args": {"merger": ["-movflags", "+faststart"]},
    }
    if is_tiktok:
        # TikTok's "download_addr" carries the watermark; prefer the clean playback formats.
        base_opts["format_sort"] = ["vcodec:h264", "ext:mp4:m4a"]

    attempts = [
        # 1) best MP4 up to ~48 MB
        "bestvideo[ext=mp4][filesize<46M]+bestaudio[ext=m4a]/"
        "bestvideo[ext=mp4][filesize_approx<46M]+bestaudio[ext=m4a]/"
        "best[ext=mp4][filesize<48M]/best[ext=mp4][filesize_approx<48M]/"
        "best[filesize<48M]/best",
        # 2) fallback: smaller resolution
        "best[ext=mp4][height<=720][filesize<48M]/best[height<=720]/best[height<=480]/worst",
    ]

    last_err: Exception | None = None
    path: str | None = None
    # TikTok intermittently answers 403 to datacenter IPs; retry a few times with a short pause.
    schedule = [(0, attempts[0]), (1, attempts[0]), (2, attempts[0]), (3, attempts[1])]
    for i, fmt in schedule:
        if i:
            time.sleep(1.5 * i)
        opts = dict(base_opts, format=fmt)
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if info and info.get("_type") == "playlist":
                    entries = [e for e in (info.get("entries") or []) if e]
                    info = entries[0] if entries else None
                if not info:
                    raise DownloadError(FAILED)
                duration = info.get("duration") or 0
                if duration and duration > MAX_DURATION_SEC:
                    raise DownloadError(TOO_LONG)
                ydl.process_ie_result(info, download=True)
            path = _find_media(tmpdir)
            if path:
                break
        except DownloadError:
            raise
        except Exception as exc:
            last_err = exc
            log.info("download attempt %d failed: %s", i + 1, type(exc).__name__)
            for name in os.listdir(tmpdir):
                try:
                    os.remove(os.path.join(tmpdir, name))
                except OSError:
                    pass

    if not path and is_tiktok:
        path = _tiktok_fallback(url, tmpdir)

    if not path:
        log.info("download failed: %s", str(last_err)[:300] if last_err else "no file")
        raise DownloadError(FAILED)

    ready = _make_telegram_ready(path, tmpdir)

    if os.path.getsize(ready) > HARD_LIMIT_BYTES:
        smaller = _compress_to_limit(ready, tmpdir)
        if not smaller:
            raise DownloadError(TOO_BIG)
        ready = smaller
    return ready


# ---------------------------------------------------------------- Update handling
async def handle_update(update: dict[str, Any]) -> None:
    message = update.get("message") or update.get("channel_post")
    if not isinstance(message, dict):
        return
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    if chat_id is None:
        return
    msg_id = message.get("message_id")
    text = message.get("text") or message.get("caption") or ""

    async with httpx.AsyncClient() as client:
        stripped = text.strip()
        if stripped.startswith("/start") or stripped.startswith("/help"):
            await send_text(client, chat_id, WELCOME)
            return

        url = extract_url(text)
        if not url:
            await send_text(client, chat_id, ASK_LINK, msg_id)
            return

        if not await asyncio.to_thread(validate_url, url):
            await send_text(client, chat_id, BAD_LINK, msg_id)
            return

        status = await send_text(client, chat_id, STATUS, msg_id)
        status_id = status.get("message_id") if isinstance(status, dict) else None
        tmpdir = tempfile.mkdtemp(prefix="tgdl_", dir="/tmp")
        try:
            async with download_slots:
                try:
                    path = await asyncio.wait_for(
                        asyncio.to_thread(download_video, url, tmpdir),
                        timeout=DOWNLOAD_TIMEOUT_SEC + 600,
                    )
                except DownloadError as exc:
                    await send_text(client, chat_id, exc.user_message, msg_id)
                    return
                except asyncio.TimeoutError:
                    await send_text(client, chat_id, BUSY_TIMEOUT, msg_id)
                    return
                except Exception as exc:
                    log.warning("unexpected download error: %s", type(exc).__name__)
                    await send_text(client, chat_id, FAILED, msg_id)
                    return

                if os.path.getsize(path) > HARD_LIMIT_BYTES:
                    await send_text(client, chat_id, TOO_BIG, msg_id)
                    return

                info = await asyncio.to_thread(_probe, path)
                data: dict[str, Any] = {"chat_id": str(chat_id), "supports_streaming": "true"}
                if msg_id:
                    data["reply_parameters"] = json.dumps(
                        {"message_id": msg_id, "allow_sending_without_reply": True})
                if info.get("duration"):
                    data["duration"] = str(int(info["duration"]))
                if info.get("width"):
                    data["width"] = str(info["width"])
                if info.get("height"):
                    data["height"] = str(info["height"])
                with open(path, "rb") as fh:
                    result = await tg_call(
                        client, "sendVideo", data,
                        files={"video": ("video.mp4", fh, "video/mp4")},
                        timeout=180,
                    )
                if result is None:
                    # Some files are rejected as video; try sending as a document.
                    with open(path, "rb") as fh:
                        result = await tg_call(
                            client, "sendDocument", {"chat_id": str(chat_id)},
                            files={"document": ("video.mp4", fh, "video/mp4")},
                            timeout=180,
                        )
                if result is None:
                    await send_text(client, chat_id, UPLOAD_FAILED, msg_id)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
            await delete_message(client, chat_id, status_id)


async def _safe_handle(update: dict[str, Any]) -> None:
    try:
        await handle_update(update)
    except Exception as exc:
        log.exception("handler crashed: %s", type(exc).__name__)


# ---------------------------------------------------------------- Webhook setup
def webhook_base_url() -> str:
    return (os.environ.get("WEBHOOK_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")


async def setup_webhook() -> None:
    base = webhook_base_url()
    if not BOT_TOKEN or not base:
        log.info("Webhook not registered (TELEGRAM_BOT_TOKEN and WEBHOOK_URL/RENDER_EXTERNAL_URL required).")
        return
    if not base.startswith("https://"):
        log.warning("Webhook base URL must be https; skipping setWebhook.")
        return
    payload: dict[str, Any] = {
        "url": f"{base}/webhook",
        "drop_pending_updates": False,
        "allowed_updates": ["message", "channel_post"],
    }
    if WEBHOOK_SECRET:
        payload["secret_token"] = WEBHOOK_SECRET
    async with httpx.AsyncClient() as client:
        result = await tg_call(client, "setWebhook", payload, timeout=20)
    if result is not None or result is True:
        log.info("Webhook registered at %s/webhook", base)
    else:
        log.error("Failed to register webhook at %s/webhook", base)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await setup_webhook()
    yield
    for t in list(_background_tasks):
        t.cancel()


app = FastAPI(title="tg-video-bot", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/")
async def root() -> dict[str, Any]:
    return {"ok": True, "service": "tg-video-bot"}


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    return {"ok": True, "service": "tg-video-bot"}


@app.post("/webhook")
async def webhook(request: Request) -> JSONResponse:
    if WEBHOOK_SECRET:
        got = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(got.encode(), WEBHOOK_SECRET.encode()):
            return JSONResponse({"ok": False}, status_code=403)
    try:
        update = await request.json()
    except Exception:
        return JSONResponse({"ok": True})
    if isinstance(update, dict) and BOT_TOKEN:
        task = asyncio.create_task(_safe_handle(update))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
    return JSONResponse({"ok": True})
