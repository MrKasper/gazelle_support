from __future__ import annotations

import base64
import logging
import re
from collections import Counter

import requests

import config

log = logging.getLogger(__name__)

VISION_URL = "https://ocr.api.cloud.yandex.net/ocr/v1/recognizeText"


# ---------------------------------------------------------------- OCR
def extract_text_from_image(image_bytes: bytes) -> str:
    """Yandex Vision. Возвращает текст построчно (как отдаёт API)."""
    headers = {
        "Authorization": f"Api-Key {config.YANDEX_OCR_KEY}",
        "x-folder-id": config.YANDEX_FOLDER_ID,
        "Content-Type": "application/json",
    }
    payload = {
        "mimeType": "image/jpeg",
        "languageCodes": ["ru"],
        "model": "page",
        "content": base64.b64encode(image_bytes).decode("utf-8"),
    }
    resp = requests.post(VISION_URL, headers=headers, json=payload, timeout=60)
    if resp.status_code != 200:
        log.error("Vision HTTP %s: %s", resp.status_code, resp.text[:500])
        raise RuntimeError(f"Yandex Vision вернул HTTP {resp.status_code}")

    blocks = resp.json().get("result", {}).get("textAnnotation", {}).get("blocks", [])
    lines = [
        ln["text"].strip()
        for b in blocks
        for ln in b.get("lines", [])
        if ln.get("text", "").strip()
    ]
    log.info("Vision распознал %d строк", len(lines))
    return "\n".join(lines)


# ------------------------------------------------------- нормализация
_LAT2CYR = str.maketrans("ABCEHKMOPTXYaceopxy", "АВСЕНКМОРТХУасеорху")

REGION_RE = re.compile(r'([А-ЯЁ][а-яё\-]+\s+(?:край|Республика|Респ|область|обл))\b')
DISTRICT_RE = re.compile(r'\bр-?н\s+([А-ЯЁ][а-яё\-]+)')
CITY_RE = re.compile(
    r'\b(г|гор|п|пос|пгт|рп|с|д|дер|ст|аул|х)\.?\s+'
    r'([А-ЯЁ][а-яё\-]{2,}(?:\s+[А-ЯЁ][а-яё\-]+)?)'
)

STREET_TYPES = (
    r'(?:ул|улица|б-р|бульвар|шоссе|ш|пр-т|проспект|пер|переулок|пл|площадь'
    r'|тракт|туп|наб|набережная|мкр|мк-н|микрорайон|кв-л|квартал|аллея|проезд|пр-д|линия)'
)
HOUSE_MARK = r'(?:д|зд|дом|влд|влад|стр|строение)'
HOUSE_NUM = r'(\d+\s*(?:[/\\]\s*\d+)?\s*[А-Яа-яЁё]?)'

STREET_HOUSE_RE = re.compile(
    r'\b(' + STREET_TYPES + r')\.?\s+'
    r'([^,]{2,60}?)\s*,?\s*' + HOUSE_MARK + r'[.,]?\s*' + HOUSE_NUM
)
STREET_NUM_RE = re.compile(
    r'\b(' + STREET_TYPES + r')\.?\s+'
    r'([А-ЯЁ][^,]{2,60}?)\s*,\s*' + HOUSE_NUM + r'\b'
)
STREET_ONLY_RE = re.compile(r'\b(' + STREET_TYPES + r')\.?\s+([А-ЯЁ][^,]{2,60})')

ORG = r'(?:ООО|ОАО|ЗАО|ПАО|АО|ИП)'
CLIENT_POST = re.compile(r'([А-ЯЁ][А-Яа-яЁёA-Za-z0-9\-\.&" ]{1,50}?\s+' + ORG + r')\s*$')
CLIENT_PRE = re.compile(r'\b' + ORG + r'\s+"?([^",]{2,50})"?')

INDEX_RE = re.compile(r'\b\d{6}\s*,')
TIME_RE = re.compile(r'\d{1,2}[:.]\d{2}\s*[-–—]')


def _normalize(text: str) -> str:
    t = text.replace('\u00a0', ' ')
    t = re.sub(r'\s*\n\s*', ' ', t)          # ← ГЛАВНОЕ: склейка переносов внутри ячеек
    t = t.translate(_LAT2CYR)
    t = re.sub(r'\b[0ОO]{2}[ОO]\b', 'ООО', t)
    t = t.replace('«', '"').replace('»', '"').replace('“', '"').replace('”', '"')
    t = re.sub(r'\s+', ' ', t)
    t = re.sub(r'\b(ул|зд|д|ш|б|пер|пл|помещ|офис|стр)\s*\.\s*', r'\1. ', t)
    return t.strip()


def _clean(s: str) -> str:
    return re.sub(r'\s+', ' ', s).strip(' ,.')


def _norm_region(s: str) -> str:
    s = _clean(s)
    s = re.sub(r'\bРесп\b\.?', 'Республика', s)
    s = re.sub(r'\bобл\b\.?', 'область', s)
    return s


def _extract_client(prev: str) -> str:
    tail = _clean(prev[-70:])
    m = CLIENT_POST.search(tail)
    if m:
        return re.sub(r'^\d+\s*', '', _clean(m.group(1)))
    m = CLIENT_PRE.search(tail)
    if m:
        return _clean(m.group(0))
    return "Не указан"


