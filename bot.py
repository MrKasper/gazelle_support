import asyncio
import logging

import aiohttp
from vkbottle.bot import Bot, Message

import config
from services.ocr import extract_text_from_image, parse_data
from services.routing import process_route

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger(__name__)

bot = Bot(token=config.VK_TOKEN)

MAX_PHOTOS = 10          # страниц за одно сообщение
ROUTE_TIMEOUT = 120      # секунд на геокодинг + оптимизацию
MSG_LIMIT = 3500         # лимит VK ~4096, берём с запасом
LOG_RAW_OCR = True       # сырой текст Vision в лог — для разбора проблемных листов

# Шлагбаум: тяжёлая обработка по одной задаче за раз
_sem = asyncio.Semaphore(1)
_lock = asyncio.Lock()
_waiting: list[dict] = []
_active = 0


async def edit_msg(message: Message, msg_id: int | None, text: str):
    if not msg_id:
        return
    try:
        await bot.api.messages.edit(peer_id=message.peer_id, message_id=msg_id, message=text)
    except Exception as e:
        log.warning("Не удалось отредактировать сообщение: %s", e)


async def _notify_positions():
    """Обновляем позиции всем, кто ещё ждёт (вызывается фоном, без блокировки замка)."""
    async with _lock:
        snapshot = [(e["message"], e["status_id"], i + 1 + _active)
                    for i, e in enumerate(_waiting)]
    for msg, sid, pos in snapshot:
        asyncio.create_task(edit_msg(
            msg, sid, f"⏳ Вы в очереди (позиция {pos}). Начну сразу, как освобожусь."))


def _split_text(text: str, limit: int = MSG_LIMIT) -> list[str]:
    chunks, cur = [], ""
    for line in text.split("\n"):
        if cur and len(cur) + len(line) + 1 > limit:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur)
    return chunks


async def upload_photo_to_vk(peer_id: int, image_url: str) -> str | None:
    try:
        server = await asyncio.wait_for(
            bot.api.photos.get_messages_upload_server(peer_id=peer_id), timeout=15)
        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(image_url) as resp:
                if resp.status != 200:
                    # Здесь видно реальную причину: неверный ключ Static API, лимит и т.п.
                    log.error("Static API HTTP %s: %s", resp.status, (await resp.text())[:300])
                    return None
                image_data = await resp.read()

            form = aiohttp.FormData()
            form.add_field("photo", image_data, filename="map.jpg", content_type="image/jpeg")
            async with session.post(server.upload_url, data=form) as resp:
                if resp.status != 200:
                    log.error("VK upload HTTP %s", resp.status)
                    return None
                up = await resp.json()

        saved = await bot.api.photos.save_messages_photo(
            photo=up["photo"], server=up["server"], hash=up["hash"])
        return f"photo{saved[0].owner_id}_{saved[0].id}"
    except Exception as e:
        log.error("Ошибка загрузки карты в ВК: %s", e, exc_info=True)
        return None


@bot.on.message(text=["/start", "Начать", "начать", "Привет"])
async def start_handler(message: Message):
    await message.answer(
        "Привет! Отправь фото маршрутного листа (можно несколько страниц одним сообщением) — "
        "я распознаю адреса, построю маршрут и пришлю ссылки для Навигатора и карту.")


