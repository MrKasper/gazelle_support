import os
from dotenv import load_dotenv

load_dotenv()

VK_TOKEN = os.getenv("VK_TOKEN")
MAPRICOT_KEY = os.getenv("MAPRICOT_KEY")
YANDEX_GEO_KEY = os.getenv("YANDEX_GEO_KEY")
YANDEX_OCR_KEY = os.getenv("YANDEX_OCR_KEY")
YANDEX_FOLDER_ID = os.getenv("YANDEX_FOLDER_ID")

if not all([VK_TOKEN, MAPRICOT_KEY, YANDEX_GEO_KEY, YANDEX_OCR_KEY, YANDEX_FOLDER_ID]):
    raise ValueError("Ошибка: Не все ключи заданы в файле .env.")