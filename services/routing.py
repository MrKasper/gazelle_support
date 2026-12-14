"""Геокодирование, дедупликация, оптимизация маршрута и ссылки для водителя."""
from __future__ import annotations

import logging
import math
import re
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout

import requests
from mapricot import Mapricot

import config

log = logging.getLogger(__name__)

GEOCODE_URL = "https://geocode-maps.yandex.ru/1.x/"
STATIC_URL = "https://static-maps.yandex.ru/1.x/"

# Ключи Яндекса привязаны к сервису: для Static API лучше завести отдельный.
STATIC_KEY = getattr(config, "YANDEX_STATIC_KEY", None) or config.YANDEX_GEO_KEY

GEOCODE_TIMEOUT = 15
GEO_WORKERS = 5
OPTIMIZE_TIMEOUT = 12
MAX_RADIUS_KM = 200
DUP_EPS_DEG = 0.0003          # ~33 м: разные дома одной улицы НЕ склеиваются
CHUNK_SIZE = 15
MAX_POINTS_PER_LINK = 10      # ограничение Навигатора на промежуточные точки
MAX_MARKERS = 50

_local = threading.local()
mapricot_client = Mapricot(api_key=config.MAPRICOT_KEY)

_PRECISION_SCORE = {"exact": 4, "number": 3, "near": 2, "range": 1}


def _session() -> requests.Session:
    """requests.Session не потокобезопасен — держим по одному на поток."""
    s = getattr(_local, "session", None)
    if s is None:
        s = requests.Session()
        _local.session = s
    return s


# --------------------------------------------------------- геокодирование
def _geocode(address: str) -> dict | None:
    params = {
        "apikey": config.YANDEX_GEO_KEY,
        "geocode": address,
        "format": "json",
        "results": 3,          # без kind: иначе теряем дома, которых нет в базе
    }
    try:
        resp = _session().get(GEOCODE_URL, params=params, timeout=GEOCODE_TIMEOUT)
    except requests.RequestException as e:
        log.error("Геокодер: сеть упала на '%s': %s", address, e)
        return None

    if resp.status_code != 200:
        # Ключ/квота/лимит — видно сразу, а не маскируется под "адрес не найден"
        log.error("Геокодер HTTP %s на '%s': %s", resp.status_code, address, resp.text[:300])
        return None

    try:
        members = resp.json()["response"]["GeoObjectCollection"]["featureMember"]
    except (ValueError, KeyError):
        log.error("Геокодер: неожиданный ответ на '%s': %s", address, resp.text[:300])
        return None

    best, best_score = None, -1
    for m in members:
        go = m.get("GeoObject", {})
        meta = go.get("metaDataProperty", {}).get("GeocoderMetaData", {})
        if meta.get("Address", {}).get("country_code") != "RU":
            continue
        pos = go.get("Point", {}).get("pos")
        if not pos:
            continue
        score = _PRECISION_SCORE.get(meta.get("precision"), 0)
        if meta.get("kind") == "house":
            score += 1
        if score > best_score:
            lon, lat = map(float, pos.split())
            best_score = score
            best = {
                "lat": lat, "lon": lon,
                "precision": meta.get("precision", "other"),
                "found": meta.get("text") or go.get("name", ""),
            }

    if best is None:
        log.warning("Не найдено в РФ: %s", address)
    elif best_score < 4:
        log.info("Неточный адрес (%s): %s -> %s", best["precision"], address, best["found"])
    return best


def get_yandex_coordinates(address: str) -> tuple[float, float] | None:
    """Совместимая обёртка: (lat, lon) либо None."""
    res = _geocode(address)
    return (res["lat"], res["lon"]) if res else None


def haversine_distance(lat1, lon1, lat2, lon2) -> float:
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (math.sin(dlat / 2) ** 2
         + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2)
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


