# Очередь загрузок и торрент-движок (aria2 RPC).
#
# Поток «Заказать» для авторизованного пользователя:
#   1. POST /api/orders?title_id=… — берём лучшую magnet-ссылку из трекерного
#      поиска (search_all_trackers), создаём заказ в БД (status='queued').
#   2. Постоянный aria2-демон (JSON-RPC, порт 6801) запускается при старте api.
#      Воркер идёт по очереди, шлёт addUri и опрашивает tellStatus — честный
#      прогресс (сид-размер, скорость, число пиров).
#   3. По завершении генерируется превью-кадр (ffmpeg), заказ -> 'ready',
#      файл отдаётся через GET /api/stream/{id} (Range-поддержка для HTML5).
#
# Скачанные файлы живут в /srv/streams/<order_id>/ (volume streams).
# aria2 демон слушает ТОЛЬКО внутри контейнера (127.0.0.1), наружу не торчит.

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import urllib.request

STREAMS_DIR = Path(os.environ.get("NNIR_STREAMS", "/srv/streams"))
RPC_URL = os.environ.get("NNIR_ARIA2_RPC", "http://127.0.0.1:6801/jsonrpc")

QUEUED = "queued"
DOWNLOADING = "downloading"
READY = "ready"
ERROR = "error"
# Колбэки после перехода заказа в READY (app.py вешает сборку веб-копии видео).
ON_READY: list = []
# Тяжёлая раздача (>50 ГБ): ждёт одобрения админа, воркер её НЕ трогает.
PENDING = "pending_approval"
# Порог «тяжёлый торрент» — большие копии (сериалы целиком, ремастеринг).
HEAVY_SIZE_BYTES = 50 * 1024**3   # 50 ГБ
# Мёртвая раздача: сколько секунд сидим без роста данных, прежде чем отменить.
STALL_LIMIT_S = 90

