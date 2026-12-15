import asyncio
import base64
import copy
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
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

try:
    from zoneinfo import ZoneInfo
    TZ_NAME = os.getenv("TZ_NAME", "Asia/Vladivostok")
    TZ = ZoneInfo(TZ_NAME)
except Exception:
    TZ_NAME = "Asia/Vladivostok"
    TZ = timezone(timedelta(hours=10))

TOKEN = os.getenv("BOT_TOKEN", "")
GH_TOKEN = os.getenv("GH_TOKEN", "")
GH_REPO = os.getenv("GH_REPO", "")  # например: noterq/shedulik-app
APP_URL = os.getenv("APP_URL", "https://t.me/pipiskiiiq_bot/shedilk")
API_PORT = int(os.getenv("PORT", "8080"))
BACKUP_CHAT_ENV = os.getenv("BACKUP_CHAT_ID", "").strip()
MOODLE_ICS_ENV = os.getenv("MOODLE_ICS_URL", "").strip()
MOODLE_PROXY_ENV = os.getenv("MOODLE_PROXY_URL", "").strip()
MOODLE_SYNC_INTERVAL = 1800  # проверять Moodle каждые 30 минут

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
_MEMBER_CACHE: dict[int, tuple[float, bool]] = {}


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
EXTRA_LESSONS: dict = jload("extra_lessons.json", {"next_id": 1, "items": []})
ANNOUNCEMENTS: dict = jload("announcements.json", {"next_id": 1, "items": [], "scheduled": []})
ANNOUNCEMENTS.setdefault("scheduled", [])
ACTIVITY: dict = jload("activity.json", {"visits": {}, "material_views": {}})
FILES_INDEX: dict = jload("files_index.json", {})
MOODLE_STATE: dict = jload("moodle_state.json", {"seen_uids": {}, "last_sync": 0})

CONFIG: dict = {
    "admins": [],
    "admin_names": {},
    "protect_delete": False,
    "bound": None,
    "hw_topic": None,
    "backup_chat": int(BACKUP_CHAT_ENV) if BACKUP_CHAT_ENV.lstrip("-").isdigit() else None,
    "moodle_url": MOODLE_ICS_ENV,
    "morning": {"enabled": True, "time": "08:00", "last": ""},
    "reminders": {"enabled": True, "time": "20:00", "last": ""},
    "weekly_digest": {"enabled": True, "time": "19:00", "last": ""},
    "anchor": {"monday": "2026-11-16", "even": True},
}
_loaded = jload("config.json", {})
for _k, _v in _loaded.items():
    if isinstance(CONFIG.get(_k), dict) and isinstance(_v, dict):
        CONFIG[_k].update(_v)
    else:
        CONFIG[_k] = _v
if CONFIG.get("backup_chat") is None and BACKUP_CHAT_ENV.lstrip("-").isdigit():
    CONFIG["backup_chat"] = int(BACKUP_CHAT_ENV)
if not CONFIG.get("moodle_url") and MOODLE_ICS_ENV:
    CONFIG["moodle_url"] = MOODLE_ICS_ENV


def all_admin_ids() -> set[int]:
    return OWNER_IDS | {int(x) for x in CONFIG.get("admins", [])}


def save_files_index():
    jsave("files_index.json", FILES_INDEX)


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
    for hw in HOMEWORK.get("items", []):
        if any(f.get("stored") == stored_name for f in hw.get("files", [])):
            return True
    return False


def _cleanup_unused_files(stored_names: list[str]) -> None:
    changed_idx = False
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
        if base in FILES_INDEX:
            FILES_INDEX.pop(base, None)
            changed_idx = True
    if changed_idx:
        save_files_index()


# ───────────────────────── проверка членства в группе ─────────────────────────

async def is_group_member(user_id: int | None) -> bool:
    """Проверяет, состоит ли пользователь в привязанной группе (/bind). Админы всегда имеют доступ."""
    if not user_id:
        return False
    if user_id in all_admin_ids():
        return True
    bound = CONFIG.get("bound")
    if not bound or not bound.get("chat") or not BOT_INSTANCE:
        return True

    cached = _MEMBER_CACHE.get(user_id)
    if cached and time.time() - cached[0] < 300:
        return cached[1]

    chat_id = bound["chat"]
    try:
        member = await BOT_INSTANCE.get_chat_member(chat_id, user_id)
        status = getattr(member, "status", "")
        if status in ("creator", "administrator", "member"):
            ok = True
        elif status == "restricted":
            ok = bool(getattr(member, "is_member", True))
        else:
            ok = False
    except TelegramBadRequest as e:
        msg = str(e).lower()
        if "user not found" in msg or "participant" in msg:
            ok = False
        else:
            logging.warning("get_chat_member bad request for %s: %s", user_id, e)
            ok = True
    except Exception as e:
        logging.warning("get_chat_member error for %s: %s", user_id, e)
        ok = cached[1] if cached else True

    _MEMBER_CACHE[user_id] = (time.time(), ok)
    return ok


# ───────────────────────── синхронизация с GitHub (обезличенный резерв) ─────────────────────────

def _sanitize_payload_for_github(payload: dict) -> dict:
    """Убирает персональные ID и имена студентов из публичного data.json на GitHub."""
    safe = copy.deepcopy(payload)
    safe.pop("admins", None)

    for key, notes in safe.get("lesson_notes", {}).items():
        for n in notes:
            n.pop("author_id", None)
            n.pop("author_name", None)

    for lec in safe.get("lectures", []):
        lec.pop("author_id", None)
        lec.pop("author_name", None)
        for f in _item_files(lec):
            f.pop("tg_file_id", None)

    for lst in safe.get("topic_lists", []):
        for it in lst.get("items", []):
            users = _get_item_users(it)
            it["users"] = [{"id": 0, "name": f"Участник {i + 1}"} for i in range(len(users))]
            it.pop("user_id", None)
            it.pop("user_name", None)

    for ex in safe.get("exams", []):
        for f in ex.get("files", []):
            f.pop("tg_file_id", None)
        for n in ex.get("notes", []):
            n.pop("author_id", None)
            n.pop("author_name", None)

    for tm in safe.get("teams", []):
        tm.pop("author_id", None)
        members = tm.get("members", [])
        tm["members"] = [{"id": 0, "name": f"Участник {i + 1}"} for i in range(len(members))]

    for hw in safe.get("homework", []):
        hw.pop("author_id", None)
        hw.pop("author_name", None)
        hw.pop("tg_msg_key", None)
        hw.pop("reply_msg_id", None)
        for f in hw.get("files", []):
            f.pop("tg_file_id", None)

    for ann in safe.get("announcements", []):
        ann.pop("author_id", None)
        ann.pop("author_name", None)
        readers = ann.get("readers", [])
        ann["readers"] = [{"id": 0, "name": f"Участник {i + 1}"} for i in range(len(readers))]

    return safe


def build_public_payload(for_github: bool = False) -> dict:
    payload = {
        "anchor": CONFIG["anchor"],
        "admins": sorted(all_admin_ids()),
        "schedule": {
            k: {str(d): [list(x) for x in v] for d, v in days.items()}
            for k, days in SCHEDULE.items()
        },
        "extra_lessons": EXTRA_LESSONS["items"],
        "cancellations": CANCELS,
        "events": EVENTS["items"],
        "lesson_notes": LESSON_NOTES.get("by_key", {}),
        "exams": EXAMS["items"],
        "homework": HOMEWORK["items"],
        "teachers": TEACHERS["items"],
        "topic_lists": TOPICS["lists"],
        "teams": TEAMS["items"],
        "lectures": LECTURES["items"],
        "announcements": ANNOUNCEMENTS["items"],
    }
    return _sanitize_payload_for_github(payload) if for_github else payload


