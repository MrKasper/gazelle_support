import requests
import base64
import io
from PIL import Image
import re
import config

# Больше никаких easyocr и torch!

def extract_text_from_image(image_bytes: bytes) -> str:
    """Распознает текст через облачный Yandex Vision (быстро, не грузит сервер)."""
    url = "https://ocr.api.cloud.yandex.net/ocr/v1/recognizeText"
    
    # Кодируем картинку в base64
    encoded_image = base64.b64encode(image_bytes).decode('utf-8')
    
    headers = {
        "Authorization": f"Api-Key {config.YANDEX_GEO_KEY}",
        "x-folder-id": config.YANDEX_FOLDER_ID,
        "Content-Type": "application/json"
    }
    
    payload = {
        "mimeType": "image/jpeg",
        "languageCodes": ["ru", "en"],
        "model": "page", # Модель для документов
        "content": encoded_image
    }
    
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=15)
        response.raise_for_status()
        data = response.json()
        
        # В ответе Яндекс возвращает массив блоков текста
        text_blocks = []
        for block in data.get("result", {}).get("textAnnotation", {}).get("blocks", []):
            for line in block.get("lines", []):
                text_blocks.append(line.get("text", ""))
                
        return "\n".join(text_blocks)
    except Exception as e:
        print(f"Ошибка Yandex Vision: {e}")
        raise RuntimeError(f"Не удалось распознать текст: {e}")

def parse_data(text: str, default_city: str = "Ижевск") -> tuple[list[dict], str]:
    # --- ЭТУ ФУНКЦИЮ ОСТАВЛЯЕМ БЕЗ ИЗМЕНЕНИЙ ---
    # (Вставьте сюда вашу текущую функцию parse_data, которая у вас уже работает)
    results = []
    lines = [line.strip() for line in text.split('\n') if line.strip()]
    current_client = "Неизвестный клиент"
    current_city = default_city
    first_detected_city = default_city
    
    region_match = re.search(r'([А-ЯЁ][а-яё]+\s+(?:Респ|обл))', text)
    region = region_match.group(1) if region_match else ""
    
    known_cities = ["Ижевск", "Воткинск", "Сарапул", "Камбарка", "Шаркан", "Июльское", "Гавриловка", "Новый", "Можга", "Глазов"]
    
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
                next_line = lines[i+1].replace('"', '').replace("'", "").strip()
                if not re.search(r'\d', next_line) and len(next_line) > 2:
                    client_name += f" {next_line}"
            current_client = client_name

        if re.search(r'(ул|пр-т|шоссе|переулок|д\s|д\.|д:|зд\s|зд\.|зд:)', line, re.IGNORECASE):
            if "Адрес" in line or "Режим" in line:
                continue
                
            clean_line = re.sub(r'([а-яА-Я])([дД][:\.])', r'\1 \2', line)
            clean_line = clean_line.replace(';', ',').replace('"', '').replace("'", "").strip()
            
            match = re.search(r'(?:ул\.?|пр-т|шоссе|переулок)\s*([А-Яа-яЁё0-9\s\-]+?)\s*(?:,|\s)*(?:(?:д|зд)[\.:\s]+)?\s*(\d+[А-Яа-яЁё]?)(?:\s*,?\s*(?:к\.?\s*(\d+)))?', clean_line, re.IGNORECASE)
            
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
                
    final_list = [{"address": k["address"], "client": ", ".join(list(k["clients"])), "count": k["count"]} for k in unique_results.values()]
    
    return final_list, first_detected_city