ORDER_SCHEMA = """
CREATE TABLE IF NOT EXISTS downloads (
    id         TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL,
    title_id   TEXT NOT NULL,
    episode    INTEGER NOT NULL DEFAULT 1,   -- серия (для сериалов)
    source     TEXT NOT NULL DEFAULT '',     -- трекер
    magnet     TEXT NOT NULL DEFAULT '',     -- magnet-ссылка
    title      TEXT NOT NULL DEFAULT '',     -- человекочитаемое имя раздачи
    status     TEXT NOT NULL DEFAULT 'queued',
    progress   REAL NOT NULL DEFAULT 0,      -- 0..1
    file_path  TEXT NOT NULL DEFAULT '',
    file_size  INTEGER NOT NULL DEFAULT 0,
    preview    TEXT NOT NULL DEFAULT '',     -- относительный путь к превью-кадру
    error      TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    alternatives_json TEXT NOT NULL DEFAULT '[]',   -- аналоги (другие magnet)
    torrent_size INTEGER NOT NULL DEFAULT 0,        -- заявленный размер раздачи
    files_json   TEXT NOT NULL DEFAULT '[]'         -- видеофайлы торрента (серии)
);

-- Кеш «заглянуть в торрент»: magnet -> список файлов (deadline 24ч).
CREATE TABLE IF NOT EXISTS torrent_peek_cache (
    magnet      TEXT PRIMARY KEY,
    peek_json   TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def db_path_of(db: sqlite3.Connection) -> Path:
    """Путь БД из соединения (для отдельного короткого коннекта в create_order)."""
    p = str(db.execute("PRAGMA database_list").fetchone()[2])
    return Path(p)


def open_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # busy_timeout: воркер и HTTP-поиск пишут одновременно — ждём блокировку.
    # (WAL переключается один раз в app.init_db, не на каждом соединении.)
    conn.execute("PRAGMA busy_timeout = 15000")
    conn.executescript(ORDER_SCHEMA)
    return conn


# --------------------------------------------------------------------------- #
#  aria2 JSON-RPC (синхронная оболочка — вызывается через asyncio.to_thread)
# --------------------------------------------------------------------------- #

def _rpc(method: str, params: list[Any]) -> dict:
    # aria2-демон защищён secret'ом (--rpc-secret=nnir): токен идёт первым параметром.
    params = ["token:nnir"] + params
    payload = json.dumps({"jsonrpc": "2.0", "id": "x", "method": method, "params": params}).encode()
    req = urllib.request.Request(RPC_URL, data=payload, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read().decode("utf-8"))
    return data.get("result", {})


def rpc_add_magnet(magnet: str, dir_path: str, gid_extra: str) -> str:
    opts = {
        "dir": dir_path,
        "seed-time": "0",                 # не раздаём после скачивания
        "max-connection-per-server": "16",
        "split": "16",
        "file-allocation": "none",
        # Трекеры из magnet у rutor-раздач часто мёртвые/локальные — добавляем
        # живые публичные, чтобы метаданные и куски реально находились.
        "bt-tracker": ",".join([
            "udp://tracker.opentrackr.org:1337/announce",
            "udp://open.stealth.si:80/announce",
            "udp://tracker.torrent.eu.org:451/announce",
            "udp://tracker.openbittorrent.com:6969/announce",
            "udp://open.dstud.io:6969/announce",
            "udp://tracker.dler.org:6969/announce",
            "https://tracker.moeblog.cn:443/announce",
        ]),
    }
    result = _rpc("aria2.addUri", [[magnet], opts])
    return result  # gid


def rpc_tell_status(gid: str) -> dict:
    return _rpc("aria2.tellStatus", [gid])


def rpc_tell_active_gids() -> list:
    """gid активных загрузок: tellActive возвращает список объектов с полем gid."""
    res = _rpc("aria2.tellActive", [])
    if not isinstance(res, list):
        return []
    return [g.get("gid") for g in res if isinstance(g, dict) and g.get("gid")]


def rpc_remove(gid: str) -> None:
    try:
        _rpc("aria2.remove", [gid])
    except Exception:
        pass


# --------------------------------------------------------------------------- #
#  Воркер: по-одному из очереди
# --------------------------------------------------------------------------- #

class DownloadWorker:
    def __init__(self, db_path: Path, loop: asyncio.AbstractEventLoop):
        self.db_path = db_path
        self.loop = loop
        self._running = False

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self.loop.create_task(self._run())

    def _set(self, order_id: str, status: str, **fields) -> None:
        conn = open_db(self.db_path)
        try:
            sets = ["status = ?", "updated_at = ?"]
            vals: list = [status, _now_iso()]
            for k, v in fields.items():
                sets.append(f"{k} = ?")
                vals.append(v)
            vals.append(order_id)
            conn.execute(f"UPDATE downloads SET {', '.join(sets)} WHERE id = ?", vals)
            conn.commit()
        finally:
            conn.close()

    def _next_queued(self):
        conn = open_db(self.db_path)
        try:
            return conn.execute(
                "SELECT * FROM downloads WHERE status = ? ORDER BY created_at LIMIT 1", (QUEUED,)
            ).fetchone()
        finally:
            conn.close()

    async def _run(self) -> None:
        # Восстановление после рестарта: загрузки в статусе downloading не имеют
        # живого gid в aria2 (демон умер вместе с контейнером) — возвращаем их
        # в очередь, чтобы воркер перезапустил скачивание. Не-queued не трогаем.
        self._requeue_stale()
        while True:
            try:
                order = self._next_queued()
                if order is None:
                    await asyncio.sleep(2)
                    continue
                await self._process(dict(order))
            except asyncio.CancelledError:
                return
            except Exception:
                await asyncio.sleep(2)

    def _requeue_stale(self) -> None:
        """downloading-заказы без живого aria2-процесса → снова в очередь.
        Воркер и aria2-демон живут в одном контейнере: если воркер стартует,
        aria2 только что поднялся заново и не помнит gid — все downloading сироты."""
        conn = open_db(self.db_path)
        try:
            rows = conn.execute(
                "SELECT id FROM downloads WHERE status = ?", (DOWNLOADING,)
            ).fetchall()
            now = _now_iso()
            for r in rows:
                conn.execute(
                    "UPDATE downloads SET status = ?, progress = 0, updated_at = ? WHERE id = ?",
                    (QUEUED, now, r["id"]),
                )
            conn.commit()
            if rows:
                print(f"[torrent] в очередь возвращено застрявших загрузок: {len(rows)}")
        except Exception:
            pass
        finally:
            conn.close()

    async def _process(self, order: dict) -> None:
        oid = order["id"]
        self._set(oid, DOWNLOADING, progress=0.0)
        magnet = order.get("magnet") or ""
        if not magnet:
            self._set(oid, ERROR, error="нет magnet-ссылки")
            return

        work = STREAMS_DIR / oid
        work.mkdir(parents=True, exist_ok=True)
        try:
            gid = await asyncio.to_thread(rpc_add_magnet, magnet, str(work), oid)
        except Exception as e:
            self._set(oid, ERROR, error=f"aria2 недоступен: {e}")
            return

        # Мониторим, пока активен. Мёртвая раздача (0 сидов) висит вечно на
        # метаданных: если прогресс не растёт STALL_LIMIT секунд — отменяем.
        last_prog = -1.0
        stall_since = None
        final_status = None
        while True:
            try:
                st = await asyncio.to_thread(rpc_tell_status, gid)
            except Exception:
                st = {}
            status = st.get("status")
            if status in {"complete", "removed"}:
                # aria2 завершает МЕТАДАННЫ magnet'а отдельным «complete» (100KB),
                # пока данные ещё качаются другим gid. Требуем: ни одного .aria2
                # хвоста в каталоге — иначе это финал метаданных, а не файла.
                tails = list(work.rglob("*.aria2"))
                if not tails:
                    final_status = status
                    print(f"[torrent] {oid}: финал -> {status}, хвосты отсутствуют")
                    break
                # переключаемся на активную загрузку этого каталога (файл данных)
                print(f"[torrent] {oid}: complete метаданных, хвост {len(tails)} — ищем активный gid")
                live = rpc_tell_active_gids()
                nxt = None
                for lg in live:
                    st2 = rpc_tell_status(lg)
                    if st2.get("dir", "").endswith(oid):
                        nxt = lg
                        break
                if nxt and nxt != gid:
                    gid = nxt
                    continue
            if status == "error":
                # aria2 ругается и на временные сбои (трекер/пиры) — файл при этом
                # может быть недокачан. Считаем финалом только если контрольный
                # файл .aria2 уже исчез (качали до конца) — иначе ждём ещё.
                if not list(work.rglob("*.aria2")):
                    final_status = "error"
                    print(f"[torrent] {oid}: aria2 error, .aria2 нет -> error: {st.get('errorMessage','')[:60]}")
                    break
            total = int(st.get("totalLength") or 0)
            done = int(st.get("completedLength") or 0)
            prog = (done / total) if total else 0.0
            if prog != last_prog:
                last_prog = prog
                stall_since = None
                print(f"[torrent] {oid}: {status} {done}/{total} ({prog*100:.0f}%)")
                self._set(oid, DOWNLOADING, progress=prog)
            else:
                if stall_since is None:
                    stall_since = time.monotonic()
                if time.monotonic() - stall_since > STALL_LIMIT_S:
                    rpc_remove(gid)
                    self._set(oid, ERROR,
                              error="Раздача без сидов или недоступна — данных нет. "
                                    "Выберите другую раздачу или подождите и повторите.",
                              progress=0.0)
                    return
            await asyncio.sleep(2)

        if final_status != "complete":
            # aria2 сам пометил ошибку (не временную) — файл недокачан/отсутствует.
            err = (st.get("errorMessage") or "aria2 пометил загрузку ошибкой")[:180]
            rpc_remove(gid)
            self._set(oid, ERROR, error=f"aria2: {err}", progress=0.0)
            return

        files = sorted(p for p in work.glob("**/*") if p.is_file())
        target = self._pick_media_file(files)
        if target is None:
            self._set(oid, ERROR, error="медиа-файл не найден", progress=0.0)
            return

        # Браузеры на Chromium (Chrome/Edge/Яндекс) НЕ играют mkv-контейнер —
        # переупаковываем в mp4 (быстрый remux -c copy, без перекодирования:
        # h264+aac из mkv ложатся в mp4 без потери качества).
        if target.suffix.lower() == ".mkv":
            mp4 = target.with_suffix(".mp4")
            tmp = mp4.with_suffix(".mp4.tmp")
            r = os.system(
                f'ffmpeg -y -v error -i "{target}" -c copy -movflags +faststart -f mp4 "{tmp}"'
            )
            if r == 0 and tmp.exists() and tmp.stat().st_size > 1024 * 1024:
                target.unlink(missing_ok=True)
                target = tmp.rename(mp4)
                print(f"[torrent] {oid}: mkv -> mp4 (remux) {target.stat().st_size} байт")
            else:
                tmp.unlink(missing_ok=True)

        # Видеофайлы торрента = серии/части. Структура произвольна: сериал может
        # лежать в подпапках (MushokuTensei/*), в любом порядке имён — определяем
        # номера серий по имени/пути и сортируем. files_json хранит серии.
        vids = sorted(
            (p for p in work.rglob("*") if p.is_file() and p.suffix.lower() in
             {".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".mpg", ".ts", ".flv"}),
            key=lambda p: p.stat().st_size, reverse=True,
        )
        episodes = detect_episodes(vids)
        # Многосерийный торрент (сериал): плеер отдаёт первую серию как target;
        # остальные — в files (выбор серии). Одиночный фильм — как есть.
        if episodes:
            first = episodes[0]
            target = Path(first["path"])
        files_info = [{"name": d["name"], "size": d["size"],
                       "rel": Path(d["path"]).relative_to(STREAMS_DIR).as_posix(),
                       "season": d["season"], "episode": d["episode"], "label": d["label"]}
                      for d in episodes]

        preview, fsize = await asyncio.to_thread(self._make_preview, target)
        rel = preview.relative_to(STREAMS_DIR).as_posix() if preview else ""
        self._set(oid, READY, progress=1.0, file_path=str(target), file_size=fsize,
                  preview=rel, files_json=json.dumps(files_info, ensure_ascii=False))
        # Заказ готов — уведомляем подписчиков (например, app.py собирает
        # браузерную копию: AC-3/DTS браузеры не декодируют).
        for callback in ON_READY:
            try:
                callback(oid)
            except Exception:
                pass

    def _pick_media_file(self, files: list[Path]) -> Path | None:
        # Только видео — цель стрим на сайт. Не-видео (pdf/zip) не подходит:
        # заказ без видео-файла считается сбоем, а не «готовым PDF».
        vids = [f for f in files if f.suffix.lower() in
                {".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".mpg", ".ts", ".flv"}]
        if not vids:
            return None
        return max(vids, key=lambda f: f.stat().st_size)

    def _make_preview(self, media: Path) -> tuple[Path, int]:
        size = media.stat().st_size
        out = media.parent / "preview.jpg"
        probe = os.popen(
            f'ffprobe -v error -show_entries format=duration -of default=noprint_wrappers=1:nokey=1 '
            f'"{media}"'
        ).read().strip()
        try:
            dur = float(probe)
        except ValueError:
            dur = 60.0
        ts = min(max(dur * 0.25, 1.0), dur - 1.0)
        os.system(
            f'ffmpeg -y -v error -ss {ts:.2f} -i "{media}" -frames:v 1 -vf scale=960:-2 '
            f'"{out}" >/dev/null 2>&1'
        )
        return out if out.exists() else media, size


# --------------------------------------------------------------------------- #
#  «Заглянуть в торрент»: список файлов ДО скачивания
# --------------------------------------------------------------------------- #
# Пользователь хочет увидеть содержимое торрента, прежде чем качать «на веру».
# aria2 умеет скачивать ТОЛЬКО метаданные магнита (bt-metadata-only) — это
# десятки-сотни КБ, а не гигабайты данных. aria2 сохраняет настоящий .torrent
# (bt-save-metadata) → парсим его запросто (минимальный bencode-декодер) и
# возвращаем список файлов с размерами. Ничего не качаем, сразу убираем gid.

def bdecode(data: bytes, i: int = 0):
    """Минимальный декодер bencode (только для разбора .torrent)."""
    c = data[i:i + 1]
    if c == b"i":
        j = data.index(b"e", i)
        return int(data[i + 1:j]), j + 1
    if c == b"l":
        out, i = [], i + 1
        while data[i:i + 1] != b"e":
            v, i = bdecode(data, i)
            out.append(v)
        return out, i + 1
    if c == b"d":
        out, i = {}, i + 1
        while data[i:i + 1] != b"e":
            k, i = bdecode(data, i)
            v, i = bdecode(data, i)
            out[k.decode("utf-8", "ignore")] = v
        return out, i + 1
    if c.isdigit():
        j = data.index(b":", i)
        n = int(data[i:j])
        return data[j + 1:j + 1 + n], j + 1 + n
    raise ValueError(f"bad bencode at {i}")


def _decode_name(v) -> str:
    return v.decode("utf-8", "ignore") if isinstance(v, bytes) else str(v)


def _parse_torrent_files(bin_data: bytes) -> tuple[str, list[dict], int]:
    """Разобрать .torrent → (имя раздачи, файлы[{path,size}], суммарный размер)."""
    try:
        parsed, _ = bdecode(bin_data)
    except Exception:
        raise ValueError("не удалось прочитать .torrent")
    info = parsed.get("info") or {}
    main = _decode_name(info.get("name", ""))
    files: list[dict] = []
    if isinstance(info.get("files"), list):  # многофайловый торрент
        for f in info["files"]:
            parts = [_decode_name(p) for p in (f.get("path") or [])]
            path = "/".join(p for p in parts if p)
            files.append({"path": path or main, "size": int(f.get("length") or 0)})
    else:  # одиночный файл
        files.append({"path": _decode_name(info.get("name", "")), "size": int(info.get("length") or 0)})
    total = sum(f["size"] for f in files)
    return main, files, total


def _add_public_trackers(opts: dict) -> dict:
    """Живые публичные трекеры: у rutor-магнитов локальные/мёртвые трекеры,
    без подмешивания метаданные могут не прийти (сиды на них не решэрят)."""
    opts = dict(opts)
    opts["bt-tracker"] = ",".join([
        "udp://tracker.opentrackr.org:1337/announce",
        "udp://open.stealth.si:80/announce",
        "udp://tracker.torrent.eu.org:451/announce",
        "udp://tracker.openbittorrent.com:6969/announce",
        "udp://open.dstud.io:6969/announce",
        "udp://tracker.dler.org:6969/announce",
    ])
    return opts


def peek_torrent_files(magnet: str, timeout: int = 40) -> dict:
    """Список файлов магнита БЕЗ скачивания данных.
    aria2: addUri с bt-metadata-only → ждём complete (метаданные) → берём
    сохранённый .torrent → парсим файлы → удаляем временное.
    Возвращает {name, files:[{path,size}], totalBytes} или бросает ValueError."""
    if not magnet or "magnet:?" not in magnet.lower():
        raise ValueError("Некорректная magnet-ссылка")
    work = STREAMS_DIR / "_peek"
    work.mkdir(parents=True, exist_ok=True)
    gid = ""
    try:
        opts = _add_public_trackers({
            "dir": str(work),
            "bt-metadata-only": "true",   # качаем только метаданные (.torrent)
            "bt-save-metadata": "true",   # сохраняем его на диск для парсинга
            "seed-time": "0",
            "file-allocation": "none",
            "max-connection-per-server": "16",
            "split": "16",
        })
        # НЕ rpc_add_magnet: он строит собственный opts без bt-metadata-only,
        # и aria2 начал бы качать ДАННЫЕ торрента целиком. Здесь — только метаданные.
        _res = _rpc("aria2.addUri", [[magnet], opts])
        gid = str(_res) if _res else ""
        deadline = time.monotonic() + timeout
        filename = ""
        while time.monotonic() < deadline:
            try:
                st = rpc_tell_status(gid)
            except Exception:
                st = {}
            if st.get("status") in ("complete", "removed"):
                # ищем свежесохранённый .torrent
                torrents = sorted(work.glob("*.torrent"), key=lambda p: p.stat().st_mtime, reverse=True)
                if torrents:
                    filename = str(torrents[0])
                    break
            if st.get("status") == "error":
                break
            time.sleep(1)
        if not filename:
            raise ValueError("Метаданные торрента не получены (нет сидов/трекеров) — попробуйте другую раздачу.")
        name, files, total = _parse_torrent_files(Path(filename).read_bytes())
        return {"name": name, "files": files, "totalBytes": total}
    finally:
        try:
            rpc_remove(gid)
        except Exception:
            pass
        # чистим временные метаданные/папки (разные побывали раздачи) —
        # peek обязан оставлять диск нетронутым, ничего не качаем.
        for p in work.iterdir():
            try:
                if p.is_dir():
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    p.unlink(missing_ok=True)
            except Exception:
                pass


# --------------------------------------------------------------------------- #
#  Определение серий: структура торрента произвольна — сериал может лежать как
#  <dir>/MushokuTensei/S01E05.mkv, так и [05] Names, EP.05, «Сезон 1/05 серия»,
#  в любой последовательности. Ищем номер серии по имени и путям (regex).
# --------------------------------------------------------------------------- #

_EP_RE = re.compile(r"""(?ix)
    # S01E05 — классический маркер серии
    (?:s(?P<s>\d{1,2}))\s*[ex]\s*\.?\s*(?P<e>\d{1,4})
    | # 1x05 / 5x10 (номер сезона x серия)
    (?P<sx>\d{1,2})\s*x\s*\.?\s*(?P<e2x>\d{1,4})
    | # 05 / 05.5 из [..] (..), «..», - .., .. название, или начало без тэга
    # (не префикс «1x»/«1e»/год-с-точкой — иначе ловим единицу из «1x05»;
    #  и не после s/S — иначе «S1 - 06» даст серию 1 вместо 06)
    (?<![0-9sS])(?:\[|\]|\(|\)|«|»| - | |_|\b|^)\s*(?P<e3>\d{1,4}(?:\.5)?)\s*(?!\d|[\d.]*\.\d|[eEixp])
    | # episode/эпизод/серия N
    (?:ep(?:isode)?|серия|эпизод|ep\.?)\s*\D{0,2}(?P<e4>\d{1,4})
