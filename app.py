"""Точка входа: Telegram-бот + Mini App (FastAPI) в одном процессе."""
import shutil
if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):  # сборка без нашего Dockerfile
    import static_ffmpeg
    static_ffmpeg.add_paths()

import asyncio, hashlib, hmac, json, os, secrets, shutil, sqlite3, tempfile, time
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import uvicorn
from aiogram import Bot
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, MenuButtonWebApp, WebAppInfo
from fastapi import Depends, FastAPI, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse

import bot, config

ROOT = config.DATA_DIR / "web"
ROOT.mkdir(parents=True, exist_ok=True)
MAX_VIDEO = int(os.getenv("MAX_UPLOAD_MB", "200")) * 1_000_000
raw = os.getenv("WEBAPP_URL") or os.getenv("DOMAIN") or os.getenv("WEBHOOK_URL") or ""
host = urlsplit(raw if "//" in raw else "//" + raw).netloc
URL = f"https://{host}/" if host else ""
api = FastAPI(docs_url=None, openapi_url=None)
jobs: dict = {}
render_slot = asyncio.Semaphore(1)


def db(sql, *args):
    with closing(sqlite3.connect(ROOT / "editor.db")) as c, c:
        return c.execute(sql, args).fetchall()

db("CREATE TABLE IF NOT EXISTS kv(uid INT, k TEXT, v TEXT, PRIMARY KEY(uid,k))")

def get(uid, k):
    row = db("SELECT v FROM kv WHERE uid=? AND k=?", uid, k)
    return json.loads(row[0][0]) if row else None

def put(uid, k, v):
    db("REPLACE INTO kv VALUES(?,?,?)", uid, k, json.dumps(v))


def user(x_init_data: str = Header("")) -> int:
    """Проверка подписи Telegram initData."""
    data = dict(parse_qsl(x_init_data))
    got = data.pop("hash", "")
    key = hmac.new(b"WebAppData", config.BOT_TOKEN.encode(), hashlib.sha256).digest()
    text = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    good = hmac.new(key, text.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(got.encode(), good.encode()) or time.time() - int(data.get("auth_date", 0)) > 86400:
        raise HTTPException(401, "Откройте редактор заново из бота")
    return json.loads(data["user"])["id"]


def sign(path):
    return hmac.new(config.BOT_TOKEN.encode(), path.encode(), hashlib.sha256).hexdigest()[:32]

def link(uid, name):
    return f"/f/{uid}/{name}?s={sign(f'{uid}/{name}')}" if name else None

def folder(uid):
    (ROOT / str(uid)).mkdir(exist_ok=True)
    return ROOT / str(uid)


@api.get("/")
def index():
    return FileResponse(Path(__file__).with_name("webapp.html"), headers={"Cache-Control": "no-store"})

@api.get("/f/{uid}/{name}")
def files(uid: int, name: str, s: str, dl: int = 0):
    path = ROOT / str(uid) / Path(name).name
    if not hmac.compare_digest(s.encode(), sign(f"{uid}/{name}").encode()) or not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, filename="video.mp4" if dl else None,
                        headers={"Access-Control-Allow-Origin": "https://web.telegram.org"})

@api.get("/api/state")
def state(uid=Depends(user)):
    video = get(uid, "video")
    return {"banners": [link(uid, get(uid, f"b{i}")) for i in range(3)],
            "video": video and {**video, "url": link(uid, video["name"])},
            "pauses": get(uid, "pauses") or []}


async def receive(file, path, limit):
    size = 0
    with path.open("wb") as out:
        while chunk := await file.read(1 << 20):
            size += len(chunk)
            if size > limit:
                out.close(); path.unlink()
                raise HTTPException(413, f"Файл больше {limit // 1_000_000} МБ")
            out.write(chunk)

async def run(*cmd, progress=None):
    p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.DEVNULL)
    out = []
    try:
        async with asyncio.timeout(900):
            async for line in p.stdout:
                out.append(line)
                if progress and line.startswith(b"out_time_us=") and line[12:].strip().isdigit():
                    progress(int(line[12:]) / 1e6)
            if await p.wait():
                raise RuntimeError("ffmpeg")
    finally:
        if p.returncode is None:
            p.kill()
    return b"".join(out)

