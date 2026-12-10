import os
from dotenv import load_dotenv

# Загружаем переменные из файла .env
load_dotenv()

VK_TOKEN = os.getenv("VK_TOKEN")
MAPRICOT_KEY = os.getenv("MAPRICOT_KEY")
YANDEX_GEO_KEY = os.getenv("YANDEX_GEO_KEY") # Новый ключ для Яндекс Геокодера

# Проверка, что все ключи заданы
if not VK_TOKEN or not MAPRICOT_KEY or not YANDEX_GEO_KEY:
    raise ValueError(
        "Ошибка: Не заданы ключи в файле .env. "
        "Убедитесь, что VK_TOKEN, MAPRICOT_KEY и YANDEX_GEO_KEY заполнены."
    )