""")

_SEASON_RE = re.compile(r"(?ix)(?:season|сезон)\s*[—-]?\s*(?P<s>\d{1,2})|s(?P<s2>\d{1,2})$")


def _try_int(tok: str) -> int | None:
    try:
        return int(tok)
    except ValueError:
        return None


def detect_episodes(files: list[Path]) -> list[dict]:
    """Сопоставить видеофайлам номера сезона/серии. files — любые (не одноуровневые).

    Возвращает список [{path, name, size, season, episode, label}], сортированный
    по (season, episode). Если номер не найден — episode=0 (порядок по имени/as-is).
    Правила (по приоритету): подпапка сезона → SxxExx → 'x05'/E05 → [05]/.../целое
    число из имени → номер серии из «серия/эпизод N». Это надёжно для типовых
    раздач (rutor/TPB/nyaa): [NanakoRaws] ... 998 ..., «s01e05», «- 05», «1x5»."""
    out: list[dict] = []
    for p in files:
        stem = p.stem
        rel = p.as_posix().lower()
        # Сезон из полного пути (подпапка «Season 1» / «Сезон 1» / «S1»).
        season = None
        for part in p.parts:
            m = _SEASON_RE.search(part)
            if m:
                season = _try_int(m.group("s") or m.group("s2"))
                if season:
                    break
        # Номер серии: SxxExx, x05, [number], «number», - number, epN.
        episode = None
        m = _EP_RE.search(stem) or _EP_RE.search(rel)
        if m:
            ep = m.group("e") or m.group("e2x") or m.group("e3") or m.group("e4")
            episode = _try_int(ep)
            # SxxExx / 1x05 задают и сезон из той же строки.
            if season is None:
                sx = m.group("s") or m.group("sx")
                if sx:
                    season = _try_int(sx)
            # e3 — «голое» число (без s/e/x); отбросить год 19xx/20xx.
            if m.group("e3") is not None and episode and 1900 <= episode <= 2100:
                episode = None
        if episode is None:
            # Число где-то в имени (но не год 19xx/20xx и не 1080/720/и т.п.)
            for tok in re.findall(r"\d{1,4}", stem):
                n = _try_int(tok)
                if n and not (1900 <= n <= 2100) and not (n > 200) and n > 0:
                    episode = n
                    break
        out.append({
            "path": str(p),
            "name": p.name,
            "size": p.stat().st_size,
            "season": season or 1,
            "episode": episode or 0,
            "label": (f"{('S%02dE%02d' % (season, episode))}" if season and episode
                      else (f"E{episode:02d}" if episode else p.name)),
        })
    out.sort(key=lambda d: (d["season"], d["episode"]))
    return out


def create_order(db: sqlite3.Connection, user_id, title_id, episode,
                 source, magnet, run_title, size_bytes: int = 0,
                 alternatives: list[dict] | None = None,
                 force_pending: bool = False) -> tuple[dict, bool]:
    """Создать заказ. Возвращает (order, awaiting): awaiting=True — заказ ждёт
    одобрения админа и воркер его не трогает.
      * подпись: раздача >50 ГБ (heavy) ИЛИ пользователь выбрал конкретную
        раздачу (force_pending) — всегда на одобрение;
      * иначе (автовыбор лучшей, маленький) — сразу в очередь.
    Аналоги (другие раздачи того же тайтла) сохраняются для панели админа."""
    oid = "d-" + secrets.token_hex(8)
    now = _now_iso()
    heavy = size_bytes >= HEAVY_SIZE_BYTES
    awaiting = heavy or force_pending
    status = PENDING if awaiting else QUEUED
    alts_json = json.dumps(alternatives or [], ensure_ascii=False)
    # Воркер качает и часто обновляет прогресс — INSERT может пересечься с ним
    # («database is locked»). Пишем через ОТДЕЛЬНОЕ короткое соединение (вдруг
    # HTTP-коннект держит свою транзакцию) и повторяем попытками.
    last_err: Exception | None = None
    for attempt in range(5):
        try:
            w = open_db(db_path_of(db))
            try:
                w.execute(
                    "INSERT INTO downloads (id, user_id, title_id, episode, source, magnet, title, "
                    "status, created_at, updated_at, alternatives_json, torrent_size) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (oid, user_id, title_id, episode, source, magnet, run_title, status, now, now, alts_json,
                     size_bytes or 0),
                )
                w.commit()
            finally:
                w.close()
            break
        except sqlite3.OperationalError as e:
            last_err = e
            time.sleep(0.3 * (attempt + 1))
    if last_err is not None:
        raise last_err
    return _order_dict(db.execute("SELECT * FROM downloads WHERE id = ?", (oid,)).fetchone()), awaiting


def approve_order(db: sqlite3.Connection, order_id: str, admin_id: str,
                  magnet: str = "", execute_now: bool = True) -> dict | None:
    """Админ одобрил заказ: тяжёлый (pending_approval) переходит в очередь, при
    необходимости подменяется magnet (админ мог выбрать аналог)."""
    row = db.execute("SELECT * FROM downloads WHERE id = ?", (order_id,)).fetchone()
    if not row:
        return None
    if row["status"] != PENDING:
        return None  # трогаем только ожидающие одобрения
    new_magnet = magnet or row["magnet"]
    new_status = QUEUED if execute_now else PENDING
    db.execute(
        "UPDATE downloads SET status = ?, magnet = ?, updated_at = ? WHERE id = ?",
        (new_status, new_magnet, _now_iso(), order_id),
    )
    db.commit()
    updated = db.execute("SELECT * FROM downloads WHERE id = ?", (order_id,)).fetchone()
    return _order_dict(updated)


def reject_order(db: sqlite3.Connection, order_id: str) -> dict | None:
    """Админ отклонил тяжёлый заказ — остаётся rejected (воркер не трогает)."""
    row = db.execute("SELECT * FROM downloads WHERE id = ?", (order_id,)).fetchone()
    if not row:
        return None
    db.execute("UPDATE downloads SET status = 'rejected', updated_at = ? WHERE id = ?",
               (_now_iso(), order_id))
    db.commit()
    updated = db.execute("SELECT * FROM downloads WHERE id = ?", (order_id,)).fetchone()
    return _order_dict(updated)


def all_orders(db: sqlite3.Connection) -> list[dict]:
    """Все заказы (для админ-панели), с именами пользователей."""
    rows = db.execute(
        """SELECT d.*, u.name AS user_name, u.email AS user_email
           FROM downloads d LEFT JOIN users u ON u.id = d.user_id
           ORDER BY d.created_at DESC"""
    ).fetchall()
    return [_order_dict(r) for r in rows]


def order_info(db, order_id: str) -> dict | None:
    row = db.execute("SELECT * FROM downloads WHERE id = ?", (order_id,)).fetchone()
    return _order_dict_fixed(db, row) if row else None


# --- Главы видео (как в YouTube): ffprobe -show_chapters по файлу, ленивый кеш ---
_chapters_cache: dict[tuple[str, float], tuple[float, list[dict]]] = {}

def probe_chapters(path: Path, ttl: float = 3600.0) -> list[dict]:
    """Главы из контейнера (mkv/mp4): [{title, start(с), end(с), dur(с)}].
    Диапазоны берём из ffprobe; первая глава могла не иметь метки — используем
    название файла/«Начало». Кеш по (путь, mtime) на час."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return []
    key = (str(path), mtime)
    hit = _chapters_cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "quiet", "-show_chapters", "-show_format",
             "-print_format", "json", str(path)],
            capture_output=True, text=True, timeout=25,
        )
        data = json.loads(out.stdout or "{}")
        raw = data.get("chapters") or []
    except Exception:
        return []
    if not raw:
        _chapters_cache[key] = (time.time(), [])
        return []
    # Длительность файла нужна, чтобы закрыть последнюю главу: рипперы часто
    # ставят end_time=0 у последней метки, а на таймлайне это дырка в конце.
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    chapters = []
    for i, ch in enumerate(raw):
        start = float(ch.get("start_time") or 0)
        end = float(ch.get("end_time") or 0)
        title = (ch.get("tags") or {}).get("title") or ""
        if end <= start:
            # Нет конца метки — тянем до следующей главы, иначе до конца файла.
            nxt = raw[i + 1] if i + 1 < len(raw) else None
            end = float((nxt or {}).get("start_time") or 0) if nxt else 0.0
            if end <= start:
                end = duration if duration > start else start + 1.0
        if title:
            chapters.append({
                "title": title,
                "start": round(start, 3),
                "end": round(end, 3),
                "dur": round(max(0.0, end - start), 3),
            })
    _chapters_cache[key] = (time.time(), chapters)
    return chapters


