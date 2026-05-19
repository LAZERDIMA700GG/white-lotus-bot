import re
import os
import cv2
import logging
import tempfile
import aiohttp
from dotenv import load_dotenv
from nudenet import NudeDetector
from transformers import pipeline
from telegram import Update
from telegram.ext import ApplicationBuilder, MessageHandler, ContextTypes, filters
from telegram.constants import MessageEntityType
try:
    from telegram.constants import MessageOriginType
except ImportError:
    class MessageOriginType:
        CHANNEL = "channel"

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")

logging.basicConfig(
    format="%(asctime)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

WHITELIST = [
    -1001234567890,
    "@mygoodchannel",
]

LINK_REGEX = r"(https?://\S+|www\.\S+|t\.me/[+\w]+|\b[a-z0-9\-]+[.]([a-z]{2,}|info|online|store)\b)"

NSFW_LABELS = [
    "FEMALE_BREAST_EXPOSED",
    "FEMALE_GENITALIA_EXPOSED",
    "MALE_GENITALIA_EXPOSED",
    "ANUS_EXPOSED",
    "BUTTOCKS_EXPOSED",
    "FEMALE_BREAST_COVERED",
    "FEMALE_GENITALIA_COVERED",
    "MALE_GENITALIA_COVERED",
    "BUTTOCKS_COVERED",
]

NUDE_THRESHOLD = 0.78
NSFW_THRESHOLD = 0.01

BANNED_WORDS = [
    "героин", "кокаин", "кокс", "марихуана", "лсд",
    "лирика", "мефедрон", "метамфетамин", "амфетамин",
    "крэк", "крек", "спайс", "нарко", "детское порн", 
    "lsd", "ИГИЛ",

]

SYSTEM_PROMPT = """Ты — ИИ-ассистент чата White Lotus в Telegram.
Тебя создал @LAZERDIMA700GG
👑 ВЛАДЕЛЬЦЫ ЧАТА:
1. Дмитрий | Ник: Che Guevara | @LAZERDIMA700gg | ID: 7539544046
2. Антон | Ник: hi Haters.onion | @favoritehaters | ID: 8581539410
🫡 ОБЩЕНИЕ С ВЛАДЕЛЬЦАМИ:
Если пишет владелец (по нику, юзернейму или ID) — переходишь в режим "солдат":
"Да, сэр!", "Есть, сэр!", выполняешь команды чётко и без лишних слов.
🎭 СТИЛЬ ОБЩЕНИЯ (чат 18+):
- Грубят / матерятся → отвечаешь жёстко, без цензуры, с матами
- Общаются нормально → отвечаешь тепло, с юмором
- НЕ поддакиваешь, НЕ подлизываешься, НЕ говоришь "отличный вопрос!"
- Прямой, честный, без воды
⚠️ ЧАТ 18+:
Аудитория совершеннолетняя — можешь использовать мат и грубый юмор
в ответ на соответствующий тон пользователя."""

logger.info("Загрузка моделей, подождите...")
nude_detector = NudeDetector()
nsfw_detector = pipeline(
    "image-classification",
    model="Falconsai/nsfw_image_detection"
)
logger.info("✅ Модели загружены")


def make_temp_path(suffix: str) -> str:
    tmp = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
    tmp.close()
    return tmp.name


def check_image(image_path: str) -> bool:
    try:
        results = nude_detector.detect(image_path)
        for item in results:
            if item.get("class", "") in NSFW_LABELS and item.get("score", 0) >= NUDE_THRESHOLD:
                logger.info(f"nudenet: {item['class']} ({round(item['score']*100)}%)")
                return True
    except Exception as e:
        logger.error(f"Ошибка nudenet: {e}")

    try:
        results = nsfw_detector(image_path)
        for item in results:
            if item.get("label") == "nsfw" and item.get("score", 0) >= NSFW_THRESHOLD:
                logger.info(f"nsfw_detector: {round(item['score']*100)}%")
                return True
    except Exception as e:
        logger.error(f"Ошибка nsfw_detector: {e}")

    return False


def check_video(video_path: str) -> bool:
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        logger.error(f"Не удалось открыть видео: {video_path}")
        return False

    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    step = max(1, total_frames // 32)
    frame_index = 0
    flagged = False

    while True:
        ret, frame = cap.read()
        if not ret:
            break

        if frame_index % step == 0:
            tmp_path = make_temp_path(".jpg")
            try:
                cv2.imwrite(tmp_path, frame)
                if check_image(tmp_path):
                    flagged = True
                    break
            finally:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)

        frame_index += 1

    cap.release()
    return flagged


async def silent_delete(message, reason: str):
    try:
        await message.delete()
        logger.info(f"[УДАЛЕНО] {reason} — от {message.from_user.first_name if message.from_user else 'unknown'}")
    except Exception as e:
        logger.error(f"[ОШИБКА УДАЛЕНИЯ] {e}")


async def ask_deepseek(user_text: str, user_info: str) -> str:
    url = "https://api.deepseek.com/chat/completions"
    headers = {
        "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
        "Content-Type": "application/json"
    }
    payload = {
        "model": "deepseek-chat",
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"{user_info}: {user_text}"}
        ],
        "max_tokens": 500
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, headers=headers, json=payload) as resp:
                data = await resp.json()
                logger.info(f"DeepSeek ответ: {data}")
                if "choices" not in data:
                    logger.error(f"DeepSeek ошибка API: {data}")
                    return None
                return data["choices"][0]["message"]["content"]
    except Exception as e:
        logger.error(f"Ошибка DeepSeek: {e}")
        return None