async def sync_to_github() -> None:
    """Дублирует обезличенные актуальные данные в data.json на GitHub."""
    if not GH_TOKEN or not GH_REPO:
        return

    content_b64 = base64.b64encode(
        json.dumps(build_public_payload(for_github=True), ensure_ascii=False, indent=2).encode("utf-8")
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
    trigger_sync()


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


def save_extra_lessons():
    jsave("extra_lessons.json", EXTRA_LESSONS)
    trigger_sync()


def save_announcements():
    jsave("announcements.json", ANNOUNCEMENTS)
    trigger_sync()


def save_activity():
    jsave("activity.json", ACTIVITY)


def record_visit(uid: int | None, uname: str) -> None:
    if not uid:
        return
    today = datetime.now(TZ).date()
    today_iso = today.isoformat()
    visits = ACTIVITY.setdefault("visits", {})
    day_map = visits.setdefault(today_iso, {})
    key = str(uid)
    changed = False
    if day_map.get(key) != uname:
        day_map[key] = uname
        changed = True
    cutoff = (today - timedelta(days=30)).isoformat()
    for d_k in list(visits.keys()):
        if d_k < cutoff:
            visits.pop(d_k, None)
            changed = True
    if changed:
        save_activity()


def build_activity_stats() -> dict:
    today = datetime.now(TZ).date()
    visits = ACTIVITY.get("visits", {})
    daily = []
    wau_ids: set[str] = set()
    for offset in range(6, -1, -1):
        d = today - timedelta(days=offset)
        d_iso = d.isoformat()
        day_map = visits.get(d_iso, {})
        if isinstance(day_map, dict):
            wau_ids.update(day_map.keys())
            cnt = len(day_map)
        else:
            cnt = 0
        daily.append({"date": d.strftime("%d.%m"), "day": DAYS_SHORT[d.weekday()], "count": cnt})

    today_map = visits.get(today.isoformat(), {})
    dau = len(today_map) if isinstance(today_map, dict) else 0

    views_map = ACTIVITY.get("material_views", {})
    total_views = sum(int(v or 0) for v in views_map.values())
    lec_by_id = {x.get("id"): x for x in LECTURES.get("items", [])}
    top_materials = []
    for lid, vcnt in sorted(views_map.items(), key=lambda kv: int(kv[1] or 0), reverse=True):
        lec = lec_by_id.get(lid)
        if not lec or int(vcnt or 0) <= 0:
            continue
        top_materials.append({
            "id": lid,
            "title": lec.get("title", "Материал"),
            "subject": lec.get("subject", ""),
            "views": int(vcnt),
        })
        if len(top_materials) >= 5:
            break

    contrib: dict[str, dict] = {}

    def _bump(raw_name: str, field: str):
        name = str(raw_name or "").strip()
        if not name or name.startswith("Moodle") or name in ("Telegram", "Админ"):
            return
        clean = re.sub(r"\s*\(топик\)$", "", name).strip()
        row = contrib.setdefault(clean, {"name": clean, "materials": 0, "hw": 0, "notes": 0, "total": 0})
        row[field] += 1
        row["total"] += 1

    for lec in LECTURES.get("items", []):
        _bump(lec.get("author_name", ""), "materials")
    for lg in HW_LOGS.get("items", []):
        if lg.get("action") in ("add", "batch_add"):
            _bump(lg.get("user_name", ""), "hw")
    for notes in LESSON_NOTES.get("by_key", {}).values():
        for nt in notes:
            _bump(nt.get("author_name", ""), "notes")

    top_contributors = sorted(contrib.values(), key=lambda x: x["total"], reverse=True)[:5]

    return {
        "dau": dau,
        "wau": len(wau_ids),
        "total_views": total_views,
        "daily": daily,
        "top_materials": top_materials,
        "top_contributors": top_contributors,
    }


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

BELL_SLOTS = [
    (1, "09:00", "10:30"),
    (2, "10:40", "12:10"),
    (3, "12:20", "13:50"),
    (4, "14:00", "15:30"),
    (5, "15:40", "17:10"),
    (6, "17:20", "18:50"),
]
BELL_END_BY_START = {s: e for _, s, e in BELL_SLOTS}
BELL_TIME_FIXES = {"10:30": "10:40", "12:10": "12:20"}

DEFAULT_SCHEDULE = {
    "even": {
        0: [("10:40", BZD, "208"), ("12:20", HIST, "0214"), ("14:00", HIST, "0436")],
        1: [("10:40", L, LISTS), ("14:00", ORG, "0436"), ("15:40", FIZ, "")],
        2: [("10:40", VVS, "0410"), ("12:20", OFIB, "0406"), ("14:00", ORG, "407")],
        3: [("09:00", IT, "0406"), ("10:40", L, LISTS), ("14:00", MAT, "418"), ("15:40", FIZ, "")],
        4: [("09:00", MAT, "0317"), ("10:40", IT, "403/8")],
        5: [("09:00", OFIB, "0406"), ("10:40", ALG, "0414"), ("12:20", ALG, "0302")],
    },
    "odd": {
        0: [("09:00", OFIB, "0312"), ("10:40", BZD, "208"), ("12:20", HIST, "0214"), ("14:00", HIST, "0436")],
        1: [("10:40", L, LISTS), ("14:00", VVS, "0406"), ("15:40", FIZ, "")],
        2: [("10:40", VVS, "0410"), ("12:20", OFIB, "0406"), ("14:00", ORG, "407")],
        3: [("10:40", L, LISTS), ("14:00", MAT, "418"), ("15:40", FIZ, "")],
        4: [("09:00", MAT, "0317"), ("10:40", IT, "403/8"), ("12:20", BZD, "418")],
        5: [("09:00", OFIB, "0406"), ("10:40", ALG, "0414"), ("12:20", ALG, "0302")],
    },
}

SCHEDULE: dict = {}


def save_schedule_file() -> None:
    raw = {
        k: {str(d): [list(x) for x in v] for d, v in sorted(days.items())}
        for k, days in SCHEDULE.items()
    }
    jsave("schedule.json", raw)
    trigger_sync()


def read_schedule_file() -> dict:
    data_path = os.path.join(DATA_DIR, "schedule.json")
    app_path = os.path.join(APP_DIR, "schedule.json")
    path = data_path if os.path.exists(data_path) else app_path
    if not os.path.exists(path):
        raw = {k: {str(d): [list(x) for x in v] for d, v in days.items()}
               for k, days in DEFAULT_SCHEDULE.items()}
        with open(data_path, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=1)
        return copy.deepcopy(DEFAULT_SCHEDULE)
    with open(path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    result = {}
    for key in ("even", "odd"):
        result[key] = {}
        for d, lessons in raw.get(key, {}).items():
            day = int(d)
            if not 0 <= day <= 6:
                raise ValueError(f"день недели должен быть 0..6, а не {d}")
            items = []
            for entry in lessons:
                t, name, *rest = entry
                t = BELL_TIME_FIXES.get(t, t)
                datetime.strptime(t, "%H:%M")
                items.append((t, name, rest[0] if rest else ""))
            result[key][day] = sorted(items, key=lambda x: x[0])
    return result


def load_schedule() -> None:
    try:
        data = read_schedule_file()
    except Exception as e:
        logging.error("schedule.json: %s — использую встроенное расписание", e)
        data = copy.deepcopy(DEFAULT_SCHEDULE)
    SCHEDULE.clear()
    SCHEDULE.update(data)


load_schedule()


# ───────────────────────── парсинг дат (раньше API для ДЗ) ─────────────────────────

TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def parse_date(tok: str, today: date):
    t = tok.strip().lower()
    if t in ("сегодня", "today"):
        return today
    if t in ("завтра", "tomorrow"):
        return today + timedelta(days=1)
    if t == "послезавтра":
        return today + timedelta(days=2)
    iso_m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", t)
    if iso_m:
        try:
            return date(int(iso_m.group(1)), int(iso_m.group(2)), int(iso_m.group(3)))
        except ValueError:
            return None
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


def normalize_hw_deadline(raw: str) -> tuple[str, str]:
    """Возвращает (display_deadline, iso_date_or_empty)."""
    s = str(raw or "").strip()[:40]
    if not s:
        return "скоро", ""
    parsed = parse_date(s, datetime.now(TZ).date())
    if parsed:
        return parsed.strftime("%d.%m.%Y") if len(s) >= 8 and "." in s else parsed.strftime("%d.%m"), parsed.isoformat()
    return s, ""


def hw_deadline_iso(item: dict) -> str:
    if item.get("deadline_iso"):
        return str(item["deadline_iso"])
    _, iso = normalize_hw_deadline(item.get("deadline", ""))
    return iso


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


async def auth_member(request: web.Request):
    """Проверяет подпись Telegram и членство в группе. Возвращает (user, uid, uname, is_adm, err_resp)."""
    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    if user is None or "id" not in user:
        return None, None, "", False, web.json_response({"error": "Открой приложение внутри Telegram"}, status=401)
    uid = int(user["id"])
    uname = format_tg_user(user)
    is_adm = uid in all_admin_ids()
    if not is_adm and not await is_group_member(uid):
        return None, uid, uname, False, web.json_response(
            {"error": "Доступ разрешён только участникам учебной группы"}, status=403
        )
    return user, uid, uname, is_adm, None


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


def build_admin_panel_state() -> dict:
    names = CONFIG.get("admin_names", {})
    return {
        "morning": CONFIG.get("morning", {"enabled": True, "time": "08:00"}),
        "reminders": CONFIG.get("reminders", {"enabled": True, "time": "20:00"}),
        "weekly_digest": CONFIG.get("weekly_digest", {"enabled": True, "time": "19:00"}),
        "protect_delete": bool(CONFIG.get("protect_delete", False)),
        "has_bound": bool(CONFIG.get("bound")),
        "owner_admins": [
            {"id": int(oid), "name": names.get(str(oid), f"ID {oid}")}
            for oid in sorted(OWNER_IDS)
        ],
        "extra_admins": [
            {"id": int(aid), "name": names.get(str(aid), f"ID {aid}")}
            for aid in CONFIG.get("admins", [])
            if int(aid) not in OWNER_IDS
        ],
    }


async def api_get_data(request: web.Request):
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    user = verify_telegram_init_data(init_data)
    uid = int(user["id"]) if user and "id" in user else None
    is_adm = bool(uid and uid in all_admin_ids())
    is_mem = bool(is_adm or (uid and await is_group_member(uid)))

    if uid and is_mem:
        uname = format_tg_user(user)
        record_visit(uid, uname)
        if is_adm and CONFIG.setdefault("admin_names", {}).get(str(uid)) != uname:
            CONFIG["admin_names"][str(uid)] = uname
            jsave("config.json", CONFIG)

    # Посторонним отдаём обезличенную версию данных
    payload = build_public_payload(for_github=not is_mem)
    payload["is_admin"] = is_adm
    payload["is_member"] = is_mem
    payload["user_id"] = uid
    payload["has_backup_chat"] = bool(CONFIG.get("backup_chat"))
    payload["protect_delete"] = bool(CONFIG.get("protect_delete", False))
    payload["moodle_connected"] = bool(CONFIG.get("moodle_url") or MOODLE_ICS_ENV) if is_adm else False
    payload["moodle_last_sync"] = int(MOODLE_STATE.get("last_sync", 0)) if is_adm else 0
    payload["hw_logs"] = HW_LOGS.get("items", [])[:100] if is_adm else []
    payload["activity_stats"] = build_activity_stats() if is_adm else None
    payload["admin_panel"] = build_admin_panel_state() if is_adm else None
    payload["scheduled_announcements"] = ANNOUNCEMENTS.get("scheduled", []) if is_adm else []
    return web.json_response(payload)


async def api_post_moodle(request: web.Request):
    """Управление и ручная синхронизация ДЗ из Moodle прямо из Mini App (только админы)."""
    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    uid = int(user["id"]) if user and "id" in user else None
    if not uid or uid not in all_admin_ids():
        return web.json_response({"error": "Синхронизация с Moodle доступна только админам"}, status=403)

    body = await request.json()
    action = body.get("action")

    if action == "set_url":
        url = str(body.get("url", "")).strip()
        if not (url.startswith("http://") or url.startswith("https://")):
            return web.json_response({"error": "Вставь полную ссылку из Moodle (https://...)"}, status=400)
        CONFIG["moodle_url"] = url
        save_config()
        added, updated, err = await sync_moodle_ics(notify_chat=False)
        if err:
            return web.json_response({"error": f"Ссылка сохранена, но ошибка загрузки: {err}"}, status=502)
        return web.json_response({
            "ok": True,
            "added": added,
            "updated": updated,
            "moodle_connected": True,
            "moodle_last_sync": int(MOODLE_STATE.get("last_sync", 0)),
            "homework": HOMEWORK["items"],
            "hw_logs": HW_LOGS.get("items", [])[:100],
        })

    elif action == "sync":
        if not (CONFIG.get("moodle_url") or MOODLE_ICS_ENV):
            return web.json_response({"error": "Сначала укажи ссылку календаря Moodle в Настройках"}, status=400)
        added, updated, err = await sync_moodle_ics(notify_chat=bool(body.get("notify", False)))
        if err:
            return web.json_response({"error": f"Ошибка Moodle: {err}"}, status=502)
        return web.json_response({
            "ok": True,
            "added": added,
            "updated": updated,
            "moodle_connected": True,
            "moodle_last_sync": int(MOODLE_STATE.get("last_sync", 0)),
            "homework": HOMEWORK["items"],
            "hw_logs": HW_LOGS.get("items", [])[:100],
        })

    elif action == "import_ics":
        ics_text = str(body.get("ics_text", ""))
        if not ics_text or len(ics_text) > 2_000_000:
            return web.json_response({"error": "Файл .ics пустой или слишком большой"}, status=400)
        added, updated, err = await import_moodle_ics_text(ics_text, notify_chat=bool(body.get("notify", False)))
        if err:
            return web.json_response({"error": err}, status=400)
        return web.json_response({
            "ok": True,
            "added": added,
            "updated": updated,
            "moodle_connected": bool(CONFIG.get("moodle_url") or MOODLE_ICS_ENV),
            "moodle_last_sync": int(MOODLE_STATE.get("last_sync", 0)),
            "homework": HOMEWORK["items"],
            "hw_logs": HW_LOGS.get("items", [])[:100],
        })

    elif action == "disable":
        CONFIG["moodle_url"] = ""
        save_config()
        return web.json_response({
            "ok": True,
            "moodle_connected": bool(MOODLE_ICS_ENV),
            "moodle_last_sync": int(MOODLE_STATE.get("last_sync", 0)),
        })

    return web.json_response({"error": "Неизвестное действие"}, status=400)


def _sanitize_hw_files(raw_files) -> list[dict]:
    files = []
    if not isinstance(raw_files, list):
        return files
    for f in raw_files[:15]:
        if not isinstance(f, dict):
            continue
        stored = os.path.basename(str(f.get("stored", "")).strip())
        if not stored:
            continue
        entry = {
            "name": str(f.get("name", stored)).strip()[:120] or stored,
            "stored": stored,
            "size": int(f.get("size", 0) or 0),
        }
        if f.get("tg_file_id"):
            entry["tg_file_id"] = str(f["tg_file_id"])
        files.append(entry)
    return files


async def api_post_hw(request: web.Request):
    """Одиночное ДЗ — участникам группы; пакетный лист ДЗ (batch_add) и очистка логов — только админам."""
    _, uid, uname, is_adm, err = await auth_member(request)
    if err:
        return err

    body = await request.json()
    action = body.get("action")

    if action == "add":
        subject = str(body.get("subject", "")).strip()[:120]
        deadline_disp, deadline_iso = normalize_hw_deadline(body.get("deadline", ""))
        deadline_time = str(body.get("deadline_time", "")).strip()[:5]
        if deadline_time and not TIME_RE.match(deadline_time):
            deadline_time = ""
        if deadline_time and deadline_iso and deadline_time not in deadline_disp:
            deadline_disp = f"{deadline_disp} {deadline_time}"
        text = str(body.get("text", "")).strip()[:1000]
        files = _sanitize_hw_files(body.get("files"))
        if not subject or (not text and not files):
            return web.json_response({"error": "Заполни предмет и текст (или прикрепи файл)"}, status=400)
        if not text and files:
            text = "Задание во вложении"
        hid = HOMEWORK["next_id"]
        HOMEWORK["next_id"] += 1
        HOMEWORK["items"].append({
            "id": f"hw_{hid}",
            "num": hid,
            "deadline": deadline_disp,
            "deadline_iso": deadline_iso,
            "deadline_time": deadline_time,
            "subject": subject,
            "text": text,
            "files": files,
            "author_id": uid,
        })
        save_hw()
        record_hw_log("add", uid, uname, subject, deadline_disp, text)

    elif action == "batch_add":
        if not is_adm:
            return web.json_response({"error": "Лист ДЗ доступен только админам"}, status=403)
        raw_items = body.get("items", [])
        added = 0
        for row in raw_items:
            if not isinstance(row, dict):
                continue
            subject = str(row.get("subject", "")).strip()[:120]
            deadline_disp, deadline_iso = normalize_hw_deadline(row.get("deadline", ""))
            text = str(row.get("text", "")).strip()[:1000]
            if not subject or not text:
                continue
            hid = HOMEWORK["next_id"]
            HOMEWORK["next_id"] += 1
            HOMEWORK["items"].append({
                "id": f"hw_{hid}",
                "num": hid,
                "deadline": deadline_disp,
                "deadline_iso": deadline_iso,
                "subject": subject,
                "text": text,
            })
            record_hw_log("batch_add", uid, uname, subject, deadline_disp, text)
            added += 1
        if added == 0:
            return web.json_response({"error": "Заполни хотя бы одну строку с заданием"}, status=400)
        save_hw()

    elif action == "edit":
        item_id = str(body.get("id", ""))
        subject = str(body.get("subject", "")).strip()[:120]
        deadline_raw = str(body.get("deadline", "")).strip()
        deadline_time = str(body.get("deadline_time", "")).strip()[:5]
        if deadline_time and not TIME_RE.match(deadline_time):
            deadline_time = ""
        text = str(body.get("text", "")).strip()[:1000]
        has_files_field = "files" in body
        new_files = _sanitize_hw_files(body.get("files")) if has_files_field else None
        if not subject or (not text and not (new_files or [])):
            return web.json_response({"error": "Заполни предмет и текст"}, status=400)
        if not text and new_files:
            text = "Задание во вложении"
        removed_files: list[str] = []
        for item in HOMEWORK["items"]:
            if item.get("id") == item_id:
                if CONFIG.get("protect_delete") and not is_adm and item.get("author_id") != uid:
                    return web.json_response({"error": "Включена защита: править чужие ДЗ могут только админы"}, status=403)
                old_subj = item.get("subject", "")
                old_dead = item.get("deadline", "")
                old_txt = item.get("text", "")
                if deadline_raw:
                    new_dead, new_iso = normalize_hw_deadline(deadline_raw)
                else:
                    new_dead = old_dead or "скоро"
                    new_iso = item.get("deadline_iso", "")
                if deadline_time and new_iso and deadline_time not in new_dead:
                    new_dead = f"{new_dead} {deadline_time}"
                item["subject"] = subject
                item["deadline"] = new_dead
                item["deadline_iso"] = new_iso
                item["deadline_time"] = deadline_time
                item["text"] = text
                if has_files_field:
                    old_stored = {f.get("stored") for f in item.get("files", [])}
                    new_stored = {f.get("stored") for f in new_files}
                    removed_files = [s for s in (old_stored - new_stored) if s]
                    item["files"] = new_files
                record_hw_log(
                    "edit", uid, uname, subject, new_dead, text,
                    old_subject=old_subj, old_deadline=old_dead, old_text=old_txt,
                )
                break
        save_hw()
        if removed_files:
            _cleanup_unused_files(removed_files)

    elif action == "delete":
        item_id = str(body.get("id", ""))
        target = next((x for x in HOMEWORK["items"] if x.get("id") == item_id), None)
        if target:
            if CONFIG.get("protect_delete") and not is_adm and target.get("author_id") != uid:
                return web.json_response({"error": "Включена защита: удалять чужие ДЗ могут только админы"}, status=403)
            removed_files = [f.get("stored", "") for f in target.get("files", [])]
            HOMEWORK["items"] = [x for x in HOMEWORK["items"] if x.get("id") != item_id]
            save_hw()
            if removed_files:
                _cleanup_unused_files(removed_files)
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


async def _backup_file_to_telegram(dest_path: str, orig_name: str, stored_name: str) -> str:
    """Дублирует загруженный файл в резервный Telegram-канал, возвращая file_id."""
    backup_chat = CONFIG.get("backup_chat")
    if not backup_chat or not BOT_INSTANCE:
        return ""
    try:
        doc = FSInputFile(dest_path, filename=orig_name)
        msg = await BOT_INSTANCE.send_document(
            chat_id=backup_chat,
            document=doc,
            caption=f"📦 {stored_name}\n📄 {orig_name[:200]}",
            disable_notification=True,
        )
        if msg.document and msg.document.file_id:
            FILES_INDEX[stored_name] = msg.document.file_id
            save_files_index()
            return msg.document.file_id
    except Exception:
        logging.exception("Не удалось сделать резервную копию файла %s в Telegram", stored_name)
    return ""


async def api_upload_file(request: web.Request):
    """Загрузка файлов: к зачётам — только админы; материалы (?scope=material|lecture) — участники группы."""
    _, uid, _, is_adm, err = await auth_member(request)
    if err:
        return err

    scope = request.query.get("scope", "exam")
    if scope not in ("lecture", "material", "hw") and not is_adm:
        return web.json_response({"error": "Только админы могут загружать файлы к зачётам"}, status=403)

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

    tg_file_id = await _backup_file_to_telegram(dest_path, orig_name[:120], stored_name)
    file_meta = {"name": orig_name[:120], "stored": stored_name, "size": size}
    if tg_file_id:
        file_meta["tg_file_id"] = tg_file_id

    return web.json_response({"ok": True, "file": file_meta})


async def api_serve_file(request: web.Request):
    """Отдача файла по имени; если пропал с диска — восстанавливает из резервного Telegram-канала."""
    stored_name = os.path.basename(request.match_info["filename"])
    file_path = os.path.join(UPLOADS_DIR, stored_name)

    if not os.path.isfile(file_path):
        tg_fid = FILES_INDEX.get(stored_name)
        if not tg_fid:
            # Ищем tg_file_id в самих записях материалов/зачётов
            for lec in LECTURES.get("items", []):
                for f in _item_files(lec):
                    if f.get("stored") == stored_name and f.get("tg_file_id"):
                        tg_fid = f["tg_file_id"]
                        break
            if not tg_fid:
                for ex in EXAMS.get("items", []):
                    for f in ex.get("files", []):
                        if f.get("stored") == stored_name and f.get("tg_file_id"):
                            tg_fid = f["tg_file_id"]
                            break
            if not tg_fid:
                for hw in HOMEWORK.get("items", []):
                    for f in hw.get("files", []):
                        if f.get("stored") == stored_name and f.get("tg_file_id"):
                            tg_fid = f["tg_file_id"]
                            break
        if tg_fid and BOT_INSTANCE:
            try:
                await BOT_INSTANCE.download(tg_fid, destination=file_path)
                logging.info("Файл %s восстановлен из Telegram-резерва", stored_name)
            except Exception:
                logging.exception("Не удалось восстановить файл %s из Telegram", stored_name)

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


DEFAULT_SESSION_EXAMS = [
    {
        "subject": "Физические основы информационной безопасности",
        "type": "Экзамен",
        "date": "2027-01-13",
        "time": "",
        "room": "0317",
        "teacher": "Константинов О.Г., к.ф.-м.н.",
        "is_session": True,
        "note": "",
        "topics": [],
    },
    {
        "subject": "Информационные технологии",
        "type": "Экзамен",
        "date": "2027-01-18",
        "time": "",
        "room": "403/8",
        "teacher": "Голосов А.М.",
        "is_session": True,
        "note": "",
        "topics": [],
    },
    {
        "subject": "Математический анализ",
        "type": "Экзамен",
        "date": "2027-01-22",
        "time": "",
        "room": "0406",
        "teacher": "Кислова И.И., к.т.н., доц.",
        "is_session": True,
        "note": "",
        "topics": [],
    },
    {
        "subject": "Введение в специальность",
        "type": "Экзамен",
        "date": "2027-01-27",
        "time": "",
        "room": "0201-02-07",
        "teacher": "Щербинина И.А., к.п.н., доц.",
        "is_session": True,
        "note": "",
        "topics": [],
    },
]


def ensure_session_exams_seeded() -> None:
    """Однократно добавляет официальное расписание зимней сессии 20ибф.11 (11.01–30.01.2027)."""
    if CONFIG.get("session_2027_seeded"):
        return
    existing_keys = {(x.get("subject", ""), x.get("date", "")) for x in EXAMS.get("items", [])}
    added = False
    for row in DEFAULT_SESSION_EXAMS:
        if (row["subject"], row["date"]) in existing_keys:
            continue
        eid = EXAMS.get("next_id", 1)
        EXAMS["next_id"] = eid + 1
        EXAMS.setdefault("items", []).append({
            "id": f"ex_{eid}",
            "num": eid,
            "subject": row["subject"],
            "type": row["type"],
            "date": row["date"],
            "time": row["time"],
            "room": row["room"],
            "teacher": row["teacher"],
            "is_session": True,
            "note": row["note"],
            "notes": [],
            "topics": list(row["topics"]),
            "files": [],
        })
        added = True
    CONFIG["session_2027_seeded"] = True
    jsave("config.json", CONFIG)
    if added:
        jsave("exams.json", EXAMS)


async def api_post_exams(request: web.Request):
    """Зачёты: создание/правка/удаление — только админы; заметки к зачёту — участники группы."""
    body = await request.json()
    action = body.get("action")

    if action in ("add_note", "delete_note"):
        _, uid, uname, is_adm, err = await auth_member(request)
        if err:
            return err
        exam_id = str(body.get("exam_id", ""))
        exam = next((x for x in EXAMS["items"] if x.get("id") == exam_id), None)
        if not exam:
            return web.json_response({"error": "Зачёт не найден"}, status=404)
        notes = exam.setdefault("notes", [])

        if action == "add_note":
            text = str(body.get("text", "")).strip()[:400]
            if not text:
                return web.json_response({"error": "Напиши текст заметки"}, status=400)
            notes.append({
                "id": f"en_{int(time.time() * 1000)}_{uuid.uuid4().hex[:4]}",
                "text": text,
                "author_id": uid,
                "author_name": uname,
                "created_at": datetime.now(TZ).strftime("%d.%m %H:%M"),
            })
            save_exams()
        else:
            note_id = str(body.get("note_id", ""))
            target = next((n for n in notes if n.get("id") == note_id), None)
            if not target:
                return web.json_response({"error": "Заметка не найдена"}, status=404)
            if target.get("author_id") != uid and not is_adm:
                return web.json_response({"error": "Удалить заметку может автор или админ"}, status=403)
            exam["notes"] = [n for n in notes if n.get("id") != note_id]
            save_exams()

        return web.json_response({"ok": True, "exams": EXAMS["items"]})

    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    uid = int(user["id"]) if user and "id" in user else None
    if not uid or uid not in all_admin_ids():
        return web.json_response({"error": "Только админы могут менять зачёты"}, status=403)

    if action in ("add", "edit"):
        subject = str(body.get("subject", "")).strip()[:120]
        ex_type = str(body.get("type", "Зачёт")).strip()[:50]
        ex_date = str(body.get("date", "")).strip()[:20]
        ex_time = str(body.get("time", "")).strip()[:5]
        if ex_time and not TIME_RE.match(ex_time):
            ex_time = ""
        room = str(body.get("room", "")).strip()[:40]
        teacher = str(body.get("teacher", "")).strip()[:120]
        is_session = bool(body.get("is_session", False))
        note = str(body.get("note", "")).strip()[:1000]
        topics = [str(t).strip()[:300] for t in body.get("topics", []) if str(t).strip()]
        raw_files = body.get("files", [])
        files = []
        for f in raw_files:
            if isinstance(f, dict) and f.get("stored"):
                obj = {
                    "name": str(f.get("name", "Файл"))[:120],
                    "stored": os.path.basename(str(f.get("stored", ""))),
                    "size": int(f.get("size", 0)),
                }
                if f.get("tg_file_id"):
                    obj["tg_file_id"] = str(f["tg_file_id"])
                files.append(obj)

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
                "time": ex_time,
                "room": room,
                "teacher": teacher,
                "is_session": is_session,
                "note": note,
                "notes": [],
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
                        "time": ex_time,
                        "room": room,
                        "teacher": teacher,
                        "is_session": is_session,
                        "note": note,
                        "topics": topics,
                        "files": files,
                    })
                    item.setdefault("notes", [])
                    break
        save_exams()

    elif action == "delete":
        item_id = str(body.get("id", ""))
        target = next((x for x in EXAMS["items"] if x.get("id") == item_id), None)
        removed = [f.get("stored", "") for f in (target.get("files", []) if target else [])]
        EXAMS["items"] = [x for x in EXAMS["items"] if x.get("id") != item_id]
        save_exams()
        _cleanup_unused_files(removed)

    else:
        return web.json_response({"error": "Неизвестное действие"}, status=400)

    return web.json_response({"ok": True, "exams": EXAMS["items"]})


