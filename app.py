"""Arabic Telegram video downloader bot (X, TikTok, Instagram, Threads) - webhook mode for Render."""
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
    "• ثريدز (Threads)\n\n"
    "طريقة الاستخدام سهلة جداً: فقط أرسل لي رابط أي فيديو وأنا أرجّعه لك هنا ✨"
)
HELP = WELCOME
ASK_LINK = "أرسل لي رابط فيديو من فضلك 🙏\nمثال: https://x.com/... أو رابط تيك توك أو إنستغرام أو ثريدز."
BAD_LINK = "عذراً، هذا الرابط غير مدعوم أو غير صالح 😕\nأرسل رابط فيديو من X أو تيك توك أو إنستغرام أو ثريدز."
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
YOUTUBE_UNAVAILABLE = (
    "⚠️ تحميل فيديوهات يوتيوب غير متاح حالياً.\n"
    "المنصات المدعومة الآن: X (تويتر)، تيك توك، إنستغرام، وثريدز."
)
IG_STORY_NEEDS_LOGIN = (
    "عذراً، تحميل ستوريات إنستغرام (Stories) غير متاح حالياً لأن إنستغرام يشترط تسجيل الدخول 😕\n"
    "يمكنك تحميل الريلز (Reels) وفيديوهات المنشورات العامة من إنستغرام بشكل طبيعي."
)
NO_VIDEO_IN_POST = "هذا المنشور لا يحتوي على فيديو (صور فقط) 😕 أرسل رابط منشور يحتوي على فيديو."
IG_RATE_LIMITED = "إنستغرام قيّد الطلبات مؤقتاً 😕 انتظر قليلاً ثم حاول مرة أخرى."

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
                    reply_to: int | None = None, reply_markup: dict | None = None) -> dict | None:
    data: dict[str, Any] = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if reply_markup:
        data["reply_markup"] = reply_markup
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


_TT_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
# Hosts that public TikTok download services (or their redirects) serve video files from.
_TT_MAX_SOURCE_BYTES = 150 * MB  # skip huge HD sources; Telegram caps uploads at 50 MB anyway
_TT_MEDIA_SUFFIXES = (
    "tiktok.com", "tiktokcdn.com", "tiktokcdn-us.com", "tiktokcdn-eu.com",
    "tiktokv.com", "tiktokv.us", "ibytedtos.com", "byteoversea.com",
    "tikwm.com", "tikmate.app", "tikmate.cc", "nowmvideo.com",
    "tikcdn.io", "ssstik.io",
)


def _tt_err(exc: Exception) -> str:
    import urllib.error
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTPError {exc.code}"
    return type(exc).__name__


