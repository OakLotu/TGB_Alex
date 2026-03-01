import asyncio
import logging
import sqlite3
import os
from functools import wraps
from collections import defaultdict
from datetime import datetime, timedelta
from aiogram import Bot, Dispatcher, types, F, BaseMiddleware
from aiogram.filters import Command, StateFilter
from aiogram.types import Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.exceptions import TelegramBadRequest

# ================ НАСТРОЙКА ЛОГИРОВАНИЯ (ОДИН ФАЙЛ, ПЕРЕЗАПИСЬ) ================
log_formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s', 
                                  datefmt='%Y-%m-%d %H:%M:%S')

file_handler = logging.FileHandler("bot.log", mode='w', encoding='utf-8')
file_handler.setFormatter(log_formatter)
file_handler.setLevel(logging.INFO)

logging.basicConfig(
    level=logging.INFO,
    handlers=[file_handler, logging.StreamHandler()]
)

logger = logging.getLogger(__name__)

def load_env_file(path: str = ".env") -> None:
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value

load_env_file()

# ================ КОНФИГУРАЦИЯ ================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
MIN_WITHDRAW = 100
REFERRAL_BONUS = 50
DB_NAME = "referral_bot.db"
REQUIRED_CHANNELS = ["@Testgle"]
RECROLL_GIF = os.getenv("RECROLL_GIF", "").strip()  # Telegram file_id or direct https URL
RECROLL_GIF_PATH = os.getenv("RECROLL_GIF_PATH", "").strip()  # optional server file path

FIRST_ADMIN_ID = 947140797

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is not set. Add BOT_TOKEN=<token> to .env")
MAINTENANCE_BAN_LIMIT = 10
MAINTENANCE_WARNING_TEXT = "ИДИОТ СКАЗАНО ЖЕ НА ТЕХООБРАБОТКЕ"

bot = Bot(token=BOT_TOKEN)
storage = MemoryStorage()
dp = Dispatcher(storage=storage)

def _console_log(text: str):
    logger.info(text)
    print(text)

def _shorten_text(text, limit: int = 500):
    if text is None:
        return "<no text>"
    text = str(text).replace("\n", "\\n")
    return text if len(text) <= limit else text[:limit] + "...(truncated)"

def patch_bot_logging(bot_instance: Bot):
    original_send_message = bot_instance.send_message
    original_edit_message_text = bot_instance.edit_message_text

    @wraps(original_send_message)
    async def logged_send_message(chat_id, text, *args, **kwargs):
        _console_log(f"[BOT -> {chat_id}] send_message: {_shorten_text(text)}")
        return await original_send_message(chat_id, text, *args, **kwargs)

    @wraps(original_edit_message_text)
    async def logged_edit_message_text(text, *args, **kwargs):
        chat_id = kwargs.get("chat_id", "unknown")
        _console_log(f"[BOT -> {chat_id}] edit_message_text: {_shorten_text(text)}")
        return await original_edit_message_text(text, *args, **kwargs)

    bot_instance.send_message = logged_send_message
    bot_instance.edit_message_text = logged_edit_message_text

patch_bot_logging(bot)

