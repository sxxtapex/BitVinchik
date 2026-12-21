"""
БитВинчик — дайвинчик для битов
Требуется: Python 3.10+, PostgreSQL, ffmpeg (apt install ffmpeg)
  pip install -r requirements.txt
  export BOT_TOKEN="..."
  export DATABASE_URL="postgresql://beats:beats@localhost:5432/beats"
  export ADMIN_IDS="123456789,987654321"   # твои Telegram ID (необязательно)
  python beat_bot_v2.py
"""
import asyncio
import logging
import os
import tempfile
import time
from collections import defaultdict, deque
from html import escape

import asyncpg
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup,
    KeyboardButton, Message, ReplyKeyboardMarkup, BotCommand,
)

# ---------- настройки ----------
MAX_BEATS = 5            # активных битов на человека
PREVIEW_SEC = 30         # длина превью
MAX_FILE_MB = 20         # лимит Bot API на скачивание
REPORTS_TO_HIDE = 3      # жалоб, чтобы скрыть бит
MAX_STRIKES = 2          # скрытых битов -> автобан
FLOOD_LIMIT, FLOOD_WINDOW, MUTE_SEC = 12, 10, 60   # >12 действий за 10 сек -> мут на 60 сек
GENRES = ["Trap", "Drill", "Boom bap", "Lo-fi", "R&B", "Другое"]
ADMIN_IDS = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().lstrip("-").isdigit()}

router = Router()
pool: asyncpg.Pool
flood: dict[int, deque] = defaultdict(deque)
muted: dict[int, float] = {}


class Upload(StatesGroup):
    audio = State()
    contact = State()
    genre = State()


class Freestyle(StatesGroup):
    wait = State()


MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🎧 Слушать биты")],
        [KeyboardButton(text="➕ Загрузить бит"), KeyboardButton(text="📊 Мои биты")],
        [KeyboardButton(text="💬 Мои мэтчи"), KeyboardButton(text="🎚 Жанр")],
        [KeyboardButton(text="❓ Помощь")],
    ],
    resize_keyboard=True,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
    id BIGINT PRIMARY KEY, username TEXT, name TEXT,
    banned BOOLEAN DEFAULT FALSE, strikes INT DEFAULT 0, genre TEXT
);
CREATE TABLE IF NOT EXISTS beats(
    id SERIAL PRIMARY KEY, owner_id BIGINT, preview_id TEXT, title TEXT,
    genre TEXT, contact TEXT, active BOOLEAN DEFAULT TRUE,
    created TIMESTAMPTZ DEFAULT now()
);
CREATE TABLE IF NOT EXISTS reactions(
    user_id BIGINT, beat_id INT, value SMALLINT,
    created TIMESTAMPTZ DEFAULT now(), PRIMARY KEY(user_id, beat_id)
);
CREATE TABLE IF NOT EXISTS reports(
    user_id BIGINT, beat_id INT, PRIMARY KEY(user_id, beat_id)
);
ALTER TABLE users ADD COLUMN IF NOT EXISTS welcomed BOOLEAN DEFAULT FALSE;
"""


# ---------- антиспам / бан ----------
class Guard(BaseMiddleware):
    """Флуд-лимит, обновление профиля и проверка бана на каждый апдейт."""

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if not user or user.is_bot:
            return await handler(event, data)
        now = time.monotonic()
        if now < muted.get(user.id, 0):
            return
        hist = flood[user.id]
        hist.append(now)
        while hist and now - hist[0] > FLOOD_WINDOW:
            hist.popleft()
        if len(hist) > FLOOD_LIMIT:
            muted[user.id] = now + MUTE_SEC
            return
        banned = await pool.fetchval(
            """INSERT INTO users(id, username, name) VALUES($1,$2,$3)
               ON CONFLICT(id) DO UPDATE SET username=EXCLUDED.username, name=EXCLUDED.name
               RETURNING banned""",
            user.id, user.username, user.full_name,
        )
        if banned:
            return
        return await handler(event, data)


async def ban_user(uid: int):
    await pool.execute("UPDATE users SET banned=TRUE WHERE id=$1", uid)
    await pool.execute("UPDATE beats SET active=FALSE WHERE owner_id=$1", uid)


def contact_html(uid: int, username: str | None, name: str | None) -> str:
    if username:
        return f"@{username}"
    return f'<a href="tg://user?id={uid}">{escape(name or "профиль")}</a>'


# ---------- ленту ----------
def beat_kb(bid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👎", callback_data=f"r:dis:{bid}"),
         InlineKeyboardButton(text="🔥 Лайк", callback_data=f"r:like:{bid}")],
        [InlineKeyboardButton(text="🚩 Жалоба", callback_data=f"r:rep:{bid}")],
    ])


async def send_next(bot: Bot, chat_id: int, uid: int):
    genre = await pool.fetchval("SELECT genre FROM users WHERE id=$1", uid)
    beat = await pool.fetchrow(
        """SELECT id, preview_id, title, genre FROM beats
           WHERE active AND owner_id <> $1 AND ($2::text IS NULL OR genre = $2)
             AND id NOT IN (SELECT beat_id FROM reactions WHERE user_id = $1)
           ORDER BY random() LIMIT 1""",
        uid, genre,
    )
    if not beat:
        hint = f" в жанре {genre}" if genre else ""
        await bot.send_message(
            chat_id, f"Новых битов{hint} пока нет. Загляни позже или смени жанр 🙌",
            reply_markup=MENU)
        return
    await bot.send_audio(
        chat_id, beat["preview_id"],
        caption=f"🎵 <b>{escape(beat['title'])}</b>\n🏷 {escape(beat['genre'])}\n\n"
                f"Зачитай на превью и оцени 👇",
        reply_markup=beat_kb(beat["id"]),
    )


WELCOME_IMG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "welcome.jpg")
welcome_file_id: str | None = None

WELCOME = (
    "🖤 <b>БитВинчик</b> — дайвинчик для битов\n\n"
    "Битмейкеры заливают биты, рэперы слушают превью и свайпают: 🔥 или 👎\n"
    "Лайк = мэтч. Вы обмениваетесь контактами и пилите трек 🎤"
)

HELP = f"""<b>Как это работает</b>

