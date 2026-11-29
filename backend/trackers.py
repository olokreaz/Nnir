# Поиск раздач по открытым торрент-трекерам.
#
# Адаптеры (каждый — функция `search_<имя>(query) -> list[dict]`):
#   rutor  — rutor.info/rutor.is   (русскоязычные, HTML+magnet)
#   tpb    — tpb.party/piratebay.live (зеркала The Pirate Bay, HTML+magnet)
#   nyaa   — nyaa.si              (аниме, HTML+magnet)
#   eztv   — eztvx.to API         (сериалы, JSON по IMDb id)
#
# Единый формат результата:
#   {tracker, trackerName, title, size, sizeBytes, seeds, peers, date, magnet, url}
# Недоступный трекер не роняет остальные: каждая проба в своём try/except.
#
# На этой сети DNS системного резолвера режет часть трекерных доменов (в т.ч.
# 1337x.to, TPB.org), поэтому резолв идёт через DNS-over-HTTPS (dns.google),
# а HTTP — напрямую по IP с корректным Host/SNI. Cloudflare-«Just a moment»
# (1337x, eztvx web) парсингом не обходится — такие источники отсеяны;
# eztvx используется через его JSON API (Cloudflare его пропускает).

from __future__ import annotations

import http.client
import json
import re
import socket
import ssl
import urllib.parse
from typing import Optional

import urllib.request

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 " \
             "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
TIMEOUT_S = 14
MAX_PER_TRACKER = 8

# Рабочие домены по трекерам: первый — основной, остальные — запасные.
DOMAINS = {
    "rutor": ["rutor.info", "rutor.is"],
    "tpb": ["tpb.party", "piratebay.live"],
    "nyaa": ["nyaa.si"],
    "eztv": ["eztvx.to"],
}


# --------------------------------------------------------------------------- #
#  Обход DNS-блокировки: DoH-резолвер + HTTP по IP с правильным SNI
# --------------------------------------------------------------------------- #

def _do_resolve(host: str) -> list[str]:
    """Резолв через DNS-over-HTTPS (dns.google). Пусто — системным резолвером."""
    url = "https://dns.google/resolve?name=" + urllib.parse.quote(host) + "&type=A"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "curl/8"})
        with urllib.request.urlopen(req, timeout=6) as r:
            data = json.loads(r.read().decode("utf-8"))
        return [a["data"] for a in data.get("Answer", []) if a.get("type") == 1]
    except Exception:
        return []


def _resolve(host: str) -> Optional[str]:
    """Первый IP для хоста: DoH, затем системный резолвер."""
    for ip in _do_resolve(host):
        return ip
    try:
        return socket.gethostbyname(host)
    except Exception:
        return None


class _HostConn:
    """HTTPS-коннект по фиксированному IP с Host/SNI исходного домена."""

    def __init__(self, host: str, path: str, timeout: int = TIMEOUT_S):
        self.host = host
        self.path = path
        self.timeout = timeout
        self._conn: Optional[http.client.HTTPSConnection] = None

    def __enter__(self) -> http.client.HTTPResponse:
        ip = _resolve(self.host)
        if ip is None:
            raise ConnectionError(f"DNS: {self.host} не резолвится")
        ctx = ssl.create_default_context()

        class _C(http.client.HTTPSConnection):
            def connect(self) -> None:  # type: ignore[override]
                self.sock = ctx.wrap_socket(
                    socket.create_connection((ip, 443), timeout=self.timeout),
                    server_hostname=self.host,  # SNI — реальный домен
                )

        conn = _C(self.host, timeout=self.timeout)
        conn.request("GET", self.path, headers={
            "User-Agent": USER_AGENT,
            "Accept-Encoding": "identity",
            "Accept": "text/html,application/json,*/*",
            "Referer": f"https://{self.host}/",
        })
        self._conn = conn
        return conn.getresponse()

    def __exit__(self, *exc) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass


def _http_get(host: str, path: str, timeout: int = TIMEOUT_S) -> tuple[int, bytes]:
    """GET с авто-перебором доменов-запасных. Возвращает (status, body)."""
    for candidate in DOMAINS.get(host, [host]):
        try:
            with _HostConn(candidate, path, timeout) as r:
                return r.status, r.read()
        except Exception:
            continue
    return 0, b""


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", text)).replace("\xa0", " ").replace("&nbsp;", " ").strip()