async def probe(path):
    return json.loads(await run("ffprobe", "-v", "error", "-protocol_whitelist", "file",
        "-format_whitelist", "mov,matroska,png_pipe,jpeg_pipe,webp_pipe,image2",
        "-of", "json", "-show_streams", "-show_format", str(path)))

def busy(uid):
    if jobs.get(uid, {}).get("status") == "run":
        raise HTTPException(409, "Дождитесь окончания обработки")


@api.post("/api/banner/{slot}")
async def add_banner(slot: int, file: UploadFile, uid=Depends(user)):
    busy(uid)
    if slot not in (0, 1, 2):
        raise HTTPException(400, "Только 3 баннера")
    tmp, name = folder(uid) / "upload_b", f"b{slot}_{secrets.token_hex(4)}.png"
    await receive(file, tmp, 8_000_000)
    try:
        s = (await probe(tmp))["streams"][0]
        assert s["codec_name"] in ("png", "mjpeg", "webp") and max(s["width"], s["height"]) <= 6000
        await run("ffmpeg", "-v", "error", "-i", str(tmp), "-frames:v", "1", str(folder(uid) / name))
    except Exception:
        raise HTTPException(400, "Нужна картинка PNG, JPG или WEBP")
    finally:
        tmp.unlink(missing_ok=True)
    remove_banner(slot, uid)
    put(uid, f"b{slot}", name)
    return state(uid)

@api.delete("/api/banner/{slot}")
def remove_banner(slot: int, uid=Depends(user)):
    busy(uid)
    if old := get(uid, f"b{slot}"):
        (folder(uid) / old).unlink(missing_ok=True)
    put(uid, f"b{slot}", None)
    return state(uid)


@api.post("/api/video")
async def add_video(file: UploadFile, uid=Depends(user)):
    busy(uid)
    tmp = folder(uid) / "upload_v"
    await receive(file, tmp, MAX_VIDEO)
    try:
        info = await probe(tmp)
        v = next(s for s in info["streams"] if s["codec_type"] == "video")
        duration = float(info["format"]["duration"])
        assert 0.5 < duration <= 600 and max(v["width"], v["height"]) <= 4096
    except Exception:
        tmp.unlink(missing_ok=True)
        raise HTTPException(400, "Нужно видео MP4, MOV или WEBM до 10 минут")
    for old in [*folder(uid).glob("video_*"), *folder(uid).glob("result_*")]:
        old.unlink()
    name = f"video_{secrets.token_hex(4)}.mp4"
    # копия в H.264, чтобы видео играло на всех телефонах
    try:
        await run("ffmpeg", "-v", "error", "-i", str(tmp), "-map", "0:V:0", "-map", "0:a:0?",
            "-vf", "scale='min(1280,iw)':'min(1280,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1,fps=30",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-threads", "2",
            "-c:a", "aac", "-ar", "44100", "-ac", "2", "-movflags", "+faststart", str(folder(uid) / name))
    except Exception:
        raise HTTPException(400, "Не удалось прочитать это видео")
    finally:
        tmp.unlink(missing_ok=True)
    info = await probe(folder(uid) / name)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    put(uid, "video", {"name": name, "duration": float(info["format"]["duration"]),
                       "w": v["width"], "h": v["height"], "audio": len(info["streams"]) > 1})
    put(uid, "pauses", [])
    return state(uid)


@api.put("/api/pauses")
def save(pauses: list[dict], uid=Depends(user)):
    video = get(uid, "video")
    if not video or len(pauses) > 10:
        raise HTTPException(400, "Нужно видео и не больше 10 пауз")
    clean = lambda v, a, b: min(max(float(v), a), b)
    try:
        result = [{"t": clean(p["t"], 0, video["duration"] - .1), "d": clean(p["d"], 1, 30),
                   "slot": int(p["slot"]), "x": clean(p["x"], 0, 1), "y": clean(p["y"], 0, 1),
                   "w": clean(p["w"], .1, 1)} for p in pauses]
    except (KeyError, ValueError, TypeError):
        raise HTTPException(400, "Неверные настройки")
    put(uid, "pauses", sorted(result, key=lambda p: p["t"]))
    return {"ok": True}