# --------------------------------------------------------------- утилиты
def _house_part(address: str) -> str:
    """Понимает и '..., ул. Ленина, 15', и старый '..., 15, Удмуртская Респ'."""
    parts = [p.strip() for p in address.split(",") if p.strip()]
    if not parts:
        return ""
    for part in (parts[-1], parts[-2] if len(parts) > 1 else ""):
        if not part or re.fullmatch(r"\d{6}", part):   # почтовый индекс — не дом
            continue
        if re.search(r"\d", part):
            return part
    return parts[-1]


def _addr_key(address: str) -> str:
    return re.sub(r"[^а-яa-z0-9]", "", address.lower().replace("ё", "е"))


def _apply_order(points: list[dict], data) -> list[dict]:
    order = getattr(data, "optimized_order", None) if data else None
    if not order:
        return points
    try:
        idx = [int(i) for i in order]
    except (TypeError, ValueError):
        log.warning("Mapricot: нечисловой порядок %s", order)
        return points
    n = len(points)
    if sorted(idx) == list(range(1, n + 1)):      # вдруг 1-based
        idx = [i - 1 for i in idx]
    if sorted(idx) != list(range(n)):             # защита от дублей и выхода за диапазон
        log.warning("Mapricot: некорректный порядок %s (точек %d)", idx, n)
        return points
    return [points[i] for i in idx]


def safe_optimize(waypoints: list[dict]):
    """РЕАЛЬНЫЙ таймаут: без `with`, иначе shutdown(wait=True) ждёт зависший вызов."""
    ex = ThreadPoolExecutor(max_workers=1)
    try:
        future = ex.submit(mapricot_client.routing.optimize, waypoints)
        return future.result(timeout=OPTIMIZE_TIMEOUT)
    except FuturesTimeout:
        log.error("Mapricot: таймаут %s c на %d точках", OPTIMIZE_TIMEOUT, len(waypoints))
        return None
    except Exception as e:
        log.error("Mapricot упал: %s", e)
        return None
    finally:
        ex.shutdown(wait=False)


def _build_nav_text(points: list[dict]) -> str:
    """Навигатор не переваривает 35 точек — режем на плечи с перекрытием в 1 точку."""
    if len(points) < 2:
        return ""
    legs, start = [], 0
    while start < len(points) - 1:
        chunk = points[start:start + MAX_POINTS_PER_LINK]
        if len(chunk) < 2:
            break
        legs.append((start, chunk))
        start += MAX_POINTS_PER_LINK - 1

    out = []
    for n, (offset, chunk) in enumerate(legs, 1):
        first, last = chunk[0], chunk[-1]
        params = [f"lat_from={first['lat']}", f"lon_from={first['lon']}"]
        for i, pt in enumerate(chunk[1:-1]):          # последняя НЕ дублируется в via
            params.append(f"lat_via_{i}={pt['lat']}")
            params.append(f"lon_via_{i}={pt['lon']}")
        params += [f"lat_to={last['lat']}", f"lon_to={last['lon']}"]
        link = "yandexnavi://build_route_on_map?" + "&".join(params)
        if len(legs) > 1:
            out.append(f"Часть {n} (точки {offset + 1}–{offset + len(chunk)}):\n{link}")
        else:
            out.append(link)
    return "\n\n".join(out)


def _build_map_url(points: list[dict]) -> str:
    if not points:
        return ""
    marks = "~".join(f"{pt['lon']},{pt['lat']},pm2rdm" for pt in points[:MAX_MARKERS])
    return f"{STATIC_URL}?apikey={STATIC_KEY}&l=map&size=600,450&pt={marks}"