async def api_post_schedule(request: web.Request):
    """Редактирование расписания и чётности недели из Mini App (только админы)."""
    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    uid = int(user["id"]) if user and "id" in user else None
    if not uid or uid not in all_admin_ids():
        return web.json_response({"error": "Только админы могут редактировать расписание"}, status=403)

    body = await request.json()
    action = body.get("action")

    if action == "set_week_parity":
        even = bool(body.get("even"))
        today = datetime.now(TZ).date()
        CONFIG["anchor"] = {"monday": monday_of(today).isoformat(), "even": even}
        save_config()
        return web.json_response({
            "ok": True,
            "anchor": CONFIG["anchor"],
            "schedule": {k: {str(d): [list(x) for x in v] for d, v in days.items()} for k, days in SCHEDULE.items()},
        })

    week = str(body.get("week", ""))
    if week not in ("even", "odd"):
        return web.json_response({"error": "Укажи чётную (even) или нечётную (odd) неделю"}, status=400)
    try:
        day = int(body.get("day", -1))
    except (TypeError, ValueError):
        day = -1
    if not 0 <= day <= 6:
        return web.json_response({"error": "Неверный день недели"}, status=400)

    day_list = SCHEDULE.setdefault(week, {}).setdefault(day, [])

    if action in ("add_lesson", "edit_lesson"):
        t_str = str(body.get("time", "")).strip()
        subject = str(body.get("subject", "")).strip()[:120]
        room = str(body.get("room", "")).strip()[:60]
        if not TIME_RE.match(t_str):
            return web.json_response({"error": "Время укажи в формате ЧЧ:ММ"}, status=400)
        h, mi = map(int, t_str.split(":"))
        t_norm = f"{h:02d}:{mi:02d}"
        if not subject:
            return web.json_response({"error": "Укажи название предмета"}, status=400)

        if action == "add_lesson":
            day_list.append((t_norm, subject, room))
        else:
            idx = int(body.get("index", -1))
            if not 0 <= idx < len(day_list):
                return web.json_response({"error": "Пара не найдена"}, status=404)
            day_list[idx] = (t_norm, subject, room)

        SCHEDULE[week][day] = sorted(day_list, key=lambda x: x[0])
        save_schedule_file()

    elif action == "delete_lesson":
        idx = int(body.get("index", -1))
        if not 0 <= idx < len(day_list):
            return web.json_response({"error": "Пара не найдена"}, status=404)
        day_list.pop(idx)
        save_schedule_file()

    else:
        return web.json_response({"error": "Неизвестное действие"}, status=400)

    return web.json_response({
        "ok": True,
        "anchor": CONFIG["anchor"],
        "schedule": {k: {str(d): [list(x) for x in v] for d, v in days.items()} for k, days in SCHEDULE.items()},
    })


async def api_post_extra_lessons(request: web.Request):
    """Разовые пары и переносы на конкретную дату без поломки постоянного расписания (только админы)."""
    user = verify_telegram_init_data(request.headers.get("X-Telegram-Init-Data", ""))
    uid = int(user["id"]) if user and "id" in user else None
    if not uid or uid not in all_admin_ids():
        return web.json_response({"error": "Только админы могут добавлять разовые пары и переносы"}, status=403)

    body = await request.json()
    action = body.get("action")

    if action == "add":
        iso_date = str(body.get("date", "")).strip()
        t_str = str(body.get("time", "")).strip()
        subject = str(body.get("subject", "")).strip()[:120]
        room = str(body.get("room", "")).strip()[:60]
        kind = str(body.get("kind", "extra")).strip()
        if kind not in ("extra", "move"):
            kind = "extra"
        note = str(body.get("note", "")).strip()[:200]
        try:
            d_obj = date.fromisoformat(iso_date)
        except ValueError:
            return web.json_response({"error": "Укажи корректную дату"}, status=400)
        if not TIME_RE.match(t_str):
            return web.json_response({"error": "Укажи время в формате ЧЧ:ММ"}, status=400)
        h, mi = map(int, t_str.split(":"))
        t_norm = f"{h:02d}:{mi:02d}"
        if not subject:
            return web.json_response({"error": "Укажи предмет"}, status=400)

        # Если это перенос с конкретной существующей пары — автоматически отменяем исходный слот
        c_from_date = str(body.get("cancel_from_date", "")).strip()
        c_from_time = str(body.get("cancel_from_time", "")).strip()
        if kind == "move" and c_from_date and c_from_time:
            CANCELS[f"{c_from_date}|{c_from_time}"] = f"Перенесено на {d_obj:%d.%m} {t_norm}"
            save_cancels()

        eid = EXTRA_LESSONS.get("next_id", 1)
        EXTRA_LESSONS["next_id"] = eid + 1
        item = {
            "id": f"exl_{eid}",
            "date": iso_date,
            "time": t_norm,
            "subject": subject,
            "room": room,
            "kind": kind,
            "note": note,
        }
        EXTRA_LESSONS.setdefault("items", []).append(item)
        # Подчищаем старые разовые пары старше 30 дней
        cutoff = (datetime.now(TZ).date() - timedelta(days=30)).isoformat()
        EXTRA_LESSONS["items"] = [x for x in EXTRA_LESSONS["items"] if x.get("date", "") >= cutoff]
        save_extra_lessons()

        if body.get("notify") and BOT_INSTANCE and CONFIG.get("bound"):
            b = CONFIG["bound"]
            badge = "🔁 <b>Перенос пары</b>" if kind == "move" else "➕ <b>Разовая пара / консультация</b>"
            room_s = f" · ауд. {html.escape(room)}" if room else ""
            note_s = f"\n<i>{html.escape(note)}</i>" if note else ""
            await post(
                BOT_INSTANCE, b["chat"], b["thread"],
                f"{badge}\n"
                f"📅 {DAYS_SHORT[d_obj.weekday()]} {d_obj:%d.%m} в <b>{t_norm}</b>\n"
                f"📚 {html.escape(subject)}{room_s}{note_s}",
            )

    elif action == "delete":
        item_id = str(body.get("id", ""))
        EXTRA_LESSONS["items"] = [x for x in EXTRA_LESSONS.get("items", []) if x.get("id") != item_id]
        save_extra_lessons()

    else:
        return web.json_response({"error": "Неизвестное действие"}, status=400)

    return web.json_response({
        "ok": True,
        "extra_lessons": EXTRA_LESSONS["items"],
        "cancellations": CANCELS,
    })


async def _publish_announcement_item(
    title: str, text: str, uid: int | None, uname: str, notify: bool = True
) -> dict:
    aid = ANNOUNCEMENTS.get("next_id", 1)
    ANNOUNCEMENTS["next_id"] = aid + 1
    now_str = datetime.now(TZ).strftime("%d.%m %H:%M")
    readers = [{"id": uid, "name": uname, "at": now_str}] if uid else []
    item = {
        "id": f"ann_{aid}",
        "title": title,
        "text": text,
        "created_at": now_str,
        "author_id": uid,
        "author_name": uname,
        "readers": readers,
    }
    ANNOUNCEMENTS.setdefault("items", []).insert(0, item)
    ANNOUNCEMENTS["items"] = ANNOUNCEMENTS["items"][:30]
    save_announcements()

    if notify and BOT_INSTANCE and CONFIG.get("bound"):
        b = CONFIG["bound"]
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=f"✅ Прочитал ({len(readers)})", callback_data=f"annread:{item['id']}")
        ]])
        body_txt = f"📢 <b>{html.escape(title)}</b>" + (f"\n\n{html.escape(text)}" if text else "")
        try:
            await retry(lambda: BOT_INSTANCE.send_message(
                b["chat"],
                body_txt,
                message_thread_id=b["thread"],
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            ))
        except Exception:
            logging.exception("Не удалось отправить объявление в группу")
    return item