def _vtt_time(sec: float) -> str:
    """Секунды → «HH:MM:SS.mmm» (таймкод WebVTT, всегда с часами)."""
    sec = max(0.0, float(sec))
    return f"{int(sec // 3600):02d}:{int(sec % 3600 // 60):02d}:{sec % 60:06.3f}"


def _vtt_text(title: str | None) -> str:
    """Текст реплики: без переводов строк и «-->» (иначе VTT-парсер сломается)."""
    text = " ".join(str(title or "").split())
    return text.replace("-->", "→") or "Глава"


def chapters_vtt(chapters: list[dict]) -> str:
    """Главы → WebVTT для <track kind="chapters">: VidStack рисует их секциями
    прямо на таймлайне (как деления на прогресс-баре YouTube) и подписью в
    превью при наведении. Формат: WEBVTT + cue «start --> end / заголовок»."""
    lines = ["WEBVTT", ""]
    for i, ch in enumerate(chapters, 1):
        start = max(0.0, float(ch.get("start") or 0))
        end = max(start + 0.5, float(ch.get("end") or 0))  # нулевая длина → 0.5 с
        lines += [str(i), f"{_vtt_time(start)} --> {_vtt_time(end)}", _vtt_text(ch.get("title")), ""]
    return "\n".join(lines) + "\n"


