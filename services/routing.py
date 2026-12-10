import requests
import re
import math
from concurrent.futures import ThreadPoolExecutor
from mapricot import Mapricot
import config

session = requests.Session()
mapricot_client = Mapricot(api_key=config.MAPRICOT_KEY)


def get_yandex_coordinates(address: str) -> tuple[float, float] | None:
    url = "https://geocode-maps.yandex.ru/1.x/"
    has_house = bool(
        re.search(r'\d', address.split(',')[-2] if len(address.split(',')) > 2 else address.split(',')[-1]))
    kind = "house" if has_house else "street"

    params = {
        "apikey": config.YANDEX_GEO_KEY,
        "geocode": address,
        "format": "json",
        "results": 1,
        "kind": kind
    }

    try:
        response = session.get(url, params=params, timeout=10)
        data = response.json()
        members = data.get("response", {}).get("GeoObjectCollection", {}).get("featureMember", [])
        if not members:
            return None

        # ПРОВЕРКА СТРАНЫ: Если Яндекс нашел адрес не в России - отбрасываем
        geo_object = members[0]["GeoObject"]
        country = geo_object["metaDataProperty"]["GeocoderMetaData"]["Address"]["country_code"]
        if country != "RU":
            print(f"⚠️ Отклонен адрес не из России: {address} -> {country}")
            return None

        pos = geo_object["Point"]["pos"]
        lon, lat = map(float, pos.split())
        return lat, lon
    except Exception:
        return None


def haversine_distance(lat1, lon1, lat2, lon2):
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c


def process_route(parsed_data: list[dict]) -> tuple[list[dict], str, str, list[dict]]:
    skipped_points = []

    valid_addresses = []
    for item in parsed_data:
        addr = item['address']
        addr_parts = [p.strip() for p in addr.split(',')]
        house_part = addr_parts[-2] if len(addr_parts) > 2 and (
                    "Респ" in addr_parts[-1] or "обл" in addr_parts[-1]) else addr_parts[-1]

        if not re.search(r'\d', house_part):
            skipped_points.append({"address": addr, "reason": "Нет номера дома"})
            continue
        valid_addresses.append(item)

    addresses = [item['address'] for item in valid_addresses]
    with ThreadPoolExecutor(max_workers=5) as executor:
        coords_list = list(executor.map(get_yandex_coordinates, addresses))

    raw_points = []
    for item, coords in zip(valid_addresses, coords_list):
        if not coords:
            skipped_points.append({"address": item['address'], "reason": "Не найдено в России"})
            continue
        lat, lon = coords
        raw_points.append({
            'lat': lat, 'lon': lon, 'address': item['address'],
            'client': item['client'], 'count': item['count'],
            'originals': [item]
        })

    if raw_points:
        # Берем первую точку как центр отсчета (она точно правильная)
        center_lat = raw_points[0]['lat']
        center_lon = raw_points[0]['lon']

        unique_points = []
        for pt in raw_points:
            dist = haversine_distance(center_lat, center_lon, pt['lat'], pt['lon'])
            if dist > 200:  # Отсекаем всё, что дальше 200 км
                skipped_points.append({"address": pt['address'], "reason": f"Ошибка (далеко от маршрута)"})
                continue

            is_duplicate = False
            for u_pt in unique_points:
                if abs(u_pt['lat'] - pt['lat']) < 0.0015 and abs(u_pt['lon'] - pt['lon']) < 0.0015:
                    u_pt['originals'].append(pt['originals'][0])
                    is_duplicate = True
                    break
            if not is_duplicate:
                unique_points.append(pt)
    else:
        unique_points = []

    if not unique_points:
        return [], "", "", skipped_points

    def safe_optimize(waypoints):
        try:
            def run_opt():
                return mapricot_client.routing.optimize(waypoints)

            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(run_opt)
                return future.result(timeout=10)
        except Exception as e:
            print(f"Mapricot упал: {e}")
            return None

    if len(unique_points) <= 20:
        optimized_data = safe_optimize([{"lat": pt['lat'], "lon": pt['lon']} for pt in unique_points])
        if optimized_data and getattr(optimized_data, 'optimized_order', []):
            new_order = optimized_data.optimized_order
            optimized_points = [unique_points[i] for i in new_order] if len(new_order) == len(
                unique_points) else unique_points
        else:
            optimized_points = unique_points
    else:
        chunks = [unique_points[i:i + 15] for i in range(0, len(unique_points), 15)]
        optimized_points = []
        for chunk in chunks:
            optimized_data = safe_optimize([{"lat": pt['lat'], "lon": pt['lon']} for pt in chunk])
            if optimized_data and getattr(optimized_data, 'optimized_order', []):
                new_order = optimized_data.optimized_order
                if len(new_order) == len(chunk):
                    optimized_points.extend([chunk[i] for i in new_order])
                    continue
            optimized_points.extend(chunk)

    nav_link = ""
    if len(optimized_points) >= 2:
        base_url = "yandexnavi://build_route_on_map"
        params = []
        for i, pt in enumerate(optimized_points):
            params.append(f"lat_via_{i}={pt['lat']}")
            params.append(f"lon_via_{i}={pt['lon']}")
        last_pt = optimized_points[-1]
        params.append(f"lat_to={last_pt['lat']}")
        params.append(f"lon_to={last_pt['lon']}")
        nav_link = f"{base_url}?{'&'.join(params)}"

    map_url = ""
    if optimized_points:
        marks = "~".join([f"{pt['lon']},{pt['lat']},pm2rdm" for pt in optimized_points[:50]])
        map_url = f"https://static-maps.yandex.ru/1.x/?apikey={config.YANDEX_GEO_KEY}&l=map&size=600,450&pt={marks}"

    return optimized_points, nav_link, map_url, skipped_points