async def api_post_announcements(request: web.Request):
    """Объявления старосты (мгновенные и отложенные) с отслеживанием прочтения."""
    _, uid, uname, is_adm, err = await auth_member(request)
    if err:
        return err

    body = await request.json()
    action = body.get("action")

    if action == "add":
        if not is_adm:
            return web.json_response({"error": "Создавать объявления могут только админы"}, status=403)
        title = str(body.get("title", "")).strip()[:120]
        text = str(body.get("text", "")).strip()[:1200]
        if not title and not text:
            return web.json_response({"error": "Напиши заголовок или текст объявления"}, status=400)
        if not title:
            title = "Важное объявление"

        send_at = str(body.get("send_at", "")).strip()
        notify = bool(body.get("notify", True))
        if send_at:
            try:
                dt_sched = datetime.strptime(send_at, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
            except ValueError:
                return web.json_response({"error": "Неверный формат даты/времени отложенной отправки"}, status=400)
            if dt_sched > datetime.now(TZ):
                sid = ANNOUNCEMENTS.get("next_id", 1)
                ANNOUNCEMENTS["next_id"] = sid + 1
                ANNOUNCEMENTS.setdefault("scheduled", []).append({
                    "id": f"sann_{sid}",
                    "title": title,
                    "text": text,
                    "send_at": send_at,
                    "send_at_disp": dt_sched.strftime("%d.%m %H:%M"),
                    "notify": notify,
                    "author_id": uid,
                    "author_name": uname,
                })
                ANNOUNCEMENTS["scheduled"].sort(key=lambda x: x.get("send_at", ""))
                save_announcements()
                return web.json_response({
                    "ok": True,
                    "scheduled": True,
                    "announcements": ANNOUNCEMENTS["items"],
                    "scheduled_announcements": ANNOUNCEMENTS.get("scheduled", []),
                })

        await _publish_announcement_item(title, text, uid, uname, notify=notify)

    elif action == "delete_scheduled":
        if not is_adm:
            return web.json_response({"error": "Только для админов"}, status=403)
        sid = str(body.get("id", ""))
        ANNOUNCEMENTS["scheduled"] = [x for x in ANNOUNCEMENTS.get("scheduled", []) if x.get("id") != sid]
        save_announcements()

    elif action == "publish_scheduled_now":
        if not is_adm:
            return web.json_response({"error": "Только для админов"}, status=403)
        sid = str(body.get("id", ""))
        target = next((x for x in ANNOUNCEMENTS.get("scheduled", []) if x.get("id") == sid), None)
        if target:
            ANNOUNCEMENTS["scheduled"] = [x for x in ANNOUNCEMENTS.get("scheduled", []) if x.get("id") != sid]
            await _publish_announcement_item(
                target.get("title", "Объявление"),
                target.get("text", ""),
                target.get("author_id") or uid,
                target.get("author_name") or uname,
                notify=bool(target.get("notify", True)),
            )

    elif action == "read":
        ann_id = str(body.get("id", ""))
        for item in ANNOUNCEMENTS.get("items", []):
            if item.get("id") == ann_id:
                readers = item.setdefault("readers", [])
                if not any(int(r.get("id", 0)) == uid for r in readers):
                    readers.append({"id": uid, "name": uname, "at": datetime.now(TZ).strftime("%d.%m %H:%M")})
                    save_announcements()
                break

    elif action == "delete":
        if not is_adm:
            return web.json_response({"error": "Удалять объявления могут только админы"}, status=403)
        ann_id = str(body.get("id", ""))
        ANNOUNCEMENTS["items"] = [x for x in ANNOUNCEMENTS.get("items", []) if x.get("id") != ann_id]
        save_announcements()

    else:
        return web.json_response({"error": "Неизвестное действие"}, status=400)

    return web.json_response({
        "ok": True,
        "announcements": ANNOUNCEMENTS["items"],
        "scheduled_announcements": ANNOUNCEMENTS.get("scheduled", []) if is_adm else [],
    })


async def api_post_admin(request: web.Request):
    """Панель рассылок, быстрые алерты, управление админами/правами и инструменты нового семестра."""
    _, uid, uname, is_adm, err = await auth_member(request)
    if err:
        return err
    if not is_adm:
        return web.json_response({"error": "Доступно только админам"}, status=403)

    body = await request.json()
    action = body.get("action")

    if action == "update_broadcasts":
        for key, en_k, tm_k, default_t in (
            ("morning", "morning_enabled", "morning_time", "08:00"),
            ("reminders", "reminders_enabled", "reminders_time", "20:00"),
            ("weekly_digest", "digest_enabled", "digest_time", "19:00"),
        ):
            cfg = CONFIG.setdefault(key, {"enabled": True, "time": default_t, "last": ""})
            if en_k in body:
                cfg["enabled"] = bool(body[en_k])
            if tm_k in body:
                t_val = str(body[tm_k] or "").strip()
                mt = TIME_RE.match(t_val)
                if not mt:
                    return web.json_response({"error": f"Неверный формат времени ({t_val})"}, status=400)
                norm = f"{int(mt.group(1)):02d}:{mt.group(2)}"
                if cfg.get("time") != norm:
                    cfg["time"] = norm
                    cfg["last"] = ""
        save_config()
        return web.json_response({"ok": True, "admin_panel": build_admin_panel_state()})

    if action == "send_broadcast_now":
        kind = str(body.get("kind", "")).strip()
        b = CONFIG.get("bound")
        if not b or not BOT_INSTANCE:
            return web.json_response({"error": "Сначала привяжи топик командой /bind в группе"}, status=400)
        today = datetime.now(TZ).date()
        if kind == "morning":
            text = build_morning(today)
            if not text:
                return web.json_response({"error": "На сегодня нет пар и событий для утренней сводки"}, status=400)
        elif kind == "reminders":
            text = build_evening_reminders(today)
            if not text:
                return web.json_response({"error": "На завтра нет напоминаний (заметок, ДЗ и зачётов)"}, status=400)
        elif kind == "digest":
            next_mon = today if today.weekday() == 0 else today + timedelta(days=(7 - today.weekday()))
            text = build_weekly_digest(next_mon)
        else:
            return web.json_response({"error": "Неизвестный тип рассылки"}, status=400)
        await post(BOT_INSTANCE, b["chat"], b["thread"], text)
        return web.json_response({"ok": True, "message": "Отправлено в группу ✓"})

    if action == "send_alert":
        b = CONFIG.get("bound")
        if not b or not BOT_INSTANCE:
            return web.json_response({"error": "Сначала привяжи топик командой /bind в группе"}, status=400)
        kind = str(body.get("kind", "custom")).strip()
        detail = str(body.get("text", "")).strip()[:500]
        templates = {
            "late": ("⏱ <b>Преподаватель опаздывает</b>", "Ждём начала пары."),
            "room": ("🚪 <b>Срочная смена аудитории</b>", "Проверьте новое место проведения пары!"),
            "rollcall": ("🙋 <b>На паре перекличка!</b>", "Кто рядом — срочно подходите в аудиторию."),
            "custom": ("⚠️ <b>Срочное сообщение</b>", ""),
        }
        head, fallback = templates.get(kind, templates["custom"])
        msg_body = detail or fallback
        if not msg_body:
            return web.json_response({"error": "Введи текст алерта"}, status=400)
        await post(BOT_INSTANCE, b["chat"], b["thread"], f"{head}\n{html.escape(msg_body)}")
        return web.json_response({"ok": True, "message": "Алерт отправлен в группу ✓"})

    if action == "set_protect_delete":
        CONFIG["protect_delete"] = bool(body.get("enabled"))
        save_config()
        return web.json_response({
            "ok": True,
            "protect_delete": CONFIG["protect_delete"],
            "admin_panel": build_admin_panel_state(),
        })

    if action == "add_admin":
        raw_id = str(body.get("user_id", "")).strip()
        if not raw_id.isdigit():
            return web.json_response({"error": "Укажи числовой Telegram ID"}, status=400)
        new_uid = int(raw_id)
        label = str(body.get("name", "")).strip()[:80]
        if new_uid not in all_admin_ids():
            CONFIG.setdefault("admins", []).append(new_uid)
        if label:
            CONFIG.setdefault("admin_names", {})[str(new_uid)] = label
        save_config()
        return web.json_response({
            "ok": True,
            "admins": sorted(all_admin_ids()),
            "admin_panel": build_admin_panel_state(),
        })

    if action == "del_admin":
        raw_id = str(body.get("user_id", "")).strip()
        if not raw_id.isdigit():
            return web.json_response({"error": "Неверный ID"}, status=400)
        del_uid = int(raw_id)
        if del_uid in OWNER_IDS:
            return web.json_response({"error": "Создателя бота нельзя удалить из Mini App"}, status=400)
        if del_uid in CONFIG.get("admins", []):
            CONFIG["admins"].remove(del_uid)
            save_config()
        return web.json_response({
            "ok": True,
            "admins": sorted(all_admin_ids()),
            "admin_panel": build_admin_panel_state(),
        })

    if action == "copy_week":
        src_w = str(body.get("from_week", ""))
        dst_w = str(body.get("to_week", ""))
        if src_w not in ("even", "odd") or dst_w not in ("even", "odd") or src_w == dst_w:
            return web.json_response({"error": "Некорректные недели для копирования"}, status=400)
        SCHEDULE[dst_w] = copy.deepcopy(SCHEDULE.get(src_w, {}))
        save_schedule_file()
        return web.json_response({
            "ok": True,
            "schedule": {k: {str(d): [list(x) for x in v] for d, v in days.items()} for k, days in SCHEDULE.items()},
        })

    if action == "replace_room":
        old_room = str(body.get("old_room", "")).strip()
        new_room = str(body.get("new_room", "")).strip()[:60]
        subj_filter = str(body.get("subject", "")).strip()
        if not old_room or not new_room:
            return web.json_response({"error": "Укажи старую и новую аудиторию"}, status=400)
        replaced = 0
        for wk in ("even", "odd"):
            for d_idx, lessons in SCHEDULE.get(wk, {}).items():
                new_list = []
                for t, subj, room in lessons:
                    if room.strip().lower() == old_room.lower() and (not subj_filter or subj == subj_filter):
                        new_list.append((t, subj, new_room))
                        replaced += 1
                    else:
                        new_list.append((t, subj, room))
                SCHEDULE[wk][d_idx] = new_list
        if replaced > 0:
            save_schedule_file()
        return web.json_response({
            "ok": True,
            "replaced": replaced,
            "schedule": {k: {str(d): [list(x) for x in v] for d, v in days.items()} for k, days in SCHEDULE.items()},
        })

    return web.json_response({"error": "Неизвестное действие"}, status=400)


async def api_post_activity(request: web.Request):
    """Учёт просмотров материалов и выдача статистики активности для админов."""
    _, uid, uname, is_adm, err = await auth_member(request)
    if err:
        return err

    body = await request.json()
    action = body.get("action")

    if action == "view_material":
        lid = str(body.get("id", "")).strip()
        if lid:
            views = ACTIVITY.setdefault("material_views", {})
            views[lid] = int(views.get(lid, 0) or 0) + 1
            save_activity()
        return web.json_response({"ok": True})

    if action == "stats":
        if not is_adm:
            return web.json_response({"error": "Только для админов"}, status=403)
        return web.json_response({"ok": True, "activity_stats": build_activity_stats()})

    return web.json_response({"error": "Неизвестное действие"}, status=400)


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


async def api_post_events(request: web.Request):
    """Заметки и дедлайны на день (общие между ботом /note, /deadline и Mini App)."""
    _, uid, _, is_adm, err = await auth_member(request)
    if err:
        return err

    body = await request.json()
    action = body.get("action")

    if action == "add":
        iso_date = str(body.get("date", "")).strip()[:20]
        kind = "deadline" if body.get("kind") == "deadline" else "note"
        tm = str(body.get("time", "")).strip()[:10]
        text = str(body.get("text", "")).strip()[:300]
        if not iso_date or not text:
            return web.json_response({"error": "Укажи дату и текст события"}, status=400)
        try:
            d = date.fromisoformat(iso_date)
        except ValueError:
            return web.json_response({"error": "Неверная дата"}, status=400)
        add_event(kind, d, tm, text, author_id=uid)

    elif action == "delete":
        eid = int(body.get("id", 0))
        target = next((e for e in EVENTS["items"] if e.get("id") == eid), None)
        if not target:
            return web.json_response({"error": "Событие не найдено"}, status=404)
        if target.get("author_id") != uid and not is_adm:
            return web.json_response({"error": "Удалить событие может автор или админ"}, status=403)
        EVENTS["items"] = [e for e in EVENTS["items"] if e.get("id") != eid]
        save_events()

    else:
        return web.json_response({"error": "Неизвестное действие"}, status=400)

    return web.json_response({"ok": True, "events": EVENTS["items"]})


async def api_post_lesson_notes(request: web.Request):
    """Заметки к конкретным парам (контрольная, сдача, важное) — для участников группы."""
    _, uid, uname, is_adm, err = await auth_member(request)
    if err:
        return err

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
        obj = {
            "name": str(p.get("name", "file"))[:120],
            "stored": os.path.basename(str(p.get("stored", ""))),
            "size": int(p.get("size", 0)),
        }
        if p.get("tg_file_id"):
            obj["tg_file_id"] = str(p["tg_file_id"])
        out.append(obj)
    return out


async def api_post_lectures(request: web.Request):
    """Папки с материалами (фото и любые файлы): добавлять и докидывать может любой участник группы."""
    _, uid, uname, is_adm, err = await auth_member(request)
    if err:
        return err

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
    _, uid, uname, is_adm, err = await auth_member(request)
    if err:
        return err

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
    _, uid, uname, is_adm, err = await auth_member(request)
    if err:
        return err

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


# ───────────────────────── экспорт расписания в .ics (календарь) ─────────────────────────

def _ics_escape(s: str) -> str:
    return str(s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


async def api_schedule_ics(request: web.Request):
    """Отдаёт .ics файл расписания на 16 недель вперёд (с учётом чётных/нечётных недель, отмен и заметок)."""
    now = datetime.now(TZ)
    start_day = monday_of(now.date())
    dtstamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//StudyMiniApp//Schedule//RU",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:Расписание пар",
        f"X-WR-TIMEZONE:{TZ_NAME}",
    ]

    for offset in range(16 * 7):
        d = start_day + timedelta(days=offset)
        for s, e, subj, room in lessons_on(d):
            if cancel_reason(s) is not None:
                continue
            uid_ev = f"lesson-{s:%Y%m%dT%H%M}-{hashlib.md5(subj.encode('utf-8')).hexdigest()[:8]}@studyapp"
            notes = lesson_notes_for(s)
            desc_parts = [f"Неделя: {week_title(d)}"]
            for nt in notes:
                icon, lbl = NOTE_TAG_META.get(nt.get("tag", "note"), ("📝", "Заметка"))
                desc_parts.append(f"{icon} {lbl}: {nt.get('text', '')}")
            s_utc = s.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            e_utc = e.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

            lines.extend([
                "BEGIN:VEVENT",
                f"UID:{uid_ev}",
                f"DTSTAMP:{dtstamp}",
                f"DTSTART:{s_utc}",
                f"DTEND:{e_utc}",
                f"SUMMARY:{_ics_escape(subj)}",
                f"LOCATION:{_ics_escape('Ауд. ' + room if room else '')}",
                f"DESCRIPTION:{_ics_escape(chr(10).join(desc_parts))}",
                "END:VEVENT",
            ])

    # Зачёты и экзамены как события на весь день
    for ex in EXAMS.get("items", []):
        ex_date = ex.get("date", "")
        try:
            d = date.fromisoformat(ex_date)
        except ValueError:
            continue
        d_next = d + timedelta(days=1)
        summary = f"🎓 {ex.get('type', 'Зачёт')}: {ex.get('subject', '')}"
        room = ex.get("room", "")
        lines.extend([
            "BEGIN:VEVENT",
            f"UID:exam-{ex.get('id', ex_date)}@studyapp",
            f"DTSTAMP:{dtstamp}",
            f"DTSTART;VALUE=DATE:{d:%Y%m%d}",
            f"DTEND;VALUE=DATE:{d_next:%Y%m%d}",
            f"SUMMARY:{_ics_escape(summary)}",
            f"LOCATION:{_ics_escape('Ауд. ' + room if room else '')}",
            "END:VEVENT",
        ])

    lines.append("END:VCALENDAR")
    body = "\r\n".join(lines) + "\r\n"
    return web.Response(
        text=body,
        headers={
            "Content-Type": "text/calendar; charset=utf-8",
            "Content-Disposition": 'attachment; filename="schedule.ics"',
        },
    )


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
    iso = d.isoformat()
    for exl in EXTRA_LESSONS.get("items", []):
        if exl.get("date") != iso:
            continue
        t = exl.get("time", "")
        if not TIME_RE.match(t):
            continue
        h, m = map(int, t.split(":"))
        start = datetime(d.year, d.month, d.day, h, m, tzinfo=TZ)
        tag = "🔁 " if exl.get("kind") == "move" else "➕ "
        subj = f"{tag}{exl.get('subject', '')}"
        out.append((start, start + timedelta(minutes=LESSON_MINUTES), subj, exl.get("room", "")))
    out.sort(key=lambda x: x[0])
    return out


def ckey(start: datetime) -> str:
    return f"{start:%Y-%m-%d}|{start:%H:%M}"


def cancel_reason(start: datetime):
    return CANCELS.get(ckey(start))


def lesson_notes_for(start: datetime) -> list[dict]:
    return LESSON_NOTES.get("by_key", {}).get(ckey(start), [])


def fmt(start, name, room) -> str:
    end_str = BELL_END_BY_START.get(f"{start:%H:%M}") or f"{(start + timedelta(minutes=LESSON_MINUTES)):%H:%M}"
    room_part = f" · {room}" if room else ""
    return f"{start:%H:%M}–{end_str} {name}{room_part}"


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


def add_event(kind: str, d: date, tm: str, text: str, author_id: int | None = None) -> int:
    eid = EVENTS["next_id"]
    EVENTS["next_id"] += 1
    obj = {"id": eid, "date": d.isoformat(), "time": tm, "kind": kind, "text": text}
    if author_id:
        obj["author_id"] = author_id
    EVENTS["items"].append(obj)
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
            left_min = max(1, int((current[1] - now).total_seconds() // 60))
            lines.append(
                f"▶️ <b>Сейчас:</b> {html.escape(fmt(current[0], current[2], current[3]))}"
                f" (до {current[1]:%H:%M}, осталось {left_min} мин)"
            )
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


def build_evening_reminders(today: date) -> str | None:
    """Вечерние напоминания: заметки/контрольные на завтра, ДЗ на завтра, зачёты через 1 и 3 дня."""
    tomorrow = today + timedelta(days=1)
    in_3_days = today + timedelta(days=3)
    sections: list[str] = []

    # 1. Заметки на завтрашние пары
    tmr_lessons = lessons_on(tomorrow)
    lesson_blocks = []
    for s, _, subj, room in tmr_lessons:
        if cancel_reason(s) is not None:
            continue
        notes = lesson_notes_for(s)
        if not notes:
            continue
        room_part = f" · ауд. {room}" if room else ""
        for nt in notes:
            icon, lbl = NOTE_TAG_META.get(nt.get("tag", "note"), ("📝", "Заметка"))
            lesson_blocks.append(
                f"• {icon} <b>{lbl}</b> — {html.escape(subj)} ({s:%H:%M}{html.escape(room_part)})\n"
                f"  <i>{html.escape(nt.get('text', ''))}</i>"
            )
    if lesson_blocks:
        sections.append(f"📌 <b>На парах завтра ({DAYS_SHORT[tomorrow.weekday()]} {tomorrow:%d.%m}):</b>\n" + "\n".join(lesson_blocks))

    # 2. События /note и /deadline на завтра
    tmr_ev = events_on(tomorrow)
    if tmr_ev:
        sections.append("🗓 <b>События на завтра:</b>\n" + "\n".join(event_line(e) for e in tmr_ev))

    # 3. ДЗ со сроком завтра
    tmr_iso = tomorrow.isoformat()
    tmr_hw = [h for h in HOMEWORK.get("items", []) if hw_deadline_iso(h) == tmr_iso]
    if tmr_hw:
        hw_lines = [f"• <b>{html.escape(h['subject'])}</b>: {html.escape(h['text'])}" for h in tmr_hw]
        sections.append("📚 <b>Дедлайн ДЗ завтра:</b>\n" + "\n".join(hw_lines))

    # 4. Зачёты через 1 день или через 3 дня
    exam_lines = []
    for ex in EXAMS.get("items", []):
        ed_str = ex.get("date", "")
        if ed_str == tmr_iso:
            when = "ЗАВТРА"
        elif ed_str == in_3_days.isoformat():
            when = "через 3 дня"
        else:
            continue
        room_part = f" · ауд. {ex['room']}" if ex.get("room") else ""
        exam_lines.append(
            f"• 🎓 <b>{when}:</b> {html.escape(ex.get('type', 'Зачёт'))} — "
            f"<b>{html.escape(ex['subject'])}</b>{html.escape(room_part)}"
        )
    if exam_lines:
        sections.append("🎓 <b>Ближайшие зачёты:</b>\n" + "\n".join(exam_lines))

    if not sections:
        return None
    return "🌙 <b>Напоминания на завтра</b>\n\n" + "\n\n".join(sections)


def build_weekly_digest(next_monday: date) -> str:
    """Еженедельный дайджест на предстоящую неделю (отправляется в воскресенье вечером)."""
    next_sunday = next_monday + timedelta(days=6)
    end_14 = next_monday + timedelta(days=13)
    mon_iso = next_monday.isoformat()
    sun_iso = next_sunday.isoformat()
    end14_iso = end_14.isoformat()

    lines = [
        f"🗓 <b>Дайджест на неделю ({next_monday:%d.%m}–{next_sunday:%d.%m})</b>",
        f"Неделя: <b>{week_title(next_monday)}</b>",
        "",
    ]

    # 1. Сводка по дням + контрольные/заметки/разовые пары
    day_rows = []
    important_notes = []
    for i in range(6):
        d = next_monday + timedelta(days=i)
        ls = lessons_on(d)
        active = [x for x in ls if cancel_reason(x[0]) is None]
        if not active:
            day_rows.append(f"• <b>{DAYS_SHORT[i]} {d:%d.%m}</b> — пар нет")
        else:
            first_s = active[0][0]
            last_s = active[-1][0]
            last_end = BELL_END_BY_START.get(f"{last_s:%H:%M}") or f"{(last_s + timedelta(minutes=LESSON_MINUTES)):%H:%M}"
            canc_cnt = len(ls) - len(active)
            tail = f" (отменено: {canc_cnt})" if canc_cnt else ""
            day_rows.append(f"• <b>{DAYS_SHORT[i]} {d:%d.%m}</b> — {len(active)} пар ({first_s:%H:%M}–{last_end}){tail}")
        for s, _, subj, _ in active:
            for nt in lesson_notes_for(s):
                icon, lbl = NOTE_TAG_META.get(nt.get("tag", "note"), ("📝", "Заметка"))
                important_notes.append(
                    f"• {icon} {DAYS_SHORT[i]} {d:%d.%m} {s:%H:%M} ({html.escape(subj)}): "
                    f"<b>{lbl}</b> — {html.escape(nt.get('text', ''))}"
                )

    lines.append("<b>📅 Расписание:</b>")
    lines.extend(day_rows)

    if important_notes:
        lines += ["", "<b>🔥 Заметки и контрольные на парах:</b>"]
        lines.extend(important_notes[:12])

    # 2. ДЗ на неделю
    week_hw = []
    for h in HOMEWORK.get("items", []):
        iso = hw_deadline_iso(h)
        if iso and mon_iso <= iso <= sun_iso:
            week_hw.append((iso, h.get("deadline_time", "23:59"), h))
    week_hw.sort(key=lambda x: (x[0], x[1]))
    if week_hw:
        lines += ["", "<b>📚 ДЗ на этой неделе:</b>"]
        for _, _, h in week_hw[:12]:
            first_ln = h.get("text", "").splitlines()[0][:110]
            lines.append(
                f"• <b>{html.escape(h.get('subject', ''))}</b> (до {html.escape(h.get('deadline', ''))}): "
                f"{html.escape(first_ln)}"
            )

    # 3. Зачёты в ближайшие 14 дней
    soon_exams = sorted(
        [ex for ex in EXAMS.get("items", []) if mon_iso <= ex.get("date", "") <= end14_iso],
        key=lambda x: x.get("date", ""),
    )
    if soon_exams:
        lines += ["", "<b>🎓 Зачёты в ближайшие 2 недели:</b>"]
        for ex in soon_exams[:8]:
            ed = date.fromisoformat(ex["date"])
            room_s = f" · ауд. {html.escape(ex['room'])}" if ex.get("room") else ""
            lines.append(
                f"• {ed:%d.%m} ({DAYS_SHORT[ed.weekday()]}) — <b>{html.escape(ex.get('subject', ''))}</b> "
                f"({html.escape(ex.get('type', 'Зачёт'))}{room_s})"
            )

    # 4. События недели (/note, /deadline)
    week_ev = sorted(
        [e for e in EVENTS.get("items", []) if mon_iso <= e.get("date", "") <= sun_iso],
        key=lambda e: (e["date"], e.get("time") or "99:99"),
    )
    if week_ev:
        lines += ["", "<b>📌 События недели:</b>"]
        for e in week_ev[:10]:
            ed = date.fromisoformat(e["date"])
            icon = "‼️" if e.get("kind") == "deadline" else "📝"
            tm = f" {e['time']}" if e.get("time") else ""
            lines.append(f"• {icon} {ed:%d.%m} ({DAYS_SHORT[ed.weekday()]}){tm} — {html.escape(e.get('text', ''))}")

    return "\n".join(lines)[:3950]


def build_list(today: date) -> str:
    today_iso = today.isoformat()
    ev_items = sorted([e for e in EVENTS["items"] if e["date"] >= today_iso],
                      key=lambda e: (e["date"], e["time"] or "99:99", e["id"]))

    ln_items = []
    for key, notes in LESSON_NOTES.get("by_key", {}).items():
        if "|" not in key:
            continue
        d_iso, tm = key.split("|", 1)
        if d_iso < today_iso:
            continue
        try:
            d_obj = date.fromisoformat(d_iso)
        except ValueError:
            continue
        subj = next((n for s, _, n, _ in lessons_on(d_obj) if f"{s:%H:%M}" == tm), "")
        for nt in notes:
            ln_items.append((d_iso, tm, d_obj, subj, nt))
    ln_items.sort(key=lambda x: (x[0], x[1]))

    if not ev_items and not ln_items:
        return "🗂 Заметок и дедлайнов пока нет."

    lines = ["🗂 <b>Заметки и дедлайны</b>", ""]
    if ln_items:
        lines.append("<b>К парам:</b>")
        for _, tm, d_obj, subj, nt in ln_items:
            icon, lbl = NOTE_TAG_META.get(nt.get("tag", "note"), ("📝", "Заметка"))
            subj_s = f" {html.escape(subj)}" if subj else ""
            lines.append(
                f"{icon} {d_obj:%d.%m} ({DAYS_SHORT[d_obj.weekday()]}) {tm}{subj_s} — "
                f"<b>{lbl}:</b> {html.escape(nt.get('text', ''))}"
            )
        lines.append("")

    if ev_items:
        lines.append("<b>На день:</b>")
        for e in ev_items:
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
    "/bind — привязать группу/топик (доступ + уведомления)\n"
    "/unbind — отключить привязку\n"
    "/bindhw — привязать топик для автосбора ДЗ по слову «дз»\n"
    "/unbindhw — отключить автосбор ДЗ из топика\n"
    "/setbackup <code>chat_id</code> — канал для бэкапа файлов\n"
    "/setmoodle <code>URL</code> | <code>off</code> — автосинхронизация ДЗ из Moodle\n"
    "/syncmoodle — проверить новые ДЗ в Moodle прямо сейчас\n"
    "/morning <code>ЧЧ:ММ</code> | <code>off</code> | <code>on</code> — утренняя сводка\n"
    "/reminders <code>ЧЧ:ММ</code> | <code>off</code> | <code>on</code> — вечерние напоминания\n"
    "/digest <code>ЧЧ:ММ</code> | <code>on</code> | <code>off</code> | <code>now</code> — воскресный дайджест недели\n"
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
        f"Твой Telegram ID: <code>{message.from_user.id}</code>\n"
        f"ID этого чата: <code>{message.chat.id}</code>", parse_mode=ParseMode.HTML))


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
    """Формат: /hw 14.12 Матан | Решить задачи 12-18 (доступно участникам)"""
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

    deadline_disp, deadline_iso = normalize_hw_deadline(parts[0])
    subject = parts[1]
    hid = HOMEWORK["next_id"]
    HOMEWORK["next_id"] += 1
    HOMEWORK["items"].append({
        "id": f"hw_{hid}", "num": hid,
        "deadline": deadline_disp, "deadline_iso": deadline_iso,
        "subject": subject, "text": text
    })
    save_hw()
    u = message.from_user
    uname = f"{u.full_name} (@{u.username})" if u and u.username else (u.full_name if u else "Telegram")
    record_hw_log("add", u.id if u else None, uname, subject, deadline_disp, text)
    await retry(lambda: message.answer(
        f"✅ ДЗ <code>#{hid}</code> добавлено ({html.escape(subject)}, до {html.escape(deadline_disp)}).",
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
    removed_files = [f.get("stored", "") for f in target.get("files", [])]
    HOMEWORK["items"] = [x for x in HOMEWORK["items"] if x.get("num") != hid]
    save_hw()
    if removed_files:
        _cleanup_unused_files(removed_files)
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

    # Если время совпадает с конкретной парой этого дня — привязываем как заметку к паре!
    matched_lesson = next((x for x in lessons_on(d) if tm and f"{x[0]:%H:%M}" == tm), None)
    if matched_lesson:
        low = rest.lower()
        tag = "test" if any(w in low for w in ("контрольн", "кр ", "к/р", "тест", "рубеж")) else "deadline"
        nid = LESSON_NOTES.get("next_id", 1)
        LESSON_NOTES["next_id"] = nid + 1
        u = message.from_user
        uname = f"{u.full_name} (@{u.username})" if u and u.username else (u.full_name if u else "Админ")
        key = f"{d.isoformat()}|{tm}"
        LESSON_NOTES.setdefault("by_key", {}).setdefault(key, []).append({
            "id": f"ln_{nid}",
            "tag": tag,
            "text": rest[:300],
            "author_id": u.id if u else None,
            "author_name": uname,
            "created_at": datetime.now(TZ).strftime("%d.%m %H:%M"),
        })
        save_lesson_notes()
        icon, lbl = NOTE_TAG_META[tag]
        await retry(lambda: message.answer(
            f"✅ Привязано к паре <b>{html.escape(matched_lesson[2])}</b> ({DAYS_SHORT[d.weekday()]} {d:%d.%m} {tm}):\n"
            f"{icon} <b>{lbl}:</b> {html.escape(rest[:300])}",
            parse_mode=ParseMode.HTML,
        ))
        return

    eid = add_event(kind, d, tm, rest[:300], author_id=message.from_user.id if message.from_user else None)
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
    _MEMBER_CACHE.clear()
    save_config()
    where = "в этот топик" if thread else "в этот чат"
    await retry(lambda: message.answer(
        f"✅ Привязано {where}: сюда будут приходить сводки и напоминания, "
        "а доступ к Mini App открыт только участникам этого чата."))


@dp.message(Command("unbind"))
async def cmd_unbind(message: Message):
    if not await require_admin(message):
        return
    CONFIG["bound"] = None
    _MEMBER_CACHE.clear()
    save_config()
    await retry(lambda: message.answer("Привязка снята."))


@dp.message(Command("bindhw"))
async def cmd_bindhw(message: Message, command: CommandObject):
    """Привязывает текущий топик (или чат) для автосбора ДЗ по ключевому слову «дз»."""
    if not await require_admin(message):
        return
    arg = (command.args or "").strip().lower()
    if arg in ("off", "none", "clear", "выкл"):
        CONFIG["hw_topic"] = False
        save_config()
        await retry(lambda: message.answer("📚 Автосбор ДЗ из топика отключён."))
        return

    chat, thread = origin_of(message)
    CONFIG["hw_topic"] = {"chat": chat, "thread": thread}
    save_config()
    where = "к этому топику" if thread else "к этому чату"
    await retry(lambda: message.answer(
        f"✅ Автосбор ДЗ привязан {where}!\n"
        "Теперь любые сообщения со словом <b>дз</b> (или <code>#дз</code>, <code>д/з</code>) "
        "будут автоматически добавляться в список ДЗ.\n\n"
        "<i>Примеры:</i>\n"
        "• <code>ДЗ матан до 18.12: решить №12–18</code>\n"
        "• <code>#дз по истории на завтра — прочитать §5</code>\n"
        "• <code>дз 20.12 БЖД | сделать презентацию</code>\n"
        "<i>Отключить: /unbindhw</i>",
        parse_mode=ParseMode.HTML,
    ))


@dp.message(Command("unbindhw"))
async def cmd_unbindhw(message: Message):
    if not await require_admin(message):
        return
    CONFIG["hw_topic"] = False
    save_config()
    await retry(lambda: message.answer("📚 Автосбор ДЗ из топика отключён."))


@dp.message(Command("setbackup"))
async def cmd_setbackup(message: Message, command: CommandObject):
    """Задаёт закрытый канал/чат для резервного копирования загруженных файлов."""
    if not await require_admin(message):
        return
    arg = (command.args or "").strip()
    if arg.lower() in ("off", "none", "clear"):
        CONFIG["backup_chat"] = None
        save_config()
        await retry(lambda: message.answer("📦 Резервное копирование файлов в Telegram отключено."))
        return
    if arg.lstrip("-").isdigit():
        cid = int(arg)
    else:
        cid = message.chat.id
    CONFIG["backup_chat"] = cid
    save_config()
    await retry(lambda: message.answer(
        f"✅ Канал/чат для бэкапа файлов установлен: <code>{cid}</code>\n"
        "Все новые файлы и фото материалов будут дублироваться туда (убедись, что бот добавлен туда админом).",
        parse_mode=ParseMode.HTML,
    ))


@dp.message(Command("setmoodle"))
async def cmd_setmoodle(message: Message, command: CommandObject):
    """Привязывает динамический URL календаря Moodle (.ics) для автовыгрузки ДЗ."""
    if not await require_admin(message):
        return
    arg = (command.args or "").strip()
    # Удаляем сообщение с личным authtoken в ссылке ради безопасности
    try:
        await message.delete()
    except TelegramBadRequest:
        pass

    if not arg:
        state = "привязан ✅" if CONFIG.get("moodle_url") else "не настроен"
        await retry(lambda: message.answer(
            f"🎓 Moodle-календарь: {state}.\n"
            "Чтобы привязать: /setmoodle <code>ссылка_из_Moodle</code>\n"
            "Отключить: /setmoodle off",
            parse_mode=ParseMode.HTML,
        ))
        return

    if arg.lower() in ("off", "none", "clear", "выкл"):
        CONFIG["moodle_url"] = ""
        save_config()
        await retry(lambda: message.answer("🎓 Автосинхронизация с Moodle отключена."))
        return

    if not (arg.startswith("http://") or arg.startswith("https://")):
        await retry(lambda: message.answer("❌ Передай полную ссылку (начинается с https://)."))
        return

    CONFIG["moodle_url"] = arg
    save_config()
    await retry(lambda: message.answer("⏳ Ссылка Moodle сохранена, делаю первую загрузку ДЗ..."))
    added, updated, err = await sync_moodle_ics(notify_chat=False)
    if err:
        await retry(lambda: message.answer(f"⚠️ Не удалось загрузить календарь Moodle: {html.escape(err)}", parse_mode=ParseMode.HTML))
    else:
        await retry(lambda: message.answer(
            f"✅ Moodle подключён! Добавлено новых ДЗ: <b>{added}</b>, обновлено: <b>{updated}</b>.\n"
            "Дальше бот сам будет проверять новые задания каждые 30 минут.",
            parse_mode=ParseMode.HTML,
        ))


@dp.message(Command("syncmoodle"))
async def cmd_syncmoodle(message: Message):
    if not await require_admin(message):
        return
    if not CONFIG.get("moodle_url"):
        await retry(lambda: message.answer("Moodle не привязан. Используй /setmoodle <ссылка>."))
        return
    added, updated, err = await sync_moodle_ics(notify_chat=False)
    if err:
        await retry(lambda: message.answer(f"❌ Ошибка Moodle: {html.escape(err)}", parse_mode=ParseMode.HTML))
    else:
        await retry(lambda: message.answer(
            f"🔄 Проверка Moodle завершена: новых ДЗ — <b>{added}</b>, обновлено — <b>{updated}</b>.",
            parse_mode=ParseMode.HTML,
        ))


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


@dp.message(Command("reminders"))
async def cmd_reminders(message: Message, command: CommandObject):
    r = CONFIG.setdefault("reminders", {"enabled": True, "time": "20:00", "last": ""})
    arg = (command.args or "").strip().lower()
    if not arg:
        state = f"включены, в {r['time']}" if r["enabled"] else "выключены"
        bound = "" if CONFIG["bound"] else "\n⚠️ Топик не привязан — отправь /bind в нужном топике."
        await retry(lambda: message.answer(f"🌙 Вечерние напоминания: {state}.{bound}"))
        return
    if not await require_admin(message):
        return
    if arg in ("off", "выкл"):
        r["enabled"] = False
        text = "🌙 Вечерние напоминания выключены."
    elif arg in ("on", "вкл"):
        r["enabled"] = True
        text = f"🌙 Вечерние напоминания включены, время {r['time']}."
    else:
        mt = TIME_RE.match(arg)
        if not mt:
            await retry(lambda: message.answer("Формат: /reminders 20:00, /reminders off или /reminders on"))
            return
        r["time"] = f"{int(mt.group(1)):02d}:{mt.group(2)}"
        r["enabled"] = True
        r["last"] = ""
        text = f"🌙 Вечерние напоминания включены, время {r['time']}."
    save_config()
    await retry(lambda: message.answer(text))


@dp.message(Command("digest"))
async def cmd_digest(message: Message, command: CommandObject):
    """Управление воскресным дайджестом на неделю: /digest [19:00 | on | off | now]."""
    d_cfg = CONFIG.setdefault("weekly_digest", {"enabled": True, "time": "19:00", "last": ""})
    arg = (command.args or "").strip().lower()
    if not arg:
        state = f"включён (по воскресеньям в {d_cfg['time']})" if d_cfg.get("enabled") else "выключен"
        bound = "" if CONFIG["bound"] else "\n⚠️ Топик не привязан — отправь /bind в нужном топике."
        await retry(lambda: message.answer(f"🗓 Воскресный дайджест недели: {state}.{bound}\nОтправить сейчас: /digest now"))
        return
    if not await require_admin(message):
        return
    if arg in ("now", "сейчас", "test"):
        today = datetime.now(TZ).date()
        next_mon = today + timedelta(days=(7 - today.weekday()) % 7 or 7)
        if today.weekday() == 0:
            next_mon = today
        await retry(lambda: message.answer(build_weekly_digest(next_mon), parse_mode=ParseMode.HTML))
        return
    if arg in ("off", "выкл"):
        d_cfg["enabled"] = False
        text = "🗓 Воскресный дайджест выключен."
    elif arg in ("on", "вкл"):
        d_cfg["enabled"] = True
        text = f"🗓 Воскресный дайджест включён (воскресенье, {d_cfg['time']})."
    else:
        mt = TIME_RE.match(arg)
        if not mt:
            await retry(lambda: message.answer("Формат: /digest 19:00, /digest on, /digest off или /digest now"))
            return
        d_cfg["time"] = f"{int(mt.group(1)):02d}:{mt.group(2)}"
        d_cfg["enabled"] = True
        d_cfg["last"] = ""
        text = f"🗓 Воскресный дайджест включён (воскресенье, {d_cfg['time']})."
    save_config()
    await retry(lambda: message.answer(text))


@dp.callback_query(F.data.startswith("annread:"))
async def on_announcement_read_cb(call: CallbackQuery):
    """Кнопка «Прочитал» под объявлением старосты прямо в чате группы."""
    ann_id = call.data.split(":", 1)[1]
    target = next((x for x in ANNOUNCEMENTS.get("items", []) if x.get("id") == ann_id), None)
    if not target:
        await safe_answer(call, "Объявление уже удалено")
        return
    u = call.from_user
    uid = u.id
    uname = f"{u.full_name} (@{u.username})" if u.username else u.full_name
    readers = target.setdefault("readers", [])
    already = any(int(r.get("id", 0)) == uid for r in readers)
    if not already:
        readers.append({"id": uid, "name": uname, "at": datetime.now(TZ).strftime("%d.%m %H:%M")})
        save_announcements()
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=f"✅ Прочитал ({len(readers)})", callback_data=f"annread:{ann_id}")
        ]])
        try:
            await call.message.edit_reply_markup(reply_markup=kb)
        except TelegramBadRequest:
            pass
        await safe_answer(call, "Отмечено как прочитанное ✓")
    else:
        await safe_answer(call, "Ты уже отметился ✓")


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