def orders_for_user(db, user_id: str) -> list[dict]:
    rows = db.execute(
        "SELECT * FROM downloads WHERE user_id = ? ORDER BY created_at DESC", (user_id,)
    ).fetchall()
    return [_order_dict_fixed(db, r) for r in rows]


def _order_dict_fixed(db: sqlite3.Connection | None, row: sqlite3.Row) -> dict:
    """_order_dict + ленивая миграция битых серий (единый путь для list и info)."""
    d = _order_dict(row)
    files = d.get("files") or []
    if len(files) > 1 and len({f.get("episode") for f in files}) == 1:
        try:
            paths = [STREAMS_DIR / f["rel"] for f in files if f.get("rel")]
            if len(paths) > 1 and all(p.exists() for p in paths):
                fixed = detect_episodes(paths)
                if len({x["episode"] for x in fixed}) > 1:
                    d["files"] = [
                        {"name": x["name"], "size": x["size"],
                         "rel": Path(x["path"]).relative_to(STREAMS_DIR).as_posix(),
                         "season": x["season"], "episode": x["episode"], "label": x["label"]}
                        for x in fixed
                    ]
                    if db is not None:
                        db.execute("UPDATE downloads SET files_json=? WHERE id=?",
                                   (json.dumps(d["files"], ensure_ascii=False), d["id"]))
                        db.commit()
        except Exception:
            pass  # не смогли пересчитать — оставляем как есть
    return d