@bot.on.message(attachment="photo")
async def handle_photo(message: Message):
    global _active

    photos = [att for att in message.attachments if att.photo][:MAX_PHOTOS]
    if not photos:
        return

    status = await message.answer(f"⏳ Принял фото ({len(photos)} стр.). Проверяю очередь...")
    status_id = getattr(status, "message_id", None)
    entry = {"message": message, "status_id": status_id}

    async with _lock:
        _waiting.append(entry)
        position = len(_waiting) + _active

    if position > 1:
        await edit_msg(message, status_id,
                       f"⏳ Вы в очереди (позиция {position}). Начну сразу, как освобожусь.")

    await _sem.acquire()
    async with _lock:
        if entry in _waiting:
            _waiting.remove(entry)
        _active += 1
    asyncio.create_task(_notify_positions())

    try:
        await edit_msg(message, status_id, "🔍 Начинаю распознавание...")
        loop = asyncio.get_running_loop()
        pages = []

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            for idx, att in enumerate(photos, 1):
                await edit_msg(message, status_id,
                               f"🔍 Распознаю страницу {idx} из {len(photos)}...")
                biggest = max(att.photo.sizes, key=lambda s: (s.width or 0) * (s.height or 0))
                async with session.get(biggest.url) as resp:
                    if resp.status != 200:
                        raise RuntimeError(f"Не удалось скачать фото (HTTP {resp.status})")
                    image_bytes = await resp.read()
                # Vision — синхронный requests, в event loop его нельзя
                pages.append(await loop.run_in_executor(None, extract_text_from_image, image_bytes))

        raw_text = "\n".join(pages)
        if LOG_RAW_OCR:
            log.info("СЫРОЙ ТЕКСТ VISION:\n%s", raw_text)

        parsed_items, city = parse_data(raw_text)
        if not parsed_items:
            await edit_msg(message, status_id,
                           "❌ Не удалось найти адреса на фото. "
                           "Попробуй снять лист ровнее и крупнее, без бликов.")
            return

        await edit_msg(message, status_id,
                       f"⏳ Нашёл {len(parsed_items)} адресов. Ищу координаты и строю маршрут...")

        points, nav_text, map_url, skipped = await asyncio.wait_for(
            loop.run_in_executor(None, process_route, parsed_items), timeout=ROUTE_TIMEOUT)

        if not points:
            text = "❌ Ни один адрес не удалось распознать.\n\n"
            if skipped:
                text += "Причины пропуска:\n"
                text += "\n".join(f"- {s['address']} ({s['reason']})" for s in skipped[:10])
            await edit_msg(message, status_id, text)
            return

        lines = [f"📍 Итоговый маршрут ({len(points)} точек):", ""]
        for i, pt in enumerate(points, 1):
            title = f"{i}. {pt['address']}"
            if pt.get("precision") not in ("exact", "number"):
                title += " ⚠️ неточно"
            lines.append(title)
            sub = f"   👤 {pt['client']}"
            if pt.get("shop"):
                sub += f" · 🏪 {pt['shop']}"
            if pt.get("count", 1) > 1:
                sub += f" · 📦 {pt['count']} заявок"
            lines.append(sub)

        if nav_text:
            lines += ["", "👇 Ссылки для Навигатора:", nav_text]
        if skipped:
            lines += ["", f"⚠️ ПРОПУЩЕНЫ ТОЧКИ ({len(skipped)}) — исправьте вручную:"]
            lines += [f"- {s['address']} ({s['reason']})" for s in skipped[:15]]
            if len(skipped) > 15:
                lines.append(f"…и ещё {len(skipped) - 15}")

        report = "\n".join(lines)

        attachment = await upload_photo_to_vk(message.peer_id, map_url) if map_url else None
        chunks = _split_text(report)
        for i, chunk in enumerate(chunks):
            await message.answer(chunk, attachment=attachment if i == 0 else None)
            if i + 1 < len(chunks):
                await asyncio.sleep(0.4)

        if status_id:
            try:
                await bot.api.messages.delete(
                    peer_id=message.peer_id, message_ids=status_id, delete_for_all=True)
            except Exception:
                pass

    except asyncio.TimeoutError:
        log.error("Таймаут построения маршрута (%s c)", ROUTE_TIMEOUT)
        await edit_msg(message, status_id,
                       f"⚠️ Построение заняло больше {ROUTE_TIMEOUT} сек. Попробуй ещё раз.")
    except Exception as e:
        log.error("Ошибка обработки: %s", e, exc_info=True)
        await edit_msg(message, status_id, f"❌ Произошла ошибка: {e}")
    finally:
        async with _lock:
            _active -= 1
        _sem.release()
        asyncio.create_task(_notify_positions())


@bot.on.message()
async def fallback_handler(message: Message):
    if message.attachments:
        return
    await message.answer("Отправь фото маршрутного листа — я построю маршрут.")


if __name__ == "__main__":
    log.info("Бот ВКонтакте запущен...")
    bot.run_forever()