# ───────────────────────── автосинхронизация ДЗ из Moodle (.ics) ─────────────────────────

def _save_moodle_state() -> None:
    jsave("moodle_state.json", MOODLE_STATE)


def _ics_unescape(val: str) -> str:
    val = val.replace("\\n", "\n").replace("\\N", "\n")
    val = val.replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")
    val = re.sub(r"<br\s*/?>", "\n", val, flags=re.IGNORECASE)
    val = re.sub(r"<[^>]+>", "", val)
    val = html.unescape(val)
    return re.sub(r"\n{3,}", "\n\n", val).strip()


def _parse_ics_dt(raw: str) -> tuple[date | None, str]:
    """Возвращает (date, 'HH:MM') с учётом локального часового пояса TZ."""
    s = raw.strip()
    m_dt = re.match(r"^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z?)$", s)
    if m_dt:
        y, mo, da, hh, mi, se = map(int, m_dt.groups()[:6])
        if m_dt.group(7) == "Z":
            dt = datetime(y, mo, da, hh, mi, se, tzinfo=timezone.utc).astimezone(TZ)
        else:
            dt = datetime(y, mo, da, hh, mi, se, tzinfo=TZ)
        return dt.date(), dt.strftime("%H:%M")
    m_d = re.match(r"^(\d{4})(\d{2})(\d{2})$", s)
    if m_d:
        y, mo, da = map(int, m_d.groups())
        try:
            return date(y, mo, da), ""
        except ValueError:
            return None, ""
    return None, ""