def _order_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    # snake_case из БД → camelCase (ожидает фронт): date, file, title, author, torrent.
    for k in ("created_at", "updated_at", "file_path", "file_size", "title_id",
              "user_name", "user_email", "torrent_size", "web_path", "media_info"):
        if k in d:
            camel = "".join(p.capitalize() if i else p
                            for i, p in enumerate(k.split("_")))
            d[camel] = d.pop(k)
    # alternatives_json — текстом в БД; фронту отдаём массив.
    try:
        d["alternatives"] = json.loads(d.get("alternatives_json") or "[]")
    except json.JSONDecodeError:
        d["alternatives"] = []
    try:
        d["files"] = json.loads(d.get("files_json") or "[]")
    except json.JSONDecodeError:
        d["files"] = []
    d.pop("alternatives_json", None)
    d.pop("files_json", None)
    return d


def delete_order(db, order_id: str, user_id: str) -> tuple[bool, str]:
    """Пользователь удаляет СВОЙ заказ.
    Разрешено только пока он НЕ одобрен (pending) или отклонён (rejected):
    одобренные (queued/downloading/ready) пользователь лишь смотрит —
    удалить их может только админ.
    Возвращает (ok, error_text)."""
    row = db.execute(
        "SELECT * FROM downloads WHERE id = ? AND user_id = ?", (order_id, user_id)
    ).fetchone()
    if not row:
        return False, "Заказ не найден."
    if row["status"] not in (PENDING, "rejected", "error"):
        return False, "Заказ уже одобрен админом — удалить может только админ."
    db.execute("DELETE FROM downloads WHERE id = ?", (order_id,))
    db.commit()
    # Свои файлы пользователь тоже удаляет (они его, иначе остаются сиротами).
    work = STREAMS_DIR / order_id
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    return True, ""


