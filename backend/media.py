"""Приведение видеофайла к тому, что реально играет в браузере.

Зачем: торренты кладут звук в AC-3/DTS/TrueHD, а браузеры (Firefox, Safari,
часть Chrome без Dolby) такие дорожки не декодируют — плеер показывает
«не удалось воспроизвести», хотя файл целый и качается. Видео при этом обычно
H.264 и годится как есть.

Решение: рядом с оригиналом делаем «веб-копию» `<имя>.web.mp4`, где видео
копируется без перекодирования (`-c:v copy`), а звук перекодируется в AAC 2.0
(`-c:a aac -ac 2`). Это быстро (минуты на фильм, а не часы) и не теряет
качество картинки; `/api/stream` отдаёт веб-копию, если она есть.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

# Что браузеры декодируют без вопросов (в mp4/webm).
AUDIO_OK = {"aac", "mp3", "opus", "vorbis"}
VIDEO_OK = {"h264", "vp8", "vp9", "av1"}


def probe(path: Path) -> dict | None:
    """Кодеки и длительность файла через ffprobe (None — файл не читается)."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_streams", "-show_format", str(path)],
            capture_output=True, text=True, timeout=90,
        )
        data = json.loads(out.stdout or "{}")
    except Exception:
        return None

    info = {"video": "", "audio": "", "channels": 0, "duration": 0.0,
            "format": (data.get("format") or {}).get("format_name", "")}
    for stream in data.get("streams") or []:
        kind = stream.get("codec_type")
        if kind == "video" and not info["video"]:
            info["video"] = stream.get("codec_name") or ""
        elif kind == "audio" and not info["audio"]:
            info["audio"] = stream.get("codec_name") or ""
            info["channels"] = stream.get("channels") or 0
    try:
        info["duration"] = float((data.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        info["duration"] = 0.0
    return info if (info["video"] or info["audio"]) else None


def needs_web_copy(info: dict | None) -> bool:
    """Нужна ли браузерная копия: звук/видео не из «всегда играющих»."""
    if not info:
        return False
    return info.get("audio") not in AUDIO_OK or info.get("video") not in VIDEO_OK


def web_path_for(src: Path) -> Path:
    """Куда кладём копию: рядом с оригиналом, суффикс .web.mp4."""
    return src.with_name(f"{src.stem}.web.mp4")


def make_web_copy(src: Path, log=print) -> Path | None:
    """Собрать `<имя>.web.mp4` (видео copy, звук AAC). None — не получилось."""
    info = probe(src)
    if info is None:
        return None
    if not needs_web_copy(info):
        return None
    dst = web_path_for(src)

    if dst.exists() and dst.stat().st_size > 1024 * 1024:
        return dst  # уже собран раньше

    tmp = dst.with_name(dst.stem + ".tmp.mp4")
    video_args = ["-c:v", "copy"] if info["video"] in VIDEO_OK else [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
    ]
    cmd = [
        "ffmpeg", "-y", "-v", "error", "-i", str(src),
        "-map", "0:v:0", "-map", "0:a:0?",   # первый видео- и первый аудиопоток
        *video_args,
        "-c:a", "aac", "-ac", "2", "-b:a", "192k",
        "-movflags", "+faststart", "-f", "mp4", str(tmp),
    ]
    log(f"[media] {src.name}: {info['video']}/{info['audio']} → web-копия (AAC)")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    except Exception as exc:
        tmp.unlink(missing_ok=True)
        log(f"[media] {src.name}: ffmpeg упал: {type(exc).__name__}")
        return None

    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size < 1024 * 1024:
        tmp.unlink(missing_ok=True)
        log(f"[media] {src.name}: ffmpeg вернул {proc.returncode}: {(proc.stderr or '')[:200]}")
        return None

    shutil.move(str(tmp), str(dst))
    log(f"[media] {src.name}: готово, {dst.stat().st_size // (1024 * 1024)} МБ")
    return dst
