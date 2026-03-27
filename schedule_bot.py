#!/usr/bin/env python
# -*- coding: utf-8 -*-

# make shift breaks from telegram

import asyncio
import atexit
from datetime import datetime, timedelta, date
import json
import logging
import os
import requests
import sys
import time
from typing import Dict, Union, Any, Optional

from dotenv import load_dotenv
from telegram import Update, ReplyKeyboardMarkup
from telegram.error import NetworkError, TimedOut, TelegramError, Conflict
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, ConversationHandler, filters
from telegram.request import HTTPXRequest


ENV_FILE = "/run/secrets/private/environment"

if os.path.exists(ENV_FILE):
    load_dotenv(dotenv_path=ENV_FILE, override=True)
else:
    raise RuntimeError(f"Environment file not found: {ENV_FILE}")

API_BASE_URL = os.environ["SCHEDULE_API_URL"].rstrip("/")
API_TOKEN = os.getenv("API_TOKEN")
API_USER = os.getenv("API_USER")
API_PASSWORD = os.getenv("API_PASSWORD")
BOT_TOKEN = os.getenv("BOT_TOKEN")
SCHEDULE_API_USERS_FILE = os.getenv("SCHEDULE_API_USERS_FILE")
LOG_CHATID = int(os.getenv("LOG_CHATID", 0))

CONNECT_TIMEOUT = 10
READ_TIMEOUT = 60

CHOOSING, TYPING_REPLY = 0, 1
BREAKS_BTN, STATUS_BTN, HELP_BTN, DONE_BTN = "/breaks", "/status", "/help", "Отправить и закончить"
END_STR = "🏁"
RESTART_REQUESTED = False

def init():
    global logger
    logger = logging.getLogger(__name__)

    format = '%(lineno)d %(levelname)s - %(message)s'
    log_path = os.getenv('log_path')
    file_handler = logging.FileHandler(filename=f"{log_path}{os.path.basename(__file__).split('.')[0]}.log", mode='a')
    stdout_handler = logging.StreamHandler(stream=sys.stdout)
    handlers = [file_handler, stdout_handler]
    logging.basicConfig(
        format=format,
        level=logging.WARNING,
        handlers=handlers
    )

    os.getpid()
    outputFile = open(f'{__file__}.pid', "w")
    pid = str(os.getpid())
    outputFile.write(pid)
    outputFile.close()

    global global_dayoff
    global_dayoff = -1

    global last_ok
    last_ok = time.time()