def admin_delete_order(db: sqlite3.Connection, order_id: str) -> bool:
    """Админ удаляет ЛЮБОЙ заказ вместе со скачанными файлами с диска."""
    row = db.execute("SELECT * FROM downloads WHERE id = ?", (order_id,)).fetchone()
    if not row:
        return False
    # сначала убираем из очереди aria2 (если качается) — по каталогу заказа
    if row["status"] == DOWNLOADING:
        try:
            for g in rpc_tell_active_gids():
                st = rpc_tell_status(g)
                if st.get("dir", "").endswith(order_id):
                    rpc_remove(g)
        except Exception:
            pass
    db.execute("DELETE FROM downloads WHERE id = ?", (order_id,))
    db.commit()
    # файлы с диска: каталог /srv/streams/<order_id>
    work = STREAMS_DIR / order_id
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    return True


def create_upload_order(db: sqlite3.Connection, user_id, title_id: str,
                        title: str, archive_bytes: bytes) -> str:
    """Админ загрузил свой архив (zip/torrent-папка) на тайтл: распаковываем в
    /srv/streams/<order_id>/, определяем серии, помечаем ready. Возвращает id."""
    oid = "d-" + secrets.token_hex(8)
    now = _now_iso()
    work = STREAMS_DIR / oid
    work.mkdir(parents=True, exist_ok=True)
    try:
        import io
        zf = zipfile.ZipFile(io.BytesIO(archive_bytes))
        # защита от zip-slip: имена не выходят за папку заказа
        for name in zf.namelist():
            path = work / name
            if not str(path.resolve()).startswith(str(work.resolve())):
                continue
        zf.extractall(work)
    except zipfile.BadZipFile:
        # не zip — может быть отдельным видеофайлом (rar/torrent не поддерживаем)
        shutil.rmtree(work, ignore_errors=True)
        raise ValueError("Архив не распознан (ожидался .zip)")

    # серии в распакованном дереве (рекурсивно — turrent-папки произвольной глубины)
    vids = sorted(
        (p for p in work.rglob("*") if p.is_file() and p.suffix.lower() in
         {".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".mpg", ".ts", ".flv"}),
        key=lambda p: p.stat().st_size, reverse=True,
    )
    if not vids:
        shutil.rmtree(work, ignore_errors=True)
        raise ValueError("В архиве нет видео-файлов (.mp4/.mkv/…)")

    episodes = detect_episodes(vids)
    first = Path(episodes[0]["path"])
    # mkv → mp4 (remux), как в воркере, для воспроизведения в Chromium
    if first.suffix.lower() == ".mkv":
        mp4 = first.with_suffix(".mp4")
        tmp = mp4.with_suffix(".mp4.tmp")
        r = os.system(f'ffmpeg -y -v error -i "{first}" -c copy -movflags +faststart -f mp4 "{tmp}"')
        if r == 0 and tmp.exists() and tmp.stat().st_size > 1024 * 1024:
            first.unlink(missing_ok=True)
            first = tmp.rename(mp4)
        else:
            tmp.unlink(missing_ok=True)
    # превью-кадр
    preview = _make_preview_for(first)

    files_info = [{"name": d["name"], "size": d["size"],
                   "rel": Path(d["path"]).relative_to(STREAMS_DIR).as_posix(),
                   "season": d["season"], "episode": d["episode"], "label": d["label"]}
                  for d in episodes]
    db.execute(
        "INSERT INTO downloads (id, user_id, title_id, episode, source, magnet, title, "
        "status, progress, file_path, file_size, preview, error, created_at, updated_at, "
        "files_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (oid, user_id, title_id, episodes[0]["episode"] or 1, "upload", "", title,
         READY, 1.0, str(first), first.stat().st_size, preview, "", now, now,
         json.dumps(files_info, ensure_ascii=False)),
    )
    db.commit()
    return oid


def episode_preview_path(media: Path) -> Path | None:
    """Лениво создать и вернуть миниатюру серии; None, если кадр недоступен."""
    try:
        if not media.is_file():
            return None
        out = media.with_name(f"{media.stem}.nnir-preview.jpg")
        if out.is_file() and out.stat().st_mtime >= media.stat().st_mtime:
            return out
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(media)],
            capture_output=True, text=True, timeout=20, check=False,
        )
        duration = float(probe.stdout.strip()) if probe.returncode == 0 else 0.0
        if duration <= 2:
            return None
        stamp = min(max(duration * 0.18, 1.0), duration - 1.0)
        result = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", f"{stamp:.2f}", "-i", str(media),
             "-frames:v", "1", "-vf", "scale=480:-2", str(out)],
            capture_output=True, timeout=40, check=False,
        )
        return out if result.returncode == 0 and out.is_file() else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _make_preview_for(media: Path) -> str:
    """Превью-кадр для файла (копия логики воркера, без класса)."""
    out = media.parent / "preview.jpg"
    probe = os.popen(
        f'ffprobe -v error -show_entries format=duration -of default=noprint_wrappers=1:nokey=1 '
        f'"{media}"'
    ).read().strip()
    try:
        dur = float(probe)
    except ValueError:
        dur = 60.0
    ts = min(max(dur * 0.25, 1.0), dur - 1.0)
    os.system(f'ffmpeg -y -v error -ss {ts:.2f} -i "{media}" -frames:v 1 -vf scale=960:-2 '
              f'"{out}" >/dev/null 2>&1')
    return out.relative_to(STREAMS_DIR).as_posix() if out.exists() else ""