def parse_moodle_ics_events(ics_text: str) -> list[dict]:
    """Парсит VEVENT из iCal-ленты Moodle без сторонних библиотек."""
    unfolded = re.sub(r"\r?\n[ \t]", "", ics_text)
    events: list[dict] = []
    cur: dict | None = None

    for raw_line in unfolded.splitlines():
        line_s = raw_line.strip()
        if line_s == "BEGIN:VEVENT":
            cur = {}
            continue
        if line_s == "END:VEVENT":
            if cur is not None:
                events.append(cur)
                cur = None
            continue
        if cur is None or ":" not in raw_line:
            continue
        key_part, val_part = raw_line.split(":", 1)
        prop_name = key_part.split(";", 1)[0].strip().upper()
        if prop_name in ("UID", "SUMMARY", "DESCRIPTION", "CATEGORIES", "DTSTART", "DTEND"):
            cur[prop_name] = val_part.strip()

    return events


def _all_schedule_subjects() -> list[str]:
    seen = []
    for week in SCHEDULE.values():
        for lessons in week.values():
            for _, name, _ in lessons:
                if name and name not in seen:
                    seen.append(name)
    return seen


def _match_moodle_subject(categories: str, summary: str) -> str:
    cat = _ics_unescape(categories).strip()
    hay = f"{cat} {summary}".lower()
    subjects = _all_schedule_subjects()

    # 1. Прямое совпадение с предметом из расписания
    for subj in subjects:
        if subj.lower() in hay:
            return subj

    # 2. Совпадение по ключевым корням
    hints = [
        ("математический анализ", ("матан", "мат. анализ", "математич")),
        ("алгебра и геометрия", ("алгебр", "геометр", "лин. алг", "линал")),
        ("физические основы информационной безопасности", ("фоиб", "физическ", "информационной безопасн")),
        ("безопасность жизнедеятельности", ("бжд", "жизнедеятельн")),
        ("история россии", ("истор",)),
        ("основы российской государственности", ("орг", "государственност")),
        ("введение в специальность", ("ввс", "введение в спец")),
        ("информационные технологии", ("информационн", "информатик")),
        ("иностранный язык", ("иностран", "англ", "english", "немец")),
        ("физкультура", ("физкульт", "физическая культ")),
    ]
    for canon_low, roots in hints:
        if any(r in hay for r in roots):
            matched = next((s for s in subjects if s.lower() == canon_low), None)
            if matched:
                return matched

    if cat:
        return cat[:120]
    return "Moodle"


def _clean_moodle_summary(summary: str) -> str:
    s = _ics_unescape(summary)
    s = re.sub(
        r"\s*[-—–]\s*(крайний срок сдачи|срок сдачи|окончание|завершение|is due|closes|due)\s*$",
        "",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"\s*\((закрывается|завершается|сдача|окончание)\)\s*$", "", s, flags=re.IGNORECASE)
    return s.strip()


async def import_moodle_ics_text(raw_ics: str, notify_chat: bool = True) -> tuple[int, int, str]:
    """Парсит текст .ics из Moodle и добавляет/обновляет ДЗ."""
    if "BEGIN:VCALENDAR" not in raw_ics:
        return 0, 0, "Файл не похож на календарь .ics из Moodle"

    events = parse_moodle_ics_events(raw_ics)
    today = datetime.now(TZ).date()
    min_date = today - timedelta(days=7)

    seen_uids: dict = MOODLE_STATE.setdefault("seen_uids", {})
    by_uid = {h.get("moodle_uid"): h for h in HOMEWORK["items"] if h.get("moodle_uid")}

    added_items: list[dict] = []
    updated_count = 0
    changed_hw = False

    for ev in events:
        uid = ev.get("UID", "").strip()
        summary_raw = ev.get("SUMMARY", "").strip()
        if not uid or not summary_raw:
            continue

        due_date, due_time = _parse_ics_dt(ev.get("DTEND", ""))
        if not due_date:
            due_date, due_time = _parse_ics_dt(ev.get("DTSTART", ""))
        if not due_date or due_date < min_date:
            continue

        subject = _match_moodle_subject(ev.get("CATEGORIES", ""), summary_raw)
        clean_title = _clean_moodle_summary(summary_raw)
        desc = _ics_unescape(ev.get("DESCRIPTION", ""))
        if desc and desc.lower() != clean_title.lower():
            text = f"{clean_title}\n{desc}"[:950]
        else:
            text = clean_title[:950]
        if not text:
            continue

        deadline_disp = f"{due_date:%d.%m} {due_time}".strip() if due_time else due_date.strftime("%d.%m")
        deadline_iso = due_date.isoformat()

        if uid in by_uid:
            existing = by_uid[uid]
            if (
                existing.get("deadline_iso") != deadline_iso
                or existing.get("deadline_time", "") != due_time
                or existing.get("deadline") != deadline_disp
                or existing.get("text") != text
            ):
                existing["deadline"] = deadline_disp
                existing["deadline_iso"] = deadline_iso
                existing["deadline_time"] = due_time
                existing["text"] = text
                existing["subject"] = subject
                updated_count += 1
                changed_hw = True
            seen_uids[uid] = deadline_iso
            continue

        if uid in seen_uids:
            continue

        hid = HOMEWORK["next_id"]
        HOMEWORK["next_id"] += 1
        new_item = {
            "id": f"hw_{hid}",
            "num": hid,
            "deadline": deadline_disp,
            "deadline_iso": deadline_iso,
            "deadline_time": due_time,
            "subject": subject,
            "text": text,
            "moodle_uid": uid,
            "source": "moodle",
        }
        HOMEWORK["items"].append(new_item)
        by_uid[uid] = new_item
        seen_uids[uid] = deadline_iso
        added_items.append(new_item)
        changed_hw = True
        record_hw_log("add", None, "Moodle (авто)", subject, deadline_disp, text)

    MOODLE_STATE["last_sync"] = int(time.time())
    _save_moodle_state()
    if changed_hw:
        save_hw()

    if notify_chat and added_items and BOT_INSTANCE and CONFIG.get("bound"):
        b = CONFIG["bound"]
        lines = ["🆕 <b>Новые задания с Moodle:</b>", ""]
        for it in added_items[:10]:
            first_line = it["text"].splitlines()[0][:140]
            lines.append(
                f"• <b>{html.escape(it['subject'])}</b> (до {html.escape(it['deadline'])}): "
                f"{html.escape(first_line)}"
            )
        if len(added_items) > 10:
            lines.append(f"<i>…и ещё {len(added_items) - 10}</i>")
        await post(BOT_INSTANCE, b["chat"], b["thread"], "\n".join(lines))

    return len(added_items), updated_count, ""