def _size_bytes(size: str) -> int:
    """'154.72 GB'/'495.0 MiB' -> байты (приблизительно)."""
    m = re.match(r"([\d.]+)\s*(KB|MB|GB|TB|KiB|MiB|GiB|TiB)", size, re.I)
    if not m:
        return 0
    v, unit = float(m.group(1)), m.group(2).upper()
    mult = {"KB": 10**3, "MB": 10**6, "GB": 10**9, "TB": 10**12,
            "KIB": 2**10, "MIB": 2**20, "GIB": 2**30, "TIB": 2**40}
    return int(v * mult.get(unit, 1))


# --------------------------------------------------------------------------- #
#  rutor.info — русскоязычный трекер
# --------------------------------------------------------------------------- #

def search_rutor(query: str) -> list[dict]:
    q = urllib.parse.quote(query)
    status, body = _http_get("rutor", f"/search/0/0/000/0/{q}")
    if status != 200:
        return []
    try:
        html = body.decode("utf-8", "ignore")
    except Exception:
        return []
    results: list[dict] = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
        if "magnet" not in tr:
            continue
        mag = re.search(r'href="(magnet:\?[^"]+)"', tr)
        tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        tds = [_clean(t).replace("\xa0", " ") for t in tds]
        if not mag or len(tds) < 4:
            continue
        # tds: [дата, название, …размер, сиды пиры] — последняя ячейка = seeds/peers,
        # предпоследняя = размер. Иногда есть лишняя колонка комментариев.
        title = tds[1] if len(tds) > 1 else ""
        size = tds[-2] if len(tds) >= 2 else ""
        seeds_peers = tds[-1] if tds else ""
        nums = re.findall(r"\d+", seeds_peers)
        results.append({
            "tracker": "rutor",
            "trackerName": "rutor.info",
            "title": title[:200],
            "size": size,
            "sizeBytes": _size_bytes(size),
            "seeds": int(nums[0]) if nums else 0,
            "peers": int(nums[1]) if len(nums) > 1 else 0,
            "date": tds[0] if tds else "",
            "magnet": mag.group(1),
            "url": f"https://rutor.info/search/0/0/000/0/{q}",
        })
        if len(results) >= MAX_PER_TRACKER:
            break
    return results


# --------------------------------------------------------------------------- #
#  The Pirate Bay — зеркала (одинаковая HTML-структура)
# --------------------------------------------------------------------------- #

def search_tpb(query: str) -> list[dict]:
    q = urllib.parse.quote(query)
    status, body = _http_get("tpb", f"/search/{q}/0/99/0")
    if status != 200:
        return []
    try:
        html = body.decode("utf-8", "ignore")
    except Exception:
        return []
    results: list[dict] = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
        if "magnet" not in tr:
            continue
        mag = re.search(r'href="(magnet:\?[^"]+)"', tr)
        tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        tds = [_clean(t) for t in tds]
        if not mag or len(tds) < 6:
            continue
        # tds: [0 категория, 1 название, 2 дата, 3 _, 4 размер, 5 сиды, 6 пиры, 7 uploader]
        title = tds[1]
        size = tds[4] if len(tds) > 4 else ""
        results.append({
            "tracker": "tpb",
            "trackerName": "The Pirate Bay",
            "title": title[:200],
            "size": size,
            "sizeBytes": _size_bytes(size),
            "seeds": int(tds[5]) if len(tds) > 5 and tds[5].isdigit() else 0,
            "peers": int(tds[6]) if len(tds) > 6 and tds[6].isdigit() else 0,
            "date": tds[2] if len(tds) > 2 else "",
            "magnet": mag.group(1),
            "url": f"https://tpb.party/search/{q}/0/99/0",
        })
        if len(results) >= MAX_PER_TRACKER:
            break
    return results


# --------------------------------------------------------------------------- #
#  nyaa.si — аниме
# --------------------------------------------------------------------------- #