<b>🎤 Ты рэпер / исполнитель</b>
1. Жми «🎧 Слушать биты» — прилетит случайный бит (превью {PREVIEW_SEC} сек)
2. Зачитай под него фристайл
3. 🔥 Лайк — получишь контакт битмейкера, а ему уйдёт твой
4. 👎 — следующий бит, 🚩 — жалоба, если что-то не так
5. После лайка можно отправить фристайл голосовым или кружком — я перешлю автору

<b>🎹 Ты битмейкер</b>
1. «➕ Загрузить бит» → пришли mp3 (до {MAX_FILE_MB} МБ)
2. Выбери жанр — готово
3. Рэперы слышат только {PREVIEW_SEC} сек, полный бит остаётся у тебя
4. Тебя лайкнули — я пришлю уведомление с контактом рэпера
5. «📊 Мои биты» — статистика и удаление (до {MAX_BEATS} активных битов)

<b>🎚 Ещё</b>
«🎚 Жанр» — фильтр ленты, «💬 Мои мэтчи» — все контакты в одном месте.

<b>📜 Правила</b>
• Заливай только свои биты, без спама
• {REPORTS_TO_HIDE} жалобы — бит скрывается, повторно — бан
• Не жми кнопки как сумасшедший, бот включит мут на минуту"""

BACK = "С возвращением в <b>БитВинчик</b> 🖤\nЖми «🎧 Слушать биты» или заливай свои 👇"

START_KB = InlineKeyboardMarkup(inline_keyboard=[[
    InlineKeyboardButton(text="🎧 Слушать биты", callback_data="go:listen"),
    InlineKeyboardButton(text="➕ Загрузить бит", callback_data="go:upload"),
]])


async def send_welcome(m: Message):
    global welcome_file_id
    if os.path.exists(WELCOME_IMG):
        sent = await m.answer_photo(welcome_file_id or FSInputFile(WELCOME_IMG), caption=WELCOME)
        if sent.photo:
            welcome_file_id = sent.photo[-1].file_id
    else:
        await m.answer(WELCOME)


@router.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    first = await pool.fetchval(
        "UPDATE users SET welcomed=TRUE WHERE id=$1 AND NOT COALESCE(welcomed, FALSE) RETURNING TRUE",
        m.from_user.id)
    if first:
        await send_welcome(m)
        await m.answer(HELP, reply_markup=MENU)
        await m.answer("Ну что, погнали? 👇", reply_markup=START_KB)
    else:
        await m.answer(BACK, reply_markup=MENU)


@router.message(Command("help"))
@router.message(F.text == "❓ Помощь")
async def help_cmd(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(HELP, reply_markup=START_KB)


@router.callback_query(F.data == "go:listen")
async def go_listen(cb: CallbackQuery, bot: Bot, state: FSMContext):
    await state.clear()
    await cb.answer()
    await send_next(bot, cb.message.chat.id, cb.from_user.id)


@router.callback_query(F.data == "go:upload")
async def go_upload(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await begin_upload(cb.message, state, cb.from_user.id)


@router.message(F.text == "🎧 Слушать биты")
async def listen(m: Message, bot: Bot, state: FSMContext):
    await state.clear()
    await send_next(bot, m.chat.id, m.from_user.id)


@router.callback_query(F.data.startswith("r:"))
async def react(cb: CallbackQuery, bot: Bot):
    _, act, bid = cb.data.split(":")
    bid, uid = int(bid), cb.from_user.id
    beat = await pool.fetchrow(
        "SELECT owner_id, title, contact FROM beats WHERE id=$1 AND active", bid)
    if not beat:
        await cb.answer("Бит уже недоступен")
        await cb.message.edit_reply_markup(reply_markup=None)
        await send_next(bot, cb.message.chat.id, uid)
        return

    val = 1 if act == "like" else -1
    res = await pool.execute(
        "INSERT INTO reactions(user_id, beat_id, value) VALUES($1,$2,$3) ON CONFLICT DO NOTHING",
        uid, bid, val)
    if not res.endswith("1"):
        await cb.answer("Ты уже оценил этот бит")
        return

    if act == "rep":
        await pool.execute(
            "INSERT INTO reports VALUES($1,$2) ON CONFLICT DO NOTHING", uid, bid)
        cnt = await pool.fetchval("SELECT COUNT(*) FROM reports WHERE beat_id=$1", bid)
        if cnt >= REPORTS_TO_HIDE:
            hidden = await pool.fetchval(
                "UPDATE beats SET active=FALSE WHERE id=$1 AND active RETURNING id", bid)
            if hidden:
                await punish_owner(bot, beat["owner_id"], beat["title"])

    if act == "like":
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🎤 Отправить фристайл", callback_data=f"f:{bid}")],
            [InlineKeyboardButton(text="➡️ Дальше", callback_data="next")],
        ])
        await cb.message.edit_reply_markup(reply_markup=kb)
        await cb.message.answer(
            f"🔥 Мэтч! Контакт битмейкера: {beat['contact']}\n"
            f"Полный бит пришлёт автор. Можно записать фристайл — передам ему.")
        try:
            await bot.send_message(
                beat["owner_id"],
                f"🔥 Твой бит «{escape(beat['title'])}» лайкнул "
                f"{contact_html(uid, cb.from_user.username, cb.from_user.full_name)}!")
        except Exception:
            logging.warning("Не удалось уведомить %s", beat["owner_id"])
        await cb.answer()
    else:
        await cb.message.edit_reply_markup(reply_markup=None)
        await cb.answer("Жалоба принята" if act == "rep" else "")
        await send_next(bot, cb.message.chat.id, uid)


async def punish_owner(bot: Bot, owner_id: int, title: str):
    strikes = await pool.fetchval(
        "UPDATE users SET strikes = strikes + 1 WHERE id=$1 RETURNING strikes", owner_id)
    text = f"⚠️ Бит «{escape(title)}» скрыт после жалоб."
    if strikes and strikes >= MAX_STRIKES:
        await ban_user(owner_id)
        text += "\n⛔ Аккаунт заблокирован за повторные нарушения."
    try:
        await bot.send_message(owner_id, text)
    except Exception:
        pass


@router.callback_query(F.data == "next")
async def next_beat(cb: CallbackQuery, bot: Bot, state: FSMContext):
    await state.clear()
    await cb.message.edit_reply_markup(reply_markup=None)
    await cb.answer()
    await send_next(bot, cb.message.chat.id, cb.from_user.id)


# ---------- фильтр жанра ----------
@router.message(F.text == "🎚 Жанр")
async def genre_filter(m: Message, state: FSMContext):
    await state.clear()
    cur = await pool.fetchval("SELECT genre FROM users WHERE id=$1", m.from_user.id)
    names = ["Все"] + GENRES
    rows = [[InlineKeyboardButton(text=n, callback_data=f"gf:{n}") for n in names[i:i + 3]]
            for i in range(0, len(names), 3)]
    await m.answer(f"Сейчас: <b>{cur or 'Все'}</b>\nКакие биты показывать?",
                   reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data.startswith("gf:"))
async def genre_set(cb: CallbackQuery):
    g = cb.data.split(":", 1)[1]
    await pool.execute("UPDATE users SET genre=$2 WHERE id=$1",
                       cb.from_user.id, None if g == "Все" else g)
    await cb.message.edit_text(f"✅ Фильтр: <b>{g}</b>. Жми «🎧 Слушать биты».")


# ---------- загрузка ----------
@router.message(F.text == "➕ Загрузить бит")
async def upload_start(m: Message, state: FSMContext):
    await begin_upload(m, state, m.from_user.id)


async def begin_upload(m: Message, state: FSMContext, uid: int):
    await state.clear()
    n = await pool.fetchval(
        "SELECT COUNT(*) FROM beats WHERE owner_id=$1 AND active", uid)
    if n >= MAX_BEATS:
        await m.answer(f"Максимум {MAX_BEATS} активных битов. Удали один в «📊 Мои биты».")
        return
    await state.set_state(Upload.audio)
    await m.answer(
        f"Пришли бит аудиофайлом (mp3, до {MAX_FILE_MB} МБ).\n"
        f"Рэперы услышат только превью {PREVIEW_SEC} сек — полный бит остаётся у тебя.")


@router.message(Upload.audio, F.audio)
async def upload_audio(m: Message, bot: Bot, state: FSMContext):
    a = m.audio
    if a.file_size and a.file_size > MAX_FILE_MB * 1024 * 1024:
        await m.answer(f"Файл больше {MAX_FILE_MB} МБ. Пришли файл поменьше.")
        return
    title = (a.title or (a.file_name or "Без названия").rsplit(".", 1)[0])[:60]
    wait = await m.answer("⏳ Делаю превью...")
    preview_id = await make_preview(bot, m, a, title)
    if not preview_id:
        await wait.edit_text("Не удалось сделать превью. Проверь файл и попробуй ещё раз.")
        return
    await wait.delete()
    await state.update_data(preview_id=preview_id, title=title)
    if m.from_user.username:
        await state.update_data(contact=f"@{m.from_user.username}")
        await ask_genre(m, state)
    else:
        await state.set_state(Upload.contact)
        await m.answer("У тебя нет @username. Напиши контакт для связи (ссылка, @ник):")


async def make_preview(bot: Bot, m: Message, a, title: str) -> str | None:
    """Режет ffmpeg'ом кусок из середины бита и возвращает file_id превью."""
    with tempfile.TemporaryDirectory() as td:
        src, dst = os.path.join(td, "in"), os.path.join(td, "preview.mp3")
        try:
            await bot.download(a.file_id, destination=src)
            dur = a.duration or 0
            start = max(0, min(int(dur * 0.25), dur - PREVIEW_SEC)) if dur else 0
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y", "-ss", str(start), "-i", src, "-t", str(PREVIEW_SEC),
                "-vn", "-c:a", "libmp3lame", "-b:a", "128k", dst,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            if await proc.wait() != 0:
                return None
            sent = await bot.send_audio(
                m.chat.id, FSInputFile(dst, filename=f"{title} (превью).mp3"),
                title=title, caption=f"👆 Так рэперы услышат твой бит ({PREVIEW_SEC} сек)")
            return sent.audio.file_id
        except FileNotFoundError:
            logging.error("ffmpeg не установлен!")
        except Exception:
            logging.exception("Ошибка превью")
    return None