async def sync_moodle_ics(notify_chat: bool = True) -> tuple[int, int, str]:
    """Скачивает .ics из Moodle по ссылке (поддерживает HTTP и SOCKS5 через MOODLE_PROXY_URL)."""
    url = (CONFIG.get("moodle_url") or MOODLE_ICS_ENV or "").strip()
    if not url:
        return 0, 0, ""

    proxy = MOODLE_PROXY_ENV or None
    try:
        timeout = aiohttp.ClientTimeout(total=20)
        if proxy and proxy.lower().startswith(("socks4://", "socks5://", "socks5h://")):
            try:
                from aiohttp_socks import ProxyConnector
            except ImportError:
                return 0, 0, "Для SOCKS5-прокси добавь aiohttp-socks в requirements.txt (или укажи http:// вместо socks5://)"
            connector = ProxyConnector.from_url(proxy, ssl=False)
            async with aiohttp.ClientSession(connector=connector, timeout=timeout) as sess:
                async with sess.get(url) as resp:
                    if resp.status != 200:
                        return 0, 0, f"HTTP {resp.status}"
                    raw_ics = await resp.text(encoding="utf-8", errors="replace")
        else:
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.get(url, proxy=proxy, ssl=False) as resp:
                    if resp.status != 200:
                        return 0, 0, f"HTTP {resp.status}"
                    raw_ics = await resp.text(encoding="utf-8", errors="replace")
    except Exception as e:
        logging.warning("Moodle sync fetch error: %s", e)
        msg = str(e)
        if "Connect call failed" in msg or "Cannot connect to host" in msg:
            return 0, 0, "Сайт вуза блокирует IP сервера Bothost. Используй кнопку «Загрузить .ics файл» (или укажи РФ-прокси MOODLE_PROXY_URL)."
        return 0, 0, msg

    return await import_moodle_ics_text(raw_ics, notify_chat=notify_chat)


def _is_ics_document(message: Message) -> bool:
    doc = message.document
    return bool(doc and (doc.file_name or "").lower().endswith(".ics"))


@dp.message(F.document, _is_ics_document)
async def on_moodle_ics_document(message: Message):
    """Если админ присылает боту .ics файл из Moodle — автоматически импортируем ДЗ."""
    doc = message.document
    if not await is_admin(message.bot, message.chat, message.from_user.id):
        return
    if doc.file_size and doc.file_size > 2_000_000:
        await retry(lambda: message.answer("❌ Файл .ics слишком большой (макс. 2 МБ)."))
        return

    tmp_path = os.path.join(UPLOADS_DIR, f"moodle_tmp_{uuid.uuid4().hex[:8]}.ics")
    try:
        await message.bot.download(doc, destination=tmp_path)
        with open(tmp_path, "r", encoding="utf-8", errors="replace") as f:
            raw_ics = f.read()
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    added, updated, err = await import_moodle_ics_text(raw_ics, notify_chat=False)
    if err:
        await retry(lambda: message.answer(f"❌ {html.escape(err)}", parse_mode=ParseMode.HTML))
    else:
        await retry(lambda: message.answer(
            f"✅ Импорт из Moodle (.ics) готов!\nНовых ДЗ: <b>{added}</b>, обновлено: <b>{updated}</b>.",
            parse_mode=ParseMode.HTML,
        ))


# ───────────────────────── автосбор ДЗ из топика по ключевому слову «дз» ─────────────────────────

HW_KEYWORD_RE = re.compile(r"(?<![\wа-яА-ЯёЁ])(?:#?дз|д/з)(?![\wа-яА-ЯёЁ])", re.IGNORECASE)
HW_LEADING_KW_RE = re.compile(r"^(?:#?дз|д/з)(?![\wа-яА-ЯёЁ])\s*[:\-—–,\.]?\s*", re.IGNORECASE)
HW_QUESTION_START_RE = re.compile(
    r"^(?:а\s+)?(?:какое|какая|какие|что\s+(?:по|задали|там)|есть\s+ли|кто[\s\-]?(?:нибудь|знает)|"
    r"скинь(?:те)?|подскажи(?:те)?|скажи(?:те)?|напомни(?:те)?)\b",
    re.IGNORECASE,
)

RU_WEEKDAYS = {
    "понедельник": 0, "понедельника": 0, "понедельнику": 0, "пн": 0,
    "вторник": 1, "вторника": 1, "вторнику": 1, "вт": 1,
    "среда": 2, "среды": 2, "среде": 2, "среду": 2, "ср": 2,
    "четверг": 3, "четверга": 3, "четвергу": 3, "чт": 3,
    "пятница": 4, "пятницы": 4, "пятнице": 4, "пятницу": 4, "пт": 4,
    "суббота": 5, "субботы": 5, "субботе": 5, "субботу": 5, "сб": 5,
    "воскресенье": 6, "воскресенья": 6, "воскресенью": 6, "вс": 6,
}

TOPIC_SUBJECT_ALIASES = [
    ("математический анализ", r"математическ\w*\s+анализ\w*|мат\.?\s*анализ\w*|матан[ауеом]?|вышмат[ауе]?"),
    ("алгебра и геометрия", r"алгебр\w*\s+и\s+геометр\w*|алгебр[аеуы]|геометри[июя]|линал[ауе]?|лин\.?\s*алг(?:ебр[аеуы])?|ангем[ауе]?"),
    ("физические основы информационной безопасности", r"физическ\w*\s+основ\w*(?:\s+информационн\w*\s+безопасн\w*)?|фоиб[ауе]?|физик[аеиу]"),
    ("безопасность жизнедеятельности", r"безопасн\w*\s+жизнедеятельн\w*|бжд"),
    ("история россии", r"истори[июя](?:\s+россии)?"),
    ("основы российской государственности", r"основ\w*\s+российск\w*\s+государственност\w*|орг|государственност[иью]"),
    ("введение в специальность", r"введени[еюя]\s+в\s+спец\w*|ввс"),
    ("информационные технологии", r"информационн\w*\s+технолог\w*|информатик[аеиу]|инф[аеу]|ит|it"),
    ("иностранный язык", r"иностранн\w*(?:\s+язык\w*)?|англ(?:ийск\w*)?|ин\.?\s*яз[ауе]?|иняз[ауе]?|english|немецк\w*"),
    ("физкультура", r"физкульт\w*|физ[\-]?р[аеуы]|физическ\w*\s+культ\w*"),
]


def _get_hw_topic_target() -> tuple[int, int | None] | None:
    ht = CONFIG.get("hw_topic")
    if ht is False:
        return None
    if isinstance(ht, dict) and ht.get("chat") is not None:
        return int(ht["chat"]), ht.get("thread")
    b = CONFIG.get("bound")
    if isinstance(b, dict) and b.get("chat") is not None:
        return int(b["chat"]), b.get("thread")
    return None


def _is_hw_topic_message(message: Message) -> bool:
    if not message.from_user or message.from_user.is_bot:
        return False
    raw = (message.text or message.caption or "").strip()
    if not raw or raw.startswith("/"):
        return False
    target = _get_hw_topic_target()
    if target is None:
        return False
    return origin_of(message) == target


def _match_topic_subject(text: str) -> tuple[str, re.Match | None]:
    subjects = _all_schedule_subjects()

    # 1. Полное совпадение с предметами из актуального расписания
    for subj in sorted(subjects, key=len, reverse=True):
        m = re.search(rf"(?<![\wа-яА-ЯёЁ])(?:по\s+)?({re.escape(subj)})(?![\wа-яА-ЯёЁ])", text, re.IGNORECASE)
        if m:
            return subj, m

    # 2. Сокращения и разговорные названия предметов
    for canon_low, pat in TOPIC_SUBJECT_ALIASES:
        m = re.search(rf"(?<![\wа-яА-ЯёЁ])(?:по\s+)?(?:{pat})(?![\wа-яА-ЯёЁ])", text, re.IGNORECASE)
        if m:
            matched = next((s for s in subjects if s.lower() == canon_low), None)
            if matched:
                return matched, m

    return "", None


def _extract_topic_deadline(text: str, today: date) -> tuple[str, str, str, re.Match | None]:
    """Ищет дату и необязательное время сдачи в тексте сообщения.
    Возвращает (deadline_disp, deadline_iso, deadline_time, match_obj)."""
    # 1. Явная дата: ДД.ММ(.ГГГГ) или ГГГГ-ММ-ДД
    date_re = re.compile(
        r"(?P<prep>(?:сдать\s+)?(?:до|к|на|дедлайн)\s+)?"
        r"(?P<dt>\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}(?:\.\d{2,4})?)"
        r"(?:\s+(?:в\s+|до\s+)?(?P<tm>(?:[01]?\d|2[0-3]):[0-5]\d))?(?![\d\.])",
        re.IGNORECASE,
    )
    bad_before_re = re.compile(r"(?:№|§|п\.|пп\.|стр\.?|упр\.?|зад\.?|задач\w*|глав\w*|разд\.?|номер\w*)\s*$", re.IGNORECASE)

    for m in date_re.finditer(text):
        dt_tok = m.group("dt")
        prep = m.group("prep")
        prefix = text[max(0, m.start() - 18):m.start()]
        if not prep and bad_before_re.search(prefix):
            continue
        # Без предлога и без года требуем двузначный месяц (18.12, 5.02), чтобы не путать с «№1.2»
        if not prep and "-" not in dt_tok:
            parts = dt_tok.split(".")
            if len(parts) == 2 and len(parts[1]) < 2:
                continue
        parsed = parse_date(dt_tok, today)
        if not parsed:
            continue
        tm_raw = m.group("tm") or ""
        tm_norm = ""
        if tm_raw:
            hh, mi = tm_raw.split(":")
            tm_norm = f"{int(hh):02d}:{mi}"
        disp = parsed.strftime("%d.%m.%Y") if (len(dt_tok) >= 8 and "." in dt_tok) else parsed.strftime("%d.%m")
        if tm_norm:
            disp = f"{disp} {tm_norm}"
        return disp, parsed.isoformat(), tm_norm, m

    # 2. Относительные слова: сегодня / завтра / послезавтра
    rel_re = re.compile(
        r"(?<![\wа-яА-ЯёЁ])(?:(?:сдать\s+)?(?:до|к|на)\s+)?"
        r"(?P<word>сегодня|завтра|послезавтра)"
        r"(?:\s+(?:в\s+|до\s+)?(?P<tm>(?:[01]?\d|2[0-3]):[0-5]\d))?(?![\wа-яА-ЯёЁ])",
        re.IGNORECASE,
    )
    m_rel = rel_re.search(text)
    if m_rel:
        parsed = parse_date(m_rel.group("word"), today)
        if parsed:
            tm_raw = m_rel.group("tm") or ""
            tm_norm = ""
            if tm_raw:
                hh, mi = tm_raw.split(":")
                tm_norm = f"{int(hh):02d}:{mi}"
            disp = f"{parsed:%d.%m} {tm_norm}".strip()
            return disp, parsed.isoformat(), tm_norm, m_rel

    # 3. День недели с предлогом: на понедельник / к пятнице / до ср
    wd_pat = "|".join(sorted(RU_WEEKDAYS.keys(), key=len, reverse=True))
    wd_re = re.compile(
        rf"(?<![\wа-яА-ЯёЁ])(?:сдать\s+)?(?:до|к|на)\s+(?P<wd>{wd_pat})"
        r"(?:\s+(?:в\s+|до\s+)?(?P<tm>(?:[01]?\d|2[0-3]):[0-5]\d))?(?![\wа-яА-ЯёЁ])",
        re.IGNORECASE,
    )
    m_wd = wd_re.search(text)
    if m_wd:
        target_wd = RU_WEEKDAYS[m_wd.group("wd").lower()]
        delta = (target_wd - today.weekday()) % 7
        if delta == 0:
            delta = 7
        parsed = today + timedelta(days=delta)
        tm_raw = m_wd.group("tm") or ""
        tm_norm = ""
        if tm_raw:
            hh, mi = tm_raw.split(":")
            tm_norm = f"{int(hh):02d}:{mi}"
        disp = f"{parsed:%d.%m} {tm_norm}".strip()
        return disp, parsed.isoformat(), tm_norm, m_wd

    return "скоро", "", "", None


def parse_topic_hw_message(raw_text: str, today: date, has_media: bool = False) -> dict | None:
    """Разбирает сообщение из топика с ключевым словом «дз» в структуру ДЗ."""
    stripped = (raw_text or "").strip()
    if not stripped or not HW_KEYWORD_RE.search(stripped):
        return None

    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    starts_with_kw = bool(HW_LEADING_KW_RE.match(stripped))

    # Игнорируем короткие вопросы и просьбы вроде «какое дз?» или «скиньте дз по матану»
    if len(lines) == 1 and stripped.endswith("?"):
        return None
    if not starts_with_kw and HW_QUESTION_START_RE.match(stripped):
        return None

    # Формат через вертикальную черту: «дз 18.12 Матан | Решить задачи»
    if starts_with_kw and "|" in stripped:
        after_kw = HW_LEADING_KW_RE.sub("", stripped, count=1).strip()
        left, right = [x.strip() for x in after_kw.split("|", 1)]
        if right or has_media:
            d_disp, d_iso, d_time, d_match = _extract_topic_deadline(left, today)
            if not d_iso and right:
                d_disp2, d_iso2, d_time2, _ = _extract_topic_deadline(right, today)
                if d_iso2:
                    d_disp, d_iso, d_time = d_disp2, d_iso2, d_time2
            subj, _ = _match_topic_subject(left)
            if not subj:
                left_clean = (left[:d_match.start()] + left[d_match.end():]).strip(" :,-—–") if d_match else left
                left_clean = re.sub(r"^по\s+", "", left_clean, flags=re.IGNORECASE).strip()
                subj = left_clean[:120] if left_clean else "Общее"
            final_right = right if len(right) >= 3 else ("Задание во вложении" if has_media else "")
            if not final_right:
                return None
            return {
                "subject": subj[:120],
                "deadline": d_disp,
                "deadline_iso": d_iso,
                "deadline_time": d_time,
                "text": final_right[:1000],
            }

    # Свободный естественный формат
    body = HW_LEADING_KW_RE.sub("", stripped, count=1).strip() if starts_with_kw else stripped
    if not body:
        if has_media:
            return {
                "subject": "Общее",
                "deadline": "скоро",
                "deadline_iso": "",
                "deadline_time": "",
                "text": "Задание во вложении",
            }
        return None

    d_disp, d_iso, d_time, d_match = _extract_topic_deadline(body, today)
    subj, s_match = _match_topic_subject(body)

    clean_text = body
    if starts_with_kw:
        # Убираем избыточную шапку (предмет и дату в самом начале перед двоеточием/тире/переносом)
        prefix_spans = []
        if s_match and s_match.start() <= 25:
            prefix_spans.append((s_match.start(), s_match.end()))
        if d_match and d_match.start() <= 45:
            prefix_spans.append((d_match.start(), d_match.end()))

        if prefix_spans:
            prefix_spans.sort()
            first_start = prefix_spans[0][0]
            last_end = max(e for _, e in prefix_spans)
            if first_start == 0:
                between_ok = True
                if len(prefix_spans) == 2:
                    gap = body[prefix_spans[0][1]:prefix_spans[1][0]].strip(" :,-—–\n")
                    if gap:
                        between_ok = False
                if between_ok:
                    tail = body[last_end:].lstrip(" :,-—–\n\t")
                    if len(tail) >= 3:
                        clean_text = tail
                    elif has_media and not tail:
                        clean_text = "Задание во вложении"

    clean_text = re.sub(r"\n{3,}", "\n\n", clean_text).strip()
    if len(clean_text) < 3:
        if has_media:
            clean_text = "Задание во вложении"
        else:
            return None

    return {
        "subject": (subj or "Общее")[:120],
        "deadline": d_disp,
        "deadline_iso": d_iso,
        "deadline_time": d_time,
        "text": clean_text[:1000],
    }