def _tt_host_ok(url: str) -> bool:
    """https only, host on the media allowlist, and resolves only to public IPs (SSRF guard)."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme.lower() != "https" or parts.username or parts.password:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    if not host or not any(host == s or host.endswith("." + s) for s in _TT_MEDIA_SUFFIXES):
        return False
    try:
        infos = socket.getaddrinfo(host, port or 443)
    except socket.gaierror:
        return False
    return bool(infos) and all(_is_public_ip(i[4][0]) for i in infos)


class _TTSafeRedirect(__import__("urllib.request", fromlist=["request"]).HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if not _tt_host_ok(newurl):
            raise __import__("urllib.error", fromlist=["error"]).URLError("redirect to disallowed host")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _tt_open(url: str, data: bytes | None = None, headers: dict[str, str] | None = None,
             timeout: int = 30):
    import urllib.request
    hdrs = {"User-Agent": _TT_BROWSER_UA, "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}
    if headers:
        hdrs.update(headers)
    opener = urllib.request.build_opener(_TTSafeRedirect)
    return opener.open(urllib.request.Request(url, data=data, headers=hdrs), timeout=timeout)


def _tt_read_limited(resp, limit: int = 4 * MB) -> bytes:
    buf = bytearray()
    while True:
        chunk = resp.read(64 * 1024)
        if not chunk:
            break
        buf += chunk
        if len(buf) > limit:
            raise OSError("response too large")
    return bytes(buf)


def _tt_fetch_json(url: str, data: bytes | None = None, headers: dict[str, str] | None = None) -> Any:
    with _tt_open(url, data=data, headers=headers, timeout=30) as resp:
        return json.loads(_tt_read_limited(resp).decode("utf-8", "replace"))


def _tt_save_media(link: str, out: str, referer: str | None = None) -> bool:
    """Stream a media URL to disk (bounded), then confirm it is an MP4."""
    if link.startswith("//"):
        link = "https:" + link
    if not _tt_host_ok(link):
        log.info("tiktok fallback: skipped media link on disallowed host=%s",
                 (urlsplit(link).hostname or "")[:60])
        return False
    headers = {"Referer": referer} if referer else None
    try:
        with _tt_open(link, headers=headers, timeout=90) as resp, open(out, "wb") as fh:
            try:
                declared = int(resp.headers.get("Content-Length") or 0)
            except ValueError:
                declared = 0
            if declared > _TT_MAX_SOURCE_BYTES:
                raise OSError("source too large")
            total = 0
            limit = _TT_MAX_SOURCE_BYTES
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise OSError("too large")
                fh.write(chunk)
        if os.path.getsize(out) > 10 * 1024:
            with open(out, "rb") as fh:
                head = fh.read(12)
            if head[4:8] == b"ftyp":
                return True
            log.info("tiktok fallback: media link did not return an MP4")
    except Exception as exc:
        log.info("tiktok fallback download failed: %s", _tt_err(exc))
    try:
        os.remove(out)
    except OSError:
        pass
    return False


def _tt_abs_tikwm(link: str) -> str:
    return "https://www.tikwm.com" + link if link.startswith("/") else link


def _tt_from_tikwm(url: str, tmpdir: str) -> str | None:
    import urllib.parse
    form = urllib.parse.urlencode({"url": url, "hd": "1"}).encode()
    hdr_json = {"Accept": "application/json, text/javascript, */*; q=0.01",
                "Referer": "https://www.tikwm.com/", "Origin": "https://www.tikwm.com"}
    data = None
    # POST first, then GET (tikwm accepts both).
    for attempt, (endpoint, body) in enumerate((
        ("https://www.tikwm.com/api/", form),
        ("https://www.tikwm.com/api/?" + urllib.parse.urlencode({"url": url, "hd": "1"}), None),
    )):
        try:
            h = dict(hdr_json)
            if body is not None:
                h["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
            data = _tt_fetch_json(endpoint, data=body, headers=h)
            break
        except Exception as exc:
            log.info("tiktok fallback tikwm %s failed: %s", "POST" if attempt == 0 else "GET", _tt_err(exc))
    if not isinstance(data, dict):
        return None
    if data.get("code") != 0 or not isinstance(data.get("data"), dict):
        log.info("tiktok fallback tikwm returned code=%s msg=%s", data.get("code"), str(data.get("msg"))[:80])
        return None
    d = data["data"]
    if d.get("images"):
        return None  # photo slideshow, not a video
    out = os.path.join(tmpdir, "tiktok_fallback.mp4")
    # play is normally H.264; hdplay is often HEVC, so try it second.
    for key in ("play", "hdplay", "wmplay"):
        link = d.get(key)
        if isinstance(link, str) and link and _tt_save_media(_tt_abs_tikwm(link), out, "https://www.tikwm.com/"):
            return out
    return None


def _tt_from_tikmate(url: str, tmpdir: str) -> str | None:
    import urllib.parse
    form = urllib.parse.urlencode({"url": url}).encode()
    try:
        data = _tt_fetch_json(
            "https://api.tikmate.app/api/lookup", data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                     "Referer": "https://tikmate.app/", "Origin": "https://tikmate.app"},
        )
    except Exception as exc:
        log.info("tiktok fallback tikmate lookup failed: %s", _tt_err(exc))
        return None
    if not isinstance(data, dict) or not data.get("success"):
        return None
    vid = str(data.get("id") or "")
    if not vid.isdigit():
        return None
    out = os.path.join(tmpdir, "tiktok_fallback.mp4")
    # Normal token first: the HD variant can be very large.
    for key in ("token", "hd_token"):
        tok = data.get(key)
        if not isinstance(tok, str) or not tok or not re.fullmatch(r"[A-Za-z0-9_\-]{8,2000}", tok):
            continue
        link = f"https://tikmate.app/download/{tok}/{vid}.mp4"
        if _tt_save_media(link, out, "https://tikmate.app/"):
            return out
    return None


def _tt_from_ssstik(url: str, tmpdir: str) -> str | None:
    import html as html_mod
    import urllib.parse
    form = urllib.parse.urlencode({"id": url, "locale": "en", "tt": "0"}).encode()
    try:
        with _tt_open(
            "https://ssstik.io/abc?url=dl", data=form, timeout=30,
            headers={"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                     "HX-Request": "true", "HX-Trigger": "_gcaptcha_pt",
                     "HX-Current-URL": "https://ssstik.io/en",
                     "Referer": "https://ssstik.io/", "Origin": "https://ssstik.io"},
        ) as resp:
            page = _tt_read_limited(resp).decode("utf-8", "replace")
    except Exception as exc:
        log.info("tiktok fallback ssstik failed: %s", _tt_err(exc))
        return None
    links: list[str] = []
    for m in re.finditer(r"<a\b[^>]*>", page, re.IGNORECASE):
        tag = m.group(0)
        if "without_watermark" not in tag or "music" in tag:
            continue
        hm = re.search(r'href="([^"]+)"', tag)
        if not hm:
            continue
        link = html_mod.unescape(hm.group(1))
        # Prefer the standard (H.264) no-watermark file over the HD one.
        if "without_watermark_hd" in tag:
            links.append(link)
        else:
            links.insert(0, link)
    out = os.path.join(tmpdir, "tiktok_fallback.mp4")
    for link in links[:3]:
        if _tt_save_media(link, out, "https://ssstik.io/"):
            return out
    return None


def _tiktok_fallback(url: str, tmpdir: str) -> str | None:
    """Fallback when TikTok blocks yt-dlp (HTTP 403 from datacenter IPs).

    Tries public no-watermark download services in order: tikwm, tikmate, ssstik.
    Only used for TikTok links that already passed validate_url().
    """
    host = (urlsplit(url).hostname or "").lower()
    if not (host == "tiktok.com" or host.endswith(".tiktok.com")):
        return None
    for name, fn in (("tikwm", _tt_from_tikwm), ("tikmate", _tt_from_tikmate), ("ssstik", _tt_from_ssstik)):
        try:
            path = fn(url, tmpdir)
        except Exception as exc:
            log.info("tiktok fallback %s error: %s", name, _tt_err(exc))
            path = None
        if path:
            log.info("tiktok fallback succeeded via %s", name)
            return path
        log.info("tiktok fallback %s did not return a video", name)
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


def _find_deno_path() -> str | None:
    """Locate the deno binary (system PATH or alongside the active Python executable)."""
    import sys

    found = shutil.which("deno")
    if found:
        return found
    candidate = os.path.join(os.path.dirname(sys.executable), "deno")
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate
    return None


_NETSCAPE_HEADER = "# Netscape HTTP Cookie File"
_COOKIE_SECRET_FILES = ("/etc/secrets/youtube_cookies.txt", "/etc/secrets/cookies.txt")
_BOOL = r"(?:TRUE|FALSE)"
_DOMAIN = r"(?:#HttpOnly_)?\.?[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+"


def _cookie_line_ok(line: str) -> bool:
    """True if a line is a valid 7-column Netscape cookie entry."""
    s = line.rstrip("\r\n")
    if s.startswith("#HttpOnly_"):
        s = s[len("#HttpOnly_"):]
    elif not s.strip() or s.lstrip().startswith("#"):
        return False
    return len(s.split("\t")) == 7


def _rebuild_flattened_cookies(text: str) -> list[str]:
    """Rebuild Netscape lines from cookies whose newlines (and maybe tabs) became spaces."""
    # Collapse spaces/newlines only; tabs must survive for the tab-separated case.
    flat = re.sub(r"[ \r\n\f\v]+", " ", text).strip()
    rows: list[str] = []
    if "\t" in text:
        # Tabs survived; records are separated by spaces.
        pat = re.compile(
            r"(?P<d>" + _DOMAIN + r")\t(?P<sub>" + _BOOL + r")\t(?P<p>[^\t ]*)\t"
            r"(?P<sec>" + _BOOL + r")\t(?P<exp>\d*)\t(?P<n>[^\t ]*)\t(?P<v>[^\t ]*)",
            re.IGNORECASE,
        )
        for m in pat.finditer(flat):
            rows.append("\t".join([m["d"], m["sub"].upper(), m["p"] or "/", m["sec"].upper(),
                                   m["exp"] or "0", m["n"], m["v"]]))
        return rows
    # Tabs became spaces too: scan whitespace-separated tokens for record patterns.
    toks = flat.split(" ")
    dom_re = re.compile(r"^" + _DOMAIN + r"$", re.IGNORECASE)

    def starts_record(i: int) -> bool:
        return (
            i + 3 < len(toks)
            and bool(dom_re.match(toks[i]))
            and toks[i + 1].upper() in ("TRUE", "FALSE")
            and toks[i + 2].startswith("/")
            and toks[i + 3].upper() in ("TRUE", "FALSE")
        )

    i = 0
    while i < len(toks):
        if not starts_record(i):
            i += 1
            continue
        d, sub, p, sec = toks[i], toks[i + 1].upper(), toks[i + 2], toks[i + 3].upper()
        j = i + 4
        exp = "0"
        if j < len(toks) and toks[j].isdigit():
            exp = toks[j]
            j += 1
        if j >= len(toks):
            break
        name = toks[j]
        j += 1
        value = ""
        if j < len(toks) and not starts_record(j):
            value = toks[j]
            j += 1
        rows.append("\t".join([d, sub, p, sec, exp, name, value]))
        i = j
    return rows


def _normalize_youtube_cookies(raw: str) -> tuple[str | None, bool]:
    """Turn raw/base64/escaped/flattened cookies text into valid Netscape format.

    Returns (text, repaired). Never logs content.
    """
    import base64

    text = raw.strip().lstrip("\ufeff")
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    if not text:
        return None, False
    repaired = False

    # base64-encoded cookies.txt
    if "\t" not in text and "Netscape" not in text and "youtube.com" not in text:
        compact = "".join(text.split())
        try:
            decoded = base64.b64decode(compact + "=" * (-len(compact) % 4), validate=True).decode("utf-8", "replace")
            if "\t" in decoded or "youtube.com" in decoded or "Netscape" in decoded or "\\n" in decoded:
                text = decoded.strip().lstrip("\ufeff")
                repaired = True
        except Exception:
            pass

    # literal escaped newlines / tabs
    if "\\n" in text or "\\t" in text or "\\r" in text:
        text = (text.replace("\\r\\n", "\n").replace("\\n", "\n")
                    .replace("\\r", "\n").replace("\\t", "\t"))
        repaired = True
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    lines = text.split("\n")
    good = sum(1 for ln in lines if _cookie_line_ok(ln))
    if good == 0 and ("youtube.com" in text or "google.com" in text):
        rows = _rebuild_flattened_cookies(text)
        if rows:
            lines = rows
            repaired = True
    elif good == 0:
        return None, repaired

    body = [ln.rstrip() for ln in lines if ln.strip()]
    body = [ln for ln in body if not ln.startswith("# Netscape HTTP Cookie File")]
    return "\n".join([_NETSCAPE_HEADER] + body) + "\n", repaired


def _write_youtube_cookies(tmpdir: str) -> str | None:
    """Write optional YouTube cookies (env YOUTUBE_COOKIES or Render Secret File) to tmpdir."""
    import http.cookiejar

    raw = os.environ.get("YOUTUBE_COOKIES", "").strip()
    source = "env"
    if not raw:
        for path in _COOKIE_SECRET_FILES:
            try:
                if os.path.isfile(path):
                    with open(path, encoding="utf-8", errors="replace") as fh:
                        raw = fh.read().strip()
                    if raw:
                        source = "secret_file"
                        break
            except OSError:
                continue
    if not raw:
        log.info("YouTube cookies: none configured")
        return None

    text, repaired = _normalize_youtube_cookies(raw)
    if not text:
        log.warning("YouTube cookies: source=%s could not be parsed as Netscape cookies", source)
        return None
    cookie_path = os.path.join(tmpdir, "yt_cookies.txt")
    fd = os.open(cookie_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    try:
        jar = http.cookiejar.MozillaCookieJar(cookie_path)
        jar.load(ignore_discard=True, ignore_expires=True)
        entries = len(jar)
        yt_entries = sum(1 for c in jar if "youtube.com" in (c.domain or ""))
    except Exception as exc:
        log.warning("YouTube cookies: source=%s failed to load (%s)", source, type(exc).__name__)
        return None
    log.info("YouTube cookies loaded: source=%s entries=%d youtube_entries=%d repaired=%s",
             source, entries, yt_entries, repaired)
    if entries == 0:
        return None
    return cookie_path


_IG_COOKIE_SECRET_FILES = ("/etc/secrets/instagram_cookies.txt",)


def _write_instagram_cookies(tmpdir: str) -> str | None:
    """Write optional Instagram cookies (env INSTAGRAM_COOKIES or Render Secret File) to tmpdir."""
    import http.cookiejar

    raw = os.environ.get("INSTAGRAM_COOKIES", "").strip()
    source = "env"
    if not raw:
        for path in _IG_COOKIE_SECRET_FILES:
            try:
                if os.path.isfile(path):
                    with open(path, encoding="utf-8", errors="replace") as fh:
                        raw = fh.read().strip()
                    if raw:
                        source = "secret_file"
                        break
            except OSError:
                continue
    if not raw:
        return None

    text, repaired = _normalize_youtube_cookies(raw)
    if not text:
        # Retry rebuild specifically for flattened instagram.com cookies
        flat_rows = _rebuild_flattened_cookies(raw) if "instagram.com" in raw else []
        if flat_rows:
            text = "\n".join([_NETSCAPE_HEADER] + flat_rows) + "\n"
            repaired = True
    if not text:
        log.warning("Instagram cookies: source=%s could not be parsed as Netscape cookies", source)
        return None
    cookie_path = os.path.join(tmpdir, "ig_cookies.txt")
    fd = os.open(cookie_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    try:
        jar = http.cookiejar.MozillaCookieJar(cookie_path)
        jar.load(ignore_discard=True, ignore_expires=True)
        entries = len(jar)
        ig_entries = sum(1 for c in jar if "instagram.com" in (c.domain or ""))
    except Exception as exc:
        log.warning("Instagram cookies: source=%s failed to load (%s)", source, type(exc).__name__)
        return None
    log.info("Instagram cookies loaded: source=%s entries=%d ig_entries=%d repaired=%s",
             source, entries, ig_entries, repaired)
    if entries == 0:
        return None
    return cookie_path


def _unwrap_ig_login_redirect(url: str) -> str:
    """If Instagram redirected to /accounts/login/?next=..., recover the target Instagram URL."""
    from urllib.parse import parse_qs, unquote

    parts = urlsplit(url)
    if not parts.path.startswith("/accounts/login"):
        return url
    qs = parse_qs(parts.query)
    nxt = (qs.get("next") or [""])[0]
    if not nxt:
        return url
    nxt = unquote(nxt)
    if nxt.startswith("/"):
        return f"https://www.instagram.com{nxt}"
    nxt_host = (urlsplit(nxt).hostname or "").lower()
    if nxt_host == "instagram.com" or nxt_host.endswith(".instagram.com"):
        return nxt
    return url


def _resolve_instagram_url(url: str) -> str:
    """Normalize mobile/share/instagr.am URLs so yt-dlp's Instagram extractor matches them."""
    import urllib.request
    from urllib.parse import urlunsplit

    url = _unwrap_ig_login_redirect(url)
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()

    # Follow /share/... or instagr.am redirects without downloading the page body.
    if host == "instagr.am" or host.endswith(".instagr.am") or parts.path.startswith("/share/"):
        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        opener = urllib.request.build_opener(_NoRedirect)
        cur = url
        for _ in range(5):
            cur_host = (urlsplit(cur).hostname or "").lower()
            if not (
                cur_host == "instagram.com" or cur_host.endswith(".instagram.com")
                or cur_host == "instagr.am" or cur_host.endswith(".instagr.am")
            ):
                break
            req = urllib.request.Request(
                cur,
                method="HEAD",
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                    ),
                },
            )
            try:
                with opener.open(req, timeout=10) as resp:
                    loc = resp.headers.get("Location")
            except urllib.error.HTTPError as exc:
                loc = exc.headers.get("Location") if exc.headers else None
            except Exception:
                break
            if not loc:
                break
            if loc.startswith("/"):
                loc = f"https://www.instagram.com{loc}"
            loc = _unwrap_ig_login_redirect(loc)
            loc_host = (urlsplit(loc).hostname or "").lower()
            if not (
                loc_host == "instagram.com" or loc_host.endswith(".instagram.com")
                or loc_host == "instagr.am" or loc_host.endswith(".instagr.am")
            ):
                break
            cur = loc
            if not urlsplit(cur).path.startswith("/share/") and loc_host != "instagr.am":
                break
        url = _unwrap_ig_login_redirect(cur)
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()

    # yt-dlp's Instagram extractor only matches instagram.com and www.instagram.com (not m.instagram.com).
    if host == "m.instagram.com":
        url = urlunsplit((parts.scheme, "www.instagram.com", parts.path, parts.query, parts.fragment))
    return url