@router.message(Upload.audio)
async def upload_audio_wrong(m: Message):
    await m.answer("Нужен именно аудиофайл. Отправь mp3 как аудио/файл.")


@router.message(Upload.contact, F.text)
async def upload_contact(m: Message, state: FSMContext):
    await state.update_data(contact=escape(m.text[:100]))
    await ask_genre(m, state)


async def ask_genre(m: Message, state: FSMContext):
    await state.set_state(Upload.genre)
    rows = [[InlineKeyboardButton(text=g, callback_data=f"g:{g}") for g in GENRES[i:i + 3]]
            for i in range(0, len(GENRES), 3)]
    await m.answer("Выбери жанр:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(Upload.genre, F.data.startswith("g:"))
async def upload_genre(cb: CallbackQuery, state: FSMContext):
    genre = cb.data.split(":", 1)[1]
    d = await state.get_data()
    await pool.execute(
        "INSERT INTO beats(owner_id, preview_id, title, genre, contact) VALUES($1,$2,$3,$4,$5)",
        cb.from_user.id, d["preview_id"], d["title"], genre, d["contact"])
    await state.clear()
    await cb.message.edit_text(f"✅ Бит «{escape(d['title'])}» ({genre}) загружен!")
    await cb.message.answer("Когда рэперы лайкнут — я сразу напишу.", reply_markup=MENU)


# ---------- мои биты и мэтчи ----------
@router.message(F.text == "📊 Мои биты")
async def my_beats(m: Message, state: FSMContext):
    await state.clear()
    rows = await pool.fetch(
        """SELECT b.id, b.title,
                  COUNT(*) FILTER (WHERE r.value = 1)  AS likes,
                  COUNT(*) FILTER (WHERE r.value = -1) AS dis
           FROM beats b LEFT JOIN reactions r ON r.beat_id = b.id
           WHERE b.owner_id=$1 AND b.active GROUP BY b.id ORDER BY b.id""",
        m.from_user.id)
    if not rows:
        await m.answer("У тебя пока нет битов. Жми «➕ Загрузить бит».")
        return
    for r in rows:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🗑 Удалить", callback_data=f"d:{r['id']}")]])
        await m.answer(f"🎵 <b>{escape(r['title'])}</b>\n🔥 {r['likes']}   👎 {r['dis']}",
                       reply_markup=kb)


@router.callback_query(F.data.startswith("d:"))
async def delete_beat(cb: CallbackQuery):
    await pool.execute("UPDATE beats SET active=FALSE WHERE id=$1 AND owner_id=$2",
                       int(cb.data.split(":")[1]), cb.from_user.id)
    await cb.message.edit_text("🗑 Бит удалён.")


@router.message(F.text == "💬 Мои мэтчи")
async def matches(m: Message, state: FSMContext):
    await state.clear()
    uid = m.from_user.id
    mine = await pool.fetch(
        """SELECT b.title, b.contact FROM reactions r JOIN beats b ON b.id = r.beat_id
           WHERE r.user_id=$1 AND r.value=1 ORDER BY r.created DESC LIMIT 15""", uid)
    got = await pool.fetch(
        """SELECT b.title, u.id, u.username, u.name
           FROM reactions r JOIN beats b ON b.id = r.beat_id JOIN users u ON u.id = r.user_id
           WHERE b.owner_id=$1 AND r.value=1 ORDER BY r.created DESC LIMIT 15""", uid)
    text = "<b>🎧 Ты лайкнул (контакты битмейкеров):</b>\n"
    text += "\n".join(f"• {escape(r['title'])} — {r['contact']}" for r in mine) or "пока пусто"
    text += "\n\n<b>🔥 Лайкнули твои биты:</b>\n"
    text += "\n".join(
        f"• {escape(r['title'])} — {contact_html(r['id'], r['username'], r['name'])}"
        for r in got) or "пока пусто"
    await m.answer(text)


# ---------- фристайл ----------
@router.callback_query(F.data.startswith("f:"))
async def freestyle_start(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Freestyle.wait)
    await state.update_data(bid=int(cb.data.split(":")[1]))
    await cb.answer()
    await cb.message.answer("Пришли голосовое, кружок или аудио с фристайлом 🎤")


@router.message(Freestyle.wait, F.voice | F.video_note | F.audio)
async def freestyle_send(m: Message, bot: Bot, state: FSMContext):
    bid = (await state.get_data())["bid"]
    beat = await pool.fetchrow("SELECT owner_id, title FROM beats WHERE id=$1", bid)
    await state.clear()
    if not beat:
        await m.answer("Бит уже удалён.")
        return
    try:
        await bot.send_message(
            beat["owner_id"],
            f"🎤 Фристайл на «{escape(beat['title'])}» от "
            f"{contact_html(m.from_user.id, m.from_user.username, m.from_user.full_name)}:")
        await m.copy_to(beat["owner_id"])
        await m.answer("Отправлено битмейкеру ✅", reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="➡️ Дальше", callback_data="next")]]))
    except Exception:
        await m.answer("Не получилось доставить (автор мог заблокировать бота).")


