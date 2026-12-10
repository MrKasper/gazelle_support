import asyncio
import aiohttp
import logging
from vkbottle.bot import Bot, Message

import config
from services.ocr import extract_text_from_image, parse_data
from services.routing import process_route

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
bot = Bot(token=config.VK_TOKEN)

# Шлагбаум: обрабатываем только 1 фото за раз
processing_semaphore = asyncio.Semaphore(1)

# Глобальный счетчик очереди
current_queue_size = 0


async def edit_msg(message: Message, msg_id: int, text: str):
    if not msg_id:
        return
    try:
        await bot.api.messages.edit(
            peer_id=message.peer_id,
            message_id=msg_id,
            message=text
        )
    except Exception as e:
        logging.warning(f"Не удалось отредактировать сообщение: {e}")


async def upload_photo_to_vk(peer_id: int, image_url: str) -> str:
    try:
        upload_server = await asyncio.wait_for(bot.api.photos.get_messages_upload_server(peer_id=peer_id), timeout=10)

        async with aiohttp.ClientSession() as session:
            async with session.get(image_url, timeout=10) as resp:
                if resp.status != 200: return None
                image_data = await resp.read()

        form = aiohttp.FormData()
        form.add_field('photo', image_data, filename='map.jpg', content_type='image/jpeg')

        async with aiohttp.ClientSession() as session:
            async with session.post(upload_server.upload_url, data=form, timeout=10) as resp:
                if resp.status != 200: return None
                upload_result = await resp.json()

        saved_photo = await bot.api.photos.save_messages_photo(
            photo=upload_result['photo'], server=upload_result['server'], hash=upload_result['hash']
        )
        return f"photo{saved_photo[0].owner_id}_{saved_photo[0].id}"
    except Exception as e:
        logging.error(f"Ошибка загрузки фото в ВК: {e}")
        return None


@bot.on.message(text="/start")
async def start_handler(message: Message):
    await message.answer(
        "Привет! Просто отправь мне фото маршрутного листа, и я сразу выдам ссылку на Навигатор и карту.")


@bot.on.message(attachment="photo")
async def handle_photo(message: Message):
    global current_queue_size

    photos = [att for att in message.attachments if att.photo]
    status_msg = await message.answer(f"⏳ Принял фото ({len(photos)} стр.). Проверяю очередь...")
    status_id = getattr(status_msg, 'message_id', None)

    # Встаем в очередь
    current_queue_size += 1
    my_position = current_queue_size

    if my_position > 1:
        await edit_msg(message, status_id,
                       f"⏳ Вы в очереди (позиция {my_position}). Пожалуйста, подождите, как только освобожусь — сразу начну обработку.")

    try:
        async with processing_semaphore:
            # Очередь подошла
            if my_position > 1:
                await edit_msg(message, status_id, "✅ Очередь подошла! Начинаю распознавание (15-20 сек)...")
            else:
                await edit_msg(message, status_id, "🔍 Начинаю распознавание (15-20 сек)...")

            full_text = ""
            for idx, att in enumerate(photos):
                await edit_msg(message, status_id, f"🔍 Распознаю страницу {idx + 1} из {len(photos)}...")
                async with aiohttp.ClientSession() as session:
                    async with session.get(att.photo.sizes[-1].url) as resp:
                        image_bytes = await resp.read()
                full_text += "\n" + extract_text_from_image(image_bytes)

            parsed_items, city = parse_data(full_text)

            if not parsed_items:
                await edit_msg(message, status_id, "❌ Не удалось найти адреса на фото.")
                return

            await edit_msg(message, status_id, "⏳ Ищу координаты, оптимизирую маршрут и рисую карту...")

            loop = asyncio.get_running_loop()
            points, nav_link, map_url, skipped = await asyncio.wait_for(
                loop.run_in_executor(None, process_route, parsed_items),
                timeout=60.0
            )

            if not points:
                error_text = "❌ Ни один адрес не удалось распознать.\n\n"
                if skipped:
                    error_text += "Причины пропуска:\n"
                    for s in skipped[:10]:
                        error_text += f"- {s['address']} ({s['reason']})\n"
                await edit_msg(message, status_id, error_text)
                return

            report = f"📍 Итоговый маршрут ({len(points)} точек):\n\n"
            for i, pt in enumerate(points, 1):
                report += f"{i}. {pt['address']}\n"
                report += f"   👤 {pt['client']}"
                if pt['count'] > 1: report += f" (📦 {pt['count']} заявок)"
                report += "\n"

            if nav_link:
                report += f"\n👇 Ссылка для Навигатора:\n{nav_link}\n"

            if skipped:
                report += f"\n⚠️ ПРОПУЩЕНЫ ТОЧКИ (исправьте вручную):\n"
                for s in skipped:
                    report += f"- {s['address']} ({s['reason']})\n"

            attachments = []
            if map_url:
                # Пытаемся загрузить карту в ВК
                attachment = await upload_photo_to_vk(message.peer_id, map_url)
                if attachment:
                    attachments.append(attachment)
                # Если не удалось - просто НИЧЕГО не добавляем в текст, чтобы не мусорить

            # Отправляем результат
            await message.answer(report, attachment=",".join(attachments) if attachments else None)

            if status_id:
                try:
                    await bot.api.messages.delete(peer_id=message.peer_id, message_ids=status_id, delete_for_all=True)
                except:
                    pass

    except asyncio.TimeoutError:
        await edit_msg(message, status_id, "⚠️ Ошибка: Превышено время построения (60 сек). Попробуйте еще раз.")
    except Exception as e:
        logging.error(f"Ошибка: {e}", exc_info=True)
        await edit_msg(message, status_id, f"❌ Произошла ошибка: {e}")
    finally:
        # Обязательно уменьшаем счетчик очереди
        current_queue_size -= 1


if __name__ == "__main__":
    print("Бот ВКонтакте запущен...")
    bot.run_forever()