def _extract_shop(seg: str) -> str:
    num = re.search(r'№\s*(\d+)', seg)
    quoted = re.search(r'"([^"]{2,40})"', seg)
    if quoted:
        name = _clean(quoted.group(1))
        return f'{name} №{num.group(1)}' if num else name
    dashed = re.search(r'(\d{4,6})-([А-ЯЁ][а-яё]+)', seg)
    if dashed:
        return f'{dashed.group(2)} №{dashed.group(1)}'
    rc = re.search(r'(РЦ\s+[А-ЯЁ][а-яё]+)', seg)
    if rc:
        return _clean(rc.group(1))
    return ""


def _make_row(region, district, city, street_type, street, house, client, shop):
    parts = []
    if region:
        parts.append(_norm_region(region))
    if district:
        parts.append(f'{_clean(district)} р-н')
    if city:
        parts.append(_clean(city))
    street_full = f'{street_type}. {_clean(street)}' if street_type else _clean(street)
    parts.append(street_full)
    if house:
        parts.append(re.sub(r'\s+', '', house))
    return {
        "address": ", ".join(parts),
        "client": client or "Не указан",
        "shop": shop,
        "city": _clean(city) if city else "",
        "street": _clean(street).lower().replace('ё', 'е'),
        "house": re.sub(r'\s+', '', house).lower() if house else "",
    }


def _parse_segment(seg: str, prev: str) -> dict | None:
    # отрезаем "Режим работы" и всё, что за ним
    m_time = TIME_RE.search(seg)
    addr = seg[:m_time.start()] if m_time else seg[:300]
    # не даём затечь в грузополучателя следующей строки
    m_org = re.search(r'\b' + ORG + r'\b', addr[15:])
    if m_org:
        addr = addr[:15 + m_org.start()]

    region_m = REGION_RE.search(addr)
    district_m = DISTRICT_RE.search(addr)
    city_m = CITY_RE.search(addr)
    city = f'{city_m.group(1)}. {city_m.group(2)}' if city_m else ""

    client = _extract_client(prev)
    shop = _extract_shop(addr)

    m = STREET_HOUSE_RE.search(addr) or STREET_NUM_RE.search(addr)
    if m:
        return _make_row(
            region_m.group(1) if region_m else "",
            district_m.group(1) if district_m else "",
            city, m.group(1), m.group(2), m.group(3), client, shop,
        )

    m = STREET_ONLY_RE.search(addr)
    if m:
        return _make_row(
            region_m.group(1) if region_m else "",
            district_m.group(1) if district_m else "",
            city, m.group(1), m.group(2), "", client, shop,
        )
    return None


# ------------------------------------------------------------- парсер
def parse_data(text: str, default_city: str = "") -> tuple[list[dict], str]:
    t = _normalize(text)
    rows: list[dict] = []
    anchors = list(INDEX_RE.finditer(t))

    if anchors:
        for i, m in enumerate(anchors):
            start = m.start()
            end = anchors[i + 1].start() if i + 1 < len(anchors) else len(t)
            prev_start = anchors[i - 1].start() if i else 0
            row = _parse_segment(t[start:end], t[prev_start:start])
            if row:
                rows.append(row)
        log.info("Парсер: якорей-индексов %d, строк разобрано %d", len(anchors), len(rows))
    else:
        # лист без почтовых индексов — идём от улиц назад к городу
        for m in STREET_HOUSE_RE.finditer(t):
            left = t[max(0, m.start() - 180):m.start()]
            regions = list(REGION_RE.finditer(left))
            districts = list(DISTRICT_RE.finditer(left))
            cities = list(CITY_RE.finditer(left))
            city = f'{cities[-1].group(1)}. {cities[-1].group(2)}' if cities else default_city
            rows.append(_make_row(
                regions[-1].group(1) if regions else "",
                districts[-1].group(1) if districts else "",
                city, m.group(1), m.group(2), m.group(3),
                _extract_client(left), _extract_shop(t[m.end():m.end() + 80]),
            ))
        log.info("Парсер: без индексов, найдено %d", len(rows))

    # склейка дублей по (город, улица, дом)
    unique: dict[tuple, dict] = {}
    for r in rows:
        key = (r["city"].lower().replace('ё', 'е'), r["street"], r["house"])
        if key not in unique:
            unique[key] = {
                "address": r["address"], "clients": set(), "shops": set(),
                "count": 0, "city": r["city"],
            }
        u = unique[key]
        if r["client"] and r["client"] != "Не указан":
            u["clients"].add(r["client"])
        if r["shop"]:
            u["shops"].add(r["shop"])
        u["count"] += 1

    result = []
    for u in unique.values():
        result.append({
            "address": u["address"],
            "client": ", ".join(sorted(u["clients"])) or "Не указан",
            "shop": " / ".join(sorted(u["shops"])),
            "count": u["count"],
        })

    main_city = Counter(r["city"] for r in rows if r["city"]).most_common(1)
    return result, (main_city[0][0] if main_city else default_city)