@router.message(Freestyle.wait)
async def freestyle_wrong(m: Message):
    await m.answer("Жду голосовое, кружок или аудио 🎤")


# ---------- админ ----------
@router.message(Command("ban"), F.from_user.id.in_(ADMIN_IDS))
async def cmd_ban(m: Message, command: CommandObject):
    if not (command.args and command.args.strip().isdigit()):
        await m.answer("Использование: /ban <user_id>")
        return
    await ban_user(int(command.args))
    await m.answer("⛔ Забанен, его биты скрыты.")


@router.message(Command("unban"), F.from_user.id.in_(ADMIN_IDS))
async def cmd_unban(m: Message, command: CommandObject):
    if not (command.args and command.args.strip().isdigit()):
        await m.answer("Использование: /unban <user_id>")
        return
    await pool.execute("UPDATE users SET banned=FALSE, strikes=0 WHERE id=$1", int(command.args))
    await m.answer("✅ Разбанен (биты нужно загрузить заново).")


@router.message(Command("stats"), F.from_user.id.in_(ADMIN_IDS))
async def cmd_stats(m: Message):
    u = await pool.fetchval("SELECT COUNT(*) FROM users")
    b = await pool.fetchval("SELECT COUNT(*) FROM beats WHERE active")
    l = await pool.fetchval("SELECT COUNT(*) FROM reactions WHERE value=1")
    await m.answer(f"👥 {u}   🎵 {b}   🔥 {l}")


async def main():
    global pool
    logging.basicConfig(level=logging.INFO)
    pool = await asyncpg.create_pool(os.environ["DATABASE_URL"])
    async with pool.acquire() as c:
        await c.execute(SCHEMA)
    bot = Bot(os.environ["BOT_TOKEN"], default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    try:
        await bot.set_my_commands([
            BotCommand(command="start", description="Запустить БитВинчик"),
            BotCommand(command="help", description="Как это работает"),
        ])
        await bot.set_my_short_description("Дайвинчик для битов: битмейкеры ↔ рэперы 🖤")
        await bot.set_my_description(
            "БитВинчик — дайвинчик для битов 🖤\n\n"
            "Слушай превью, лайкай — и получай контакт битмейкера. "
            "Или заливай свои биты, и рэперы сами тебе напишут.\n\nЖми «Начать» 👇")
    except Exception:
        logging.exception("Не удалось выставить описание бота")
    dp = Dispatcher(storage=MemoryStorage())
    dp.update.outer_middleware(Guard())
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
