"""Проверка ссылок, анализ и скачивание через yt-dlp, обработка через FFmpeg."""
import asyncio
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import aiohttp
import yt_dlp

import config

DOMAINS = {
    "YouTube": ("youtube.com", "youtu.be"),
    "TikTok": ("tiktok.com",),
    "Instagram": ("instagram.com",),
    "Facebook": ("facebook.com", "fb.watch"),
    "X (Twitter)": ("x.com", "twitter.com"),
    "Pinterest": ("pinterest.com", "pin.it"),
    "Reddit": ("reddit.com", "redd.it"),
}
PINTEREST_RE = re.compile(r"(^|\.)pinterest\.(com|ru|de|fr|es|it|ca|ch|at|pt|jp|co\.uk|com\.au|com\.mx)$")
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
QUALITY_NAMES = {360: "низкое качество", 720: "хорошее качество", 1080: "Full HD"}
JOB_TIMEOUT = 600


class DownloadError(Exception):
    """Ошибка с понятным для пользователя текстом."""


@dataclass
class Option:
    key: str            # "360", "720", "1080" или "best"
    label: str
    selector: str       # формат для yt-dlp
    size: int | None    # примерный размер в байтах


@dataclass
class VideoInfo:
    url: str
    platform: str
    title: str
    options: list[Option]
    multiple: bool = False


def platform_of(url: str) -> str | None:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or parts.username or port not in (None, 80, 443):
        return None
    if PINTEREST_RE.search(host):
        return "Pinterest"
    for name, domains in DOMAINS.items():
        if any(host == d or host.endswith("." + d) for d in domains):
            return name
    return None


def extract_url(text: str) -> str | None:
    match = URL_RE.search(text or "")
    return match.group(0).rstrip(".,;:!?)]»") if match else None