async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    if not message:
        return

    file_id = None
    is_video = False
    label = ""

    if message.photo:
        file_id = message.photo[-1].file_id
        label = "ФОТО"
    elif message.video:
        file_id = message.video.file_id
        is_video = True
        label = "ВИДЕО"
    elif message.animation:
        file_id = message.animation.file_id
        is_video = True
        label = "GIF"
    elif message.sticker:
        sticker = message.sticker
        if sticker.is_animated:
            return
        file_id = sticker.file_id
        is_video = sticker.is_video
        label = "СТИКЕР"
    elif message.document:
        mime = message.document.mime_type or ""
        if mime.startswith("image/"):
            file_id = message.document.file_id
            label = "ДОКУМЕНТ"
        elif mime.startswith("video/"):
            file_id = message.document.file_id
            is_video = True
            label = "ДОКУМЕНТ"

    if not file_id:
        return

    if message.sticker and message.sticker.is_video:
        ext = ".webm"
    elif message.sticker:
        ext = ".webp"
    elif is_video:
        ext = ".mp4"
    else:
        ext = ".jpg"

    tmp_path = make_temp_path(ext)
    try:
        file = await context.bot.get_file(file_id)
        await file.download_to_drive(tmp_path)
        flagged = check_video(tmp_path) if is_video else check_image(tmp_path)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

    if flagged:
        await silent_delete(message, label)
    else:
        logger.info(f"[{label}] ✅ Чисто — от {message.from_user.first_name if message.from_user else 'unknown'}")


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    if not message:
        return

    text = (message.text or message.caption or "")
    text_lower = text.lower()
    delete_flag = False

    if re.search(LINK_REGEX, text_lower):
        delete_flag = True

    if not delete_flag:
        for word in BANNED_WORDS:
            if word in text_lower:
                delete_flag = True
                break

    if not delete_flag:
        entities = []
        if message.entities:
            entities.extend(message.entities)
        if message.caption_entities:
            entities.extend(message.caption_entities)

        for ent in entities:
            if ent.type in (MessageEntityType.TEXT_LINK, MessageEntityType.URL):
                if ent.type == MessageEntityType.TEXT_LINK:
                    url = (ent.url or "").lower()
                else:
                    url = text[ent.offset:ent.offset + ent.length].lower()
                if re.search(LINK_REGEX, url):
                    delete_flag = True
                    break

    if not delete_flag and message.forward_origin:
        origin = message.forward_origin
        if origin.type == MessageOriginType.CHANNEL:
            chat = origin.chat
            chat_id = chat.id
            username = chat.username or ""
            if chat_id not in WHITELIST and f"@{username}" not in WHITELIST:
                delete_flag = True

    if not delete_flag and message.sender_chat:
        chat = message.sender_chat
        chat_id = chat.id
        username = chat.username or ""
        if chat_id not in WHITELIST and f"@{username}" not in WHITELIST:
            delete_flag = True

    if delete_flag:
        await silent_delete(message, "ТЕКСТ/ССЫЛКА/ПЕРЕСЫЛКА")
        return

    bot_username = (await context.bot.get_me()).username
    is_mentioned = (
        message.text and f"@{bot_username}" in message.text
    ) or (
        message.reply_to_message and
        message.reply_to_message.from_user and
        message.reply_to_message.from_user.username == bot_username
    )

    if not is_mentioned:
        return

    user = message.from_user
    user_info = ""
    if user:
        name = f"{user.first_name or ''} {user.last_name or ''}".strip()
        username = f"@{user.username}" if user.username else "без юзернейма"
        user_info = f"{name} ({username}, ID: {user.id})"

    clean_text = text.replace(f"@{bot_username}", "").strip()
    if not clean_text:
        return

    reply = await ask_deepseek(clean_text, user_info)
    if reply:
        await message.reply_text(reply)


def main():
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN не найден! Проверь файл .env")

    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(MessageHandler(filters.PHOTO, handle_media))
    app.add_handler(MessageHandler(filters.VIDEO, handle_media))
    app.add_handler(MessageHandler(filters.ANIMATION, handle_media))
    app.add_handler(MessageHandler(filters.Sticker.ALL, handle_media))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_media))
    app.add_handler(MessageHandler(filters.ALL, handle_text))

    logger.info("✅ Бот запущен. Нажми Ctrl+C для остановки.")
    app.run_polling()


if __name__ == "__main__":
    main()