import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import mimetypes
import os
import re
import time
import urllib.parse
import uuid
from datetime import date, datetime, timedelta, timezone

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(os.getenv("TZ_NAME", "Asia/Vladivostok"))
except Exception:
    TZ = timezone(timedelta(hours=10))

TOKEN = os.getenv("BOT_TOKEN", "")
GH_TOKEN = os.getenv("GH_TOKEN", "")
GH_REPO = os.getenv("GH_REPO", "")  # например: noterq/shedulik-app
APP_URL = os.getenv("APP_URL", "https://t.me/pipiskiiiq_bot/shedilk")
API_PORT = int(os.getenv("PORT", "8080"))

OWNER_IDS_RAW = os.getenv("ADMIN_IDS", "829970441, 469525066, 5469525066")
OWNER_IDS = {int(x) for x in OWNER_IDS_RAW.replace(" ", "").split(",") if x.isdigit()}

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.getenv("DATA_DIR") or APP_DIR
UPLOADS_DIR = os.path.join(DATA_DIR, "uploads")
MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 МБ
os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(UPLOADS_DIR, exist_ok=True)

LESSON_MINUTES = 90
MAX_AHEAD = 3
MAX_DAYS = 14

DAYS = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]
DAYS_SHORT = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

NOTE_TAG_META = {
    "test": ("🔥", "Контрольная"),
    "deadline": ("⏰", "Сдача"),
    "important": ("📌", "Важно"),
    "note": ("📝", "Заметка"),
}

BOT_INSTANCE: Bot | None = None


# ───────────────────────── файлы-хранилища ─────────────────────────

