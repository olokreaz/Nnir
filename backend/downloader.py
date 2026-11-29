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
import secrets
import shutil
import sqlite3
import time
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
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def open_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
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

        # Видеофайлы торрента = серии/части. Для админ-панели: сколько их, имена, размер.
        vids = sorted(
            (p for p in work.rglob("*") if p.is_file() and p.suffix.lower() in
             {".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".mpg", ".ts", ".flv"}),
            key=lambda p: p.stat().st_size, reverse=True,
        )
        files_info = [{"name": p.name, "size": p.stat().st_size} for p in vids]

        preview, fsize = await asyncio.to_thread(self._make_preview, target)
        rel = preview.relative_to(STREAMS_DIR).as_posix() if preview else ""
        self._set(oid, READY, progress=1.0, file_path=str(target), file_size=fsize,
                  preview=rel, files_json=json.dumps(files_info, ensure_ascii=False))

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
#  Хелперы для эндпоинтов app.py
# --------------------------------------------------------------------------- #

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
    db.execute(
        "INSERT INTO downloads (id, user_id, title_id, episode, source, magnet, title, "
        "status, created_at, updated_at, alternatives_json, torrent_size) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (oid, user_id, title_id, episode, source, magnet, run_title, status, now, now, alts_json,
         size_bytes or 0),
    )
    db.commit()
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
    return _order_dict(row) if row else None


def orders_for_user(db, user_id: str) -> list[dict]:
    rows = db.execute(
        "SELECT * FROM downloads WHERE user_id = ? ORDER BY created_at DESC", (user_id,)
    ).fetchall()
    return [_order_dict(r) for r in rows]


def _order_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    # snake_case из БД → camelCase (ожидает фронт): date, file, title, author, torrent.
    for k in ("created_at", "updated_at", "file_path", "file_size", "title_id",
              "user_name", "user_email", "torrent_size"):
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