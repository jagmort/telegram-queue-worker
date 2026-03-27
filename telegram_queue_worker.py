#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import html
import json
import logging
import re
import os
import sys
import time
from typing import Any, Dict, List, Optional

import requests
from dotenv import load_dotenv

ENV_FILE = "/run/secrets/private/environment"

if os.path.exists(ENV_FILE):
    load_dotenv(dotenv_path=ENV_FILE, override=True)
else:
    raise RuntimeError(f"Environment file not found: {ENV_FILE}")

QUEUE_API_URL = os.environ["QUEUE_API_URL"].rstrip("/")
QUEUE_API_USER = os.environ.get("API_USER")
QUEUE_API_PASSWORD = os.environ.get("API_PASSWORD")
QUEUE_API_TOKEN = os.environ.get("API_TOKEN")
BOT_TOKEN = os.environ.get("BOT_TOKEN")

CONNECT_TIMEOUT = int(os.getenv("CONNECT_TIMEOUT", "10"))
READ_TIMEOUT = int(os.getenv("READ_TIMEOUT", "60"))
BATCH_SIZE = int(os.getenv("BATCH_SIZE", "50"))
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "30"))

PRE_RE = re.compile(r"^\s*<pre>(.*)</pre>\s*$", re.DOTALL)

logging.basicConfig(
    level=logging.INFO,
    format="%(lineno)d %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger(__name__)


def api_headers() -> Dict[str, str]:
    return {
        "X-API-Token": QUEUE_API_TOKEN,
        "Content-Type": "application/json; charset=utf-8",
    }


def queue_get(action: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    url = f"{QUEUE_API_URL}?action={action}"
    resp = requests.get(
        url,
        headers={"X-API-Token": QUEUE_API_TOKEN},
        params=params or {},
        auth=(QUEUE_API_USER, QUEUE_API_PASSWORD),
        timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Queue GET failed: {data}")
    return data


def queue_post(action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    url = f"{QUEUE_API_URL}?action={action}"
    resp = requests.post(
        url,
        headers=api_headers(),
        data=json.dumps(payload, ensure_ascii=False),
        auth=(QUEUE_API_USER, QUEUE_API_PASSWORD),
        timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Queue POST failed: {data}")
    return data

def split_plain_text(text: str, max_len: int = 3800) -> List[str]:
    """
    Режет текст на части, предпочитая границы по \n, потом по пробелу.
    """
    if len(text) <= max_len:
        return [text]

    parts: List[str] = []
    rest = text

    while len(rest) > max_len:
        chunk = rest[:max_len]

        split_pos = chunk.rfind("\n")
        if split_pos < max_len // 2:
            split_pos = chunk.rfind(" ")
        if split_pos < max_len // 2:
            split_pos = max_len

        parts.append(rest[:split_pos].rstrip())
        rest = rest[split_pos:].lstrip()

    if rest:
        parts.append(rest)

    return parts

def split_pre_html_message(html_text: str, max_payload_len: int = 4000) -> List[str]:
    """
    Если сообщение имеет вид <pre>...</pre>, режет содержимое внутри pre
    и возвращает список HTML-кусков, каждый тоже в <pre>...</pre>.
    """
    m = PRE_RE.match(html_text)
    if not m:
        return [html_text]

    pre_content = m.group(1)

    # Внутри <pre> у тебя обычно уже готовый текст.
    # Если там есть HTML entities, сначала раскодируем, чтобы резать по реальному тексту.
    plain = html.unescape(pre_content)

    # Учитываем длину обёртки <pre></pre>
    wrapper_len = len("<pre></pre>")
    max_text_len = max_payload_len - wrapper_len

    parts = split_plain_text(plain, max_text_len)

    return [f"<pre>{html.escape(part)}</pre>" for part in parts]

def telegram_send_one(payload: Dict[str, Any]) -> Dict[str, Any]:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"

    try:
        resp = requests.post(
            url,
            headers={"Content-Type": "application/json; charset=utf-8"},
            data=json.dumps(payload, ensure_ascii=False),
            timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
        )
    except requests.RequestException as e:
        return {
            "success": False,
            "error": f"requests error: {e}",
        }

    try:
        data = resp.json()
    except ValueError:
        return {
            "success": False,
            "error": f"invalid telegram json: HTTP {resp.status_code}, body={resp.text[:1000]}",
        }

    if resp.status_code >= 400 or not data.get("ok"):
        return {
            "success": False,
            "error": data.get("description") or f"telegram http {resp.status_code}",
        }

    return {
        "success": True,
        "telegram_message_id": data.get("result", {}).get("message_id"),
    }

def telegram_send(message: Dict[str, Any]) -> Dict[str, Any]:
    text = str(message["message_text"])
    parse_mode = message.get("parse_mode")

    if parse_mode == "HTML" and PRE_RE.match(text):
        parts = split_pre_html_message(text, max_payload_len=4000)
    elif parse_mode == "MarkdownV2":
        parts = [text]
    else:
        parts = split_plain_text(text, max_len=4000)

    last_message_id = None

    for i, part in enumerate(parts, start=1):
        payload: Dict[str, Any] = {
            "chat_id": message["chat_id"],
            "text": part,
            "disable_notification": bool(message.get("disable_notification", 0)),
        }

        if parse_mode == "HTML":
            payload["parse_mode"] = "HTML"
        elif parse_mode == "MarkdownV2":
            payload["parse_mode"] = "MarkdownV2"

        result = telegram_send_one(payload)

        if not result["success"]:
            return {
                "success": False,
                "error": f"part {i}/{len(parts)} failed: {result['error']}",
            }

        last_message_id = result.get("telegram_message_id")

    return {
        "success": True,
        "telegram_message_id": last_message_id,
    }


def process_once() -> int:
    claim = queue_get("claim", {"limit": BATCH_SIZE})
    lock_token = claim.get("lock_token")
    messages = claim.get("messages", [])

    if not lock_token or not messages:
        logger.info("Queue is empty")
        return 0

    logger.info("Claimed %s messages", len(messages))

    results: List[Dict[str, Any]] = []

    for msg in messages:
        send_result = telegram_send(msg)
        result = {
            "id": int(msg["id"]),
            "success": bool(send_result["success"]),
            "telegram_message_id": send_result.get("telegram_message_id"),
            "error": send_result.get("error"),
        }
        results.append(result)

        if result["success"]:
            logger.info("Sent message id=%s chat_id=%s", msg["id"], msg["chat_id"])
        else:
            logger.warning("Failed message id=%s error=%s", msg["id"], result["error"])

    queue_post("ack", {
        "lock_token": lock_token,
        "results": results,
    })

    logger.info("Acked %s messages", len(results))
    return len(results)


def main() -> None:
    while True:
        try:
            process_once()
        except Exception as e:
            logger.exception("Worker failed: %s", e)

        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
