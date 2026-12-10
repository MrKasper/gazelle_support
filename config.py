import os
from dotenv import load_dotenv

load_dotenv()

VK_TOKEN = os.getenv("VK_TOKEN")
MAPRICOT_KEY = os.getenv("MAPRICOT_KEY")
YANDEX_GEO_KEY = os.getenv("YANDEX_GEO_KEY")
YANDEX_FOLDER_ID = os.getenv("YANDEX_FOLDER_ID")

if not VK_TOKEN or not MAPRICOT_KEY or not YANDEX_GEO_KEY or not YANDEX_FOLDER_ID:
    raise ValueError("Ошибка: Не заданы ключи в файле .env.")