# ================ КЛАСС БАЗЫ ДАННЫХ (БЕЗОПАСНЫЙ ДЛЯ ПОТОКОВ) ================
class Database:
    def __init__(self, db_name):
        self.conn = sqlite3.connect(db_name, check_same_thread=False)
        self.create_tables()
    
    def create_tables(self):
        cursor = self.conn.cursor()
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                balance REAL DEFAULT 0,
                withdrawn REAL DEFAULT 0,
                referral_code TEXT UNIQUE,
                referred_by INTEGER,
                registration_date TEXT,
                is_subscribed INTEGER DEFAULT 0,
                total_clicks INTEGER DEFAULT 0,
                is_banned INTEGER DEFAULT 0
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                added_date TEXT,
                FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS referral_clicks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                referrer_id INTEGER,
                click_date TEXT,
                ip_address TEXT
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS withdraw_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                amount REAL,
                status TEXT DEFAULT 'pending',
                request_date TEXT,
                payment_details TEXT
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS required_channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_url TEXT UNIQUE,
                added_date TEXT
            )
        ''')
        cursor.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", 
                       ("referral_bonus", str(REFERRAL_BONUS)))
        cursor.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", 
                       ("min_withdraw", str(MIN_WITHDRAW)))
        cursor.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", 
                       ("bot_status", "active"))
        self.conn.commit()
    
    # ----- Пользователи -----
    def get_user(self, user_id):
        cursor = self.conn.cursor()
        cursor.execute('SELECT * FROM users WHERE user_id = ?', (user_id,))
        return cursor.fetchone()
    
    def add_user(self, user_id, username, first_name, referred_by=None):
        referral_code = f"ref_{user_id}"
        registration_date = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor = self.conn.cursor()
        try:
            cursor.execute('''
                INSERT INTO users (user_id, username, first_name, referral_code, referred_by, registration_date)
                VALUES (?, ?, ?, ?, ?, ?)
            ''', (user_id, username, first_name, referral_code, referred_by, registration_date))
            self.conn.commit()
            return True
        except sqlite3.IntegrityError:
            cursor.execute('UPDATE users SET username = ? WHERE user_id = ?', (username, user_id))
            self.conn.commit()
            return False
    
    def update_subscription(self, user_id, status):
        cursor = self.conn.cursor()
        cursor.execute('UPDATE users SET is_subscribed = ? WHERE user_id = ?', (status, user_id))
        self.conn.commit()
    
    def add_balance(self, user_id, amount):
        cursor = self.conn.cursor()
        cursor.execute('UPDATE users SET balance = balance + ? WHERE user_id = ?', (amount, user_id))
        self.conn.commit()
    
    def add_withdrawn(self, user_id, amount):
        cursor = self.conn.cursor()
        cursor.execute('UPDATE users SET withdrawn = withdrawn + ? WHERE user_id = ?', (amount, user_id))
        self.conn.commit()
    
    def ban_user(self, user_id):
        cursor = self.conn.cursor()
        cursor.execute('UPDATE users SET is_banned = 1 WHERE user_id = ?', (user_id,))
        self.conn.commit()
    
    def unban_user(self, user_id):
        cursor = self.conn.cursor()
        cursor.execute('UPDATE users SET is_banned = 0 WHERE user_id = ?', (user_id,))
        self.conn.commit()
    
    def get_all_users(self):
        cursor = self.conn.cursor()
        cursor.execute('SELECT user_id, first_name, username FROM users')
        return cursor.fetchall()
    
    def get_referrals_count(self, user_id):
        cursor = self.conn.cursor()
        cursor.execute('SELECT COUNT(*) FROM users WHERE referred_by = ?', (user_id,))
        return cursor.fetchone()[0]
    
    def get_user_by_username(self, username):
        cursor = self.conn.cursor()
        cursor.execute('SELECT user_id, username, first_name FROM users WHERE username = ?', (username,))
        return cursor.fetchone()
    
    def get_inviter_info(self, referred_by):
        if not referred_by:
            return None
        return self.get_user(referred_by)
    
    # ----- Админы -----
    def is_admin(self, user_id):
        cursor = self.conn.cursor()
        cursor.execute('SELECT 1 FROM admins WHERE user_id = ?', (user_id,))
        return cursor.fetchone() is not None
    
    def add_admin(self, user_id, username=None):
        added_date = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor = self.conn.cursor()
        try:
            cursor.execute('''
                INSERT INTO admins (user_id, username, added_date)
                VALUES (?, ?, ?)
            ''', (user_id, username, added_date))
            self.conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False
    
    def remove_admin(self, user_id):
        cursor = self.conn.cursor()
        cursor.execute('DELETE FROM admins WHERE user_id = ?', (user_id,))
        self.conn.commit()
    
    def get_all_admins(self):
        cursor = self.conn.cursor()
        cursor.execute('SELECT user_id, username FROM admins')
        return cursor.fetchall()
    
    # ----- Реферальная система -----
    def add_referral_click(self, referrer_id, ip):
        click_date = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor = self.conn.cursor()
        cursor.execute('''
            INSERT INTO referral_clicks (referrer_id, click_date, ip_address)
            VALUES (?, ?, ?)
        ''', (referrer_id, click_date, ip))
        cursor.execute('UPDATE users SET total_clicks = total_clicks + 1 WHERE user_id = ?', (referrer_id,))
        self.conn.commit()
    
    def get_top_users(self, period):
        cursor = self.conn.cursor()
        if period == 'day':
            sql = "datetime('now', '-1 day')"
        elif period == 'week':
            sql = "datetime('now', '-7 days')"
        elif period == 'month':
            sql = "datetime('now', '-30 days')"
        else:
            sql = "'2000-01-01'"
        cursor.execute(f'''
            SELECT u.user_id, u.username, u.first_name, COUNT(DISTINCT ru.user_id) as referral_count
            FROM users u
            LEFT JOIN users ru ON u.user_id = ru.referred_by
                AND ru.registration_date >= {sql}
            GROUP BY u.user_id
            ORDER BY referral_count DESC
            LIMIT 10
        ''')
        return cursor.fetchall()
    
    # ----- Заявки на вывод -----
    def create_withdraw_request(self, user_id, amount, payment_details):
        request_date = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor = self.conn.cursor()
        cursor.execute('''
            INSERT INTO withdraw_requests (user_id, amount, request_date, payment_details)
            VALUES (?, ?, ?, ?)
        ''', (user_id, amount, request_date, payment_details))
        self.conn.commit()
        return cursor.lastrowid
    
    def get_pending_withdrawals(self):
        cursor = self.conn.cursor()
        cursor.execute('SELECT * FROM withdraw_requests WHERE status = "pending"')
        return cursor.fetchall()
    
    def update_withdraw_status(self, request_id, status):
        cursor = self.conn.cursor()
        cursor.execute('UPDATE withdraw_requests SET status = ? WHERE id = ?', (status, request_id))
        self.conn.commit()
    
    # ----- Настройки -----
    def get_setting(self, key):
        cursor = self.conn.cursor()
        cursor.execute('SELECT value FROM settings WHERE key = ?', (key,))
        result = cursor.fetchone()
        return result[0] if result else None
    
    def set_setting(self, key, value):
        cursor = self.conn.cursor()
        cursor.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)', (key, value))
        self.conn.commit()
    
    # ----- Каналы подписки -----
    def add_channel(self, channel_url):
        added_date = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cursor = self.conn.cursor()
        try:
            cursor.execute('''
                INSERT INTO required_channels (channel_url, added_date)
                VALUES (?, ?)
            ''', (channel_url, added_date))
            self.conn.commit()
            return True
        except sqlite3.IntegrityError:
            return False
    
    def remove_channel(self, channel_url):
        cursor = self.conn.cursor()
        cursor.execute('DELETE FROM required_channels WHERE channel_url = ?', (channel_url,))
        self.conn.commit()
    
    def get_channels(self):
        cursor = self.conn.cursor()
        cursor.execute('SELECT channel_url FROM required_channels')
        return [row[0] for row in cursor.fetchall()]

db = Database(DB_NAME)
maintenance_violations = defaultdict(int)

# ================ АВТОДОБАВЛЕНИЕ ПЕРВОГО АДМИНА ================
if not db.is_admin(FIRST_ADMIN_ID):
    if not db.get_user(FIRST_ADMIN_ID):
        db.add_user(FIRST_ADMIN_ID, None, "Main Admin")
    db.add_admin(FIRST_ADMIN_ID, "Main Admin")
    logger.info(f"✅ Первый администратор {FIRST_ADMIN_ID} добавлен автоматически.")

class MaintenanceMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if user is None:
            return await handler(event, data)

        if db.get_setting("bot_status") != "maintenance":
            return await handler(event, data)

        if db.is_admin(user.id):
            return await handler(event, data)

        if isinstance(event, Message):
            maintenance_violations[user.id] += 1
            tries = maintenance_violations[user.id]

            if tries >= MAINTENANCE_BAN_LIMIT:
                if not db.get_user(user.id):
                    db.add_user(user.id, user.username, user.first_name)
                db.ban_user(user.id)
                maintenance_violations.pop(user.id, None)
                await event.answer(
                    f"{MAINTENANCE_WARNING_TEXT}\n"
                    f"Вы отправили {MAINTENANCE_BAN_LIMIT} сообщений во время техработ и были забанены."
                )
                return

            await event.answer(
                f"{MAINTENANCE_WARNING_TEXT}\n"
                f"Нарушение: {tries}/{MAINTENANCE_BAN_LIMIT}"
            )
        elif isinstance(event, CallbackQuery):
            await event.answer(MAINTENANCE_WARNING_TEXT, show_alert=True)
        return

maintenance_middleware = MaintenanceMiddleware()
dp.message.outer_middleware(maintenance_middleware)
dp.callback_query.outer_middleware(maintenance_middleware)

class ConsoleTrafficMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if user:
            if isinstance(event, Message):
                _console_log(
                    f"[USER {user.id} @{user.username or '-'}] message: {_shorten_text(event.text)}"
                )
            elif isinstance(event, CallbackQuery):
                _console_log(
                    f"[USER {user.id} @{user.username or '-'}] callback: {_shorten_text(event.data)}"
                )
        return await handler(event, data)

traffic_middleware = ConsoleTrafficMiddleware()
dp.message.outer_middleware(traffic_middleware)
dp.callback_query.outer_middleware(traffic_middleware)

@dp.error()
async def global_error_handler(event):
    logger.exception("Unhandled update error: %s", event.exception)
    return True

# ================ СОСТОЯНИЯ FSM ================
class WithdrawStates(StatesGroup):
    waiting_for_details = State()

class AdminStates(StatesGroup):
    waiting_for_subscription = State()
    waiting_for_balance = State()
    waiting_for_user_search = State()
    waiting_for_broadcast = State()
    waiting_for_channel_add = State()
    waiting_for_referral_bonus = State()
    waiting_for_min_withdraw = State()

# ================ КЛАВИАТУРЫ ================
def get_main_keyboard(user_id: int) -> ReplyKeyboardMarkup:
    keyboard = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="👤 Личный кабинет"), KeyboardButton(text="🔗 Реферальная ссылка")],
            [KeyboardButton(text="🏆 Топ участников"), KeyboardButton(text="📊 Статистика")]
        ],
        resize_keyboard=True
    )
    keyboard.keyboard.append([KeyboardButton(text="🔞 Онлайн секас")])
    if db.is_admin(user_id):
        keyboard.keyboard.append([KeyboardButton(text="⚙️ Админ панель")])
    return keyboard

def get_admin_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📢 Рассылка по юзерам")],
            [KeyboardButton(text="👥 Управление пользователями")],
            [KeyboardButton(text="👑 Управление админами")],
            [KeyboardButton(text="💰 Изменение стоимости реферала")],
            [KeyboardButton(text="📋 Текущие заявки на вывод")],
            [KeyboardButton(text="💳 Изменение мин. суммы вывода")],
            [KeyboardButton(text="📢 Добавление каналов в подписку")],
            [KeyboardButton(text="🛠 Постановка бота на техработы")],
            [KeyboardButton(text="🔙 Назад")]
        ],
        resize_keyboard=True
    )

def get_user_management_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🔍 Поиск пользователя")],
            [KeyboardButton(text="🚫 Забанить пользователя")],
            [KeyboardButton(text="✅ Разбанить пользователя")],
            [KeyboardButton(text="💰 Изменить баланс")],
            [KeyboardButton(text="🔙 Назад в админку")]
        ],
        resize_keyboard=True
    )

def get_back_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="🔙 Назад")]],
        resize_keyboard=True
    )

def get_subscription_keyboard() -> InlineKeyboardMarkup:
    channels = db.get_channels() or REQUIRED_CHANNELS
    inline_keyboard = []
    for channel in channels:
        inline_keyboard.append([InlineKeyboardButton(
            text="📢 Перейти на канал",
            url=f"https://t.me/{channel.replace('@', '')}"
        )])
    inline_keyboard.append([InlineKeyboardButton(
        text="✅ Проверить подписку",
        callback_data="check_subscription"
    )])
    return InlineKeyboardMarkup(inline_keyboard=inline_keyboard)

# ================ ПРОВЕРКА ПОДПИСКИ ================
async def check_all_subscriptions(user_id: int) -> bool:
    channels = db.get_channels() or REQUIRED_CHANNELS
    for channel in channels:
        try:
            member = await bot.get_chat_member(chat_id=channel, user_id=user_id)
            if member.status not in ['member', 'administrator', 'creator']:
                return False
        except:
            continue
    return True

# ================ КОМАНДА СТАРТ ================
@dp.message(Command("start"))
async def start_command(message: Message):
    user_id = message.from_user.id
    username = message.from_user.username
    first_name = message.from_user.first_name

    user = db.get_user(user_id)
    if user and user[10] == 1:
        await message.answer("⛔️ Вы забанены в боте.")
        return

    args = message.text.split()
    referrer_id = None
    valid_referrer_id = None
    if len(args) > 1 and args[1].startswith('ref_'):
        try:
            referrer_id = int(args[1].replace('ref_', ''))
            if referrer_id != user_id and db.get_user(referrer_id):
                valid_referrer_id = referrer_id
        except:
            pass

    # Save referred_by on first registration so referral stats are counted correctly.
    db.add_user(user_id, username, first_name, referred_by=valid_referrer_id)

    if valid_referrer_id and not user:
        db.add_referral_click(valid_referrer_id, "telegram")
        bonus = float(db.get_setting("referral_bonus"))
        db.add_balance(valid_referrer_id, bonus)
        try:
            await bot.send_message(
                valid_referrer_id,
                f"🎉 По вашей ссылке зарегистрировался {first_name}!\n💰 Вам начислено {bonus} ₽!"
            )
        except:
            pass

    is_subscribed = await check_all_subscriptions(user_id)
    if not is_subscribed:
        channels_text = "каналы" if len(db.get_channels()) > 1 else "канал"
        await message.answer(
            f"❕ Для использования бота подпишитесь на {channels_text}:",
            reply_markup=get_subscription_keyboard()
        )
    else:
        db.update_subscription(user_id, 1)
        await message.answer(
            f"👋 Добро пожаловать, {first_name}!",
            reply_markup=get_main_keyboard(user_id)
        )

# ================ ПРОВЕРКА ПОДПИСКИ (CALLBACK) ================
@dp.callback_query(F.data == "check_subscription")
async def check_subscription_callback(callback: CallbackQuery):
    user_id = callback.from_user.id
    user = db.get_user(user_id)
    if user and user[10] == 1:
        await callback.message.edit_text("⛔️ Вы забанены в боте.")
        await callback.answer()
        return

    is_subscribed = await check_all_subscriptions(user_id)
    if is_subscribed:
        db.update_subscription(user_id, 1)
        await callback.message.edit_text(
            f"✅ Подписка подтверждена!\n\n👋 Добро пожаловать, {callback.from_user.first_name}!",
            reply_markup=None
        )
        await callback.message.answer(
            "Выберите действие:",
            reply_markup=get_main_keyboard(user_id)
        )
    else:
        await callback.answer("❌ Вы не подписались на каналы!", show_alert=True)
    await callback.answer()

# ================ ЛИЧНЫЙ КАБИНЕТ ================
@dp.message(F.text == "👤 Личный кабинет")
async def profile(message: Message):
    user_id = message.from_user.id

    user = db.get_user(user_id)
    if not user:
        await message.answer("❌ Ошибка. Нажми /start")
        return

    if user[10] == 1:
        await message.answer("⛔️ Вы забанены в боте.")
        return

    referrals = db.get_referrals_count(user_id)
    inviter = "Нет"
    if user[6]:
        inviter_info = db.get_user(user[6])
        if inviter_info:
            inviter = inviter_info[2] or f"ID: {user[6]}"

    text = (f"📝 Имя: {user[2]}\n"
            f"🆔 ID: <code>{user[0]}</code>\n\n"
            f"📭 На вывод: {user[3]} ₽\n"
            f"🗣 Партнёров приглашено: {referrals}\n"
            f"👥 Вас привёл: {inviter}\n"
            f"➖➖➖➖➖➖➖➖➖➖➖\n"
            f"🤑 Выведено: {user[4]} ₽")

    keyboard = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="💸 ВЫВОД")], [KeyboardButton(text="🔙 Назад")]],
        resize_keyboard=True
    )
    min_withdraw = float(db.get_setting("min_withdraw"))
    if user[3] < min_withdraw:
        keyboard = ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="🔙 Назад")]],
            resize_keyboard=True
        )

    await message.answer(text, parse_mode="HTML", reply_markup=keyboard)

# ================ РЕФЕРАЛЬНАЯ ССЫЛКА ================
@dp.message(F.text == "🔗 Реферальная ссылка")
async def referral_link(message: Message):
    user_id = message.from_user.id

    user = db.get_user(user_id)
    if not user:
        await message.answer("❌ Ошибка. Нажми /start")
        return
    if user[10] == 1:
        await message.answer("⛔️ Вы забанены в боте.")
        return

    bot_username = (await bot.me()).username
    link = f"https://t.me/{bot_username}?start={user[5]}"
    bonus = db.get_setting("referral_bonus")

    text = f"😉 За каждого реферала вы будете получать {bonus} ₽\n\n🔗 Ваша реферальная ссылка:\n<code>{link}</code>"

    keyboard = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📋 Скопировать ссылку")],
            [KeyboardButton(text="🔙 Назад")]
        ],
        resize_keyboard=True
    )
    await message.answer(text, parse_mode="HTML", reply_markup=keyboard)

@dp.message(F.text == "📋 Скопировать ссылку")
async def copy_link(message: Message):
    user_id = message.from_user.id
    user = db.get_user(user_id)
    if user:
        bot_username = (await bot.me()).username
        link = f"https://t.me/{bot_username}?start={user[5]}"
        await message.answer(f"<code>{link}</code>", parse_mode="HTML")

# ================ СТАТИСТИКА ================
@dp.message(F.text == "📊 Статистика")
async def user_stats(message: Message):
    user_id = message.from_user.id

    user = db.get_user(user_id)
    if not user:
        await message.answer("❌ Ошибка. Нажми /start")
        return
    if user[10] == 1:
        await message.answer("⛔️ Вы забанены в боте.")
        return

    referrals = db.get_referrals_count(user_id)
    inviter = "Нет"
    if user[6]:
        inviter_info = db.get_user(user[6])
        if inviter_info:
            inviter = inviter_info[2] or f"ID: {user[6]}"

    text = (f"📝 Имя: {user[2]}\n"
            f"🆔 ID: <code>{user[0]}</code>\n\n"
            f"📭 На вывод: {user[3]} ₽\n"
            f"🗣 Партнёров приглашено: {referrals}\n"
            f"👥 Вас привёл: {inviter}\n"
            f"➖➖➖➖➖➖➖➖➖➖➖\n"
            f"🤑 Выведено: {user[4]} ₽")

    await message.answer(text, parse_mode="HTML", reply_markup=get_back_keyboard())

# ================ ТОП УЧАСТНИКОВ ================
@dp.message(F.text == "🏆 Топ участников")
async def show_top(message: Message):
    user_id = message.from_user.id
    user = db.get_user(user_id)
    if user and user[10] == 1:
        await message.answer("⛔️ Вы забанены в боте.")
        return

    top_users = db.get_top_users("all")
    if top_users:
        text = "🏆 <b>Топ участников:</b>\n\n"
        for i, user_data in enumerate(top_users, 1):
            name = user_data[2] or f"ID: {user_data[0]}"
            if len(name) > 15:
                name = name[:12] + "..."
            text += f"{i}) {name} - {user_data[3]} рефералов\n"
    else:
        text = "📊 Пока нет участников"

    await message.answer(text, parse_mode="HTML", reply_markup=get_back_keyboard())

# ================ 18+ ================
@dp.message(F.text == "🔞 Онлайн секас")
async def adult_sticker(message: Message):
    user_id = message.from_user.id
    user = db.get_user(user_id)
    if user and user[10] == 1:
        await message.answer("⛔️ Вы забанены в боте.")
        return
    if RECROLL_GIF:
        try:
            await message.answer_animation(RECROLL_GIF)
        except Exception:
            await message.answer("❌ Не удалось отправить GIF. Проверьте RECROLL_GIF.")
    elif RECROLL_GIF_PATH and os.path.exists(RECROLL_GIF_PATH):
        try:
            await message.answer_animation(FSInputFile(RECROLL_GIF_PATH))
        except Exception:
            await message.answer("❌ Не удалось отправить файл recroll.")
    else:
        await message.answer("❌ GIF не настроен. Укажи RECROLL_GIF в коде.")
    await message.answer("Выберите действие:", reply_markup=get_main_keyboard(user_id))

# ================ ВЫВОД СРЕДСТВ ================
@dp.message(F.text == "💸 ВЫВОД")
async def withdraw_request(message: Message, state: FSMContext):
    user_id = message.from_user.id
    user = db.get_user(user_id)
    if not user or user[3] < float(db.get_setting("min_withdraw")):
        min_sum = db.get_setting("min_withdraw")
        await message.answer(f"❌ Недостаточно средств. Минимум для вывода: {min_sum} ₽")
        return
    if user[10] == 1:
        await message.answer("⛔️ Вы забанены в боте.")
        return

    await message.answer(
        f"💰 Введите реквизиты для вывода:\n\nДоступно: <b>{user[3]}</b> ₽",
        parse_mode="HTML"
    )
    await state.set_state(WithdrawStates.waiting_for_details)

@dp.message(WithdrawStates.waiting_for_details)
async def process_withdraw(message: Message, state: FSMContext):
    user_id = message.from_user.id
    payment_details = message.text
    user = db.get_user(user_id)
    if not user:
        await message.answer("❌ Ошибка. Нажми /start")
        await state.clear()
        return

    amount = user[3]
    db.create_withdraw_request(user_id, amount, payment_details)
    db.add_balance(user_id, -amount)
    db.add_withdrawn(user_id, amount)

    admins = db.get_all_admins()
    for admin_id, _ in admins:
        try:
            await bot.send_message(
                admin_id,
                f"💰 <b>Новая заявка на вывод!</b>\n\n"
                f"👤 Пользователь: {message.from_user.full_name}\n"
                f"🆔 ID: {user_id}\n"
                f"📛 Username: @{message.from_user.username}\n"
                f"💵 Сумма: {amount} ₽\n"
                f"📝 Реквизиты: {payment_details}",
                parse_mode="HTML"
            )
        except:
            pass

    await message.answer(
        f"✅ Заявка на вывод <b>{amount}</b> ₽ создана!\nОжидай обработки.",
        parse_mode="HTML",
        reply_markup=get_main_keyboard(user_id)
    )
    await state.clear()

# ================ АДМИН ПАНЕЛЬ ================
@dp.message(F.text == "⚙️ Админ панель")
async def admin_panel(message: Message):
    if not db.is_admin(message.from_user.id):
        await message.answer("⛔️ Доступ запрещен")
        return
    await message.answer(
        "⚙️ <b>Админ панель</b>\n\nВыбери действие:",
        parse_mode="HTML",
        reply_markup=get_admin_keyboard()
    )

# --- Рассылка ---
@dp.message(F.text == "📢 Рассылка по юзерам")
async def broadcast(message: Message, state: FSMContext):
    if not db.is_admin(message.from_user.id):
        return
    await message.answer("📢 Введите текст для рассылки:")
    await state.set_state(AdminStates.waiting_for_broadcast)

@dp.message(AdminStates.waiting_for_broadcast)
async def process_broadcast(message: Message, state: FSMContext):
    if not db.is_admin(message.from_user.id):
        await state.clear()
        return
    text = message.text
    users = db.get_all_users()
    sent = failed = 0
    status_msg = await message.answer(f"📤 Рассылка... 0/{len(users)}")
    for i, user in enumerate(users):
        try:
            await bot.send_message(user[0], text)
            sent += 1
        except:
            failed += 1
        if i % 10 == 0 or i == len(users)-1:
            try:
                await status_msg.edit_text(f"📤 Рассылка... {i}/{len(users)}")
            except:
                pass
    await status_msg.edit_text(f"✅ Рассылка завершена!\n📨 Отправлено: {sent}\n❌ Не доставлено: {failed}")
    await state.clear()

# --- Управление пользователями ---
@dp.message(F.text == "👥 Управление пользователями")
async def user_management(message: Message):
    if not db.is_admin(message.from_user.id):
        return
    await message.answer("👥 Управление пользователями:", reply_markup=get_user_management_keyboard())

@dp.message(F.text == "🔍 Поиск пользователя")
async def search_user(message: Message, state: FSMContext):
    if not db.is_admin(message.from_user.id):
        return
    await message.answer("🔍 Введите ID или username:")
    await state.set_state(AdminStates.waiting_for_user_search)

@dp.message(AdminStates.waiting_for_user_search)
async def process_user_search(message: Message, state: FSMContext):
    if not db.is_admin(message.from_user.id):
        await state.clear()
        return
    search = message.text.strip()
    if search.isdigit():
        user = db.get_user(int(search))
        if user:
            referrals = db.get_referrals_count(user[0])
            text = (f"📋 <b>Информация</b>\n"
                    f"🆔 ID: {user[0]}\n"
                    f"👤 Имя: {user[2]}\n"
                    f"📛 Username: @{user[1] or 'нет'}\n"
                    f"💰 Баланс: {user[3]} ₽\n"
                    f"💳 Выведено: {user[4]} ₽\n"
                    f"👥 Рефералов: {referrals}\n"
                    f"🔗 Переходов: {user[9]}\n"
                    f"✅ Подписка: {'Да' if user[8] else 'Нет'}\n"
                    f"🚫 Бан: {'Да' if user[10] else 'Нет'}")
            await message.answer(text, parse_mode="HTML")
        else:
            await message.answer("❌ Не найден")
    else:
        username = search.replace('@', '')
        user = db.get_user_by_username(username)
        if user:
            await message.answer(f"✅ Найден ID: <code>{user[0]}</code>", parse_mode="HTML")
        else:
            await message.answer("❌ Не найден")
    await state.clear()

# --- Бан / Разбан ---
@dp.message(F.text == "🚫 Забанить пользователя")
async def ban_user(message: Message, state: FSMContext):
    if not db.is_admin(message.from_user.id):
        return
    await message.answer("🚫 Введите ID пользователя:")
    await state.set_state("ban_user")

@dp.message(F.text == "✅ Разбанить пользователя")
async def unban_user(message: Message, state: FSMContext):
    if not db.is_admin(message.from_user.id):
        return
    await message.answer("✅ Введите ID пользователя:")
    await state.set_state("unban_user")

@dp.message(
    StateFilter("ban_user", "unban_user"),
    lambda message: db.is_admin(message.from_user.id) and message.text.isdigit()
)
async def process_ban_unban(message: Message, state: FSMContext):
    cur = await state.get_state()
    uid = int(message.text)
    if cur == "ban_user":
        db.ban_user(uid)
        await message.answer(f"✅ Пользователь {uid} забанен")
        try:
            await bot.send_message(uid, "⛔️ Вы забанены в боте.")
        except:
            pass
    elif cur == "unban_user":
        db.unban_user(uid)
        await message.answer(f"✅ Пользователь {uid} разбанен")
        try:
            await bot.send_message(uid, "✅ Вы разбанены.")
        except:
            pass
    await state.clear()

# --- Изменение баланса админом ---
@dp.message(F.text == "💰 Изменить баланс")
async def change_balance_admin(message: Message, state: FSMContext):
    if not db.is_admin(message.from_user.id):
        return
    await message.answer(
        "💰 Введите ID и сумму через пробел:\nПример: <code>123456789 100</code>",
        parse_mode="HTML"
    )
    await state.set_state(AdminStates.waiting_for_balance)

@dp.message(AdminStates.waiting_for_balance)
async def process_balance_change_admin(message: Message, state: FSMContext):
    if not db.is_admin(message.from_user.id):
        await state.clear()
        return
    try:
        parts = message.text.split()
        if len(parts) != 2 or not parts[0].isdigit():
            await message.answer("❌ Неверный формат")
            return
        uid, amount = int(parts[0]), float(parts[1])
        user = db.get_user(uid)
        if not user:
            await message.answer("❌ Пользователь не найден")
            await state.clear()
            return
        db.add_balance(uid, amount)
        await message.answer(
            f"✅ Баланс {uid} изменён на {amount} ₽\nТекущий: {user[3] + amount} ₽"
        )
        if amount > 0:
            try:
                await bot.send_message(uid, f"💰 Вам начислено {amount} ₽!")
            except:
                pass
    except Exception as e:
        await message.answer(f"❌ Ошибка: {e}")
    await state.clear()

# --- Изменение стоимости реферала ---
@dp.message(F.text == "💰 Изменение стоимости реферала")
async def change_referral_bonus(message: Message, state: FSMContext):
    if not db.is_admin(message.from_user.id):
        return
    cur = db.get_setting("referral_bonus")
    await message.answer(f"💰 Текущая стоимость: {cur} ₽\nВведите новую:")
    await state.set_state(AdminStates.waiting_for_referral_bonus)

@dp.message(AdminStates.waiting_for_referral_bonus)
async def process_referral_bonus(message: Message, state: FSMContext):
    if not db.is_admin(message.from_user.id):
        await state.clear()
        return
    try:
        new = float(message.text)
        db.set_setting("referral_bonus", str(new))
        await message.answer(f"✅ Стоимость изменена на {new} ₽")
    except:
        await message.answer("❌ Введите число")
    await state.clear()

# --- Изменение мин. суммы вывода ---
@dp.message(F.text == "💳 Изменение мин. суммы вывода")
async def change_min_withdraw(message: Message, state: FSMContext):
    if not db.is_admin(message.from_user.id):
        return
    cur = db.get_setting("min_withdraw")
    await message.answer(f"💳 Текущий минимум: {cur} ₽\nВведите новый:")
    await state.set_state(AdminStates.waiting_for_min_withdraw)

@dp.message(AdminStates.waiting_for_min_withdraw)
async def process_min_withdraw(message: Message, state: FSMContext):
    if not db.is_admin(message.from_user.id):
        await state.clear()
        return
    try:
        new = float(message.text)
        db.set_setting("min_withdraw", str(new))
        await message.answer(f"✅ Минимум изменён на {new} ₽")
    except:
        await message.answer("❌ Введите число")
    await state.clear()

# --- Заявки на вывод ---
@dp.message(F.text == "📋 Текущие заявки на вывод")
async def view_withdrawals(message: Message):
    if not db.is_admin(message.from_user.id):
        return
    withdrawals = db.get_pending_withdrawals()
    if not withdrawals:
        await message.answer("📋 Нет активных заявок")
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[])
    for w in withdrawals:
        user = db.get_user(w[1])
        kb.inline_keyboard.append([InlineKeyboardButton(
            text=f"#{w[0]} | {user[2]} | {w[2]} ₽",
            callback_data=f"withdraw_{w[0]}"
        )])
    await message.answer(f"📋 Заявок: {len(withdrawals)}", reply_markup=kb)

@dp.callback_query(lambda c: c.data.startswith('withdraw_'))
async def process_withdrawal(callback: CallbackQuery):
    if not db.is_admin(callback.from_user.id):
        await callback.answer("⛔️ Доступ запрещен", show_alert=True)
        return
    req_id = int(callback.data.split('_')[1])
    w = db.conn.cursor().execute('SELECT * FROM withdraw_requests WHERE id = ?', (req_id,)).fetchone()
    if not w:
        await callback.answer("❌ Заявка не найдена", show_alert=True)
        return
    user = db.get_user(w[1])
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"confirm_withdraw_{req_id}"),
         InlineKeyboardButton(text="❌ Отклонить", callback_data=f"reject_withdraw_{req_id}")]
    ])
    text = (f"<b>Заявка #{req_id}</b>\n"
            f"👤 {user[2]}\n"
            f"🆔 {user[0]}\n"
            f"💰 {w[2]} ₽\n"
            f"📝 {w[5]}\n"
            f"📅 {w[4]}")
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()

@dp.callback_query(lambda c: c.data.startswith('confirm_withdraw_'))
async def confirm_withdrawal(callback: CallbackQuery):
    if not db.is_admin(callback.from_user.id):
        return
    req_id = int(callback.data.split('_')[2])
    db.update_withdraw_status(req_id, 'completed')
    w = db.conn.cursor().execute('SELECT * FROM withdraw_requests WHERE id = ?', (req_id,)).fetchone()
    try:
        await bot.send_message(w[1], f"✅ Ваша заявка на {w[2]} ₽ одобрена!")
    except:
        pass
    await callback.message.edit_text("✅ Заявка подтверждена")
    await callback.answer()

@dp.callback_query(lambda c: c.data.startswith('reject_withdraw_'))
async def reject_withdrawal(callback: CallbackQuery):
    if not db.is_admin(callback.from_user.id):
        return
    req_id = int(callback.data.split('_')[2])
    db.update_withdraw_status(req_id, 'rejected')
    w = db.conn.cursor().execute('SELECT * FROM withdraw_requests WHERE id = ?', (req_id,)).fetchone()
    db.add_balance(w[1], w[2])
    try:
        await bot.send_message(w[1], f"❌ Заявка на {w[2]} ₽ отклонена, средства возвращены.")
    except:
        pass
    await callback.message.edit_text("❌ Заявка отклонена")
    await callback.answer()

# --- Управление админами (добавление/удаление) ---
@dp.message(F.text == "👑 Управление админами")
async def admin_management(message: Message):
    if not db.is_admin(message.from_user.id):
        return
    admins = db.get_all_admins()
    admins_list = "\n".join([f"• {a[1]} (ID: {a[0]})" for a in admins]) if admins else "• Нет админов"
    kb = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="➕ Добавить админа")],
            [KeyboardButton(text="➖ Удалить админа")],
            [KeyboardButton(text="🔙 Назад в админку")]
        ],
        resize_keyboard=True
    )
    await message.answer(
        f"👑 <b>Управление администраторами</b>\n\nТекущие админы:\n{admins_list}",
        parse_mode="HTML",
        reply_markup=kb
    )

@dp.message(F.text == "➕ Добавить админа")
async def add_admin(message: Message, state: FSMContext):
    if not db.is_admin(message.from_user.id):
        return
    await message.answer("➕ Введите ID или @username пользователя (он должен быть в базе users):")
    await state.set_state("add_admin")

@dp.message(F.text == "➖ Удалить админа")
async def remove_admin(message: Message, state: FSMContext):
    if not db.is_admin(message.from_user.id):
        return
    await message.answer("➖ Введите ID админа для удаления:")
    await state.set_state("remove_admin")

@dp.message(F.text == "🔙 Назад в админку")
async def back_to_admin_panel(message: Message, state: FSMContext):
    if not db.is_admin(message.from_user.id):
        return
    if await state.get_state():
        await state.clear()
    await message.answer(
        "⚙️ <b>Админ панель</b>\n\nВыбери действие:",
        parse_mode="HTML",
        reply_markup=get_admin_keyboard()
    )

@dp.message(StateFilter("add_admin", "remove_admin"), lambda msg: db.is_admin(msg.from_user.id))
async def process_admin_change(message: Message, state: FSMContext):
    cur = await state.get_state()
    if cur == "add_admin":
        inp = message.text.strip()
        target_id = None
        target_username = None

        if inp.startswith('@'):
            username = inp[1:]
            user = db.get_user_by_username(username)
            if user:
                target_id = user[0]
                target_username = user[1]
            else:
                await message.answer("❌ Пользователь с таким username не найден в таблице users")
                await state.clear()
                return
        elif inp.isdigit():
            target_id = int(inp)
            user = db.get_user(target_id)
            if user:
                target_username = user[1]
            else:
                await message.answer("❌ Пользователь с таким ID не найден в таблице users")
                await state.clear()
                return
        else:
            await message.answer("❌ Неверный формат. Введите ID или @username")
            await state.clear()
            return

        if db.is_admin(target_id):
            await message.answer("❌ Этот пользователь уже является админом")
        else:
            if db.add_admin(target_id, target_username):
                await message.answer(f"✅ Админ {target_username or target_id} добавлен")
                try:
                    await bot.send_message(target_id, "👑 Вас назначили администратором бота!")
                except:
                    pass
            else:
                await message.answer("❌ Не удалось добавить админа")
        await state.clear()

    elif cur == "remove_admin":
        try:
            rid = int(message.text.strip())
            if not db.is_admin(rid):
                await message.answer("❌ Пользователь не является админом")
            else:
                db.remove_admin(rid)
                await message.answer(f"✅ Админ {rid} удалён")
                try:
                    await bot.send_message(rid, "👑 Вы удалены из администраторов.")
                except:
                    pass
        except ValueError:
            await message.answer("❌ Введите числовой ID")
        await state.clear()

# --- Управление каналами подписки ---
@dp.message(F.text == "📢 Добавление каналов в подписку")
async def channel_menu(message: Message):
    if not db.is_admin(message.from_user.id):
        return
    channels = db.get_channels()
    txt = "\n".join([f"• {ch}" for ch in channels]) if channels else "• Каналы не добавлены"
    kb = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="➕ Добавить канал")],
            [KeyboardButton(text="➖ Удалить канал")],
            [KeyboardButton(text="🔙 Назад в админку")]
        ],
        resize_keyboard=True
    )
    await message.answer(
        f"📢 <b>Каналы для подписки</b>\n{txt}\n\nВсего: {len(channels)}",
        parse_mode="HTML",
        reply_markup=kb
    )

@dp.message(F.text == "➕ Добавить канал")
async def add_channel(message: Message, state: FSMContext):
    if not db.is_admin(message.from_user.id):
        return
    await message.answer("➕ Введите username канала (например @channel):")
    await state.set_state(AdminStates.waiting_for_channel_add)

@dp.message(AdminStates.waiting_for_channel_add)
async def process_add_channel(message: Message, state: FSMContext):
    if not db.is_admin(message.from_user.id):
        await state.clear()
        return
    ch = message.text.strip()
    if not ch.startswith('@'):
        ch = '@' + ch
    if db.add_channel(ch):
        await message.answer(f"✅ Канал {ch} добавлен")
    else:
        await message.answer(f"❌ Канал {ch} уже существует")
    await state.clear()

@dp.message(F.text == "➖ Удалить канал")
async def remove_channel_menu(message: Message):
    if not db.is_admin(message.from_user.id):
        return
    channels = db.get_channels()
    if not channels:
        await message.answer("❌ Нет каналов")
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[])
    for ch in channels:
        kb.inline_keyboard.append([InlineKeyboardButton(text=f"❌ {ch}", callback_data=f"remove_channel_{ch}")])
    kb.inline_keyboard.append([InlineKeyboardButton(text="🔙 Отмена", callback_data="cancel_remove_channel")])
    await message.answer("Выберите канал для удаления:", reply_markup=kb)

@dp.callback_query(lambda c: c.data.startswith('remove_channel_'))
async def process_remove_channel(callback: CallbackQuery):
    if not db.is_admin(callback.from_user.id):
        await callback.answer("⛔️ Доступ запрещен", show_alert=True)
        return
    ch = callback.data.replace('remove_channel_', '')
    db.remove_channel(ch)
    await callback.message.edit_text(f"✅ Канал {ch} удалён")
    await callback.answer()

@dp.callback_query(F.data == "cancel_remove_channel")
async def cancel_remove_channel(callback: CallbackQuery):
    await callback.message.edit_text("❌ Удаление отменено")
    await callback.answer()

# --- Технические работы ---
@dp.message(F.text == "🛠 Постановка бота на техработы")
async def toggle_maintenance(message: Message):
    if not db.is_admin(message.from_user.id):
        return
    cur = db.get_setting("bot_status")
    if cur == "active":
        db.set_setting("bot_status", "maintenance")
        users = db.get_all_users()
        notify_text = "🛠 Бот временно переведен в режим техработ. Пожалуйста, попробуйте позже."
        sent = 0
        failed = 0
        for user_id, _, _ in users:
            try:
                await bot.send_message(user_id, notify_text)
                sent += 1
            except:
                failed += 1
        await message.answer(
            f"🛠 Бот переведён в режим техработ\n📣 Рассылка отправлена: {sent}\n❌ Не доставлено: {failed}"
        )
    else:
        db.set_setting("bot_status", "active")
        await message.answer("✅ Бот снова активен")

# ================ КНОПКА НАЗАД ================
@dp.message(F.text.startswith("🔙 Назад"))
async def back_handler(message: Message, state: FSMContext):
    user_id = message.from_user.id
    current_state = await state.get_state()

    if current_state:
        await state.clear()
        await message.answer("⏺ Действие отменено.")

    user = db.get_user(user_id)
    if user and user[10] == 1:
        await message.answer("⛔️ Вы забанены в боте.")
        return

    if "в админку" in message.text.lower():
        if not db.is_admin(user_id):
            await message.answer("⛔️ Доступ запрещен")
            return
        await message.answer(
            "⚙️ <b>Админ панель</b>\n\nВыбери действие:",
            parse_mode="HTML",
            reply_markup=get_admin_keyboard()
        )
        return

    await message.answer(
        "Главное меню:",
        reply_markup=get_main_keyboard(user_id)
    )

# ================ ЗАПУСК ================
async def main():
    # Ignore updates that were sent while bot was offline.
    await bot.delete_webhook(drop_pending_updates=True)

    logger.info("=" * 50)
    logger.info("Бот запущен и готов к работе!")
    logger.info(f"📢 Каналы: {', '.join(db.get_channels()) or 'не настроены'}")
    logger.info("📊 База данных: referral_bot.db")
    logger.info("🚀 Нажми Ctrl+C для остановки")
    logger.info("=" * 50)

    print("🤖 Бот запущен и готов к работе!")
    print(f"📢 Каналы для подписки: {', '.join(db.get_channels()) or 'не настроены'}")
    print("📊 База данных: referral_bot.db")
    print("🚀 Нажми Ctrl+C для остановки")

    await dp.start_polling(bot)

if __name__ == '__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("🛑 Бот остановлен пользователем")
        print("\n🛑 Бот остановлен")
    except Exception as e:
        logger.critical(f"Критическая ошибка: {e}", exc_info=True)
        print(f"\n❌ Критическая ошибка: {e}")