def _is_permanent_download_error(msg: str) -> str | None:
    """Return a user-facing error message if retrying cannot help, or 'stop' to stop retrying."""
    low = msg.lower()
    if "there is no video in this post" in low or "no video could be found" in low:
        return NO_VIDEO_IN_POST
    if "http error 429" in low or "too many requests" in low or "rate-limit" in low:
        return "rate_limit"
    if (
        "you need to log in" in low
        or "this content is unreachable" in low
        or "/accounts/login" in low
        or "login required" in low
        or "video #1 is unavailable" in low
        or "is unavailable" in low
        or "private video" in low
        or "empty media response" in low
    ):
        return "stop"
    return None


class _YtdlpLog:
    """Forward yt-dlp warnings/errors to app logs (cookie contents redacted)."""

    @staticmethod
    def _clean(msg: Any) -> str:
        s = " ".join(str(msg).split())
        if "cookie" in s.lower():
            s = re.sub(r"'[^']*'|\"[^\"]*\"", "'<redacted>'", s)
        return s[:300]

    def debug(self, msg: Any) -> None:
        pass

    def info(self, msg: Any) -> None:
        pass

    def warning(self, msg: Any) -> None:
        log.warning("yt-dlp: %s", self._clean(msg))

    def error(self, msg: Any) -> None:
        log.error("yt-dlp: %s", self._clean(msg))