# ------------------------------------------------------------- основной
def process_route(parsed_data: list[dict]) -> tuple[list[dict], str, str, list[dict]]:
    """Возвращает (точки, текст_ссылок, url_карты, пропущенные)."""
    skipped: list[dict] = []
    valid: list[dict] = []

    for item in parsed_data:
        addr = item.get("address", "")
        if not re.search(r"\d", _house_part(addr)):
            skipped.append({"address": addr, "reason": "Нет номера дома"})
            continue
        valid.append(item)

    if not valid:
        return [], "", "", skipped

    with ThreadPoolExecutor(max_workers=GEO_WORKERS) as ex:
        geocoded = list(ex.map(_geocode, [i["address"] for i in valid]))

    raw_points = []
    for item, geo in zip(valid, geocoded):
        if not geo:
            skipped.append({"address": item["address"], "reason": "Не найдено в России"})
            continue
        raw_points.append({
            "lat": geo["lat"], "lon": geo["lon"],
            "address": item["address"],
            "client": item.get("client", "Не указан"),
            "shop": item.get("shop", ""),
            "count": item.get("count", 1),
            "precision": geo["precision"],
            "found": geo["found"],
            "originals": [item],
            "_clients": {item.get("client", "Не указан")},
            "_shops": {item.get("shop", "")} - {""},
        })

    if not raw_points:
        return [], "", "", skipped

    # Центр — медиана, а не первая точка: одна кривая точка не вырежет весь рейс
    center_lat = sorted(p["lat"] for p in raw_points)[len(raw_points) // 2]
    center_lon = sorted(p["lon"] for p in raw_points)[len(raw_points) // 2]

    unique_points: list[dict] = []
    for pt in raw_points:
        if haversine_distance(center_lat, center_lon, pt["lat"], pt["lon"]) > MAX_RADIUS_KM:
            skipped.append({"address": pt["address"], "reason": "Далеко от маршрута (>200 км)"})
            continue

        key = _addr_key(pt["address"])
        dup = None
        for u in unique_points:
            same_addr = _addr_key(u["address"]) == key
            near = (abs(u["lat"] - pt["lat"]) < DUP_EPS_DEG
                    and abs(u["lon"] - pt["lon"]) < DUP_EPS_DEG)
            if same_addr or near:
                dup = u
                break

        if dup:
            dup["originals"].extend(pt["originals"])
            dup["count"] += pt["count"]          # заявки суммируются
            dup["_clients"] |= pt["_clients"]    # клиенты не теряются
            dup["_shops"] |= pt["_shops"]
            if pt["precision"] == "exact" and dup["precision"] != "exact":
                dup.update(lat=pt["lat"], lon=pt["lon"], precision=pt["precision"])
        else:
            unique_points.append(pt)

    if not unique_points:
        return [], "", "", skipped

    # --- оптимизация ---
    if len(unique_points) <= 20:
        optimized = _apply_order(
            unique_points,
            safe_optimize([{"lat": p["lat"], "lon": p["lon"]} for p in unique_points]),
        )
    else:
        chunks = [unique_points[i:i + CHUNK_SIZE] for i in range(0, len(unique_points), CHUNK_SIZE)]
        ordered_chunks = [chunks[0]]
        rest = chunks[1:]
        while rest:   # жадно связываем чанки, чтобы маршрут не прыгал между кусками
            tail = ordered_chunks[-1][-1]
            nxt = min(rest, key=lambda c: haversine_distance(
                tail["lat"], tail["lon"], c[0]["lat"], c[0]["lon"]))
            rest.remove(nxt)
            ordered_chunks.append(nxt)

        optimized = []
        for chunk in ordered_chunks:
            optimized.extend(_apply_order(
                chunk,
                safe_optimize([{"lat": p["lat"], "lon": p["lon"]} for p in chunk]),
            ))

    for pt in optimized:
        pt["client"] = ", ".join(sorted(pt.pop("_clients"))) or "Не указан"
        pt["shop"] = " / ".join(sorted(pt.pop("_shops")))

    log.info("Маршрут: %d точек, пропущено %d", len(optimized), len(skipped))
    return optimized, _build_nav_text(optimized), _build_map_url(optimized), skipped