def _needs_redirect(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    path = parts.path
    return (host in ("pin.it", "fb.watch", "v.redd.it")
            or (host.endswith("reddit.com") and "/s/" in path)
            or (host.endswith("facebook.com") and path.startswith("/share/")))


async def resolve_url(url: str) -> str:
    """Раскрывает короткие ссылки, не выходя за пределы поддерживаемых сайтов."""
    if not _needs_redirect(url):
        return url
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        async with aiohttp.ClientSession(headers=headers,
                                         timeout=aiohttp.ClientTimeout(total=20)) as session:
            for _ in range(5):
                async with session.get(url, allow_redirects=False) as resp:
                    location = resp.headers.get("Location")
                if resp.status not in (301, 302, 303, 307, 308) or not location:
                    break
                target = urljoin(url, location)
                if not platform_of(target) or "/login" in urlsplit(target).path:
                    break
                url = target
    except (aiohttp.ClientError, asyncio.TimeoutError):
        raise DownloadError("Не удалось открыть короткую ссылку. Пришлите полную ссылку на видео.")
    return url


def explain_error(error: Exception) -> str:
    text = str(error).lower()
    rules = [
        (("confirm you’re not a bot", "confirm you're not a bot"),
         "Сайт заблокировал запрос с сервера бота (проверка «вы не робот»). Попробуйте позже."),
        (("confirm your age", "age-restricted", "inappropriate"),
         "Видео имеет возрастное ограничение и недоступно без входа в аккаунт."),
        (("private", "login required", "log in", "logged-in", "sign in", "cookies",
          "authentication", "members-only", "registered users"),
         "Видео приватное или требует входа в аккаунт. Такой контент бот не скачивает."),
        (("not available in your country", "geo restrict", "geo-restrict", "in your location"),
         "Видео недоступно в регионе сервера."),
        (("removed", "deleted", "does not exist", "404", "video unavailable",
          "not available", "no longer"),
         "Видео удалено или недоступно по этой ссылке."),
        (("429", "too many requests", "rate-limit", "rate limit"),
         "Сайт временно ограничил запросы. Попробуйте через несколько минут."),
        (("403", "forbidden", "blocked"), "Сайт отклонил запрос сервера. Попробуйте позже."),
        (("no video", "no media"), "В этой публикации не найдено видео."),
        (("unsupported url",), "Это не ссылка на отдельное видео или публикацию."),
        (("timed out", "timeout", "connection"), "Сайт не отвечает. Попробуйте ещё раз."),
    ]
    for needles, message in rules:
        if any(n in text for n in needles):
            return message
    return "Не удалось обработать это видео. Проверьте ссылку или попробуйте позже."


def _base_options() -> dict:
    return {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "playlist_items": "1",  # в карусели берём только первое видео
        "socket_timeout": 30,
        "retries": 3,
        "cachedir": False,
        "allowed_extractors": ["default", "-generic"],  # никаких посторонних сайтов
    }


def _first_entry(info: dict) -> tuple[dict, bool]:
    if info.get("_type") not in ("playlist", "multi_video"):
        return info, False
    entries = [e for e in (info.get("entries") or []) if e]
    if not entries:
        raise DownloadError("В этой публикации не найдено видео.")
    total = info.get("playlist_count") or len(entries)
    return entries[0], total > 1


def _resolution(fmt: dict) -> int | None:
    """Короткая сторона кадра: вертикальное 1080x1920 тоже считается 1080p."""
    sides = [s for s in (fmt.get("width"), fmt.get("height")) if s]
    return int(min(sides)) if sides else None


def _is_h264(fmt: dict) -> bool:
    codec = (fmt.get("vcodec") or "").lower()
    return codec.startswith(("avc", "h264"))


def _size(fmt: dict, duration: float | None) -> int | None:
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if not size and fmt.get("tbr") and duration:
        size = fmt["tbr"] * 1000 / 8 * duration
    return int(size) if size else None


def build_options(info: dict) -> list[Option]:
    """Кнопки только для тех качеств, которые реально есть у видео."""
    duration = info.get("duration")
    formats = info.get("formats") or [info]
    videos = [f for f in formats
              if f.get("vcodec") != "none" and f.get("ext") not in ("mhtml", "jpg", "png")
              and f.get("format_id") is not None]
    audios = [f for f in formats
              if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")]
    audio = max(audios, key=lambda f: (f.get("ext") == "m4a", f.get("abr") or f.get("tbr") or 0),
                default=None)

    def make(key: str, label: str, fmt: dict) -> Option:
        fid = str(fmt["format_id"])
        size = _size(fmt, duration)
        if fmt.get("acodec") == "none":
            selector = f"{fid}+ba[ext=m4a]/{fid}+ba/{fid}"
            if size and audio:
                size += _size(audio, duration) or 0
        else:
            selector = fid
        return Option(key, label, selector, size)

    def rank(fmt: dict):
        return (_is_h264(fmt), _resolution(fmt) or 0, fmt.get("ext") == "mp4",
                fmt.get("acodec") not in (None, "none"), fmt.get("tbr") or 0)

    options = []
    for key, low, high in ((360, 0, 480), (720, 481, 900), (1080, 901, 1200)):
        bucket = [f for f in videos if low < (_resolution(f) or -1) <= high]
        if not bucket:
            continue
        # сначала ближе всего к нужному разрешению, затем H.264
        top = max(_resolution(f) for f in bucket)
        near = [f for f in bucket if _resolution(f) >= top * 0.95]
        best = max(near, key=rank)
        real = _resolution(best)
        options.append(make(str(key), f"🔹 {real}p — {QUALITY_NAMES[key]}", best))

    if not options and videos:
        # сайт не сообщает разрешение (или оно выше 1080p)
        unknown = [f for f in videos if not _resolution(f)]
        best = max(unknown, key=rank) if unknown else min(videos, key=_resolution)
        options.append(make("best", "🔹 Доступное качество", best))
    return options


def _analyze_sync(url: str, platform: str) -> VideoInfo:
    try:
        with yt_dlp.YoutubeDL(_base_options()) as ydl:
            raw = ydl.extract_info(url, download=False)
    except DownloadError:
        raise
    except Exception as e:
        raise DownloadError(explain_error(e)) from e
    if not raw:
        raise DownloadError("Видео не найдено.")
    if raw.get("extractor_key") == "YoutubeTab":
        raise DownloadError("Пришлите ссылку на отдельное видео, а не на канал или плейлист.")
    info, multiple = _first_entry(raw)
    if info.get("availability") in ("private", "premium_only", "subscriber_only", "needs_auth"):
        raise DownloadError("Видео приватное или платное. Такой контент бот не скачивает.")
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        raise DownloadError("Прямые эфиры и ещё не начавшиеся трансляции не поддерживаются.")
    if (info.get("duration") or 0) > config.MAX_DURATION:
        raise DownloadError(f"Видео слишком длинное (лимит {config.MAX_DURATION // 60} мин).")
    options = build_options(info)
    if not options:
        raise DownloadError("В этой публикации не найдено видео.")
    title = (info.get("title") or "Видео").strip()[:150]
    return VideoInfo(url, platform, title, options, multiple)


async def analyze(url: str) -> VideoInfo:
    platform = platform_of(url)
    if not platform:
        raise DownloadError("Эта соцсеть не поддерживается. Список сайтов: /help")
    url = await resolve_url(url)
    try:
        return await asyncio.wait_for(asyncio.to_thread(_analyze_sync, url, platform), 90)
    except asyncio.TimeoutError:
        raise DownloadError("Сайт слишком долго отвечает. Попробуйте ещё раз.")


def too_big_message(size: int) -> str:
    return (f"Файл получается около {size / 1_000_000:.0f} МБ, а бот может отправить "
            f"не больше {config.MAX_FILE_BYTES // 1_000_000} МБ. "
            "Выберите качество ниже или видео покороче.")


def _download_sync(url: str, selector: str, folder: Path) -> Path:
    sizes: dict[str, int] = {}
    started = time.monotonic()
    abort_reason: list[str] = []

    def hook(progress: dict) -> None:
        sizes[progress.get("filename", "")] = progress.get("downloaded_bytes") or 0
        total = sum(sizes.values())
        if total > config.MAX_FILE_BYTES * 1.15:
            abort_reason.append(too_big_message(total))
        elif time.monotonic() - started > JOB_TIMEOUT:
            abort_reason.append("Загрузка заняла слишком много времени.")
        if abort_reason:
            raise yt_dlp.utils.DownloadCancelled(abort_reason[0])

    options = _base_options() | {
        "format": selector,
        "outtmpl": str(folder / "source.%(ext)s"),
        "merge_output_format": "mkv",
        "progress_hooks": [hook],
    }
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            ydl.extract_info(url, download=True)
    except Exception as e:
        raise DownloadError(abort_reason[0] if abort_reason else explain_error(e)) from e
    files = [p for p in folder.glob("source.*")
             if p.suffix not in (".part", ".ytdl") and p.stat().st_size > 0]
    if not files:
        raise DownloadError("Не удалось скачать видео: получен пустой файл.")
    return max(files, key=lambda p: p.stat().st_size)


async def _run(*cmd: str, timeout: int = JOB_TIMEOUT) -> bytes:
    process = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(process.communicate(), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        process.kill()
        await process.wait()
        raise DownloadError("Обработка видео заняла слишком много времени.")
    if process.returncode != 0:
        raise DownloadError("Файл повреждён или не удалось его обработать.")
    return out


async def probe(path: Path) -> dict:
    out = await _run("ffprobe", "-v", "error", "-print_format", "json",
                     "-show_streams", "-show_format", str(path), timeout=60)
    data = json.loads(out)
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    duration = float(data.get("format", {}).get("duration") or 0)
    if not video or duration <= 0:
        raise DownloadError("В скачанном файле нет видео. Отправка отменена.")
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    return {
        "vcodec": video.get("codec_name"),
        "pix_fmt": video.get("pix_fmt"),
        "acodec": audio.get("codec_name") if audio else None,
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "duration": int(duration),
    }


async def download(url: str, selector: str, folder: Path) -> tuple[Path, dict]:
    """Скачивает видео и готовит MP4, который проигрывается в Telegram."""
    source = await asyncio.to_thread(_download_sync, url, selector, folder)
    meta = await probe(source)
    copy_video = meta["vcodec"] == "h264" and meta["pix_fmt"] in ("yuv420p", "yuvj420p")
    video_args = (["-c:v", "copy"] if copy_video else
                  ["-c:v", "libx264", "-preset", "veryfast", "-crf", "25", "-pix_fmt", "yuv420p",
                   "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-threads", "2"])
    audio_args = ["-c:a", "copy"] if meta["acodec"] in ("aac", None) else ["-c:a", "aac", "-b:a", "128k"]
    result = folder / "video.mp4"
    await _run("ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(source),
               "-map", "0:V:0", "-map", "0:a:0?", *video_args, *audio_args,
               "-movflags", "+faststart", str(result))
    source.unlink(missing_ok=True)
    size = result.stat().st_size
    if size == 0:
        raise DownloadError("Получился пустой файл. Отправка отменена.")
    if size > config.MAX_FILE_BYTES:
        raise DownloadError(too_big_message(size))
    return result, await probe(result)
