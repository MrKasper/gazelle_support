import easyocr
import numpy as np
import io
from PIL import Image
import re

reader = easyocr.Reader(['ru', 'en'], gpu=False)


def extract_text_from_image(image_bytes: bytes) -> str:
    try:
        image = Image.open(io.BytesIO(image_bytes)).convert('RGB')
        best_text = ""
        max_cyrillic = 0
        for angle in [0, 90, -90, 180]:
            rotated = image.rotate(angle, expand=True) if angle != 0 else image
            image_np = np.array(rotated)
            result = reader.readtext(image_np)
            text = "\n".join([item[1] for item in result])
            cyrillic_count = len(re.findall(r'[а-яА-Я]', text))
            if cyrillic_count > max_cyrillic:
                max_cyrillic = cyrillic_count
                best_text = text
        return best_text
    except Exception as e:
        raise RuntimeError(f"Ошибка при работе EasyOCR: {e}") from e


def parse_data(text: str, default_city: str = "Ижевск") -> tuple[list[dict], str]:
    results = []
    lines = [line.strip() for line in text.split('\n') if line.strip()]
    current_client = "Неизвестный клиент"
    current_city = default_city
    first_detected_city = default_city

    region_match = re.search(r'([А-ЯЁ][а-яё]+\s+(?:Респ|обл))', text)
    region = region_match.group(1) if region_match else ""

    known_cities = ["Ижевск", "Воткинск", "Сарапул", "Камбарка", "Шаркан", "Июльское", "Гавриловка", "Новый", "Можга",
                    "Глазов"]

    for i, line in enumerate(lines):
        if "ТКООО" in line or "ТК-" in line or "Склад" in line or "Кол-во" in line:
            continue

        found_city = None
        for city in known_cities:
            if re.search(rf'\b{city}\b', line, re.IGNORECASE):
                found_city = city
                break
        if not found_city:
            city_match = re.search(r'(?:г|с|п|д)[\.\s,]+\s*([А-ЯЁ][а-яё\-]+)', line, re.IGNORECASE)
            if city_match:
                found_city = city_match.group(1).capitalize()
        if found_city:
            current_city = found_city
            if first_detected_city == default_city:
                first_detected_city = current_city

        if re.search(r'\b(ООО|00О|0ОО|АО|ИП)\b', line, re.IGNORECASE):
            client_name = line.replace('00О', 'ООО').replace('0ОО', 'ООО').replace('"', '').replace("'", "").strip()
            if client_name in ['ООО', 'ИП', 'АО', 'ООО.'] and i + 1 < len(lines):
                next_line = lines[i + 1].replace('"', '').replace("'", "").strip()
                if not re.search(r'\d', next_line) and len(next_line) > 2:
                    client_name += f" {next_line}"
            current_client = client_name

        if re.search(r'(ул|пр-т|шоссе|переулок|д\s|д\.|д:|зд\s|зд\.|зд:)', line, re.IGNORECASE):
            if "Адрес" in line or "Режим" in line:
                continue

            clean_line = re.sub(r'([а-яА-Я])([дД][:\.])', r'\1 \2', line)
            clean_line = clean_line.replace(';', ',').replace('"', '').replace("'", "").strip()

            # Ищем улицу. Делаем наличие "д" или "зд" НЕОБЯЗАТЕЛЬНЫМ, если есть запятая и цифра.
            match = re.search(
                r'(?:ул\.?|пр-т|шоссе|переулок)\s*([А-Яа-яЁё0-9\s\-]+?)\s*(?:,|\s)*(?:(?:д|зд)[\.:\s]+)?\s*(\d+[А-Яа-яЁё]?)(?:\s*,?\s*(?:к\.?\s*(\d+)))?',
                clean_line, re.IGNORECASE)

            if match:
                street = match.group(1).strip(' ,')
                house = match.group(2).strip().replace('О', '0').replace('о', '0')
                korpus = match.group(3)

                street = street.replace('Лснина', 'Ленина').replace('Цзеточная', 'Цветочная')
                street = street.replace('У, муртская', 'Удмуртская').replace('Автозаво, ская', 'Автозаводская')
                street = re.sub(r'Удмуртская\s*Респ', '', street, flags=re.IGNORECASE)
                street = street.replace(',', '')
                street = re.sub(r'\s+', ' ', street).strip()

                full_house = house
                if korpus:
                    full_house += f"к{korpus}"

                addr = f"{current_city}, {street}, {full_house}"
                if region:
                    addr += f", {region}"

                results.append({"address": addr, "client": current_client})
            else:
                match_street = re.search(r'(?:ул\.?|пр-т)\s*([А-Яа-яЁё0-9\s\-]+)', clean_line, re.IGNORECASE)
                if match_street:
                    street = match_street.group(1).strip(' ,')
                    street = re.sub(r'\s*(?:д|зд)[\.:]?\s*$', '', street, flags=re.IGNORECASE).strip(' ,')
                    street = street.replace('Лснина', 'Ленина').replace('Цзеточная', 'Цветочная').replace(',', '')
                    street = re.sub(r'\s+', ' ', street).strip()

                    if street:
                        addr = f"{current_city}, {street}"
                        if region:
                            addr += f", {region}"
                        results.append({"address": addr, "client": current_client})

    for item in results:
        item['client'] = item['client'].rstrip(':').strip()
        if item['client'] in ["ООО", "ИП", "АО", "ООО.", ""]:
            item['client'] = "Неизвестный клиент"

    unique_results = {}
    for item in results:
        key = re.sub(r'\s+', ' ', item['address']).strip().lower()
        if key not in unique_results:
            unique_results[key] = {"address": item['address'], "clients": set(), "count": 0}
        unique_results[key]["clients"].add(item['client'])
        unique_results[key]["count"] += 1

    final_list = [{"address": k["address"], "client": ", ".join(list(k["clients"])), "count": k["count"]} for k in
                  unique_results.values()]

    return final_list, first_detected_city