_HW_MEDIA_GROUPS: dict[str, dict] = {}
_PENDING_MG_MESSAGES: dict[str, list[tuple[float, Message]]] = {}


def _prune_media_group_cache() -> None:
    now_ts = time.time()
    for mg_id in list(_HW_MEDIA_GROUPS.keys()):
        if now_ts - _HW_MEDIA_GROUPS[mg_id].get("ts", 0) > 120:
            _HW_MEDIA_GROUPS.pop(mg_id, None)
    for mg_id in list(_PENDING_MG_MESSAGES.keys()):
        items = [(ts, m) for ts, m in _PENDING_MG_MESSAGES[mg_id] if now_ts - ts <= 90]
        if items:
            _PENDING_MG_MESSAGES[mg_id] = items
        else:
            _PENDING_MG_MESSAGES.pop(mg_id, None)


async def _download_hw_media(message: Message) -> dict | None:
    """Скачивает фото или документ из сообщения Telegram в UPLOADS_DIR и возвращает метаданные файла."""
    orig_name = ""
    src_file_id = ""
    file_size = 0

    if message.photo:
        ph = message.photo[-1]
        src_file_id = ph.file_id
        file_size = int(ph.file_size or 0)
        orig_name = f"photo_{message.message_id}.jpg"
    elif message.document:
        doc = message.document
        if doc.file_size and doc.file_size > MAX_UPLOAD_BYTES:
            return None
        src_file_id = doc.file_id
        file_size = int(doc.file_size or 0)
        orig_name = os.path.basename(doc.file_name or f"file_{message.message_id}").strip() or f"file_{message.message_id}"
    else:
        return None

    _, ext = os.path.splitext(orig_name)
    safe_ext = re.sub(r"[^a-zA-Z0-9.]", "", ext).lower()[:10]
    if not safe_ext and message.photo:
        safe_ext = ".jpg"
    stored_name = f"hw_{int(time.time())}_{uuid.uuid4().hex[:8]}{safe_ext}"
    dest_path = os.path.join(UPLOADS_DIR, stored_name)

    try:
        await message.bot.download(src_file_id, destination=dest_path)
        if os.path.isfile(dest_path):
            actual_size = os.path.getsize(dest_path)
            if actual_size > MAX_UPLOAD_BYTES:
                os.remove(dest_path)
                return None
            file_size = actual_size
    except Exception:
        logging.exception("Не удалось скачать вложение из топика ДЗ (%s)", orig_name)
        if os.path.exists(dest_path):
            try:
                os.remove(dest_path)
            except OSError:
                pass
        return None

    # Дублируем в резервный канал (если задан), иначе сохраняем исходный Telegram file_id для автовосстановления
    tg_fid = await _backup_file_to_telegram(dest_path, orig_name[:120], stored_name)
    if not tg_fid and src_file_id:
        tg_fid = src_file_id
        FILES_INDEX[stored_name] = tg_fid
        save_files_index()

    meta = {"name": orig_name[:120], "stored": stored_name, "size": file_size}
    if tg_fid:
        meta["tg_file_id"] = tg_fid
    return meta


def _topic_hw_reply_text(item: dict, updated: bool = False) -> str:
    head = f"✏️ <b>ДЗ #{item['num']} обновлено из топика</b>" if updated else f"✅ <b>ДЗ #{item['num']} добавлено из топика</b>"
    preview = item["text"]
    if len(preview) > 260:
        preview = preview[:257] + "..."
    files_cnt = len(item.get("files", []))
    files_line = f"\n📎 <b>Вложений загружено:</b> {files_cnt}" if files_cnt else ""
    return (
        f"{head}\n"
        f"📚 <b>Предмет:</b> {html.escape(item['subject'])}\n"
        f"⏰ <b>Сдать до:</b> {html.escape(item['deadline'])}\n"
        f"📝 {html.escape(preview)}{files_line}"
    )


def _topic_hw_reply_kb(hid: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🗑 Отменить", callback_data=f"hwdel:{hid}")
    ]])


def _is_hw_topic_album_part(message: Message) -> bool:
    """Ловит остальные фото/файлы из Telegram-альбома (без подписи) в топике ДЗ."""
    if not message.from_user or message.from_user.is_bot:
        return False
    if not message.media_group_id or (message.text or message.caption):
        return False
    if not (message.photo or message.document):
        return False
    target = _get_hw_topic_target()
    if target is None:
        return False
    return origin_of(message) == target


@dp.message(F.photo | F.document, _is_hw_topic_album_part)
async def on_topic_hw_album_part(message: Message):
    """Прикрепляет дополнительные фото/файлы из одного альбома к уже созданному авто-ДЗ."""
    _prune_media_group_cache()
    mg_id = str(message.media_group_id)
    linked = _HW_MEDIA_GROUPS.get(mg_id)
    if not linked:
        _PENDING_MG_MESSAGES.setdefault(mg_id, []).append((time.time(), message))
        return

    hw_item = next((x for x in HOMEWORK.get("items", []) if x.get("id") == linked["hw_id"]), None)
    if not hw_item:
        return

    media = await _download_hw_media(message)
    if not media:
        return

    files = hw_item.setdefault("files", [])
    if len(files) >= 15:
        return
    files.append(media)
    save_hw()

    reply_id = hw_item.get("reply_msg_id")
    if reply_id:
        try:
            await retry(lambda: message.bot.edit_message_text(
                chat_id=message.chat.id,
                message_id=reply_id,
                text=_topic_hw_reply_text(hw_item, updated=False),
                reply_markup=_topic_hw_reply_kb(hw_item["num"]),
                parse_mode=ParseMode.HTML,
            ))
        except TelegramBadRequest:
            pass


@dp.message(F.text | F.caption, _is_hw_topic_message)
async def on_topic_hw_message(message: Message):
    """Автоматически подтягивает ДЗ (вместе с фото и файлами) из привязанного топика по слову «дз»."""
    _prune_media_group_cache()
    raw = (message.text or message.caption or "").strip()
    has_media = bool(message.photo or message.document)
    parsed = parse_topic_hw_message(raw, datetime.now(TZ).date(), has_media=has_media)
    if not parsed:
        return

    msg_key = f"{message.chat.id}:{message.message_id}"
    if any(x.get("tg_msg_key") == msg_key for x in HOMEWORK.get("items", [])):
        return

    attached_files: list[dict] = []
    if has_media:
        media = await _download_hw_media(message)
        if media:
            attached_files.append(media)

    mg_id = str(message.media_group_id) if message.media_group_id else ""
    if mg_id and mg_id in _PENDING_MG_MESSAGES:
        for _, pending_msg in _PENDING_MG_MESSAGES.pop(mg_id, []):
            if len(attached_files) >= 15:
                break
            extra = await _download_hw_media(pending_msg)
            if extra:
                attached_files.append(extra)

    u = message.from_user
    uname = f"{u.full_name} (@{u.username})" if u and u.username else (u.full_name if u else "Топик")

    hid = HOMEWORK["next_id"]
    HOMEWORK["next_id"] += 1
    item = {
        "id": f"hw_{hid}",
        "num": hid,
        "deadline": parsed["deadline"],
        "deadline_iso": parsed["deadline_iso"],
        "deadline_time": parsed["deadline_time"],
        "subject": parsed["subject"],
        "text": parsed["text"],
        "files": attached_files,
        "source": "topic",
        "tg_msg_key": msg_key,
        "author_id": u.id if u else None,
        "author_name": uname,
    }
    HOMEWORK["items"].append(item)
    if mg_id:
        _HW_MEDIA_GROUPS[mg_id] = {"hw_id": item["id"], "ts": time.time()}
    save_hw()
    record_hw_log("add", u.id if u else None, f"{uname} (топик)", item["subject"], item["deadline"], item["text"])

    try:
        sent = await retry(lambda: message.reply(
            _topic_hw_reply_text(item, updated=False),
            reply_markup=_topic_hw_reply_kb(hid),
            parse_mode=ParseMode.HTML,
        ))
        if sent:
            item["reply_msg_id"] = sent.message_id
            jsave("homework.json", HOMEWORK)
    except Exception:
        logging.exception("Не удалось отправить подтверждение авто-ДЗ из топика")


@dp.edited_message(F.text | F.caption, _is_hw_topic_message)
async def on_topic_hw_edited(message: Message):
    """Если автор отредактировал сообщение с ДЗ в топике — обновляем запись автоматически."""
    msg_key = f"{message.chat.id}:{message.message_id}"
    existing = next((x for x in HOMEWORK.get("items", []) if x.get("tg_msg_key") == msg_key), None)
    if not existing:
        return

    raw = (message.text or message.caption or "").strip()
    has_media = bool(message.photo or message.document or existing.get("files"))
    parsed = parse_topic_hw_message(raw, datetime.now(TZ).date(), has_media=has_media)
    if not parsed:
        return

    old_subj = existing.get("subject", "")
    old_dead = existing.get("deadline", "")
    old_txt = existing.get("text", "")

    existing["subject"] = parsed["subject"]
    existing["deadline"] = parsed["deadline"]
    existing["deadline_iso"] = parsed["deadline_iso"]
    existing["deadline_time"] = parsed["deadline_time"]
    existing["text"] = parsed["text"]
    save_hw()

    u = message.from_user
    uname = f"{u.full_name} (@{u.username})" if u and u.username else (u.full_name if u else "Топик")
    record_hw_log(
        "edit", u.id if u else None, f"{uname} (топик)",
        existing["subject"], existing["deadline"], existing["text"],
        old_subj, old_dead, old_txt,
    )

    reply_id = existing.get("reply_msg_id")
    if reply_id:
        try:
            await retry(lambda: message.bot.edit_message_text(
                chat_id=message.chat.id,
                message_id=reply_id,
                text=_topic_hw_reply_text(existing, updated=True),
                reply_markup=_topic_hw_reply_kb(existing["num"]),
                parse_mode=ParseMode.HTML,
            ))
        except TelegramBadRequest:
            pass


@dp.callback_query(F.data.startswith("hwdel:"))
async def on_topic_hw_delete_cb(call: CallbackQuery):
    """Кнопка отмены авто-добавленного ДЗ из топика (доступна автору и админам)."""
    try:
        hid = int(call.data.split(":", 1)[1])
    except ValueError:
        await safe_answer(call)
        return

    target = next((x for x in HOMEWORK.get("items", []) if x.get("num") == hid), None)
    if not target:
        try:
            await call.message.edit_text("🗑 Это ДЗ уже удалено.")
        except TelegramBadRequest:
            pass
        await safe_answer(call, "Уже удалено")
        return

    uid = call.from_user.id
    is_adm = await is_admin(call.bot, call.message.chat, uid)
    is_author = target.get("author_id") == uid
    if not (is_adm or is_author):
        await safe_answer(call, "Удалить может только автор сообщения или админ", alert=True)
        return

    removed_files = [f.get("stored", "") for f in target.get("files", [])]
    HOMEWORK["items"] = [x for x in HOMEWORK["items"] if x.get("num") != hid]
    save_hw()
    if removed_files:
        _cleanup_unused_files(removed_files)
    u = call.from_user
    uname = f"{u.full_name} (@{u.username})" if u and u.username else (u.full_name if u else "Telegram")
    record_hw_log("delete", uid, uname, target.get("subject", ""), target.get("deadline", ""), target.get("text", ""))
    try:
        await call.message.edit_text(f"🗑 Авто-ДЗ #{hid} отменено.")
    except TelegramBadRequest:
        pass
    await safe_answer(call, "ДЗ отменено")


async def moodle_tick():
    if not (CONFIG.get("moodle_url") or MOODLE_ICS_ENV):
        return
    last = int(MOODLE_STATE.get("last_sync", 0))
    if time.time() - last < MOODLE_SYNC_INTERVAL:
        return
    await sync_moodle_ics(notify_chat=True)


# ───────────────────────── утренняя сводка и вечерние напоминания ─────────────────────────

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


async def evening_tick(bot: Bot):
    now = datetime.now(TZ)
    today = now.date()

    r = CONFIG.setdefault("reminders", {"enabled": True, "time": "20:00", "last": ""})
    b = CONFIG["bound"]
    if not (r.get("enabled") and b) or r.get("last") == today.isoformat():
        return
    h, mi = map(int, r.get("time", "20:00").split(":"))
    due = now.replace(hour=h, minute=mi, second=0, microsecond=0)
    if not (due <= now < due + timedelta(hours=3)):
        return

    r["last"] = today.isoformat()
    save_config()
    text = build_evening_reminders(today)
    if text:
        await post(bot, b["chat"], b["thread"], text)


async def weekly_digest_tick(bot: Bot):
    """Отправляет дайджест на предстоящую неделю по воскресеньям вечером."""
    now = datetime.now(TZ)
    today = now.date()
    if today.weekday() != 6:  # только воскресенье
        return
    d_cfg = CONFIG.setdefault("weekly_digest", {"enabled": True, "time": "19:00", "last": ""})
    b = CONFIG["bound"]
    if not (d_cfg.get("enabled") and b) or d_cfg.get("last") == today.isoformat():
        return
    h, mi = map(int, d_cfg.get("time", "19:00").split(":"))
    due = now.replace(hour=h, minute=mi, second=0, microsecond=0)
    if not (due <= now < due + timedelta(hours=3)):
        return

    d_cfg["last"] = today.isoformat()
    save_config()
    next_monday = today + timedelta(days=1)
    await post(bot, b["chat"], b["thread"], build_weekly_digest(next_monday))


async def scheduled_announcements_tick():
    """Публикует отложенные объявления, когда наступило их время."""
    sched = ANNOUNCEMENTS.get("scheduled", [])
    if not sched:
        return
    now_key = datetime.now(TZ).strftime("%Y-%m-%d %H:%M")
    due = [x for x in sched if x.get("send_at", "") <= now_key]
    if not due:
        return
    ANNOUNCEMENTS["scheduled"] = [x for x in sched if x.get("send_at", "") > now_key]
    for it in due:
        await _publish_announcement_item(
            it.get("title", "Объявление"),
            it.get("text", ""),
            it.get("author_id"),
            it.get("author_name", "Староста"),
            notify=bool(it.get("notify", True)),
        )


async def scheduler_loop(bot: Bot):
    while True:
        try:
            await morning_tick(bot)
            await evening_tick(bot)
            await weekly_digest_tick(bot)
            await scheduled_announcements_tick()
            await moodle_tick()
        except Exception:
            logging.exception("Ошибка планировщика")
        await asyncio.sleep(30)


async def main():
    global BOT_INSTANCE
    logging.basicConfig(level=logging.INFO)
    ensure_session_exams_seeded()
    await sync_to_github()

    bot = Bot(TOKEN, session=AiohttpSession(timeout=60))
    BOT_INSTANCE = bot

    app = web.Application(middlewares=[cors_middleware], client_max_size=MAX_UPLOAD_BYTES)
    app.router.add_get("/api/data", api_get_data)
    app.router.add_get("/api/schedule.ics", api_schedule_ics)
    app.router.add_post("/api/hw", api_post_hw)
    app.router.add_post("/api/moodle", api_post_moodle)
    app.router.add_post("/api/exams", api_post_exams)
    app.router.add_post("/api/schedule", api_post_schedule)
    app.router.add_post("/api/extra_lessons", api_post_extra_lessons)
    app.router.add_post("/api/announcements", api_post_announcements)
    app.router.add_post("/api/activity", api_post_activity)
    app.router.add_post("/api/admin", api_post_admin)
    app.router.add_post("/api/cancel", api_post_cancel)
    app.router.add_post("/api/events", api_post_events)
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