def jload(name: str, default):
    path = os.path.join(DATA_DIR, name)
    if not os.path.exists(path):
        path = os.path.join(APP_DIR, name)
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def jsave(name: str, data) -> None:
    with open(os.path.join(DATA_DIR, name), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


CANCELS: dict = jload("cancellations.json", {})
EVENTS: dict = jload("events.json", {"next_id": 1, "items": []})
EXAMS: dict = jload("exams.json", {"next_id": 1, "items": []})
HOMEWORK: dict = jload("homework.json", {"next_id": 1, "items": []})
HW_LOGS: dict = jload("hw_logs.json", {"items": []})
TEACHERS: dict = jload("teachers.json", {"next_id": 1, "items": []})
TOPICS: dict = jload("topics.json", {"next_id": 1, "lists": []})
TEAMS: dict = jload("teams.json", {"next_id": 1, "items": []})
LECTURES: dict = jload("lectures.json", {"next_id": 1, "items": []})
LESSON_NOTES: dict = jload("lesson_notes.json", {"next_id": 1, "by_key": {}})

CONFIG: dict = {
    "admins": [],
    "bound": None,
    "morning": {"enabled": True, "time": "08:00", "last": ""},
    "anchor": {"monday": "2026-11-16", "even": True},
}
_loaded = jload("config.json", {})
for _k, _v in _loaded.items():
    if isinstance(CONFIG.get(_k), dict) and isinstance(_v, dict):
        CONFIG[_k].update(_v)
    else:
        CONFIG[_k] = _v


def all_admin_ids() -> set[int]:
    return OWNER_IDS | {int(x) for x in CONFIG.get("admins", [])}


def save_hw_logs():
    HW_LOGS["items"] = HW_LOGS.get("items", [])[:200]
    jsave("hw_logs.json", HW_LOGS)


def record_hw_log(
    action: str,
    user_id: int | None,
    user_name: str,
    subject: str,
    deadline: str,
    text: str,
    old_subject: str = "",
    old_deadline: str = "",
    old_text: str = "",
) -> None:
    entry = {
        "id": f"log_{int(time.time() * 1000)}_{uuid.uuid4().hex[:4]}",
        "ts": datetime.now(TZ).strftime("%d.%m.%Y %H:%M"),
        "action": action,
        "user_id": user_id,
        "user_name": user_name,
        "subject": subject,
        "deadline": deadline,
        "text": text,
    }
    if action == "edit":
        entry["old_subject"] = old_subject
        entry["old_deadline"] = old_deadline
        entry["old_text"] = old_text
    HW_LOGS.setdefault("items", []).insert(0, entry)
    save_hw_logs()


def _item_files(item: dict) -> list[dict]:
    if isinstance(item.get("files"), list):
        return item["files"]
    if isinstance(item.get("photos"), list):
        return item["photos"]
    return []


def _is_file_referenced(stored_name: str) -> bool:
    for ex in EXAMS.get("items", []):
        if any(f.get("stored") == stored_name for f in ex.get("files", [])):
            return True
    for lec in LECTURES.get("items", []):
        if any(f.get("stored") == stored_name for f in _item_files(lec)):
            return True
    return False


def _cleanup_unused_files(stored_names: list[str]) -> None:
    for name in stored_names:
        base = os.path.basename(str(name or ""))
        if not base or _is_file_referenced(base):
            continue
        path = os.path.join(UPLOADS_DIR, base)
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass


# ───────────────────────── синхронизация с GitHub (резерв/статика) ─────────────────────────

def build_public_payload() -> dict:
    return {
        "anchor": CONFIG["anchor"],
        "admins": sorted(all_admin_ids()),
        "schedule": {
            k: {str(d): [list(x) for x in v] for d, v in days.items()}
            for k, days in SCHEDULE.items()
        },
        "cancellations": CANCELS,
        "lesson_notes": LESSON_NOTES.get("by_key", {}),
        "exams": EXAMS["items"],
        "homework": HOMEWORK["items"],
        "teachers": TEACHERS["items"],
        "topic_lists": TOPICS["lists"],
        "teams": TEAMS["items"],
        "lectures": LECTURES["items"],
    }


async def sync_to_github() -> None:
    """Дублирует актуальные данные в data.json на GitHub."""
    if not GH_TOKEN or not GH_REPO:
        return

    content_b64 = base64.b64encode(
        json.dumps(build_public_payload(), ensure_ascii=False, indent=2).encode("utf-8")
    ).decode("ascii")

    url = f"https://api.github.com/repos/{GH_REPO}/contents/data.json"
    headers = {
        "Authorization": f"Bearer {GH_TOKEN}",
        "Accept": "application/vnd.github+json",
    }

    try:
        async with aiohttp.ClientSession(headers=headers) as sess:
            sha = None
            async with sess.get(url) as resp:
                if resp.status == 200:
                    sha = (await resp.json()).get("sha")

            body = {"message": "sync from bot", "content": content_b64}
            if sha:
                body["sha"] = sha

            async with sess.put(url, json=body) as resp:
                if resp.status not in (200, 201):
                    logging.error("GitHub sync error %s: %s", resp.status, await resp.text())
    except Exception:
        logging.exception("Ошибка синхронизации с GitHub")


def trigger_sync() -> None:
    try:
        asyncio.get_running_loop().create_task(sync_to_github())
    except RuntimeError:
        pass


def save_cancels():
    jsave("cancellations.json", CANCELS)
    trigger_sync()


def save_events():
    jsave("events.json", EVENTS)


def save_config():
    jsave("config.json", CONFIG)
    trigger_sync()


def save_exams():
    jsave("exams.json", EXAMS)
    trigger_sync()


def save_hw():
    jsave("homework.json", HOMEWORK)
    trigger_sync()


def save_teachers():
    jsave("teachers.json", TEACHERS)
    trigger_sync()


def save_topics():
    jsave("topics.json", TOPICS)
    trigger_sync()


def save_teams():
    jsave("teams.json", TEAMS)
    trigger_sync()


def save_lectures():
    jsave("lectures.json", LECTURES)
    trigger_sync()


def save_lesson_notes():
    jsave("lesson_notes.json", LESSON_NOTES)
    trigger_sync()


# ───────────────────────── расписание (schedule.json) ─────────────────────────

L = "Иностранный язык"
FIZ = "Физкультура"
OFIB = "Физические основы информационной безопасности"
BZD = "Безопасность жизнедеятельности"
HIST = "История России"
ORG = "Основы российской государственности"
VVS = "Введение в специальность"
IT = "Информационные технологии"
MAT = "Математический анализ"
ALG = "Алгебра и геометрия"
LISTS = "Смотрим по спискам"

DEFAULT_SCHEDULE = {
    "even": {
        0: [("10:40", BZD, "208"), ("12:20", HIST, "0214"), ("14:00", HIST, "0436")],
        1: [("10:40", L, LISTS), ("14:00", ORG, "0436"), ("15:40", FIZ, "")],
        2: [("10:40", VVS, "0410"), ("12:20", OFIB, "0406"), ("14:00", ORG, "407")],
        3: [("09:00", IT, "0406"), ("10:30", L, LISTS), ("14:00", MAT, "418"), ("15:40", FIZ, "")],
        4: [("09:00", MAT, "0317"), ("10:40", IT, "403/8")],
        5: [("09:00", OFIB, "0406"), ("10:30", ALG, "0414"), ("12:20", ALG, "0302")],
    },
    "odd": {
        0: [("09:00", OFIB, "0312"), ("10:40", BZD, "208"), ("12:20", HIST, "0214"), ("14:00", HIST, "0436")],
        1: [("10:40", L, LISTS), ("14:00", VVS, "0406"), ("15:40", FIZ, "")],
        2: [("10:40", VVS, "0410"), ("12:20", OFIB, "0406"), ("14:00", ORG, "407")],
        3: [("10:30", L, LISTS), ("14:00", MAT, "418"), ("15:40", FIZ, "")],
        4: [("09:00", MAT, "0317"), ("10:40", IT, "403/8"), ("12:10", BZD, "418")],
        5: [("09:00", OFIB, "0406"), ("10:30", ALG, "0414"), ("12:20", ALG, "0302")],
    },
}

SCHEDULE: dict = {}


def read_schedule_file() -> dict:
    path = os.path.join(APP_DIR, "schedule.json")
    if not os.path.exists(path):
        raw = {k: {str(d): [list(x) for x in v] for d, v in days.items()}
               for k, days in DEFAULT_SCHEDULE.items()}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=1)
        return DEFAULT_SCHEDULE
    with open(path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    result = {}
    for key in ("even", "odd"):
        result[key] = {}
        for d, lessons in raw[key].items():
            day = int(d)
            if not 0 <= day <= 6:
                raise ValueError(f"день недели должен быть 0..6, а не {d}")
            items = []
            for entry in lessons:
                t, name, *rest = entry
                datetime.strptime(t, "%H:%M")
                items.append((t, name, rest[0] if rest else ""))
            result[key][day] = sorted(items, key=lambda x: x[0])
    return result


def load_schedule() -> None:
    try:
        data = read_schedule_file()
    except Exception as e:
        logging.error("schedule.json: %s — использую встроенное расписание", e)
        data = DEFAULT_SCHEDULE
    SCHEDULE.clear()
    SCHEDULE.update(data)


load_schedule()


# ───────────────────────── API для Mini App (aiohttp.web) ─────────────────────────

def verify_telegram_init_data(init_data: str) -> dict | None:
    """Проверяет подпись Telegram WebApp initData и возвращает словарь пользователя."""
    if not init_data or not TOKEN:
        return None
    try:
        pairs = urllib.parse.parse_qsl(init_data, keep_blank_values=True)
        data_map = dict(pairs)
        received_hash = data_map.pop("hash", None)
        if not received_hash:
            return None

        check_string = "\n".join(f"{k}={v}" for k, v in sorted(data_map.items()))
        secret_key = hmac.new(b"WebAppData", TOKEN.encode("utf-8"), hashlib.sha256).digest()
        calculated_hash = hmac.new(
            secret_key, check_string.encode("utf-8"), hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(calculated_hash, received_hash):
            return None

        user_raw = data_map.get("user")
        return json.loads(user_raw) if user_raw else {}
    except Exception:
        return None


def format_tg_user(user: dict) -> str:
    first = str(user.get("first_name", "")).strip()
    last = str(user.get("last_name", "")).strip()
    uname = str(user.get("username", "")).strip()
    full = f"{first} {last}".strip() or f"ID {user.get('id', '')}"
    return f"{full} (@{uname})" if uname else full


@web.middleware
async def cors_middleware(request: web.Request, handler):
    if request.method == "OPTIONS":
        resp = web.Response(status=200)
    else:
        resp = await handler(request)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Telegram-Init-Data"
    return resp


async def api_get_data(request: web.Request):
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    user = verify_telegram_init_data(init_data)
    uid = int(user["id"]) if user and "id" in user else None
    is_adm = bool(uid and uid in all_admin_ids())
    payload = build_public_payload()
    payload["is_admin"] = is_adm
    payload["user_id"] = uid
    payload["hw_logs"] = HW_LOGS.get("items", [])[:100] if is_adm else []
    return web.json_response(payload)


async def api_post_hw(request: web.Request):
    """Одиночное ДЗ — всем; пакетный лист ДЗ (batch_add) и очистка логов — только админам."""
    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if user is None:
        return web.json_response({"error": "Открой приложение внутри Telegram"}, status=401)

    uid = int(user["id"]) if "id" in user else None
    uname = format_tg_user(user)
    is_adm = bool(uid and uid in all_admin_ids())
    body = await request.json()
    action = body.get("action")

    if action == "add":
        subject = str(body.get("subject", "")).strip()[:120]
        deadline = str(body.get("deadline", "")).strip()[:40] or "скоро"
        text = str(body.get("text", "")).strip()[:1000]
        if not subject or not text:
            return web.json_response({"error": "Заполни предмет и текст"}, status=400)
        hid = HOMEWORK["next_id"]
        HOMEWORK["next_id"] += 1
        HOMEWORK["items"].append({
            "id": f"hw_{hid}",
            "num": hid,
            "deadline": deadline,
            "subject": subject,
            "text": text,
        })
        save_hw()
        record_hw_log("add", uid, uname, subject, deadline, text)

    elif action == "batch_add":
        if not is_adm:
            return web.json_response({"error": "Лист ДЗ доступен только админам"}, status=403)
        raw_items = body.get("items", [])
        added = 0
        for row in raw_items:
            if not isinstance(row, dict):
                continue
            subject = str(row.get("subject", "")).strip()[:120]
            deadline = str(row.get("deadline", "")).strip()[:40] or "скоро"
            text = str(row.get("text", "")).strip()[:1000]
            if not subject or not text:
                continue
            hid = HOMEWORK["next_id"]
            HOMEWORK["next_id"] += 1
            HOMEWORK["items"].append({
                "id": f"hw_{hid}",
                "num": hid,
                "deadline": deadline,
                "subject": subject,
                "text": text,
            })
            record_hw_log("batch_add", uid, uname, subject, deadline, text)
            added += 1
        if added == 0:
            return web.json_response({"error": "Заполни хотя бы одну строку с заданием"}, status=400)
        save_hw()

    elif action == "edit":
        item_id = str(body.get("id", ""))
        subject = str(body.get("subject", "")).strip()[:120]
        deadline = str(body.get("deadline", "")).strip()[:40]
        text = str(body.get("text", "")).strip()[:1000]
        if not subject or not text:
            return web.json_response({"error": "Заполни предмет и текст"}, status=400)
        for item in HOMEWORK["items"]:
            if item.get("id") == item_id:
                old_subj = item.get("subject", "")
                old_dead = item.get("deadline", "")
                old_txt = item.get("text", "")
                new_dead = deadline or old_dead or "скоро"
                item["subject"] = subject
                item["deadline"] = new_dead
                item["text"] = text
                record_hw_log(
                    "edit", uid, uname, subject, new_dead, text,
                    old_subject=old_subj, old_deadline=old_dead, old_text=old_txt,
                )
                break
        save_hw()

    elif action == "delete":
        item_id = str(body.get("id", ""))
        target = next((x for x in HOMEWORK["items"] if x.get("id") == item_id), None)
        if target:
            HOMEWORK["items"] = [x for x in HOMEWORK["items"] if x.get("id") != item_id]
            save_hw()
            record_hw_log(
                "delete", uid, uname,
                target.get("subject", ""),
                target.get("deadline", ""),
                target.get("text", ""),
            )

    elif action == "clear_logs":
        if not is_adm:
            return web.json_response({"error": "Только админы могут очищать логи"}, status=403)
        HW_LOGS["items"] = []
        save_hw_logs()

    else:
        return web.json_response({"error": "Неизвестное действие"}, status=400)

    return web.json_response({
        "ok": True,
        "homework": HOMEWORK["items"],
        "hw_logs": HW_LOGS.get("items", [])[:100] if is_adm else [],
    })


async def api_upload_file(request: web.Request):
    """Загрузка файлов: к зачётам — только админы; материалы (?scope=material|lecture) — все участники (любые типы)."""
    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    uid = int(user["id"]) if user and "id" in user else None
    scope = request.query.get("scope", "exam")

    if scope in ("lecture", "material"):
        if not uid:
            return web.json_response({"error": "Открой приложение внутри Telegram"}, status=401)
    else:
        if not uid or uid not in all_admin_ids():
            return web.json_response({"error": "Только админы могут загружать файлы"}, status=403)

    reader = await request.multipart()
    field = await reader.next()
    if not field or field.name != "file":
        return web.json_response({"error": "Файл не передан"}, status=400)

    orig_name = os.path.basename(field.filename or "file").strip() or "file"
    _, ext = os.path.splitext(orig_name)
    safe_ext = re.sub(r"[^a-zA-Z0-9.]", "", ext).lower()[:10]

    stored_name = f"{int(time.time())}_{uuid.uuid4().hex[:8]}{safe_ext}"
    dest_path = os.path.join(UPLOADS_DIR, stored_name)

    size = 0
    try:
        with open(dest_path, "wb") as f:
            while True:
                chunk = await field.read_chunk()
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    f.close()
                    os.remove(dest_path)
                    return web.json_response({"error": "Файл больше 25 МБ"}, status=413)
                f.write(chunk)
    except Exception:
        if os.path.exists(dest_path):
            os.remove(dest_path)
        return web.json_response({"error": "Ошибка сохранения файла"}, status=500)

    return web.json_response({
        "ok": True,
        "file": {"name": orig_name[:120], "stored": stored_name, "size": size}
    })


async def api_serve_file(request: web.Request):
    """Отдача прикреплённого файла по имени."""
    stored_name = os.path.basename(request.match_info["filename"])
    file_path = os.path.join(UPLOADS_DIR, stored_name)
    if not os.path.isfile(file_path):
        return web.Response(status=404, text="Файл не найден")

    display_name = request.query.get("name") or stored_name
    encoded_name = urllib.parse.quote(display_name)
    mime_type = mimetypes.guess_type(display_name)[0] or "application/octet-stream"

    return web.FileResponse(
        path=file_path,
        headers={
            "Content-Type": mime_type,
            "Content-Disposition": f"inline; filename*=UTF-8''{encoded_name}",
            "Cache-Control": "public, max-age=604800",
        },
    )


async def api_post_exams(request: web.Request):
    """Редактировать зачёты могут ТОЛЬКО админы."""
    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    uid = int(user["id"]) if user and "id" in user else None
    if not uid or uid not in all_admin_ids():
        return web.json_response({"error": "Только админы могут менять зачёты"}, status=403)

    body = await request.json()
    action = body.get("action")

    if action in ("add", "edit"):
        subject = str(body.get("subject", "")).strip()[:120]
        ex_type = str(body.get("type", "Зачёт")).strip()[:50]
        ex_date = str(body.get("date", "")).strip()[:20]
        room = str(body.get("room", "")).strip()[:40]
        topics = [str(t).strip()[:300] for t in body.get("topics", []) if str(t).strip()]
        raw_files = body.get("files", [])
        files = [
            {
                "name": str(f.get("name", "Файл"))[:120],
                "stored": os.path.basename(str(f.get("stored", ""))),
                "size": int(f.get("size", 0)),
            }
            for f in raw_files
            if isinstance(f, dict) and f.get("stored")
        ]

        if not subject or not ex_date:
            return web.json_response({"error": "Укажи предмет и дату"}, status=400)

        if action == "add":
            eid = EXAMS["next_id"]
            EXAMS["next_id"] += 1
            EXAMS["items"].append({
                "id": f"ex_{eid}",
                "num": eid,
                "subject": subject,
                "type": ex_type,
                "date": ex_date,
                "room": room,
                "topics": topics,
                "files": files,
            })
        else:
            item_id = str(body.get("id", ""))
            for item in EXAMS["items"]:
                if item.get("id") == item_id:
                    item.update({
                        "subject": subject,
                        "type": ex_type,
                        "date": ex_date,
                        "room": room,
                        "topics": topics,
                        "files": files,
                    })
                    break
        save_exams()

    elif action == "delete":
        item_id = str(body.get("id", ""))
        EXAMS["items"] = [x for x in EXAMS["items"] if x.get("id") != item_id]
        save_exams()

    else:
        return web.json_response({"error": "Неизвестное действие"}, status=400)

    return web.json_response({"ok": True, "exams": EXAMS["items"]})


async def api_post_cancel(request: web.Request):
    """Отмена и возврат пар из Mini App (только для админов)."""
    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    uid = int(user["id"]) if user and "id" in user else None
    if not uid or uid not in all_admin_ids():
        return web.json_response({"error": "Только админы могут отменять пары"}, status=403)

    body = await request.json()
    action = body.get("action")
    iso_date = str(body.get("date", "")).strip()
    time_str = str(body.get("time", "")).strip()
    subject = str(body.get("subject", "")).strip()
    room = str(body.get("room", "")).strip()
    reason = str(body.get("reason", "")).strip()[:200]

    if not iso_date or not time_str:
        return web.json_response({"error": "Не указана дата или время пары"}, status=400)

    key = f"{iso_date}|{time_str}"
    try:
        d = date.fromisoformat(iso_date)
        date_label = f"{DAYS_SHORT[d.weekday()]} {d:%d.%m}"
    except ValueError:
        date_label = iso_date

    room_part = f" · {room}" if room else ""
    lesson_label = f"{time_str} {subject}{room_part}".strip()

    if action == "cancel":
        CANCELS[key] = reason
        save_cancels()
        if BOT_INSTANCE and CONFIG.get("bound"):
            b = CONFIG["bound"]
            note = f"❌ <b>Пара отменена</b>\n{date_label}, {html.escape(lesson_label)}"
            if reason:
                note += f"\nПричина: <i>{html.escape(reason)}</i>"
            await post(BOT_INSTANCE, b["chat"], b["thread"], note)

    elif action == "restore":
        CANCELS.pop(key, None)
        save_cancels()
        if BOT_INSTANCE and CONFIG.get("bound"):
            b = CONFIG["bound"]
            await post(
                BOT_INSTANCE,
                b["chat"],
                b["thread"],
                f"✅ <b>Пара возвращена</b>\n{date_label}, {html.escape(lesson_label)}",
            )

    else:
        return web.json_response({"error": "Неизвестное действие"}, status=400)

    return web.json_response({"ok": True, "cancellations": CANCELS})


async def api_post_lesson_notes(request: web.Request):
    """Заметки к конкретным парам (контрольная, сдача, важное) — добавлять может любой студент."""
    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if user is None or "id" not in user:
        return web.json_response({"error": "Открой приложение внутри Telegram"}, status=401)

    uid = int(user["id"])
    uname = format_tg_user(user)
    is_adm = uid in all_admin_ids()
    body = await request.json()
    action = body.get("action")

    iso_date = str(body.get("date", "")).strip()[:20]
    time_str = str(body.get("time", "")).strip()[:10]
    if not iso_date or not time_str:
        return web.json_response({"error": "Не указана дата или время пары"}, status=400)

    key = f"{iso_date}|{time_str}"
    by_key = LESSON_NOTES.setdefault("by_key", {})

    if action == "add":
        text = str(body.get("text", "")).strip()[:300]
        tag = str(body.get("tag", "note")).strip()
        subject = str(body.get("subject", "")).strip()[:120]
        notify = bool(body.get("notify", False))
        if tag not in NOTE_TAG_META:
            tag = "note"
        if not text:
            return web.json_response({"error": "Напиши текст заметки"}, status=400)

        nid = LESSON_NOTES.get("next_id", 1)
        LESSON_NOTES["next_id"] = nid + 1
        note_obj = {
            "id": f"ln_{nid}",
            "tag": tag,
            "text": text,
            "author_id": uid,
            "author_name": uname,
            "created_at": datetime.now(TZ).strftime("%d.%m %H:%M"),
        }
        by_key.setdefault(key, []).append(note_obj)
        save_lesson_notes()

        if notify and is_adm and BOT_INSTANCE and CONFIG.get("bound"):
            b = CONFIG["bound"]
            icon, tag_label = NOTE_TAG_META[tag]
            try:
                d = date.fromisoformat(iso_date)
                date_label = f"{DAYS_SHORT[d.weekday()]} {d:%d.%m}"
            except ValueError:
                date_label = iso_date
            subj_part = f" · {subject}" if subject else ""
            await post(
                BOT_INSTANCE,
                b["chat"],
                b["thread"],
                f"{icon} <b>{tag_label} на паре</b>\n"
                f"{date_label}, {html.escape(time_str + subj_part)}\n"
                f"{html.escape(text)}",
            )

    elif action == "edit":
        note_id = str(body.get("id", ""))
        text = str(body.get("text", "")).strip()[:300]
        tag = str(body.get("tag", "note")).strip()
        if tag not in NOTE_TAG_META:
            tag = "note"
        if not text:
            return web.json_response({"error": "Напиши текст заметки"}, status=400)

        notes = by_key.get(key, [])
        target = next((n for n in notes if n.get("id") == note_id), None)
        if not target:
            return web.json_response({"error": "Заметка не найдена"}, status=404)
        if target.get("author_id") != uid and not is_adm:
            return web.json_response({"error": "Редактировать заметку может автор или админ"}, status=403)
        target["tag"] = tag
        target["text"] = text
        save_lesson_notes()

    elif action == "delete":
        note_id = str(body.get("id", ""))
        notes = by_key.get(key, [])
        target = next((n for n in notes if n.get("id") == note_id), None)
        if not target:
            return web.json_response({"error": "Заметка не найдена"}, status=404)
        if target.get("author_id") != uid and not is_adm:
            return web.json_response({"error": "Удалить заметку может автор или админ"}, status=403)
        new_notes = [n for n in notes if n.get("id") != note_id]
        if new_notes:
            by_key[key] = new_notes
        else:
            by_key.pop(key, None)
        save_lesson_notes()

    else:
        return web.json_response({"error": "Неизвестное действие"}, status=400)

    return web.json_response({"ok": True, "lesson_notes": by_key})


def _sanitize_files(raw_files) -> list[dict]:
    out = []
    for p in (raw_files or [])[:50]:
        if not isinstance(p, dict) or not p.get("stored"):
            continue
        out.append({
            "name": str(p.get("name", "file"))[:120],
            "stored": os.path.basename(str(p.get("stored", ""))),
            "size": int(p.get("size", 0)),
        })
    return out


async def api_post_lectures(request: web.Request):
    """Папки с материалами (фото и любые файлы): добавлять и докидывать может любой из группы."""
    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if user is None or "id" not in user:
        return web.json_response({"error": "Открой приложение внутри Telegram"}, status=401)

    uid = int(user["id"])
    uname = format_tg_user(user)
    is_adm = uid in all_admin_ids()
    body = await request.json()
    action = body.get("action")

    if action == "add":
        subject = str(body.get("subject", "")).strip()[:120]
        title = str(body.get("title", "")).strip()[:150]
        lec_date = str(body.get("date", "")).strip()[:20] or datetime.now(TZ).date().isoformat()
        note = str(body.get("note", "")).strip()[:500]
        files = _sanitize_files(body.get("files") if "files" in body else body.get("photos", []))

        if not subject or not title:
            return web.json_response({"error": "Укажи предмет и название материала"}, status=400)
        if not files:
            return web.json_response({"error": "Добавь хотя бы один файл"}, status=400)

        lid = LECTURES.get("next_id", 1)
        LECTURES["next_id"] = lid + 1
        LECTURES["items"].insert(0, {
            "id": f"lec_{lid}",
            "subject": subject,
            "title": title,
            "date": lec_date,
            "note": note,
            "author_id": uid,
            "author_name": uname,
            "created_at": datetime.now(TZ).strftime("%d.%m.%Y %H:%M"),
            "files": files,
        })
        save_lectures()

    elif action == "edit":
        item_id = str(body.get("id", ""))
        target = next((x for x in LECTURES["items"] if x.get("id") == item_id), None)
        if not target:
            return web.json_response({"error": "Материал не найден"}, status=404)
        if target.get("author_id") != uid and not is_adm:
            return web.json_response({"error": "Редактировать материал может автор или админ"}, status=403)

        subject = str(body.get("subject", "")).strip()[:120]
        title = str(body.get("title", "")).strip()[:150]
        lec_date = str(body.get("date", "")).strip()[:20] or target.get("date", "")
        note = str(body.get("note", "")).strip()[:500]
        if not subject or not title:
            return web.json_response({"error": "Укажи предмет и название материала"}, status=400)

        current_files = list(_item_files(target))
        old_stored = [f.get("stored", "") for f in current_files]
        if "files" in body:
            new_files = _sanitize_files(body.get("files"))
        elif "photos" in body:
            new_files = _sanitize_files(body.get("photos"))
        else:
            new_files = current_files
        if not new_files:
            return web.json_response({"error": "В материале должен остаться хотя бы один файл"}, status=400)

        target["subject"] = subject
        target["title"] = title
        target["date"] = lec_date
        target["note"] = note
        target["files"] = new_files
        target.pop("photos", None)
        save_lectures()

        new_stored = {f.get("stored", "") for f in new_files}
        removed = [s for s in old_stored if s and s not in new_stored]
        _cleanup_unused_files(removed)

    elif action in ("add_files", "add_photos"):
        item_id = str(body.get("id", ""))
        target = next((x for x in LECTURES["items"] if x.get("id") == item_id), None)
        if not target:
            return web.json_response({"error": "Материал не найден"}, status=404)
        new_files = _sanitize_files(body.get("files") if "files" in body else body.get("photos", []))
        if not new_files:
            return web.json_response({"error": "Файлы не переданы"}, status=400)
        existing = list(_item_files(target))
        if len(existing) + len(new_files) > 50:
            return web.json_response({"error": "Максимум 50 файлов в одном материале"}, status=400)
        existing.extend(new_files)
        target["files"] = existing
        target.pop("photos", None)
        save_lectures()

    elif action in ("delete_file", "delete_photo"):
        item_id = str(body.get("id", ""))
        stored = os.path.basename(str(body.get("stored", "")))
        target = next((x for x in LECTURES["items"] if x.get("id") == item_id), None)
        if not target:
            return web.json_response({"error": "Материал не найден"}, status=404)
        if target.get("author_id") != uid and not is_adm:
            return web.json_response({"error": "Удалять файлы может автор материала или админ"}, status=403)
        target["files"] = [f for f in _item_files(target) if f.get("stored") != stored]
        target.pop("photos", None)
        save_lectures()
        _cleanup_unused_files([stored])

    elif action == "delete":
        item_id = str(body.get("id", ""))
        target = next((x for x in LECTURES["items"] if x.get("id") == item_id), None)
        if not target:
            return web.json_response({"error": "Материал не найден"}, status=404)
        if target.get("author_id") != uid and not is_adm:
            return web.json_response({"error": "Удалить материал может автор или админ"}, status=403)
        removed_files = [f.get("stored", "") for f in _item_files(target)]
        LECTURES["items"] = [x for x in LECTURES["items"] if x.get("id") != item_id]
        save_lectures()
        _cleanup_unused_files(removed_files)

    else:
        return web.json_response({"error": "Неизвестное действие"}, status=400)

    return web.json_response({"ok": True, "lectures": LECTURES["items"]})


async def api_post_teachers(request: web.Request):
    """Карточки преподавателей (редактирование только для админов)."""
    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    uid = int(user["id"]) if user and "id" in user else None
    if not uid or uid not in all_admin_ids():
        return web.json_response({"error": "Только админы могут менять карточки преподавателей"}, status=403)

    body = await request.json()
    action = body.get("action")

    if action in ("add", "edit"):
        subject = str(body.get("subject", "")).strip()[:120]
        name = str(body.get("name", "")).strip()[:150]
        contacts = str(body.get("contacts", "")).strip()[:200]
        consultations = str(body.get("consultations", "")).strip()[:250]
        requirements = str(body.get("requirements", "")).strip()[:1200]
        if not subject or not name:
            return web.json_response({"error": "Укажи предмет и ФИО преподавателя"}, status=400)

        if action == "add":
            tid = TEACHERS["next_id"]
            TEACHERS["next_id"] += 1
            TEACHERS["items"].append({
                "id": f"tch_{tid}",
                "subject": subject,
                "name": name,
                "contacts": contacts,
                "consultations": consultations,
                "requirements": requirements,
            })
        else:
            item_id = str(body.get("id", ""))
            for item in TEACHERS["items"]:
                if item.get("id") == item_id:
                    item.update({
                        "subject": subject,
                        "name": name,
                        "contacts": contacts,
                        "consultations": consultations,
                        "requirements": requirements,
                    })
                    break
        save_teachers()

    elif action == "delete":
        item_id = str(body.get("id", ""))
        TEACHERS["items"] = [x for x in TEACHERS["items"] if x.get("id") != item_id]
        save_teachers()

    else:
        return web.json_response({"error": "Неизвестное действие"}, status=400)

    return web.json_response({"ok": True, "teachers": TEACHERS["items"]})


def _get_item_users(item: dict) -> list[dict]:
    if isinstance(item.get("users"), list):
        return item["users"]
    if item.get("user_id"):
        return [{"id": int(item["user_id"]), "name": str(item.get("user_name", ""))}]
    return []


async def api_post_topics(request: web.Request):
    """Доклады и презентации: выбор только одной темы на человека и лимит людей на тему."""
    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if user is None or "id" not in user:
        return web.json_response({"error": "Открой приложение внутри Telegram"}, status=401)

    uid = int(user["id"])
    uname = format_tg_user(user)
    is_adm = uid in all_admin_ids()
    body = await request.json()
    action = body.get("action")

    if action == "create_list":
        if not is_adm:
            return web.json_response({"error": "Создавать списки тем могут только админы"}, status=403)
        subject = str(body.get("subject", "")).strip()[:120]
        title = str(body.get("title", "")).strip()[:150]
        max_per_topic = max(1, min(15, int(body.get("max_per_topic", 1))))
        raw_lines = [str(x).strip()[:300] for x in body.get("topics", []) if str(x).strip()]
        if not subject or not title or not raw_lines:
            return web.json_response({"error": "Заполни предмет, название и список тем"}, status=400)

        lid = TOPICS["next_id"]
        TOPICS["next_id"] += 1
        items = [
            {"idx": i + 1, "text": line, "users": []}
            for i, line in enumerate(raw_lines)
        ]
        TOPICS["lists"].append({
            "id": f"tpl_{lid}",
            "subject": subject,
            "title": title,
            "max_per_topic": max_per_topic,
            "items": items,
        })
        save_topics()

    elif action == "update_limit":
        if not is_adm:
            return web.json_response({"error": "Менять лимит могут только админы"}, status=403)
        list_id = str(body.get("list_id", ""))
        max_per_topic = max(1, min(15, int(body.get("max_per_topic", 1))))
        target_list = next((x for x in TOPICS["lists"] if x.get("id") == list_id), None)
        if not target_list:
            return web.json_response({"error": "Список не найден"}, status=404)
        target_list["max_per_topic"] = max_per_topic
        save_topics()

    elif action == "delete_list":
        if not is_adm:
            return web.json_response({"error": "Удалять списки могут только админы"}, status=403)
        list_id = str(body.get("list_id", ""))
        TOPICS["lists"] = [x for x in TOPICS["lists"] if x.get("id") != list_id]
        save_topics()

    elif action == "claim":
        list_id = str(body.get("list_id", ""))
        idx = int(body.get("idx", 0))
        target_list = next((x for x in TOPICS["lists"] if x.get("id") == list_id), None)
        if not target_list:
            return web.json_response({"error": "Список не найден"}, status=404)

        # Запрещаем занимать несколько тем в одном списке — можно выбрать только одну
        for existing_item in target_list.get("items", []):
            if any(int(u.get("id", 0)) == uid for u in _get_item_users(existing_item)):
                return web.json_response(
                    {"error": "Можно выбрать только одну тему. Сначала сними бронь с текущей темы."},
                    status=409,
                )

        item = next((t for t in target_list["items"] if t.get("idx") == idx), None)
        if not item:
            return web.json_response({"error": "Тема не найдена"}, status=404)

        users = list(_get_item_users(item))
        max_slots = max(1, int(target_list.get("max_per_topic", 1)))
        if len(users) >= max_slots:
            return web.json_response({"error": "Все места на эту тему уже заняты"}, status=409)

        users.append({"id": uid, "name": uname})
        item["users"] = users
        item.pop("user_id", None)
        item.pop("user_name", None)
        save_topics()

    elif action == "unclaim":
        list_id = str(body.get("list_id", ""))
        idx = int(body.get("idx", 0))
        target_uid = int(body.get("target_uid") or uid)
        target_list = next((x for x in TOPICS["lists"] if x.get("id") == list_id), None)
        if not target_list:
            return web.json_response({"error": "Список не найден"}, status=404)
        item = next((t for t in target_list["items"] if t.get("idx") == idx), None)
        if not item:
            return web.json_response({"error": "Тема не найдена"}, status=404)
        if target_uid != uid and not is_adm:
            return web.json_response({"error": "Можно снять только свою бронь"}, status=403)

        users = [u for u in _get_item_users(item) if int(u.get("id", 0)) != target_uid]
        item["users"] = users
        item.pop("user_id", None)
        item.pop("user_name", None)
        save_topics()

    else:
        return web.json_response({"error": "Неизвестное действие"}, status=400)

    return web.json_response({"ok": True, "topic_lists": TOPICS["lists"]})


async def api_post_teams(request: web.Request):
    """Поиск напарников в бригады для лабораторных."""
    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if user is None or "id" not in user:
        return web.json_response({"error": "Открой приложение внутри Telegram"}, status=401)

    uid = int(user["id"])
    uname = format_tg_user(user)
    is_adm = uid in all_admin_ids()
    body = await request.json()
    action = body.get("action")

    if action == "create":
        subject = str(body.get("subject", "")).strip()[:120]
        title = str(body.get("title", "")).strip()[:200]
        max_size = max(2, min(8, int(body.get("max_size", 3))))
        if not subject or not title:
            return web.json_response({"error": "Укажи предмет и описание бригады"}, status=400)

        tmid = TEAMS["next_id"]
        TEAMS["next_id"] += 1
        TEAMS["items"].insert(0, {
            "id": f"tm_{tmid}",
            "subject": subject,
            "title": title,
            "max_size": max_size,
            "author_id": uid,
            "members": [{"id": uid, "name": uname}],
        })
        save_teams()

    elif action == "join":
        team_id = str(body.get("id", ""))
        team = next((x for x in TEAMS["items"] if x.get("id") == team_id), None)
        if not team:
            return web.json_response({"error": "Бригада не найдена"}, status=404)
        members = team.setdefault("members", [])
        if any(m.get("id") == uid for m in members):
            return web.json_response({"ok": True, "teams": TEAMS["items"]})
        if len(members) >= int(team.get("max_size", 3)):
            return web.json_response({"error": "Все места в бригаде уже заняты"}, status=409)
        members.append({"id": uid, "name": uname})
        save_teams()

    elif action == "leave":
        team_id = str(body.get("id", ""))
        team = next((x for x in TEAMS["items"] if x.get("id") == team_id), None)
        if team:
            team["members"] = [m for m in team.get("members", []) if m.get("id") != uid]
            if not team["members"]:
                TEAMS["items"] = [x for x in TEAMS["items"] if x.get("id") != team_id]
            save_teams()

    elif action == "delete":
        team_id = str(body.get("id", ""))
        team = next((x for x in TEAMS["items"] if x.get("id") == team_id), None)
        if not team:
            return web.json_response({"error": "Бригада не найдена"}, status=404)
        if team.get("author_id") != uid and not is_adm:
            return web.json_response({"error": "Удалить бригаду может автор или админ"}, status=403)
        TEAMS["items"] = [x for x in TEAMS["items"] if x.get("id") != team_id]
        save_teams()

    else:
        return web.json_response({"error": "Неизвестное действие"}, status=400)

    return web.json_response({"ok": True, "teams": TEAMS["items"]})


# ───────────────────────── четность недели ─────────────────────────

def monday_of(d: date) -> date:
    return d - timedelta(days=d.weekday())


def is_even_week(d: date) -> bool:
    anchor = date.fromisoformat(CONFIG["anchor"]["monday"])
    weeks = (monday_of(d) - anchor).days // 7
    return (weeks % 2 == 0) == CONFIG["anchor"]["even"]


def week_key(d: date) -> str:
    return "even" if is_even_week(d) else "odd"


def week_title(d: date) -> str:
    return "чётная (знаменатель)" if is_even_week(d) else "нечётная (числитель)"


# ───────────────────────── пары, отмены, заметки, события ─────────────────────────

def lessons_on(d: date):
    out = []
    for t, name, room in SCHEDULE[week_key(d)].get(d.weekday(), []):
        h, m = map(int, t.split(":"))
        start = datetime(d.year, d.month, d.day, h, m, tzinfo=TZ)
        out.append((start, start + timedelta(minutes=LESSON_MINUTES), name, room))
    return out


def ckey(start: datetime) -> str:
    return f"{start:%Y-%m-%d}|{start:%H:%M}"


def cancel_reason(start: datetime):
    return CANCELS.get(ckey(start))


def lesson_notes_for(start: datetime) -> list[dict]:
    return LESSON_NOTES.get("by_key", {}).get(ckey(start), [])


def fmt(start, name, room) -> str:
    room_part = f" · {room}" if room else ""
    return f"{start:%H:%M} {name}{room_part}"


def line(item, mark: str = "") -> str:
    s, e, n, r = item
    text = html.escape(fmt(s, n, r))
    reason = cancel_reason(s)
    if reason is not None:
        tail = f" — <i>{html.escape(reason)}</i>" if reason else " — <i>отменена</i>"
        base = f"❌ <s>{text}</s>{tail}"
    else:
        base = f"{mark + ' ' if mark else ''}{text}"

    notes = lesson_notes_for(s)
    if notes:
        note_lines = []
        for nt in notes:
            icon, label = NOTE_TAG_META.get(nt.get("tag", "note"), ("📝", "Заметка"))
            prefix = f"<b>{label}:</b> " if nt.get("tag") != "note" else ""
            note_lines.append(f"   └ {icon} {prefix}{html.escape(nt.get('text', ''))}")
        return base + "\n" + "\n".join(note_lines)
    return base


def events_on(d: date) -> list:
    items = [e for e in EVENTS["items"] if e["date"] == d.isoformat()]
    return sorted(items, key=lambda e: (e["time"] or "99:99", e["id"]))


def event_line(e: dict) -> str:
    if e["kind"] == "deadline":
        t = f"{e['time']} " if e["time"] else ""
        return f"‼️ <b>{t}{html.escape(e['text'])}</b>"
    return f"📝 {html.escape(e['text'])}"


def add_event(kind: str, d: date, tm: str, text: str) -> int:
    eid = EVENTS["next_id"]
    EVENTS["next_id"] += 1
    EVENTS["items"].append({"id": eid, "date": d.isoformat(), "time": tm,
                            "kind": kind, "text": text})
    save_events()
    return eid


_last_prune = None


def prune_events(today: date) -> None:
    global _last_prune
    if _last_prune == today:
        return
    _last_prune = today
    limit = (today - timedelta(days=7)).isoformat()
    before = len(EVENTS["items"])
    EVENTS["items"] = [e for e in EVENTS["items"] if e["date"] >= limit]
    if len(EVENTS["items"]) != before:
        save_events()


def day_label(d: date, today: date) -> str:
    delta = (d - today).days
    if delta == 0:
        return "Сегодня"
    if delta == 1:
        return "Завтра"
    if delta == 2:
        return "Послезавтра"
    return DAYS[d.weekday()]


# ───────────────────────── тексты ─────────────────────────

def build_now(now: datetime) -> str:
    today = now.date()
    lessons = lessons_on(today)
    active = [x for x in lessons if cancel_reason(x[0]) is None]
    lines = [f"🕒 <b>{DAYS[today.weekday()]} {now:%d.%m.%Y, %H:%M}</b>",
             f"Неделя: {week_title(today)}", ""]

    current = next((x for x in active if x[0] <= now < x[1]), None)
    upcoming = next((x for x in active if x[0] > now), None)

    if not lessons:
        lines.append("Сегодня пар нет 🎉")
    else:
        if current:
            lines.append(f"▶️ <b>Сейчас:</b> {html.escape(fmt(current[0], current[2], current[3]))}"
                         f" (до {current[1]:%H:%M})")
        elif upcoming:
            lines.append("▶️ <b>Сейчас:</b> пары нет")
        elif not active:
            lines.append("🎉 Сегодня все пары отменены")
        else:
            lines.append("✅ Пары на сегодня закончились")

        if upcoming:
            lines.append(f"⏭ <b>Дальше:</b> {html.escape(fmt(upcoming[0], upcoming[2], upcoming[3]))}")

        lines += ["", "📋 <b>Сегодня:</b>"]
        for item in lessons:
            mark = "▶️" if item == current else ("✔️" if item[1] <= now else "▫️")
            lines.append(line(item, mark))

    ev = events_on(today)
    if ev:
        lines += [""] + [event_line(e) for e in ev]

    if not upcoming and not current:
        d = today
        for _ in range(8):
            d += timedelta(days=1)
            nxt = lessons_on(d)
            if nxt:
                lines += ["", f"📅 <b>Ближайший день: {DAYS[d.weekday()]} {d:%d.%m}</b> "
                              f"({week_title(d)})"]
                for item in nxt:
                    lines.append(line(item, "▫️"))
                lines += [event_line(e) for e in events_on(d)]
                break

    return "\n".join(lines)


def build_day(d: date, today: date) -> str:
    lessons = lessons_on(d)
    lines = [f"📅 <b>{day_label(d, today)} · {DAYS[d.weekday()]} {d:%d.%m}</b>",
             f"Неделя: {week_title(d)}", ""]
    if not lessons:
        lines.append("Пар нет 🎉")
    else:
        for item in lessons:
            lines.append(line(item, "▫️"))
    ev = events_on(d)
    if ev:
        lines += [""] + [event_line(e) for e in ev]
    return "\n".join(lines)


def build_week(monday: date, today: date, label: str) -> str:
    sunday = monday + timedelta(days=6)
    lines = [f"📆 <b>{label}</b>: {monday:%d.%m} – {sunday:%d.%m}",
             f"Неделя: {week_title(monday)}"]
    for i in range(7):
        d = monday + timedelta(days=i)
        lessons = lessons_on(d)
        ev = events_on(d)
        if not lessons and not ev:
            continue
        pin = "📍 " if d == today else ""
        lines += ["", f"{pin}<b>{DAYS[i]} {d:%d.%m}</b>"]
        for item in lessons:
            lines.append(line(item))
        lines += [event_line(e) for e in ev]
    return "\n".join(lines)


def build_morning(today: date):
    lessons = lessons_on(today)
    ev = events_on(today)
    soon = [e for e in EVENTS["items"]
            if e["kind"] == "deadline"
            and today < date.fromisoformat(e["date"]) <= today + timedelta(days=3)]
    if not lessons and not ev and not soon:
        return None

    lines = [f"☀️ <b>Доброе утро!</b> {DAYS[today.weekday()]} {today:%d.%m}",
             f"Неделя: {week_title(today)}", ""]
    if not lessons:
        lines.append("Сегодня пар нет 🎉")
    else:
        active = [x for x in lessons if cancel_reason(x[0]) is None]
        if not active:
            lines += ["🎉 Все пары сегодня отменены", ""]
        for item in lessons:
            lines.append(line(item, "▫️"))
    if ev:
        lines += [""] + [event_line(e) for e in ev]
    if soon:
        lines += ["", "⏰ <b>Ближайшие дедлайны:</b>"]
        for e in sorted(soon, key=lambda e: (e["date"], e["time"] or "")):
            ed = date.fromisoformat(e["date"])
            t = f" {e['time']}" if e["time"] else ""
            lines.append(f"• {ed:%d.%m} ({DAYS_SHORT[ed.weekday()]}){t} — {html.escape(e['text'])}")
    return "\n".join(lines)


def build_list(today: date) -> str:
    items = sorted([e for e in EVENTS["items"] if e["date"] >= today.isoformat()],
                   key=lambda e: (e["date"], e["time"] or "99:99", e["id"]))
    if not items:
        return "🗂 Заметок и дедлайнов пока нет."
    lines = ["🗂 <b>Заметки и дедлайны</b>", ""]
    for e in items:
        ed = date.fromisoformat(e["date"])
        icon = "‼️" if e["kind"] == "deadline" else "📝"
        t = f" {e['time']}" if e["time"] else ""
        lines.append(f"{icon} {ed:%d.%m} ({DAYS_SHORT[ed.weekday()]}){t} — "
                     f"{html.escape(e['text'])}  <code>#{e['id']}</code>")
    return "\n".join(lines)[:3900]


# ───────────────────────── клавиатуры ─────────────────────────

def week_label(offset: int) -> str:
    if offset == 0:
        return "Эта неделя"
    if offset == 1:
        return "Следующая неделя"
    return f"Через {offset} нед."


def keyboard(view=None) -> InlineKeyboardMarkup:
    if view is None:
        rows = []
        if APP_URL:
            rows.append([InlineKeyboardButton(text="📱 Открыть приложение", url=APP_URL)])
        rows += [
            [InlineKeyboardButton(text="📅 Что сейчас?", callback_data="now"),
             InlineKeyboardButton(text="🌙 Завтра", callback_data="day:1")],
            [InlineKeyboardButton(text="🗓 Эта неделя", callback_data="w:0"),
             InlineKeyboardButton(text="➡️ Следующая", callback_data="w:1")],
        ]
    elif view[0] == "w":
        n = view[1]
        nav = []
        if n > 0:
            nav.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"w:{n - 1}"))
        if n < MAX_AHEAD:
            nav.append(InlineKeyboardButton(text="Вперёд ▶️", callback_data=f"w:{n + 1}"))
        rows = [nav, [InlineKeyboardButton(text="📅 Что сейчас?", callback_data="now"),
                      InlineKeyboardButton(text="🌙 Завтра", callback_data="day:1")]]
    else:
        n = view[1]
        nav = []
        if n > 0:
            prev = "now" if n == 1 else f"day:{n - 1}"
            nav.append(InlineKeyboardButton(text="◀️ День", callback_data=prev))
        if n < MAX_DAYS:
            nav.append(InlineKeyboardButton(text="День ▶️", callback_data=f"day:{n + 1}"))
        rows = [nav, [InlineKeyboardButton(text="📅 Что сейчас?", callback_data="now"),
                      InlineKeyboardButton(text="🗓 Неделя", callback_data="w:0")]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_days_kb() -> InlineKeyboardMarkup:
    today = datetime.now(TZ).date()
    buttons = []
    for i in range(14):
        d = today + timedelta(days=i)
        ls = lessons_on(d)
        if not ls:
            continue
        flag = " ❌" if any(cancel_reason(x[0]) is not None for x in ls) else ""
        buttons.append(InlineKeyboardButton(
            text=f"{DAYS_SHORT[d.weekday()]} {d:%d.%m}{flag}",
            callback_data=f"c:d:{d:%Y%m%d}"))
    rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
    rows.append([InlineKeyboardButton(text="✖️ Закрыть", callback_data="c:x")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_lessons_kb(d: date) -> InlineKeyboardMarkup:
    rows = []
    for s, e, n, r in lessons_on(d):
        icon = "❌" if cancel_reason(s) is not None else "✅"
        rows.append([InlineKeyboardButton(
            text=f"{icon} {s:%H:%M} {n[:30]}",
            callback_data=f"c:l:{d:%Y%m%d}:{s:%H%M}")])
    rows.append([InlineKeyboardButton(text="◀️ К дням", callback_data="c:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


ADMIN_MENU_TEXT = "⚙️ <b>Управление парами</b>\nВыбери день:"


def admin_day_text(d: date) -> str:
    return (f"⚙️ <b>{DAYS[d.weekday()]} {d:%d.%m}</b>\n"
            "Нажми на пару — отменить (✅). Нажми на отменённую (❌) — вернуть.")


# ───────────────────────── вспомогательное для Telegram ─────────────────────────

dp = Dispatcher()
PENDING: dict = {}
_ADMIN_CACHE: dict = {}


async def retry(coro_func, attempts: int = 3):
    for i in range(attempts):
        try:
            return await coro_func()
        except (TelegramNetworkError, asyncio.TimeoutError):
            if i == attempts - 1:
                raise
            await asyncio.sleep(1.5)


async def safe_edit(message: Message, text: str, markup: InlineKeyboardMarkup):
    try:
        await retry(lambda: message.edit_text(
            text, reply_markup=markup, parse_mode=ParseMode.HTML))
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            raise


async def safe_answer(call: CallbackQuery, text: str = None, alert: bool = False):
    try:
        await call.answer(text, show_alert=alert)
    except (TelegramNetworkError, TelegramBadRequest):
        pass


async def is_admin(bot: Bot, chat, user_id: int) -> bool:
    if user_id in all_admin_ids():
        return True
    if chat.type in ("group", "supergroup"):
        cached = _ADMIN_CACHE.get(chat.id)
        if cached and time.time() - cached[0] < 300:
            return user_id in cached[1]
        try:
            admins = await bot.get_chat_administrators(chat.id)
            ids = {a.user.id for a in admins}
        except Exception:
            ids = cached[1] if cached else set()
        _ADMIN_CACHE[chat.id] = (time.time(), ids)
        return user_id in ids
    return False


async def require_admin(message: Message) -> bool:
    if await is_admin(message.bot, message.chat, message.from_user.id):
        return True
    await retry(lambda: message.answer("Эта команда только для админов."))
    return False


def origin_of(message: Message):
    thread = message.message_thread_id if message.is_topic_message else None
    return message.chat.id, thread


def target_for(origin_chat: int, origin_thread):
    b = CONFIG["bound"]
    if b:
        return b["chat"], b["thread"]
    return origin_chat, origin_thread


async def post(bot: Bot, chat_id: int, thread, text: str):
    try:
        await retry(lambda: bot.send_message(
            chat_id, text, message_thread_id=thread, parse_mode=ParseMode.HTML))
    except Exception:
        logging.exception("Не удалось отправить сообщение в %s/%s", chat_id, thread)


# ───────────────────────── парсинг дат ─────────────────────────

TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def parse_date(tok: str, today: date):
    t = tok.lower()
    if t in ("сегодня", "today"):
        return today
    if t in ("завтра", "tomorrow"):
        return today + timedelta(days=1)
    if t == "послезавтра":
        return today + timedelta(days=2)
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?", t)
    if not m:
        return None
    dd, mm = int(m.group(1)), int(m.group(2))
    try:
        if m.group(3):
            y = int(m.group(3))
            y += 2000 if y < 100 else 0
            return date(y, mm, dd)
        d = date(today.year, mm, dd)
        if (today - d).days > 60:
            d = date(today.year + 1, mm, dd)
        return d
    except ValueError:
        return None


def parse_parity(s: str):
    s = s.lower()
    if s.startswith(("нечет", "нечёт", "odd", "числ")):
        return False
    if s.startswith(("чет", "чёт", "even", "знам")):
        return True
    return None


# ───────────────────────── команды ─────────────────────────

HELP_TEXT = (
    "<b>Команды для всех</b>\n"
    "/schedule — кнопки с расписанием и Mini App\n"
    "/hw <code>ДД.ММ Предмет | Текст</code> — добавить ДЗ\n"
    "/list — заметки и дедлайны\n"
    "/myid — твой Telegram ID\n\n"
    "<b>Команды для админов</b>\n"
    "/delhw <code>номер</code> — удалить ДЗ\n"
    "/exam <code>ДД.ММ Предмет | Ауд. | Тема 1; Тема 2</code> — добавить зачёт\n"
    "/delexam <code>номер</code> — удалить зачёт\n"
    "/cancel — отменить пару или вернуть её\n"
    "/note <code>ДД.ММ текст</code> — заметка на день\n"
    "/deadline <code>ДД.ММ [ЧЧ:ММ] текст</code> — дедлайн или контрольная\n"
    "/del <code>номер</code> — удалить заметку или дедлайн\n"
    "/setweek <code>чёт|нечёт</code> — какая сейчас неделя\n"
    "/bind — слать уведомления и сводку в этот топик\n"
    "/unbind — отключить привязку\n"
    "/morning <code>ЧЧ:ММ</code> | <code>off</code> | <code>on</code> — утренняя сводка\n"
    "/reload — перечитать schedule.json\n"
    "/addadmin, /deladmin, /admins — управление админами"
)


@dp.message(Command("start", "schedule"))
async def cmd_schedule(message: Message):
    await retry(lambda: message.answer("Выбери, что показать:", reply_markup=keyboard(None)))


@dp.message(Command("help"))
async def cmd_help(message: Message):
    await retry(lambda: message.answer(HELP_TEXT, parse_mode=ParseMode.HTML))


@dp.message(Command("myid"))
async def cmd_myid(message: Message):
    await retry(lambda: message.answer(
        f"Твой Telegram ID: <code>{message.from_user.id}</code>", parse_mode=ParseMode.HTML))


@dp.message(Command("list"))
async def cmd_list(message: Message):
    today = datetime.now(TZ).date()
    await retry(lambda: message.answer(build_list(today), parse_mode=ParseMode.HTML))


@dp.message(Command("cancel"))
async def cmd_cancel(message: Message):
    if not await require_admin(message):
        return
    PENDING.pop(message.from_user.id, None)
    await retry(lambda: message.answer(ADMIN_MENU_TEXT, reply_markup=admin_days_kb(),
                                       parse_mode=ParseMode.HTML))


@dp.message(Command("hw"))
async def cmd_hw(message: Message, command: CommandObject):
    """Формат: /hw 14.12 Матан | Решить задачи 12-18 (доступно всем)"""
    args = (command.args or "").strip()
    if "|" not in args:
        await retry(lambda: message.answer(
            "Формат: /hw <code>ДД.ММ Предмет | Текст задания</code>", parse_mode=ParseMode.HTML))
        return
    left, text = [x.strip() for x in args.split("|", 1)]
    parts = left.split(maxsplit=1)
    if len(parts) < 2 or not text:
        await retry(lambda: message.answer(
            "Формат: /hw <code>ДД.ММ Предмет | Текст задания</code>", parse_mode=ParseMode.HTML))
        return

    deadline, subject = parts[0], parts[1]
    hid = HOMEWORK["next_id"]
    HOMEWORK["next_id"] += 1
    HOMEWORK["items"].append({
        "id": f"hw_{hid}", "num": hid, "deadline": deadline, "subject": subject, "text": text
    })
    save_hw()
    u = message.from_user
    uname = f"{u.full_name} (@{u.username})" if u and u.username else (u.full_name if u else "Telegram")
    record_hw_log("add", u.id if u else None, uname, subject, deadline, text)
    await retry(lambda: message.answer(
        f"✅ ДЗ <code>#{hid}</code> добавлено ({html.escape(subject)}, до {html.escape(deadline)}).",
        parse_mode=ParseMode.HTML))


@dp.message(Command("delhw"))
async def cmd_delhw(message: Message, command: CommandObject):
    if not await require_admin(message):
        return
    arg = (command.args or "").strip().lstrip("#")
    if not arg.isdigit():
        await retry(lambda: message.answer("Формат: /delhw <code>номер</code>", parse_mode=ParseMode.HTML))
        return
    hid = int(arg)
    target = next((x for x in HOMEWORK["items"] if x.get("num") == hid), None)
    if not target:
        await retry(lambda: message.answer(f"ДЗ #{hid} не найдено."))
        return
    HOMEWORK["items"] = [x for x in HOMEWORK["items"] if x.get("num") != hid]
    save_hw()
    u = message.from_user
    uname = f"{u.full_name} (@{u.username})" if u and u.username else (u.full_name if u else "Telegram")
    record_hw_log("delete", u.id if u else None, uname, target.get("subject", ""), target.get("deadline", ""), target.get("text", ""))
    await retry(lambda: message.answer(f"🗑 ДЗ #{hid} удалено."))


@dp.message(Command("exam"))
async def cmd_exam(message: Message, command: CommandObject):
    if not await require_admin(message):
        return
    args = (command.args or "").strip()
    parts = [x.strip() for x in args.split("|")]
    if len(parts) < 3:
        await retry(lambda: message.answer(
            "Формат: /exam <code>ДД.ММ Предмет | Ауд. | Тема 1; Тема 2; Тема 3</code>",
            parse_mode=ParseMode.HTML))
        return
    left_parts = parts[0].split(maxsplit=1)
    d = parse_date(left_parts[0], datetime.now(TZ).date()) if left_parts else None
    if d is None or len(left_parts) < 2:
        await retry(lambda: message.answer(
            "Неверная дата. Пример: /exam <code>24.12 Матан | 418 | Тема 1; Тема 2</code>",
            parse_mode=ParseMode.HTML))
        return

    subject = left_parts[1]
    room = parts[1]
    topics = [t.strip() for t in parts[2].split(";") if t.strip()]
    eid = EXAMS["next_id"]
    EXAMS["next_id"] += 1
    EXAMS["items"].append({
        "id": f"ex_{eid}", "num": eid, "subject": subject,
        "date": d.isoformat(), "type": "Зачёт", "room": room, "topics": topics, "files": []
    })
    save_exams()
    await retry(lambda: message.answer(
        f"🎓 Зачёт <code>#{eid}</code> добавлен: {html.escape(subject)} "
        f"({d:%d.%m}, ауд. {html.escape(room)}), тем: {len(topics)}.",
        parse_mode=ParseMode.HTML))


@dp.message(Command("delexam"))
async def cmd_delexam(message: Message, command: CommandObject):
    if not await require_admin(message):
        return
    arg = (command.args or "").strip().lstrip("#")
    if not arg.isdigit():
        await retry(lambda: message.answer("Формат: /delexam <code>номер</code>", parse_mode=ParseMode.HTML))
        return
    eid = int(arg)
    before = len(EXAMS["items"])
    EXAMS["items"] = [x for x in EXAMS["items"] if x.get("num") != eid]
    if len(EXAMS["items"]) == before:
        await retry(lambda: message.answer(f"Зачёт #{eid} не найден."))
        return
    save_exams()
    await retry(lambda: message.answer(f"🗑 Зачёт #{eid} удалён."))


async def _add_event_cmd(message: Message, command: CommandObject, kind: str):
    if not await require_admin(message):
        return
    today = datetime.now(TZ).date()
    usage = ("Формат: /note <code>ДД.ММ текст</code>" if kind == "note"
             else "Формат: /deadline <code>ДД.ММ [ЧЧ:ММ] текст</code>")
    parts = (command.args or "").split(maxsplit=1)
    d = parse_date(parts[0], today) if parts else None
    if d is None or len(parts) < 2:
        await retry(lambda: message.answer(usage, parse_mode=ParseMode.HTML))
        return

    rest, tm = parts[1].strip(), ""
    if kind == "deadline":
        first, *tail = rest.split(maxsplit=1)
        m = TIME_RE.match(first)
        if m:
            tm = f"{int(m.group(1)):02d}:{m.group(2)}"
            rest = tail[0].strip() if tail else ""
    if not rest:
        await retry(lambda: message.answer(usage, parse_mode=ParseMode.HTML))
        return

    eid = add_event(kind, d, tm, rest[:300])
    e = {"kind": kind, "time": tm, "text": rest[:300]}
    what = "Дедлайн добавлен" if kind == "deadline" else "Заметка добавлена"
    text = (f"✅ {what} на {DAYS_SHORT[d.weekday()]} {d:%d.%m}:\n{event_line(e)}\n"
            f"<i>Удалить: /del {eid}</i>")
    await retry(lambda: message.answer(text, parse_mode=ParseMode.HTML))

    chat, thread = origin_of(message)
    tchat, tthread = target_for(chat, thread)
    if (tchat, tthread) != (chat, thread):
        title = "🔔 <b>Новый дедлайн</b>" if kind == "deadline" else "🔔 <b>Новая заметка</b>"
        await post(message.bot, tchat, tthread,
                   f"{title} на {DAYS_SHORT[d.weekday()]} {d:%d.%m}\n{event_line(e)}")


@dp.message(Command("note"))
async def cmd_note(message: Message, command: CommandObject):
    await _add_event_cmd(message, command, "note")


@dp.message(Command("deadline"))
async def cmd_deadline(message: Message, command: CommandObject):
    await _add_event_cmd(message, command, "deadline")


@dp.message(Command("del"))
async def cmd_del(message: Message, command: CommandObject):
    if not await require_admin(message):
        return
    arg = (command.args or "").strip().lstrip("#")
    if not arg.isdigit():
        await retry(lambda: message.answer("Формат: /del <code>номер</code> (номера видно в /list)",
                                           parse_mode=ParseMode.HTML))
        return
    eid = int(arg)
    before = len(EVENTS["items"])
    EVENTS["items"] = [e for e in EVENTS["items"] if e["id"] != eid]
    if len(EVENTS["items"]) == before:
        await retry(lambda: message.answer(f"Записи #{eid} нет."))
        return
    save_events()
    await retry(lambda: message.answer(f"🗑 Запись #{eid} удалена."))


@dp.message(Command("setweek"))
async def cmd_setweek(message: Message, command: CommandObject):
    today = datetime.now(TZ).date()
    arg = (command.args or "").strip()
    if not arg:
        await retry(lambda: message.answer(
            f"Сейчас неделя: {week_title(today)}.\n"
            "Чтобы изменить: /setweek чёт или /setweek нечёт"))
        return
    if not await require_admin(message):
        return
    even = parse_parity(arg)
    if even is None:
        await retry(lambda: message.answer("Не понял. Пиши: /setweek чёт  или  /setweek нечёт"))
        return
    CONFIG["anchor"] = {"monday": monday_of(today).isoformat(), "even": even}
    save_config()
    mon = monday_of(today)
    await retry(lambda: message.answer(
        f"✅ Текущая неделя ({mon:%d.%m}–{mon + timedelta(days=6):%d.%m}): {week_title(today)}.\n"
        f"Следующая: {week_title(today + timedelta(days=7))}."))


@dp.message(Command("bind"))
async def cmd_bind(message: Message):
    if not await require_admin(message):
        return
    chat, thread = origin_of(message)
    CONFIG["bound"] = {"chat": chat, "thread": thread}
    save_config()
    where = "в этот топик" if thread else "в этот чат"
    await retry(lambda: message.answer(
        f"✅ Теперь уведомления об отменах и утренняя сводка будут приходить {where}."))


@dp.message(Command("unbind"))
async def cmd_unbind(message: Message):
    if not await require_admin(message):
        return
    CONFIG["bound"] = None
    save_config()
    await retry(lambda: message.answer("Привязка снята."))


@dp.message(Command("morning"))
async def cmd_morning(message: Message, command: CommandObject):
    m = CONFIG["morning"]
    arg = (command.args or "").strip().lower()
    if not arg:
        state = f"включена, в {m['time']}" if m["enabled"] else "выключена"
        bound = "" if CONFIG["bound"] else "\n⚠️ Топик не привязан — отправь /bind в нужном топике."
        await retry(lambda: message.answer(f"☀️ Утренняя сводка: {state}.{bound}"))
        return
    if not await require_admin(message):
        return
    if arg in ("off", "выкл"):
        m["enabled"] = False
        text = "☀️ Утренняя сводка выключена."
    elif arg in ("on", "вкл"):
        m["enabled"] = True
        text = f"☀️ Утренняя сводка включена, время {m['time']}."
    else:
        mt = TIME_RE.match(arg)
        if not mt:
            await retry(lambda: message.answer("Формат: /morning 08:00, /morning off или /morning on"))
            return
        m["time"] = f"{int(mt.group(1)):02d}:{mt.group(2)}"
        m["enabled"] = True
        m["last"] = ""
        text = f"☀️ Утренняя сводка включена, время {m['time']}."
    save_config()
    if m["enabled"] and not CONFIG["bound"]:
        text += "\n⚠️ Топик не привязан — отправь /bind в нужном топике."
    await retry(lambda: message.answer(text))


@dp.message(Command("reload"))
async def cmd_reload(message: Message):
    if not await require_admin(message):
        return
    try:
        data = read_schedule_file()
    except Exception as e:
        await retry(lambda: message.answer(f"❌ Ошибка в schedule.json: {e}"))
        return
    SCHEDULE.clear()
    SCHEDULE.update(data)
    trigger_sync()
    await retry(lambda: message.answer("✅ Расписание перечитано из schedule.json и синхронизировано."))


def _target_user_id(message: Message, command: CommandObject):
    arg = (command.args or "").strip()
    if arg.lstrip("-").isdigit():
        return int(arg)
    r = message.reply_to_message
    if r and r.from_user and not r.forum_topic_created:
        return r.from_user.id
    return None


@dp.message(Command("admins"))
async def cmd_admins(message: Message):
    if not await require_admin(message):
        return
    ids = "\n".join(f"• <code>{uid}</code>" for uid in sorted(all_admin_ids()))
    await retry(lambda: message.answer(f"👑 <b>Администраторы бота:</b>\n{ids}", parse_mode=ParseMode.HTML))


@dp.message(Command("addadmin"))
async def cmd_addadmin(message: Message, command: CommandObject):
    if not await require_admin(message):
        return
    uid = _target_user_id(message, command)
    if uid is None:
        await retry(lambda: message.answer("Формат: /addadmin <code>ID</code> или ответом на сообщение человека",
                                           parse_mode=ParseMode.HTML))
        return
    if uid not in all_admin_ids():
        CONFIG["admins"].append(uid)
        save_config()
    await retry(lambda: message.answer(f"✅ Админ добавлен: <code>{uid}</code>",
                                       parse_mode=ParseMode.HTML))


@dp.message(Command("deladmin"))
async def cmd_deladmin(message: Message, command: CommandObject):
    if not await require_admin(message):
        return
    uid = _target_user_id(message, command)
    if uid is None or uid not in CONFIG["admins"]:
        await retry(lambda: message.answer("Такого админа нет в ручном списке."))
        return
    CONFIG["admins"].remove(uid)
    save_config()
    await retry(lambda: message.answer(f"🗑 Админ удалён: <code>{uid}</code>",
                                       parse_mode=ParseMode.HTML))


# ───────────────────────── кнопки расписания ─────────────────────────

@dp.callback_query(F.data.regexp(r"^(now|w:\d+|day:\d+)$"))
async def on_button(call: CallbackQuery):
    now = datetime.now(TZ)
    today = now.date()
    data = call.data

    if data == "now":
        text, markup = build_now(now), keyboard(None)
    elif data.startswith("w:"):
        n = max(0, min(MAX_AHEAD, int(data.split(":")[1])))
        monday = monday_of(today) + timedelta(days=7 * n)
        text, markup = build_week(monday, today, week_label(n)), keyboard(("w", n))
    else:
        n = max(1, min(MAX_DAYS, int(data.split(":")[1])))
        text = build_day(today + timedelta(days=n), today)
        markup = keyboard(("d", n))

    await safe_edit(call.message, text, markup)
    await safe_answer(call)


# ───────────────────────── админ-панель отмены ─────────────────────────

@dp.callback_query(F.data.startswith("c:"))
async def on_admin(call: CallbackQuery):
    uid = call.from_user.id
    msg = call.message
    if not await is_admin(call.bot, msg.chat, uid):
        await safe_answer(call, "Только для админов", alert=True)
        return

    chat, thread = msg.chat.id, (msg.message_thread_id if msg.is_topic_message else None)
    parts = call.data.split(":")
    action = parts[1]

    if action == "x":
        PENDING.pop(uid, None)
        try:
            await msg.delete()
        except TelegramBadRequest:
            pass
        await safe_answer(call)
        return

    if action == "menu":
        PENDING.pop(uid, None)
        await safe_edit(msg, ADMIN_MENU_TEXT, admin_days_kb())
        await safe_answer(call)
        return

    d = datetime.strptime(parts[2], "%Y%m%d").date()

    if action == "d":
        PENDING.pop(uid, None)
        await safe_edit(msg, admin_day_text(d), admin_lessons_kb(d))
        await safe_answer(call)
        return

    if action == "l":
        hhmm = parts[3]
        item = next((x for x in lessons_on(d) if f"{x[0]:%H%M}" == hhmm), None)
        if item is None:
            await safe_answer(call, "Такой пары нет", alert=True)
            return
        s, e, n, r = item
        key = ckey(s)

        if key in CANCELS:
            del CANCELS[key]
            save_cancels()
            await safe_edit(msg, admin_day_text(d), admin_lessons_kb(d))
            await safe_answer(call, "Пара возвращена ✅")
            tchat, tthread = target_for(chat, thread)
            await post(call.bot, tchat, tthread,
                       f"✅ <b>Пара возвращена</b>\n{DAYS_SHORT[d.weekday()]} {d:%d.%m}, "
                       f"{html.escape(fmt(s, n, r))}")
            return

        PENDING[uid] = {"chat": chat, "thread": thread, "msg": msg.message_id,
                        "key": key, "date": d, "item": item}
        cancel_kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="◀️ Не отменять", callback_data=f"c:d:{d:%Y%m%d}")]])
        await safe_edit(
            msg,
            f"Отмена пары:\n<b>{html.escape(fmt(s, n, r))}</b> ({d:%d.%m})\n\n"
            "✍️ Напиши причину <b>ответом на это сообщение</b>\n"
            "(или отправь «-», если причину указывать не нужно).",
            cancel_kb)
        await safe_answer(call)


def is_pending_reply(message: Message) -> bool:
    if not message.from_user or not message.text:
        return False
    p = PENDING.get(message.from_user.id)
    return bool(p and p["chat"] == message.chat.id)


@dp.message(F.text, is_pending_reply)
async def receive_reason(message: Message):
    p = PENDING.pop(message.from_user.id)
    text = message.text.strip()
    reason = "" if text in {"-", "—", "–"} else text[:200]

    CANCELS[p["key"]] = reason
    save_cancels()

    d = p["date"]
    s, e, n, r = p["item"]
    try:
        await retry(lambda: message.bot.edit_message_text(
            chat_id=p["chat"], message_id=p["msg"],
            text=admin_day_text(d) + "\n\n✅ Пара отменена, уведомление отправлено.",
            reply_markup=admin_lessons_kb(d), parse_mode=ParseMode.HTML))
    except TelegramBadRequest:
        pass
    try:
        await message.delete()
    except TelegramBadRequest:
        pass

    note = (f"❌ <b>Пара отменена</b>\n{DAYS_SHORT[d.weekday()]} {d:%d.%m}, "
            f"{html.escape(fmt(s, n, r))}")
    if reason:
        note += f"\nПричина: <i>{html.escape(reason)}</i>"
    tchat, tthread = target_for(p["chat"], p["thread"])
    await post(message.bot, tchat, tthread, note)


# ───────────────────────── утренняя сводка ─────────────────────────

async def morning_tick(bot: Bot):
    now = datetime.now(TZ)
    today = now.date()
    prune_events(today)

    m, b = CONFIG["morning"], CONFIG["bound"]
    if not (m["enabled"] and b) or m["last"] == today.isoformat():
        return
    h, mi = map(int, m["time"].split(":"))
    due = now.replace(hour=h, minute=mi, second=0, microsecond=0)
    if not (due <= now < due + timedelta(hours=3)):
        return

    m["last"] = today.isoformat()
    save_config()
    text = build_morning(today)
    if text:
        await post(bot, b["chat"], b["thread"], text)


async def scheduler_loop(bot: Bot):
    while True:
        try:
            await morning_tick(bot)
        except Exception:
            logging.exception("Ошибка планировщика")
        await asyncio.sleep(30)


async def main():
    global BOT_INSTANCE
    logging.basicConfig(level=logging.INFO)
    await sync_to_github()

    bot = Bot(TOKEN, session=AiohttpSession(timeout=60))
    BOT_INSTANCE = bot

    app = web.Application(middlewares=[cors_middleware], client_max_size=MAX_UPLOAD_BYTES)
    app.router.add_get("/api/data", api_get_data)
    app.router.add_post("/api/hw", api_post_hw)
    app.router.add_post("/api/exams", api_post_exams)
    app.router.add_post("/api/cancel", api_post_cancel)
    app.router.add_post("/api/lesson_notes", api_post_lesson_notes)
    app.router.add_post("/api/lectures", api_post_lectures)
    app.router.add_post("/api/materials", api_post_lectures)
    app.router.add_post("/api/teachers", api_post_teachers)
    app.router.add_post("/api/topics", api_post_topics)
    app.router.add_post("/api/teams", api_post_teams)
    app.router.add_post("/api/upload", api_upload_file)
    app.router.add_get("/files/{filename}", api_serve_file)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", API_PORT)
    await site.start()
    logging.info("Mini App API запущен на порту %s", API_PORT)

    task = asyncio.create_task(scheduler_loop(bot))
    try:
        await dp.start_polling(bot)
    finally:
        task.cancel()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