def download_video(url: str, tmpdir: str) -> str:
    """Blocking download via yt-dlp. Returns path to a Telegram-ready MP4."""
    import yt_dlp

    host = (urlsplit(url).hostname or "").lower()
    is_tiktok = host == "tiktok.com" or host.endswith(".tiktok.com")
    is_instagram = (
        host == "instagram.com" or host.endswith(".instagram.com")
        or host == "instagr.am" or host.endswith(".instagr.am")
    )
    is_threads = (
        host == "threads.net" or host.endswith(".threads.net")
        or host == "threads.com" or host.endswith(".threads.com")
    )
    is_youtube = (
        host == "youtube.com" or host.endswith(".youtube.com")
        or host == "youtu.be" or host.endswith(".youtu.be")
        or host == "youtube-nocookie.com" or host.endswith(".youtube-nocookie.com")
    )

    ig_cookie_file: str | None = None
    is_ig_story = False
    if is_instagram:
        url = _resolve_instagram_url(url)
        is_ig_story = "/stories/" in (urlsplit(url).path or "").lower()
        ig_cookie_file = _write_instagram_cookies(tmpdir)
        if is_ig_story and not ig_cookie_file:
            log.info("Instagram story rejected: no INSTAGRAM_COOKIES configured")
            raise DownloadError(IG_STORY_NEEDS_LOGIN)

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

    if is_instagram and ig_cookie_file:
        base_opts["cookiefile"] = ig_cookie_file

    if is_youtube:
        deno_path = _find_deno_path()
        if deno_path:
            base_opts["js_runtimes"] = {"deno": {"path": deno_path}}
        yt_proxy = os.environ.get("YOUTUBE_PROXY", "").strip()
        if yt_proxy:
            base_opts["proxy"] = yt_proxy
        base_opts["remote_components"] = ["ejs:github"]
        base_opts["logger"] = _YtdlpLog()
        cookie_file = _write_youtube_cookies(tmpdir)
        if cookie_file:
            base_opts["cookiefile"] = cookie_file

    last_err: Exception | None = None
    path: str | None = None
    if is_youtube:
        # Try yt-dlp default (tv_samsung + visionos with deno/EJS) first, then alternate clients
        # in case a datacenter IP is blocked on one YouTube Innertube client.
        if cookie_file:
            # Logged-in web cookies only work with cookie-supporting web clients.
            schedule = [
                (0, attempts[0], {"youtube": {"player_client": ["web", "web_safari"]}}),
                (1, attempts[0], {"youtube": {"player_client": ["mweb", "tv"]}}),
                (2, attempts[1], None),
                (3, attempts[1], {"youtube": {"player_client": ["android_vr", "web_embedded"]}}),
            ]
        else:
            schedule = [
                (0, attempts[0], None),
                (1, attempts[0], {"youtube": {"player_client": ["tv_samsung", "android_vr", "web_safari", "mweb"]}}),
                (2, attempts[1], {"youtube": {"player_client": ["mediaconnect", "android_vr", "web_embedded"]}}),
                (3, attempts[1], None),
            ]
    elif is_instagram:
        # Keep Instagram retries minimal so we don't trigger IP-level 429 rate limits on Render.
        schedule = [
            (0, attempts[0], None),
            (1, attempts[1], None),
        ]
    else:
        # TikTok intermittently answers 403 to datacenter IPs; retry a few times with a short pause.
        schedule = [
            (0, attempts[0], None),
            (1, attempts[0], None),
            (2, attempts[0], None),
            (3, attempts[1], None),
        ]

    for i, fmt, extractor_args in schedule:
        if i:
            time.sleep(1.5 * i)
        opts = dict(base_opts, format=fmt)
        if extractor_args:
            opts["extractor_args"] = extractor_args
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if info and info.get("_type") == "playlist":
                    entries = [e for e in (info.get("entries") or []) if e]
                    info = entries[0] if entries else None
                if not info:
                    log.info("download failed: empty extract_info result for host=%s", host)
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
            reason = " ".join(str(exc).split())[:180]
            log.info("download attempt %d failed: %s: %s", i + 1, type(exc).__name__, reason)
            for name in os.listdir(tmpdir):
                if name in ("yt_cookies.txt", "ig_cookies.txt"):
                    continue
                try:
                    os.remove(os.path.join(tmpdir, name))
                except OSError:
                    pass
            perm = _is_permanent_download_error(str(exc))
            if perm == NO_VIDEO_IN_POST:
                raise DownloadError(NO_VIDEO_IN_POST)
            if perm == "rate_limit":
                if is_instagram:
                    raise DownloadError(IG_RATE_LIMITED)
                break
            if perm == "stop":
                if is_ig_story:
                    raise DownloadError(IG_STORY_NEEDS_LOGIN)
                break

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