def search_nyaa(query: str) -> list[dict]:
    q = urllib.parse.quote(query)
    status, body = _http_get("nyaa", f"/?f=0&c=0_0&q={q}")
    if status != 200:
        return []
    try:
        html = body.decode("utf-8", "ignore")
    except Exception:
        return []
    results: list[dict] = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
        if "magnet" not in tr:
            continue
        mag = re.search(r'href="(magnet:\?[^"]+)"', tr)
        tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        tds = [_clean(t) for t in tds]
        if not mag or len(tds) < 5:
            continue
        # tds: [0 категория, 1 название, 2 _, 3 размер, 4 дата, 5 сиды, 6 пиры, 7 загрузки]
        title = tds[1]
        size = tds[3] if len(tds) > 3 else ""
        date = tds[4] if len(tds) > 4 else ""
        results.append({
            "tracker": "nyaa",
            "trackerName": "nyaa.si",
            "title": title[:200],
            "size": size,
            "sizeBytes": _size_bytes(size),
            "seeds": int(tds[5]) if len(tds) > 5 and tds[5].isdigit() else 0,
            "peers": int(tds[6]) if len(tds) > 6 and tds[6].isdigit() else 0,
            "date": date,
            "magnet": mag.group(1),
            "url": f"https://nyaa.si/?f=0&c=0_0&q={q}",
        })
        if len(results) >= MAX_PER_TRACKER:
            break
    return results


# --------------------------------------------------------------------------- #
#  EZTV API — сериалы по IMDb id (JSON, Cloudflare пропускает API)
# --------------------------------------------------------------------------- #

def search_eztv_by_imdb(imdb_id: str) -> list[dict]:
    imdb_num = re.sub(r"\D", "", imdb_id or "")
    if not imdb_num:
        return []
    status, body = _http_get("eztv", f"/api/get-torrents?imdb_id={imdb_num}")
    if status != 200:
        return []
    try:
        data = json.loads(body.decode("utf-8", "ignore"))
    except Exception:
        return []
    results: list[dict] = []
    for t in (data.get("torrents") or [])[:MAX_PER_TRACKER]:
        results.append({
            "tracker": "eztv",
            "trackerName": "EZTV",
            "title": t.get("title", ""),
            "size": t.get("size", ""),
            "sizeBytes": int(t.get("size_bytes", 0) or 0),
            "seeds": int(t.get("seeders", 0) or 0),
            "peers": int(t.get("leechers", 0) or 0),
            "date": t.get("date_released_unix", ""),
            "magnet": t.get("magnet_url", ""),
            "url": t.get("url", ""),
        })
    return results


# --------------------------------------------------------------------------- #
#  Общий поиск по всем трекерам
# --------------------------------------------------------------------------- #

async def search_all_trackers(query: str, imdb_id: str = "", anime: bool = False) -> list[dict]:
    """Параллельный опрос всех адаптеров. Сбои трекеров не роняют остальные.
    anime=True — всегда опрашиваем nyaa (аниме-раздачи идут по латинице:
    «Mushoku Tensei», а не русскому «Реинкарнация безработного»).
    Результаты сортируются по количеству сидов, дубликаты magnet убираются."""
    import asyncio

    async def run(fn, *args):
        try:
            return await asyncio.wait_for(asyncio.to_thread(fn, *args), timeout=TIMEOUT_S + 4)
        except Exception:
            return []

    batch = [run(search_rutor, query), run(search_tpb, query)]
    has_cyr = bool(re.search(r"[\u0400-\u04ff]", query))
    if anime or has_cyr:
        # nyaa ищет по латинице; для аниме всегда, для кириллицы — на всякий случай.
        batch.append(run(search_nyaa, query))
    if imdb_id:
        batch.append(run(search_eztv_by_imdb, imdb_id))

    merged: list[dict] = []
    seen: set[str] = set()
    for chunk in await asyncio.gather(*batch, return_exceptions=True):
        if not isinstance(chunk, list):
            continue
        for item in chunk:
            mag = item.get("magnet", "")
            if not mag or mag in seen:
                continue
            seen.add(mag)
            merged.append(item)
    merged.sort(key=lambda x: x.get("seeds", 0), reverse=True)
    return merged[:24]