def api_get(action: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    url = f"{API_BASE_URL}?action={action}"
    auth = (API_USER, API_PASSWORD) if API_USER and API_PASSWORD else None

    resp = requests.get(
        url,
        headers={"X-API-Token": API_TOKEN},
        params=params or {},
        auth=auth,
        timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
    )
    resp.raise_for_status()
    data = resp.json()

    if not data.get("ok"):
        raise RuntimeError(f"API GET failed: {data}")

    return data

def api_post(action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    url = f"{API_BASE_URL}?action={action}"
    auth = (API_USER, API_PASSWORD) if API_USER and API_PASSWORD else None

    resp = requests.post(
        url,
        headers={
            "X-API-Token": API_TOKEN,
            "Content-Type": "application/json; charset=utf-8",
        },
        data=json.dumps(payload, ensure_ascii=False),
        auth=auth,
        timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
    )
    resp.raise_for_status()
    data = resp.json()

    if not data.get("ok"):
        raise RuntimeError(f"API POST failed: {data}")

    return data

async def error_handler(update, context):
    if isinstance(context.error, Conflict):
        logger.warning("Polling conflict, restarting")
    else:
        logger.exception("Unhandled error")

async def safe_reply(message, text, attempts=5, **kwargs) -> bool:
    for attempt in range(1, attempts + 1):
        try:
            await message.reply_text(text, **kwargs)
            logger.warning(f"Reply sent successfully on attempt {attempt}")
            return True
        except (TimedOut, NetworkError) as e:
            logger.error("Reply failed on attempt %s: %s", attempt, e)
            if attempt == attempts:
                return False
            await asyncio.sleep(2)
    return False

def show_status(user_data: Dict[str, str]) -> str:
    if user_data:
        facts = [f"{key} на {value} мин." for key, value in user_data.items()]
        return "\n".join(facts).join(["\n", "\n"])
    else:
        return " "

def auth_user(id) -> Union[dict, bool, None]:
    if not os.path.isfile(SCHEDULE_API_USERS_FILE):
        return False
    with open(SCHEDULE_API_USERS_FILE) as json_file:
        auth_users = json.load(json_file)

    if str(id) in auth_users:
        user = auth_users[str(id)]
    else:
        user = None

    return user

def short_name(name: str) -> str:
    names = name.split(' ')
    return f'{names[0]} {names[1][0]}.{names[2][0]}.'

def get_dayoff() -> int:
    global global_dayoff

    if global_dayoff < 0:
        data = api_get("get_dayoff", {"date": date.today().isoformat()})
        global_dayoff = 1 if data["dayoff"] else 0

    return global_dayoff

def get_shift(branch: str = "volga") -> Dict:
    data = api_get("get_shift", {"branch": branch})
    return data["shift"]

def get_breaks(branch: str = "volga") -> Dict:
    data = api_get("get_breaks", {"branch": branch})
    return data["breaks"]

def save_breaks(data: dict, user: str) -> None:
    global shift

    if not data:
        return

    now = datetime.strptime(datetime.now().strftime('%Y-%m-%d %H:%M'), '%Y-%m-%d %H:%M')

    for k, b in data.items():
        try:
            if int(b) > 0:
                to = now + timedelta(minutes=int(b))
                shift[k][1] = to.strftime('%Y-%m-%d %H:%M:%S')
            else:
                shift[k][1] = None
        except (KeyError, ValueError):
            logger.error(f'Key/Value error: {k}')

    items = []
    for full_name, leave_dt in shift.values():
        if leave_dt == 0:
            continue
        items.append({
            "name": full_name,
            "leave": leave_dt,
        })

    api_post("save_breaks", {
        "user": user,
        "items": items,
    })

def stop_branch(branch_code: str = '') -> str:
    data = api_post("stop_branch", {"branch": branch_code})
    return data["text"]

def start_branch(branch_code: str = '') -> str:
    data = api_post("start_branch", {"branch": branch_code})
    return data["text"]

async def bot(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if auth_user(update.effective_user.id) is None:
        logger.error(f'Unauth: {update.effective_user.id}')
        try:
            await safe_reply(update.message, "Unauthorized Access")
        except (TimedOut, NetworkError) as e:
            logger.warning(f"Reply failed: {e}")
        return ConversationHandler.END

    logger.warning(f'Bot: {auth_user(update.effective_user.id)["login"]}')

    try:
        command = update.message.text.split()
    except AttributeError:
        logger.error(f'Bot: AttributeError')
        ConversationHandler.END
        return

    if len(command) != 3:
        text = 'Неверный формат'
        logger.error(f'Bot: Wrong command {update.message.text}')
    elif command[1].lower() not in ['volga', 'ural', 'south', 'full']:
        text = 'Неизвестный МРФ'
        logger.error(f'Bot: Unknown branch {update.message.text}')
    elif command[2].lower() not in ['start', 'stop']:
        text = 'Неизвестная команда'
        logger.error(f'Bot: Unknown command {update.message.text}')
    else:
        if command[2].lower() == 'start':
            text = start_branch(command[1].lower())
        elif command[2].lower() == 'stop':
            text = stop_branch(command[1].lower())
        
    reply_keyboard = [[BREAKS_BTN, STATUS_BTN, HELP_BTN]]

    markup = ReplyKeyboardMarkup(reply_keyboard, resize_keyboard=True)
    try:
        await safe_reply(
            update.message, 
            text,
            reply_markup=markup,
        )
    except (TimedOut, NetworkError) as e:
        logger.warning(f"Reply failed: {e}")

    return ConversationHandler.END
 
async def breaks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if auth_user(update.effective_user.id) is None:
        logger.error(f'Unauth: {update.effective_user.id}')
        try:
            await safe_reply(update.message, "Unauthorized Access")
        except (TimedOut, NetworkError) as e:
            logger.warning(f"Reply failed: {e}")
        return ConversationHandler.END

    logger.warning(f'Start: {auth_user(update.effective_user.id)["login"]}')

    global shift
    shift = get_shift(auth_user(update.effective_user.id)["branch"])
    
    reply_keyboard = [[DONE_BTN]] + [[k] for k in shift.keys()]

    global markup
    markup = ReplyKeyboardMarkup(reply_keyboard, one_time_keyboard=True)
    await safe_reply(
        update.message,
        'Выберите сотрудника:',
        reply_markup=markup,
    )
    return CHOOSING

async def help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if auth_user(update.effective_user.id) is None:
        logger.error(f'Unauth: {update.effective_user.id}')
        await safe_reply(update.message, "Unauthorized Access")
        return ConversationHandler.END

    logger.warning(f'Help: {auth_user(update.effective_user.id)["login"]}')

    text = '/status — информация о перерывах\n/breaks — добавление перерыва сотруднику\n/bot (volga|ural|south) stop — остановка бота для МРФ\n/bot (volga|ural|south) start — запуск бота\n/bot full stop — полная остановка бота'

    reply_keyboard = [[BREAKS_BTN, STATUS_BTN, HELP_BTN]]

    markup = ReplyKeyboardMarkup(reply_keyboard, resize_keyboard=True)
    await safe_reply(
        update.message, 
        text,
        reply_markup=markup,
    )
    return ConversationHandler.END

async def status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if auth_user(update.effective_user.id) is None:
        logger.error(f'Unauth: {update.effective_user.id}')
        await safe_reply(update.message, "Unauthorized Access")
        return ConversationHandler.END

    logger.warning(f'Status: {auth_user(update.effective_user.id)["login"]}')

    text = 'Перерывы:'
    for k, v in get_breaks(auth_user(update.effective_user.id)["branch"]).items():
        text += f"\n{k} до {v[1]}"

    reply_keyboard = [[BREAKS_BTN, STATUS_BTN, HELP_BTN]]

    markup = ReplyKeyboardMarkup(reply_keyboard, resize_keyboard=True)
    await safe_reply(
        update.message,
        text,
        reply_markup=markup,
    )
    return ConversationHandler.END

async def choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_data = context.user_data
    text = update.message.text

    logger.warning(f'Choice: "{text}" {auth_user(update.effective_user.id)["login"]}')

    if text not in shift:
        reply_keyboard = [[BREAKS_BTN, STATUS_BTN, HELP_BTN]]
        markup = ReplyKeyboardMarkup(reply_keyboard, resize_keyboard=True)
        await safe_reply(
            update.message,
            f"Неизвестный сотрудник: {text}",
            reply_markup=markup
        )
        logger.error(f'Invalid employee: {text}')
        user_data.clear()
        return ConversationHandler.END
    context.user_data["choice"] = text
    await safe_reply(update.message, f"{text} — перерыв в минутах?")

    return TYPING_REPLY

async def received_information(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    global markup
    user_data = context.user_data
    text = update.message.text

    logger.warning(f'Received: "{text}" {auth_user(update.effective_user.id)["login"]}')

    try:
        int(text)
    except ValueError:
        reply_keyboard = [[BREAKS_BTN, STATUS_BTN, HELP_BTN]]
        markup = ReplyKeyboardMarkup(reply_keyboard, resize_keyboard=True)
        try:
            await safe_reply(
                update.message,
                "Неверное число",
                reply_markup=markup
            )
        except (TimedOut, NetworkError) as e:
            logger.warning(f"Reply failed: {e}")
        logger.error(f'Invalid value: {text}')
        user_data.clear()
        return ConversationHandler.END
    
    category = user_data["choice"]
    user_data[category] = text
    del user_data["choice"]
    await safe_reply(update.message, f"{show_status(user_data)}", reply_markup=markup)

    return CHOOSING

async def done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    logger.warning(f'Done: {auth_user(update.effective_user.id)["login"]}')

    user_data = context.user_data

    if user_data:
        text = f'{show_status(user_data)}'
        save_breaks(user_data, auth_user(update.effective_user.id)['login'])
    else:
        text = f'{END_STR}'

    reply_keyboard = [[BREAKS_BTN, STATUS_BTN, HELP_BTN]]
    markup = ReplyKeyboardMarkup(reply_keyboard, resize_keyboard=True)
    await safe_reply(update.message, text, reply_markup=markup)
    user_data.clear()
    return ConversationHandler.END

async def restart(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global RESTART_REQUESTED

    user = auth_user(update.effective_user.id)
    if user is None:
        logger.error(f"Unauth: {update.effective_user.id}")
        await safe_reply(update.message, "Unauthorized Access")
        return

    logger.warning(f"Stop: {user['login']}")
    RESTART_REQUESTED = True

    await safe_reply(update.message, "Restarting...")

    context.application.stop_running()

async def notify_started(context):
    try:
        await context.bot.send_message(
            chat_id=LOG_CHATID,
            text="Schedule bot is running",
            disable_notification=True,
        )
    except (TimedOut, NetworkError) as e:
        logger.warning("Startup notification failes: %s", e)

def build_application() -> Application:
    request = HTTPXRequest(
        connection_pool_size=8,
        connect_timeout=30.0,
        read_timeout=60.0,
        write_timeout=60.0,
        pool_timeout=30.0,
    )

    get_updates_request = HTTPXRequest(
        connection_pool_size=2,
        connect_timeout=30.0,
        read_timeout=60.0,
        write_timeout=60.0,
        pool_timeout=30.0,
    )

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .request(request)
        .get_updates_request(get_updates_request)
        .build()
    )

    conv_handler = ConversationHandler(
        entry_points=[
            CommandHandler("start", help),
            CommandHandler("status", status),
            CommandHandler("help", help),
            CommandHandler("breaks", breaks),
            CommandHandler("bot", bot),
        ],
        states={
            CHOOSING: [
                MessageHandler(
                    filters.TEXT & ~(filters.COMMAND | filters.Regex(DONE_BTN)),
                    choice,
                )
            ],
            TYPING_REPLY: [
                MessageHandler(
                    filters.TEXT & ~(filters.COMMAND | filters.Regex(DONE_BTN)),
                    received_information,
                )
            ],
        },
        fallbacks=[
            MessageHandler(filters.Regex(DONE_BTN), done)
        ],
    )

    application.add_error_handler(error_handler)

    application.add_handler(CommandHandler("restart", restart))
    application.add_handler(conv_handler)

    application.job_queue.run_once(notify_started, when=5)

    return application

def main() -> None:
    global RESTART_REQUESTED

    try:
        RESTART_REQUESTED = False
        application = build_application()
        logger.warning("Starting polling")
        application.run_polling(allowed_updates=Update.ALL_TYPES)
        logger.warning("Polling stopped normally")

        if RESTART_REQUESTED:
            logger.warning("Restart completed, starting new application instance")
            sys.exit(1)

        sys.exit(0)

    except Exception as e:
        logger.exception("Fatal polling error: %s", e)
        sys.exit(1)


if __name__ == '__main__':
    init()

    logger.warning('Bot started')
    atexit.register(lambda: logger.warning('Bot stopped'))

    main()