# ---------------------------------------------------------------- Storage (SQLite)
import sqlite3
from datetime import datetime, timedelta, timezone

DATA_DB_PATH = os.environ.get("DATA_DB_PATH", "/tmp/tg_video_bot.sqlite3").strip() or "/tmp/tg_video_bot.sqlite3"
ENV_FORCE_SUB_CHANNEL = os.environ.get("FORCE_SUB_CHANNEL", "").strip()
ENV_SPONSOR_TEXT = os.environ.get("SPONSOR_TEXT", "").strip()
ADMIN_IDS: set[int] = set()
for _part in os.environ.get("ADMIN_USER_ID", "").replace(" ", "").split(","):
    if _part.lstrip("-").isdigit():
        ADMIN_IDS.add(int(_part))

_db_lock = __import__("threading").Lock()


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(DATA_DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    try:
        with _db_lock, _db() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users(
                    user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
                    joined_at TEXT, last_seen TEXT, downloads_count INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS downloads(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, platform TEXT, created_at TEXT);
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
                """
            )
    except Exception as exc:
        log.warning("init_db failed: %s", type(exc).__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def track_user(user: dict[str, Any] | None) -> None:
    if not isinstance(user, dict) or not isinstance(user.get("id"), int) or user.get("is_bot"):
        return
    try:
        now = _now()
        with _db_lock, _db() as conn:
            conn.execute(
                """INSERT INTO users(user_id, username, first_name, joined_at, last_seen)
                   VALUES(?, ?, ?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,
                     first_name=excluded.first_name, last_seen=excluded.last_seen""",
                (user["id"], user.get("username"), user.get("first_name"), now, now),
            )
    except Exception as exc:
        log.warning("track_user failed: %s", type(exc).__name__)


def record_download(user_id: int | None, platform: str) -> None:
    try:
        with _db_lock, _db() as conn:
            conn.execute("INSERT INTO downloads(user_id, platform, created_at) VALUES(?, ?, ?)",
                         (user_id, platform, _now()))
            if user_id is not None:
                conn.execute("UPDATE users SET downloads_count = downloads_count + 1 WHERE user_id = ?", (user_id,))
    except Exception as exc:
        log.warning("record_download failed: %s", type(exc).__name__)


def get_setting(key: str, default: str) -> str:
    try:
        with _db_lock, _db() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return default if row is None else (row["value"] or "")
    except Exception as exc:
        log.warning("get_setting failed: %s", type(exc).__name__)
        return default


def set_setting(key: str, value: str) -> None:
    with _db_lock, _db() as conn:
        conn.execute("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, value))


def current_channel() -> str:
    return get_setting("force_sub_channel", ENV_FORCE_SUB_CHANNEL).strip()


def current_sponsor() -> str:
    return get_setting("sponsor_text", ENV_SPONSOR_TEXT).strip()


def all_user_ids() -> list[int]:
    with _db_lock, _db() as conn:
        return [r["user_id"] for r in conn.execute("SELECT user_id FROM users").fetchall()]


def stats_snapshot() -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    day_ago = (now - timedelta(hours=24)).isoformat(timespec="seconds")
    # "today" in Libya time (UTC+2)
    libya = timezone(timedelta(hours=2))
    today_start = datetime.now(libya).replace(hour=0, minute=0, second=0, microsecond=0) \
        .astimezone(timezone.utc).isoformat(timespec="seconds")
    with _db_lock, _db() as conn:
        q = lambda sql, *a: conn.execute(sql, a).fetchone()[0]
        out = {
            "users": q("SELECT COUNT(*) FROM users"),
            "active_24h": q("SELECT COUNT(*) FROM users WHERE last_seen >= ?", day_ago),
            "downloads": q("SELECT COUNT(*) FROM downloads"),
            "downloads_today": q("SELECT COUNT(*) FROM downloads WHERE created_at >= ?", today_start),
            "by_platform": {r["platform"]: r["n"] for r in conn.execute(
                "SELECT platform, COUNT(*) AS n FROM downloads GROUP BY platform ORDER BY n DESC").fetchall()},
        }
    return out


def platform_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    table = [
        (("x.com", "twitter.com", "t.co"), "X"),
        (("tiktok.com",), "TikTok"),
        (("instagram.com", "instagr.am"), "Instagram"),
        (("threads.net", "threads.com"), "Threads"),
        (("youtube.com", "youtu.be", "youtube-nocookie.com"), "YouTube"),
        (("facebook.com", "fb.watch", "fb.com"), "Facebook"),
        (("reddit.com", "redd.it"), "Reddit"),
    ]
    for domains, name in table:
        if any(host == d or host.endswith("." + d) for d in domains):
            return name
    return "Other"


def is_youtube_url(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == d or host.endswith("." + d)
               for d in ("youtube.com", "youtu.be", "youtube-nocookie.com"))


def youtube_enabled() -> bool:
    """YouTube downloads are only offered when a (residential) proxy is configured."""
    return bool(os.environ.get("YOUTUBE_PROXY", "").strip())


def is_admin(user_id: int | None) -> bool:
    return user_id is not None and user_id in ADMIN_IDS


def normalize_channel(raw: str) -> str | None:
    c = raw.strip()
    for pre in ("https://t.me/", "http://t.me/", "t.me/", "https://telegram.me/"):
        if c.lower().startswith(pre):
            c = c[len(pre):]
            break
    c = c.strip("/").split("/")[0].split("?")[0]
    if c.lstrip("-").isdigit():
        return c  # numeric channel id (-100...)
    c = c.lstrip("@")
    if re.fullmatch(r"[A-Za-z0-9_]{4,64}", c):
        return "@" + c
    return None


# ---------------------------------------------------------------- Update handling
FORCE_SUB_TEXT = (
    "🔒 للاستفادة من البوت، اشترك أولاً في قناتنا 👇\n\n"
    "بعد الاشتراك اضغط «✅ تحققت من الاشتراك» ثم أرسل رابط الفيديو مرة أخرى."
)
SUB_OK_TEXT = "✅ تم التحقق من اشتراكك! أرسل لي الآن رابط أي فيديو 🎬"
SUB_NOT_YET = "❌ لم يتم العثور على اشتراكك في القناة بعد. اشترك ثم حاول مرة أخرى."
ADMIN_ONLY = "هذا الأمر خاص بمشرف البوت فقط."
CAPTION_LIMIT = 1024

ADMIN_COMMANDS = (
    "/admin - لوحة التحكم\n"
    "/stats - الإحصائيات\n"
    "/setchannel @channel - تفعيل الاشتراك الإجباري\n"
    "/clearchannel - إيقاف الاشتراك الإجباري\n"
    "/setad <النص> - تفعيل الإعلان تحت الفيديو\n"
    "/clearad - إيقاف الإعلان\n"
    "/broadcast <النص> - إرسال رسالة لكل المستخدمين\n"
    "/myid - عرض معرّفك"
)


async def tg_call_full(client: httpx.AsyncClient, method: str, data: dict[str, Any],
                       timeout: float = 20) -> tuple[bool, Any, str]:
    """Like tg_call but also reports failures, so callers can distinguish 'not member' from API errors."""
    try:
        resp = await client.post(_api(method), json=data, timeout=timeout)
        body = resp.json()
        return bool(body.get("ok")), body.get("result"), str(body.get("description", ""))
    except Exception as exc:
        return False, None, type(exc).__name__


def _member_ok(member: Any) -> bool:
    if not isinstance(member, dict):
        return False
    status = member.get("status")
    if status in ("creator", "administrator", "member"):
        return True
    return status == "restricted" and bool(member.get("is_member"))


async def is_subscribed(client: httpx.AsyncClient, channel: str, user_id: int) -> bool:
    """True if subscribed. Fails open (returns True) if Telegram reports an API/permission error."""
    chat_id: Any = int(channel) if channel.lstrip("-").isdigit() else channel
    ok, result, desc = await tg_call_full(client, "getChatMember", {"chat_id": chat_id, "user_id": user_id})
    if ok:
        return _member_ok(result)
    low = desc.lower()
    if "user not found" in low or "participant_id_invalid" in low or "member not found" in low:
        return False
    log.warning("getChatMember failed for %s (fail-open, allowing download): %s", channel, desc[:150])
    return True


async def channel_link(client: httpx.AsyncClient, channel: str) -> str | None:
    if not channel.lstrip("-").isdigit():
        return "https://t.me/" + channel.lstrip("@")
    ok, result, _ = await tg_call_full(client, "getChat", {"chat_id": int(channel)})
    if ok and isinstance(result, dict):
        if result.get("username"):
            return "https://t.me/" + result["username"]
        if result.get("invite_link"):
            return result["invite_link"]
    return None


async def force_sub_keyboard(client: httpx.AsyncClient, channel: str) -> dict:
    rows: list[list[dict[str, str]]] = []
    link = await channel_link(client, channel)
    if link:
        rows.append([{"text": "📢 اشترك في القناة", "url": link}])
    rows.append([{"text": "✅ تحققت من الاشتراك", "callback_data": "check_sub"}])
    return {"inline_keyboard": rows}


def with_sponsor(caption: str | None) -> str | None:
    sponsor = current_sponsor()
    if not sponsor:
        return caption
    base = caption or ""
    room = CAPTION_LIMIT - (len(base) + 2 if base else 0)
    if room <= 0:
        return base[:CAPTION_LIMIT]
    return (base + "\n\n" + sponsor[:room]) if base else sponsor[:CAPTION_LIMIT]


async def handle_callback(cq: dict[str, Any]) -> None:
    cq_id = cq.get("id")
    user = cq.get("from") or {}
    user_id = user.get("id")
    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    async with httpx.AsyncClient() as client:
        await asyncio.to_thread(track_user, user)
        if cq.get("data") != "check_sub" or user_id is None:
            if cq_id:
                await tg_call(client, "answerCallbackQuery", {"callback_query_id": cq_id})
            return
        channel = await asyncio.to_thread(current_channel)
        ok = True if not channel else await is_subscribed(client, channel, user_id)
        if ok:
            await tg_call(client, "answerCallbackQuery", {"callback_query_id": cq_id, "text": "تم التحقق ✅"})
            if chat_id is not None:
                await send_text(client, chat_id, SUB_OK_TEXT)
                if msg.get("message_id"):
                    await delete_message(client, chat_id, msg.get("message_id"))
        else:
            await tg_call(client, "answerCallbackQuery",
                          {"callback_query_id": cq_id, "text": SUB_NOT_YET, "show_alert": True})


def _cmd(text: str) -> tuple[str, str]:
    parts = text.strip().split(None, 1)
    if not parts:
        return "", ""
    cmd = parts[0].lower().split("@", 1)[0]
    return cmd, (parts[1].strip() if len(parts) > 1 else "")


async def run_broadcast(admin_chat_id: int, text: str) -> None:
    ids = await asyncio.to_thread(all_user_ids)
    sent = failed = 0
    async with httpx.AsyncClient() as client:
        for uid in ids:
            ok, _, desc = await tg_call_full(client, "sendMessage",
                                             {"chat_id": uid, "text": text, "disable_web_page_preview": True})
            if ok:
                sent += 1
            else:
                failed += 1
                if "retry after" in desc.lower():
                    m = re.search(r"retry after (\d+)", desc.lower())
                    await asyncio.sleep(min(int(m.group(1)) if m else 5, 60))
            await asyncio.sleep(0.05)
        await send_text(client, admin_chat_id, f"📣 انتهى البث.\nتم الإرسال إلى {sent} | فشل {failed}")


async def handle_admin_command(client: httpx.AsyncClient, chat_id: int, user_id: int | None,
                               cmd: str, arg: str) -> bool:
    """Returns True if cmd was an admin command (handled)."""
    admin_cmds = {"/admin", "/stats", "/setchannel", "/clearchannel", "/setad", "/clearad", "/broadcast"}
    if cmd not in admin_cmds:
        return False
    if not is_admin(user_id):
        await send_text(client, chat_id, ADMIN_ONLY)
        return True

    if cmd == "/admin":
        st = await asyncio.to_thread(stats_snapshot)
        ch = await asyncio.to_thread(current_channel)
        ad = await asyncio.to_thread(current_sponsor)
        await send_text(client, chat_id, (
            "🛠 لوحة تحكم البوت\n\n"
            f"📢 الاشتراك الإجباري: {ch or 'غير مفعّل'}\n"
            f"📝 الإعلان تحت الفيديو: {ad or 'غير مفعّل'}\n"
            f"👥 إجمالي المستخدمين: {st['users']}\n"
            f"⬇️ إجمالي التحميلات: {st['downloads']}\n\n"
            "الأوامر:\n" + ADMIN_COMMANDS
        ))
    elif cmd == "/stats":
        st = await asyncio.to_thread(stats_snapshot)
        lines = [f"• {p}: {n}" for p, n in st["by_platform"].items()] or ["• لا توجد تحميلات بعد"]
        await send_text(client, chat_id, (
            "📊 إحصائيات البوت\n\n"
            f"👥 إجمالي المستخدمين: {st['users']}\n"
            f"🟢 نشطون خلال 24 ساعة: {st['active_24h']}\n"
            f"⬇️ إجمالي التحميلات: {st['downloads']}\n"
            f"📅 تحميلات اليوم: {st['downloads_today']}\n\n"
            "حسب المنصة:\n" + "\n".join(lines)
        ))
    elif cmd == "/setchannel":
        ch = normalize_channel(arg) if arg else None
        if not ch:
            await send_text(client, chat_id, "الاستخدام: /setchannel @channel")
        else:
            await asyncio.to_thread(set_setting, "force_sub_channel", ch)
            await send_text(client, chat_id,
                            f"✅ تم تفعيل الاشتراك الإجباري في {ch}\n"
                            "تأكد أن البوت مشرف (Admin) في القناة حتى يقدر يتحقق من الاشتراك.")
    elif cmd == "/clearchannel":
        await asyncio.to_thread(set_setting, "force_sub_channel", "")
        await send_text(client, chat_id, "✅ تم إيقاف الاشتراك الإجباري.")
    elif cmd == "/setad":
        if not arg:
            await send_text(client, chat_id, "الاستخدام: /setad نص الإعلان")
        else:
            await asyncio.to_thread(set_setting, "sponsor_text", arg[:CAPTION_LIMIT])
            await send_text(client, chat_id, "✅ تم تفعيل الإعلان، وسيظهر تحت كل فيديو.")
    elif cmd == "/clearad":
        await asyncio.to_thread(set_setting, "sponsor_text", "")
        await send_text(client, chat_id, "✅ تم إيقاف الإعلان.")
    elif cmd == "/broadcast":
        if not arg:
            await send_text(client, chat_id, "الاستخدام: /broadcast نص الرسالة")
        else:
            await send_text(client, chat_id, "📣 بدأ إرسال الرسالة لكل المستخدمين...")
            task = asyncio.create_task(run_broadcast(chat_id, arg))
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)
    return True


async def handle_update(update: dict[str, Any]) -> None:
    if isinstance(update.get("callback_query"), dict):
        await handle_callback(update["callback_query"])
        return

    message = update.get("message") or update.get("channel_post")
    if not isinstance(message, dict):
        return
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    if chat_id is None:
        return
    msg_id = message.get("message_id")
    text = message.get("text") or message.get("caption") or ""
    sender = message.get("from") if isinstance(message.get("from"), dict) else None
    user_id = sender.get("id") if sender else (chat_id if chat.get("type") == "private" else None)
    if chat.get("type", "private") == "private":
        await asyncio.to_thread(track_user, sender or {"id": chat_id})

    async with httpx.AsyncClient() as client:
        stripped = text.strip()
        cmd, arg = _cmd(stripped) if stripped.startswith("/") else ("", "")

        if cmd in ("/start", "/help"):
            await send_text(client, chat_id, WELCOME)
            return
        if cmd == "/myid":
            await send_text(client, chat_id, f"معرّفك هو: {user_id if user_id is not None else chat_id}")
            return
        if cmd and await handle_admin_command(client, chat_id, user_id, cmd, arg):
            return

        url = extract_url(text)
        if not url:
            await send_text(client, chat_id, ASK_LINK, msg_id)
            return

        if not await asyncio.to_thread(validate_url, url):
            bad_host = (urlsplit(url).hostname or "").lower()
            log.info("URL rejected by validate_url: host=%s", bad_host[:80])
            await send_text(client, chat_id, BAD_LINK, msg_id)
            return

        if is_youtube_url(url) and not youtube_enabled():
            log.info("YouTube link rejected: no YOUTUBE_PROXY configured")
            await send_text(client, chat_id, YOUTUBE_UNAVAILABLE, msg_id)
            return

        channel = await asyncio.to_thread(current_channel)
        if channel and not is_admin(user_id) and user_id is not None:
            if not await is_subscribed(client, channel, user_id):
                await send_text(client, chat_id, FORCE_SUB_TEXT, msg_id,
                                reply_markup=await force_sub_keyboard(client, channel))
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
                caption = await asyncio.to_thread(with_sponsor, None)
                data: dict[str, Any] = {"chat_id": str(chat_id), "supports_streaming": "true"}
                if caption:
                    data["caption"] = caption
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
                    doc_data: dict[str, Any] = {"chat_id": str(chat_id)}
                    if caption:
                        doc_data["caption"] = caption
                    with open(path, "rb") as fh:
                        result = await tg_call(
                            client, "sendDocument", doc_data,
                            files={"document": ("video.mp4", fh, "video/mp4")},
                            timeout=180,
                        )
                if result is not None:
                    plat = platform_of(url)
                    log.info("download succeeded: platform=%s", plat)
                    await asyncio.to_thread(record_download, user_id, plat)
                else:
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
        "allowed_updates": ["message", "channel_post", "callback_query"],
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
    init_db()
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