async def render(uid, job, video, pauses):
    d, src = folder(uid), str(folder(uid) / video["name"])
    total = video["duration"] + sum(p["d"] for p in pauses)
    enc = ["-r", "30", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-threads", "2",
           "-c:a", "aac", "-ar", "44100", "-ac", "2", "-progress", "pipe:1"]
    silence = ["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo"]
    try:
        async with render_slot:
            with tempfile.TemporaryDirectory() as tmp:
                parts, done, prev = [], 0.0, 0.0

                async def segment(length, *args):
                    nonlocal done
                    out = f"{tmp}/{len(parts)}.mp4"
                    await run("ffmpeg", "-v", "error", *args, "-t", f"{length:.3f}", *enc, out,
                              progress=lambda s: job.update(percent=int((done + min(s, length)) / total * 95)))
                    done += length
                    parts.append(out)

                for p in [*pauses, None]:
                    end = p["t"] if p else video["duration"]
                    if end - prev > .05:
                        extra = [] if video["audio"] else [*silence, "-shortest"]
                        await segment(end - prev, "-ss", str(prev), "-i", src, *extra)
                    prev = end
                    if p:
                        banner = get(uid, f"b{p['slot']}")
                        frame = f"{tmp}/frame.png"
                        await run("ffmpeg", "-v", "error", "-y", "-ss", str(p["t"]), "-i", src, "-frames:v", "1", frame)
                        graph = (f"[1]scale={max(2, round(video['w'] * p['w']))}:-1[b];"
                                 f"[0][b]overlay={round(video['w'] * p['x'])}:{round(video['h'] * p['y'])}[v]")
                        await segment(p["d"], "-loop", "1", "-framerate", "30", "-i", frame,
                                      "-i", str(d / banner), *silence,
                                      "-filter_complex", graph, "-map", "[v]", "-map", "2:a")
                listing = Path(tmp, "list.txt")
                listing.write_text("".join(f"file '{x}'\n" for x in parts))
                name = f"result_{secrets.token_hex(4)}.mp4"
                for old in d.glob("result_*"):
                    old.unlink()
                await run("ffmpeg", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(listing),
                          "-c:v", "copy", "-c:a", "aac", "-movflags", "+faststart", str(d / name))
                job.update(status="done", percent=100, url=link(uid, name))
    except Exception:
        bot.log.exception("render")
        job.update(status="error")

@api.post("/api/export")
async def export(uid=Depends(user)):
    busy(uid)
    video, pauses = get(uid, "video"), get(uid, "pauses")
    if not video or not pauses or not all(get(uid, f"b{p['slot']}") for p in pauses):
        raise HTTPException(400, "Добавьте видео и паузу с загруженным баннером")
    job = jobs[uid] = {"status": "run", "percent": 0}
    job_task = asyncio.create_task(render(uid, job, video, pauses))
    api.state.task = getattr(api.state, "task", set()) | {job_task}
    return job

@api.get("/api/job")
def job_state(uid=Depends(user)):
    return jobs.get(uid, {"status": "none"})


def keyboard():
    return Kb(inline_keyboard=[[Btn(text="🌐 Открыть редактор", web_app=WebAppInfo(url=URL))]]) if URL else None

async def start(message):
    bot.db.add_user(message.from_user.id)
    await message.answer(bot.GREETING, reply_markup=keyboard())

bot.router.message.register(start, CommandStart())
bot.router.message.handlers.insert(0, bot.router.message.handlers.pop())  # раньше старого /start

async def main():
    if URL:
        b = Bot(config.BOT_TOKEN)
        try:
            await b.set_chat_menu_button(menu_button=MenuButtonWebApp(text="🌐 Редактор", web_app=WebAppInfo(url=URL)))
        except Exception as e:
            print("Не удалось установить кнопку меню:", e)
        finally:
            await b.session.close()
    else:
        print("Нет адреса: задайте переменную WEBAPP_URL")
    server = uvicorn.Server(uvicorn.Config(api, host="0.0.0.0", port=int(os.getenv("PORT") or 3000)))
    await asyncio.gather(server.serve(), bot.main())

if __name__ == "__main__":
    asyncio.run(main())
