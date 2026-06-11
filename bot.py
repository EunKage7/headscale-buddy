#!/usr/bin/env python3
"""
headscale-buddy — a Telegram bot that manages your Headscale server.

Features:
  * list devices and see who is online
  * issue pre-auth keys (one-time / reusable)
  * one-tap invite message with join instructions
  * kick devices (with confirmation)
  * network map with exit-node detection
  * connection history (SQLite)
  * watchdog: restarts Headscale if it stops responding, alerts you
  * latency check (direct vs DERP relay) via the tailscale CLI
  * optional WebDAV file bridge: send the bot a file -> it lands in your
    cloud; ask "get <name>" -> the bot sends it back

Configuration is done entirely through environment variables — see
.env.example in the repository.
"""

import asyncio
import hashlib
import html
import logging
import os
import shutil
import sqlite3
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, unquote

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

# ----------------------------------------------------------------- config ---

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_IDS = {
    int(x) for x in os.environ["ADMIN_IDS"].replace(" ", "").split(",") if x
}
HS_URL = os.environ.get("HS_URL", "http://127.0.0.1:8080")
HS_API_KEY = os.environ["HS_API_KEY"]
HS_USER_ID = os.environ.get("HS_USER_ID", "1")
SERVER_URL = os.environ.get("SERVER_URL", HS_URL)
DB_PATH = os.environ.get("DB_PATH", "buddy.db")
LANG = os.environ.get("BOT_LANGUAGE", "en").lower()
TZ = timezone(timedelta(hours=float(os.environ.get("TZ_OFFSET", "0"))))

WATCHDOG_ENABLED = os.environ.get("WATCHDOG_ENABLED", "true").lower() == "true"
HS_RESTART_CMD = os.environ.get(
    "HS_RESTART_CMD", "sudo systemctl restart headscale"
)
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "60"))
WATCHDOG_INTERVAL = int(os.environ.get("WATCHDOG_INTERVAL", "60"))
WATCHDOG_FAILS = int(os.environ.get("WATCHDOG_FAILS", "3"))
RESTART_COOLDOWN = int(os.environ.get("RESTART_COOLDOWN", "600"))

# optional WebDAV file bridge (Nextcloud, ownCloud, any WebDAV collection)
WEBDAV_URL = os.environ.get("WEBDAV_URL", "").rstrip("/")
WEBDAV_USER = os.environ.get("WEBDAV_USER", "")
WEBDAV_PASS = os.environ.get("WEBDAV_PASS", "")
WEBDAV_FOLDER = os.environ.get("WEBDAV_FOLDER", "TelegramFiles")
FILES_ENABLED = bool(WEBDAV_URL)

HAS_TAILSCALE = shutil.which("tailscale") is not None

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("headscale-buddy")

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

# ------------------------------------------------------------------ i18n ----

TEXTS: dict[str, dict[str, str]] = {
    "en": {
        "private": "⛔ This is a private bot.",
        "hello": "🛡 <b>headscale-buddy</b> — your network at a glance.\nPick an action:",
        "btn_devices": "📡 Devices",
        "btn_map": "🗺 Map",
        "btn_newkey": "🔑 New key",
        "btn_invite": "➕ Invite",
        "btn_history": "📊 History",
        "btn_kick": "❌ Kick",
        "btn_files": "📁 Files",
        "btn_status": "🩺 Server",
        "btn_pings": "🏓 Pings",
        "btn_menu": "◀️ Menu",
        "devices_title": "📡 <b>Devices</b> ({online}/{total} online)",
        "last_seen": "      last seen: {when}",
        "map_title": "🗺 <b>Network map</b>",
        "map_exit_hint": "⭐ exit node — internet traffic can be routed through it",
        "key_question": "🔑 What kind of key?",
        "key_once": "1️⃣ One-time, 24 h",
        "key_multi": "♾ Reusable, 30 days",
        "key_ready": "🔑 Key ready ({kind}):\n\n<code>{key}</code>\n\n"
                     "Connect with:\n<code>tailscale up --login-server {server} --authkey KEY</code>",
        "key_kind_once": "one-time, 24 h",
        "key_kind_multi": "reusable, 30 days",
        "ev_key_issued": "🔑 key issued ({kind})",
        "ev_key_invite": "🔑 key issued (invite)",
        "invite_text": "➕ <b>Invitation to the network</b>\n"
                       "(one-time key, valid 24 h)\n\n"
                       "💻 <b>Windows / Linux / Mac</b>\n"
                       "1. Install Tailscale: https://tailscale.com/download\n"
                       "2. In a terminal (as admin/root):\n"
                       "<code>tailscale up --login-server {server} --authkey {key}</code>\n\n"
                       "📱 <b>iPhone / Android</b>\n"
                       "1. Install the Tailscale app\n"
                       "2. On the login screen: menu → “Use custom coordination server”\n"
                       "3. Server: <code>{server}</code>\n\n"
                       "Forward this message to the person you are inviting ☝️",
        "history_empty": "📊 History is empty — events will start piling up from now on.",
        "history_title": "📊 <b>Recent events</b>",
        "kick_question": "❌ Who gets kicked out?",
        "kick_gone": "Already gone",
        "kick_confirm": "Really delete <b>{name}</b> ({ip})?",
        "kick_yes": "🗑 Yes, delete",
        "kick_no": "◀️ Cancel",
        "kicked": "🗑 <b>{name}</b> removed from the network.",
        "ev_kicked": "❌ removed from network",
        "ev_node_new": "➕ joined the network",
        "ev_node_online": "🟢 online",
        "ev_node_offline": "🔴 offline",
        "notif_new_node": "➕ New device on the network: <b>{name}</b> (<code>{ip}</code>)",
        "status_collecting": "Collecting…",
        "status_title": "🩺 <b>Server</b>",
        "status_hs": "Headscale: {health}",
        "status_uptime": "Uptime: {v}",
        "status_disk": "Disk: {v}",
        "status_mem": "Memory: {v}",
        "hs_ok": "🟢 OK",
        "hs_down": "🔴 NOT RESPONDING",
        "pinging": "Pinging…",
        "pings_title": "🏓 <b>Pings</b> (from the server, inside the tailnet)",
        "ping_offline": "⚫ {name} — offline",
        "ping_self": "🧠 {name} — this server",
        "ping_direct": "🟢 {name} — direct {ms}",
        "ping_relay": "🟡 {name} — via DERP relay {ms}",
        "ping_dead": "🔴 {name} — no response",
        "pings_hint": "🟢 direct is best, 🟡 relay means slower traffic",
        "wd_restarted": "♻️ Headscale stopped responding — restarted it automatically.",
        "wd_recovered": "🟢 Headscale is responding again.",
        "ev_wd_restart": "♻️ restarted by watchdog",
        "ev_wd_recover": "🟢 recovered",
        "started": "🛡 <b>headscale-buddy is up.</b> /menu",
        "files_disabled": "📁 File bridge is not configured (set WEBDAV_URL).",
        "file_too_big_in": "😕 Telegram does not let bots download files over 20 MB.",
        "file_saving": "⏳ Saving to your cloud…",
        "file_saved": "💾 Saved: <code>{folder}/{name}</code> ({size})\n"
                      "Say “get {hint}” and I will send it back.",
        "file_save_fail": "🔴 Could not save: {err}",
        "file_get_words": "get |file |fetch ",
        "files_root": "Cloud",
        "btn_up": "⬆️ Up",
        "files_title": "📁 <b>/{path}</b> — {nf} folder(s), {n} file(s) ({size})\n"
                       "Tap one and I will send it. "
                       "“get <i>name</i>” searches the whole cloud.{extra}",
        "files_truncated": "\n(first 15 shown — find the rest via “get <i>name</i>”)",
        "file_not_found": "🤷 Nothing matching “{q}” anywhere in the cloud.",
        "file_pick": "Found {n} — which one?",
        "file_stale": "List is stale, open 📁 Files again",
        "file_fetching": "⏳ Fetching from the cloud…",
        "file_too_big_out": "😕 “{name}” is {size} — over Telegram's 50 MB bot limit. "
                            "Grab it directly: {url}",
        "file_fail": "🔴 Failed: {err}",
        "dav_down": "🔴 WebDAV is not responding: {err}",
        "ev_file": "💾 {name}",
    },
    "ru": {
        "private": "⛔ Это приватный бот.",
        "hello": "🛡 <b>headscale-buddy</b> — твоя сеть как на ладони.\nВыбирай:",
        "btn_devices": "📡 Устройства",
        "btn_map": "🗺 Карта",
        "btn_newkey": "🔑 Новый ключ",
        "btn_invite": "➕ Пригласить",
        "btn_history": "📊 История",
        "btn_kick": "❌ Кикнуть",
        "btn_files": "📁 Файлы",
        "btn_status": "🩺 Сервер",
        "btn_pings": "🏓 Пинги",
        "btn_menu": "◀️ Меню",
        "devices_title": "📡 <b>Устройства</b> ({online}/{total} онлайн)",
        "last_seen": "      был в сети: {when}",
        "map_title": "🗺 <b>Карта сети</b>",
        "map_exit_hint": "⭐ exit-node — через него можно гнать интернет-трафик",
        "key_question": "🔑 Какой ключ выдать?",
        "key_once": "1️⃣ Одноразовый, 24 ч",
        "key_multi": "♾ Многоразовый, 30 дней",
        "key_ready": "🔑 Ключ готов ({kind}):\n\n<code>{key}</code>\n\n"
                     "Подключение:\n<code>tailscale up --login-server {server} --authkey КЛЮЧ</code>",
        "key_kind_once": "одноразовый, 24 ч",
        "key_kind_multi": "многоразовый, 30 дней",
        "ev_key_issued": "🔑 выдан ключ ({kind})",
        "ev_key_invite": "🔑 выдан ключ (приглашение)",
        "invite_text": "➕ <b>Приглашение в сеть</b>\n"
                       "(ключ одноразовый, живёт 24 часа)\n\n"
                       "💻 <b>Windows / Linux / Mac</b>\n"
                       "1. Поставь Tailscale: https://tailscale.com/download\n"
                       "2. В терминале (от админа):\n"
                       "<code>tailscale up --login-server {server} --authkey {key}</code>\n\n"
                       "📱 <b>iPhone / Android</b>\n"
                       "1. Поставь приложение Tailscale\n"
                       "2. На экране входа: меню → «Use custom coordination server»\n"
                       "3. Адрес: <code>{server}</code>\n\n"
                       "Перешли это сообщение тому, кого приглашаешь ☝️",
        "history_empty": "📊 История пока пустая — события начнут копиться с этого момента.",
        "history_title": "📊 <b>Последние события</b>",
        "kick_question": "❌ Кого выкидываем из сети?",
        "kick_gone": "Уже нет такого",
        "kick_confirm": "Точно удалить <b>{name}</b> ({ip})?",
        "kick_yes": "🗑 Да, удалить",
        "kick_no": "◀️ Отмена",
        "kicked": "🗑 <b>{name}</b> удалён из сети.",
        "ev_kicked": "❌ удалено из сети",
        "ev_node_new": "➕ добавлено в сеть",
        "ev_node_online": "🟢 в сети",
        "ev_node_offline": "🔴 ушло из сети",
        "notif_new_node": "➕ Новое устройство в сети: <b>{name}</b> (<code>{ip}</code>)",
        "status_collecting": "Собираю…",
        "status_title": "🩺 <b>Сервер</b>",
        "status_hs": "Headscale: {health}",
        "status_uptime": "Аптайм: {v}",
        "status_disk": "Диск: {v}",
        "status_mem": "Память: {v}",
        "hs_ok": "🟢 OK",
        "hs_down": "🔴 НЕ ОТВЕЧАЕТ",
        "pinging": "Пингую…",
        "pings_title": "🏓 <b>Пинги</b> (с сервера, по VPN)",
        "ping_offline": "⚫ {name} — оффлайн",
        "ping_self": "🧠 {name} — это сам сервер",
        "ping_direct": "🟢 {name} — напрямую {ms}",
        "ping_relay": "🟡 {name} — через релей {ms}",
        "ping_dead": "🔴 {name} — нет ответа",
        "pings_hint": "🟢 напрямую = лучший вариант, 🟡 релей = медленнее",
        "wd_restarted": "♻️ Headscale завис — перезапустил его автоматически.",
        "wd_recovered": "🟢 Headscale снова отвечает.",
        "ev_wd_restart": "♻️ перезапущен watchdog-ом",
        "ev_wd_recover": "🟢 восстановился",
        "started": "🛡 <b>headscale-buddy запущен.</b> /menu",
        "files_disabled": "📁 Файловый мост не настроен (нужен WEBDAV_URL).",
        "file_too_big_in": "😕 Telegram не даёт ботам скачивать файлы больше 20 МБ.",
        "file_saving": "⏳ Сохраняю в облако…",
        "file_saved": "💾 Сохранил: <code>{folder}/{name}</code> ({size})\n"
                      "Скажи «дай {hint}» — пришлю обратно.",
        "file_save_fail": "🔴 Не получилось сохранить: {err}",
        "file_get_words": "дай |найди |файл |get ",
        "files_root": "Облако",
        "btn_up": "⬆️ Наверх",
        "files_title": "📁 <b>/{path}</b> — {nf} папок, {n} файлов ({size})\n"
                       "Жми — пришлю. «дай <i>имя</i>» ищет по всему облаку.{extra}",
        "files_truncated": "\n(показаны первые 15 — остальное ищи через «дай <i>имя</i>»)",
        "file_not_found": "🤷 Не нашёл «{q}» нигде в облаке.",
        "file_pick": "Нашёл {n} шт. — какой?",
        "file_stale": "Список устарел, открой 📁 Файлы заново",
        "file_fetching": "⏳ Тащу из облака…",
        "file_too_big_out": "😕 «{name}» весит {size} — больше лимита Telegram (50 МБ). "
                            "Забери напрямую: {url}",
        "file_fail": "🔴 Не вышло: {err}",
        "dav_down": "🔴 WebDAV не отвечает: {err}",
        "ev_file": "💾 {name}",
    },
}

def t(key: str, **kw) -> str:
    s = TEXTS.get(LANG, TEXTS["en"]).get(key) or TEXTS["en"][key]
    return s.format(**kw) if kw else s

# ------------------------------------------------------------------- db -----

def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS events ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " ts TEXT NOT NULL, node TEXT NOT NULL, event TEXT NOT NULL)"
    )
    return conn

def add_event(node: str, event: str) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO events (ts, node, event) VALUES (?, ?, ?)",
            (datetime.now(TZ).isoformat(timespec="seconds"), node, event),
        )

def recent_events(limit: int = 25) -> list[tuple[str, str, str]]:
    with db() as conn:
        return conn.execute(
            "SELECT ts, node, event FROM events ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()

# ------------------------------------------------------------- headscale ----

async def hs_request(method: str, path: str, payload: dict | None = None) -> dict:
    headers = {"Authorization": f"Bearer {HS_API_KEY}"}
    async with aiohttp.ClientSession(headers=headers) as session:
        async with session.request(
            method, f"{HS_URL}{path}", json=payload,
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            resp.raise_for_status()
            return await resp.json()

async def hs_nodes() -> list[dict]:
    return (await hs_request("GET", "/api/v1/node")).get("nodes", [])

async def hs_create_key(reusable: bool, hours: int) -> str:
    expiration = (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    data = await hs_request("POST", "/api/v1/preauthkey", {
        "user": HS_USER_ID,
        "reusable": reusable,
        "ephemeral": False,
        "expiration": expiration,
    })
    return data["preAuthKey"]["key"]

async def hs_delete_node(node_id: str) -> None:
    await hs_request("DELETE", f"/api/v1/node/{node_id}")

# -------------------------------------------------------------- webdav ------

FILE_CACHE: dict[str, str] = {}   # short id -> relative path (for callbacks)

def cache_path(path: str) -> str:
    fid = hashlib.md5(path.encode()).hexdigest()[:12]
    FILE_CACHE[fid] = path
    return fid

def _dav_prefix() -> str:
    """Path part of WEBDAV_URL, e.g. /remote.php/dav/files/admin"""
    from urllib.parse import urlparse
    return urlparse(WEBDAV_URL).path.rstrip("/")

def href_to_rel(href: str) -> str:
    path = unquote(href)
    prefix = _dav_prefix()
    if prefix and path.startswith(prefix):
        path = path[len(prefix):]
    return path.strip("/")

def fmt_size(n: int) -> str:
    if n >= 1 << 20:
        return f"{n / (1 << 20):.1f} MB"
    return f"{max(n >> 10, 1)} KB"

async def dav_request(method: str, path: str, **kw) -> tuple[int, bytes]:
    auth = aiohttp.BasicAuth(WEBDAV_USER, WEBDAV_PASS)
    timeout = aiohttp.ClientTimeout(total=kw.pop("total", 120))
    async with aiohttp.ClientSession(auth=auth, timeout=timeout) as s:
        async with s.request(method, f"{WEBDAV_URL}{path}", **kw) as resp:
            return resp.status, await resp.read()

async def dav_upload(name: str, data: bytes) -> None:
    await dav_request("MKCOL", f"/{quote(WEBDAV_FOLDER)}")  # 405 if exists
    status, _ = await dav_request(
        "PUT", f"/{quote(WEBDAV_FOLDER)}/{quote(name)}", data=data
    )
    if status not in (200, 201, 204):
        raise RuntimeError(f"WebDAV PUT -> {status}")

async def dav_list_dir(path: str = "") -> tuple[list[dict], list[dict]]:
    """Folder contents at depth 1: (folders, files). path='' is the root."""
    status, body = await dav_request(
        "PROPFIND", f"/{quote(path)}" if path else "/",
        headers={"Depth": "1", "Content-Type": "application/xml"},
        data='<?xml version="1.0"?><d:propfind xmlns:d="DAV:"><d:prop>'
             '<d:getcontentlength/><d:getlastmodified/><d:resourcetype/>'
             '</d:prop></d:propfind>',
    )
    if status == 404:
        return [], []
    if status != 207:
        raise RuntimeError(f"WebDAV PROPFIND -> {status}")
    ns = {"d": "DAV:"}
    folders, files = [], []
    for resp in ET.fromstring(body).findall("d:response", ns):
        rel = href_to_rel(resp.findtext("d:href", "", ns))
        if rel == path.strip("/"):
            continue  # the folder itself
        name = rel.rsplit("/", 1)[-1]
        if resp.find(".//d:collection", ns) is not None:
            folders.append({"path": rel, "name": name})
            continue
        size = int(resp.findtext(".//d:getcontentlength", "0", ns) or 0)
        mod = resp.findtext(".//d:getlastmodified", "", ns)
        try:
            ts = datetime.strptime(mod, "%a, %d %b %Y %H:%M:%S %Z")
        except ValueError:
            ts = datetime.min
        files.append({"path": rel, "name": name, "size": size, "ts": ts})
    folders.sort(key=lambda f: f["name"].lower())
    files.sort(key=lambda f: f["ts"], reverse=True)
    return folders, files

async def dav_search(query: str) -> list[dict]:
    """Search by file name across the whole cloud.

    Uses WebDAV SEARCH (Nextcloud/ownCloud). If the server does not
    support it, falls back to listing the upload folder.
    """
    prefix = _dav_prefix()  # e.g. /remote.php/dav/files/admin
    if "/dav/" in prefix:
        dav_root = WEBDAV_URL[: WEBDAV_URL.rfind("/dav/") + len("/dav/")]
        scope = prefix[prefix.rfind("/dav/") + len("/dav"):]
        body_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<d:searchrequest xmlns:d="DAV:"><d:basicsearch>'
            '<d:select><d:prop><d:getcontentlength/><d:resourcetype/>'
            '</d:prop></d:select>'
            f'<d:from><d:scope><d:href>{scope}</d:href>'
            '<d:depth>infinity</d:depth></d:scope></d:from>'
            '<d:where><d:like><d:prop><d:displayname/></d:prop>'
            f'<d:literal>%{html.escape(query)}%</d:literal></d:like></d:where>'
            '<d:orderby/></d:basicsearch></d:searchrequest>'
        )
        auth = aiohttp.BasicAuth(WEBDAV_USER, WEBDAV_PASS)
        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(auth=auth, timeout=timeout) as s:
            async with s.request("SEARCH", dav_root, data=body_xml,
                                 headers={"Content-Type": "text/xml"}) as resp:
                status, body = resp.status, await resp.read()
        if status == 207:
            ns = {"d": "DAV:"}
            out = []
            for el in ET.fromstring(body).findall("d:response", ns):
                if el.find(".//d:collection", ns) is not None:
                    continue
                rel = href_to_rel(el.findtext("d:href", "", ns))
                size = int(el.findtext(".//d:getcontentlength", "0", ns) or 0)
                out.append({"path": rel, "name": rel.rsplit("/", 1)[-1],
                            "size": size})
            return out
    # fallback: plain WebDAV server — search the upload folder only
    _, files = await dav_list_dir(WEBDAV_FOLDER)
    return [f for f in files if query in f["name"].lower()]

async def dav_download(path: str) -> bytes:
    status, body = await dav_request("GET", f"/{quote(path)}")
    if status != 200:
        raise RuntimeError(f"WebDAV GET -> {status}")
    return body

# -------------------------------------------------------------- helpers -----

def is_exit_node(n: dict) -> bool:
    return "0.0.0.0/0" in (n.get("approvedRoutes") or [])

def node_ip(n: dict) -> str:
    for ip in n.get("ipAddresses", []):
        if ":" not in ip:
            return ip
    return "?"

def fmt_seen(iso: str) -> str:
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(TZ)
        return dt.strftime("%d.%m %H:%M")
    except ValueError:
        return "?"

def node_line(n: dict) -> str:
    mark = "🟢" if n.get("online") else "🔴"
    name = html.escape(n.get("givenName") or n.get("name") or "?")
    extra = " ⭐" if is_exit_node(n) else ""
    line = f"{mark} <b>{name}</b> — <code>{node_ip(n)}</code>{extra}"
    if not n.get("online"):
        line += "\n" + t("last_seen", when=fmt_seen(n.get("lastSeen", "")))
    return line

def main_menu() -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(text=t("btn_devices"), callback_data="devices"),
            InlineKeyboardButton(text=t("btn_map"), callback_data="map"),
        ],
        [
            InlineKeyboardButton(text=t("btn_newkey"), callback_data="newkey"),
            InlineKeyboardButton(text=t("btn_invite"), callback_data="invite"),
        ],
        [
            InlineKeyboardButton(text=t("btn_history"), callback_data="history"),
            InlineKeyboardButton(text=t("btn_kick"), callback_data="kick"),
        ],
    ]
    if FILES_ENABLED:
        rows.append([InlineKeyboardButton(text=t("btn_files"), callback_data="files")])
    status_row = [InlineKeyboardButton(text=t("btn_status"), callback_data="status")]
    if HAS_TAILSCALE:
        status_row.append(InlineKeyboardButton(text=t("btn_pings"), callback_data="pings"))
    rows.append(status_row)
    return InlineKeyboardMarkup(inline_keyboard=rows)

def back_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t("btn_menu"), callback_data="menu")]
    ])

def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS

async def run_cmd(cmd: list[str] | str, timeout: int = 15) -> str:
    try:
        if isinstance(cmd, str):
            proc = await asyncio.create_subprocess_shell(
                cmd, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        else:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return out.decode(errors="replace").strip()
    except Exception as e:
        return f"? ({type(e).__name__})"

# -------------------------------------------------------------- handlers ----

@dp.message(CommandStart())
@dp.message(Command("menu"))
async def cmd_start(message: Message) -> None:
    if not is_admin(message.from_user.id):
        await message.answer(t("private"))
        return
    await message.answer(t("hello"), reply_markup=main_menu())

@dp.callback_query(F.data == "menu")
async def cb_menu(cb: CallbackQuery) -> None:
    if not is_admin(cb.from_user.id):
        return await cb.answer("⛔")
    await cb.message.edit_text(t("hello"), reply_markup=main_menu())
    await cb.answer()

@dp.callback_query(F.data == "devices")
async def cb_devices(cb: CallbackQuery) -> None:
    if not is_admin(cb.from_user.id):
        return await cb.answer("⛔")
    nodes = await hs_nodes()
    online = sum(1 for n in nodes if n.get("online"))
    lines = [t("devices_title", online=online, total=len(nodes)), ""]
    lines += [node_line(n) for n in nodes]
    await cb.message.edit_text("\n".join(lines), reply_markup=back_menu())
    await cb.answer()

@dp.callback_query(F.data == "map")
async def cb_map(cb: CallbackQuery) -> None:
    if not is_admin(cb.from_user.id):
        return await cb.answer("⛔")
    nodes = await hs_nodes()
    lines = [t("map_title"), "", f"🌐 {html.escape(SERVER_URL)}", "│"]
    for i, n in enumerate(nodes):
        branch = "└─" if i == len(nodes) - 1 else "├─"
        mark = "🟢" if n.get("online") else "🔴"
        name = html.escape(n.get("givenName") or "?")
        tag = " ⭐ exit-node" if is_exit_node(n) else ""
        lines.append(f"{branch} {mark} <b>{name}</b> <code>{node_ip(n)}</code>{tag}")
    lines += ["", t("map_exit_hint")]
    await cb.message.edit_text("\n".join(lines), reply_markup=back_menu())
    await cb.answer()

@dp.callback_query(F.data == "newkey")
async def cb_newkey(cb: CallbackQuery) -> None:
    if not is_admin(cb.from_user.id):
        return await cb.answer("⛔")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t("key_once"), callback_data="key_once")],
        [InlineKeyboardButton(text=t("key_multi"), callback_data="key_multi")],
        [InlineKeyboardButton(text=t("btn_menu"), callback_data="menu")],
    ])
    await cb.message.edit_text(t("key_question"), reply_markup=kb)
    await cb.answer()

@dp.callback_query(F.data.in_({"key_once", "key_multi"}))
async def cb_make_key(cb: CallbackQuery) -> None:
    if not is_admin(cb.from_user.id):
        return await cb.answer("⛔")
    reusable = cb.data == "key_multi"
    key = await hs_create_key(reusable, 720 if reusable else 24)
    kind = t("key_kind_multi") if reusable else t("key_kind_once")
    add_event("key", t("ev_key_issued", kind=kind))
    await cb.message.edit_text(
        t("key_ready", kind=kind, key=key, server=SERVER_URL),
        reply_markup=back_menu(),
    )
    await cb.answer("OK")

@dp.callback_query(F.data == "invite")
async def cb_invite(cb: CallbackQuery) -> None:
    if not is_admin(cb.from_user.id):
        return await cb.answer("⛔")
    key = await hs_create_key(reusable=False, hours=24)
    add_event("key", t("ev_key_invite"))
    await cb.message.edit_text(
        t("invite_text", server=SERVER_URL, key=key),
        reply_markup=back_menu(), disable_web_page_preview=True,
    )
    await cb.answer("OK")

@dp.callback_query(F.data == "history")
async def cb_history(cb: CallbackQuery) -> None:
    if not is_admin(cb.from_user.id):
        return await cb.answer("⛔")
    rows = recent_events()
    if not rows:
        text = t("history_empty")
    else:
        lines = [t("history_title"), ""]
        for ts, node, event in rows:
            try:
                when = datetime.fromisoformat(ts).strftime("%d.%m %H:%M")
            except ValueError:
                when = ts
            lines.append(f"<code>{when}</code> {html.escape(node)} — {event}")
        text = "\n".join(lines)
    await cb.message.edit_text(text, reply_markup=back_menu())
    await cb.answer()

@dp.callback_query(F.data == "kick")
async def cb_kick(cb: CallbackQuery) -> None:
    if not is_admin(cb.from_user.id):
        return await cb.answer("⛔")
    nodes = await hs_nodes()
    rows = [
        [InlineKeyboardButton(
            text=f"{'🟢' if n.get('online') else '🔴'} {n.get('givenName')} ({node_ip(n)})",
            callback_data=f"kick_{n['id']}",
        )]
        for n in nodes
    ]
    rows.append([InlineKeyboardButton(text=t("btn_menu"), callback_data="menu")])
    await cb.message.edit_text(
        t("kick_question"),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await cb.answer()

@dp.callback_query(F.data.startswith("kick_"))
async def cb_kick_confirm(cb: CallbackQuery) -> None:
    if not is_admin(cb.from_user.id):
        return await cb.answer("⛔")
    node_id = cb.data.removeprefix("kick_")
    nodes = await hs_nodes()
    node = next((n for n in nodes if n["id"] == node_id), None)
    if node is None:
        return await cb.answer(t("kick_gone"), show_alert=True)
    name = html.escape(node.get("givenName") or "?")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t("kick_yes"), callback_data=f"kickok_{node_id}")],
        [InlineKeyboardButton(text=t("kick_no"), callback_data="kick")],
    ])
    await cb.message.edit_text(
        t("kick_confirm", name=name, ip=node_ip(node)), reply_markup=kb
    )
    await cb.answer()

@dp.callback_query(F.data.startswith("kickok_"))
async def cb_kick_do(cb: CallbackQuery) -> None:
    if not is_admin(cb.from_user.id):
        return await cb.answer("⛔")
    node_id = cb.data.removeprefix("kickok_")
    nodes = await hs_nodes()
    node = next((n for n in nodes if n["id"] == node_id), None)
    name = html.escape((node or {}).get("givenName") or f"id {node_id}")
    await hs_delete_node(node_id)
    add_event(name, t("ev_kicked"))
    await cb.message.edit_text(t("kicked", name=name), reply_markup=back_menu())
    await cb.answer("OK")

STATS_CMD = ("uptime -p; df -h / | awk 'NR==2{print $3\" / \"$2\" (\"$5\")\"}';"
             " free -m | awk 'NR==2{print $3\" / \"$2\" MB\"}'")

@dp.callback_query(F.data == "status")
async def cb_status(cb: CallbackQuery) -> None:
    if not is_admin(cb.from_user.id):
        return await cb.answer("⛔")
    await cb.answer(t("status_collecting"))
    health = t("hs_ok")
    try:
        await hs_request("GET", "/health")
    except Exception:
        health = t("hs_down")
    stats = (await run_cmd(["sh", "-c", STATS_CMD])).split("\n") + ["?"] * 3
    text = "\n".join([
        t("status_title"), "",
        t("status_hs", health=health),
        t("status_uptime", v=stats[0]),
        t("status_disk", v=stats[1]),
        t("status_mem", v=stats[2]),
    ])
    await cb.message.edit_text(text, reply_markup=back_menu())

@dp.callback_query(F.data == "pings")
async def cb_pings(cb: CallbackQuery) -> None:
    if not is_admin(cb.from_user.id):
        return await cb.answer("⛔")
    await cb.answer(t("pinging"))
    nodes = await hs_nodes()
    lines = [t("pings_title"), ""]
    me = await run_cmd(["tailscale", "ip", "-4"], timeout=5)
    for n in nodes:
        name = html.escape(n.get("givenName") or "?")
        ip = node_ip(n)
        if not n.get("online"):
            lines.append(t("ping_offline", name=name))
            continue
        if ip == me:
            lines.append(t("ping_self", name=name))
            continue
        out = await run_cmd(
            ["tailscale", "ping", "-c", "1", "--timeout", "3s", ip], timeout=10
        )
        ms = out.rsplit(" in ", 1)[-1].split("\n")[0] if "pong" in out else ""
        if "via DERP" in out:
            lines.append(t("ping_relay", name=name, ms=ms))
        elif "pong" in out:
            lines.append(t("ping_direct", name=name, ms=ms))
        else:
            lines.append(t("ping_dead", name=name))
    lines += ["", t("pings_hint")]
    await cb.message.edit_text("\n".join(lines), reply_markup=back_menu())

# ----------------------------------------------------------- file bridge ----

async def show_folder(cb: CallbackQuery, path: str) -> None:
    try:
        folders, files = await dav_list_dir(path)
    except Exception as e:
        return await cb.message.edit_text(
            t("dav_down", err=html.escape(str(e))), reply_markup=back_menu()
        )
    rows = []
    for f in folders[:15]:
        rows.append([InlineKeyboardButton(
            text=f"📂 {f['name'][:40]}",
            callback_data=f"nav_{cache_path(f['path'])}",
        )])
    for f in files[:15]:
        rows.append([InlineKeyboardButton(
            text=f"📄 {f['name'][:38]} ({fmt_size(f['size'])})",
            callback_data=f"file_{cache_path(f['path'])}",
        )])
    nav = []
    if path:
        parent = path.rsplit("/", 1)[0] if "/" in path else ""
        nav.append(InlineKeyboardButton(
            text=t("btn_up"), callback_data=f"nav_{cache_path(parent)}"
        ))
    nav.append(InlineKeyboardButton(text=t("btn_menu"), callback_data="menu"))
    rows.append(nav)
    total = sum(f["size"] for f in files)
    extra = t("files_truncated") if (len(folders) > 15 or len(files) > 15) else ""
    await cb.message.edit_text(
        t("files_title", path=html.escape(path) or t("files_root"),
          nf=len(folders), n=len(files), size=fmt_size(total), extra=extra),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )

@dp.callback_query(F.data == "files")
async def cb_files(cb: CallbackQuery) -> None:
    if not is_admin(cb.from_user.id):
        return await cb.answer("⛔")
    if not FILES_ENABLED:
        return await cb.answer(t("files_disabled"), show_alert=True)
    await cb.answer("…")
    await show_folder(cb, "")

@dp.callback_query(F.data.startswith("nav_"))
async def cb_nav(cb: CallbackQuery) -> None:
    if not is_admin(cb.from_user.id):
        return await cb.answer("⛔")
    path = FILE_CACHE.get(cb.data.removeprefix("nav_"))
    if path is None:
        return await cb.answer(t("file_stale"), show_alert=True)
    await cb.answer()
    await show_folder(cb, path)

@dp.callback_query(F.data.startswith("file_"))
async def cb_file_get(cb: CallbackQuery) -> None:
    if not is_admin(cb.from_user.id):
        return await cb.answer("⛔")
    path = FILE_CACHE.get(cb.data.removeprefix("file_"))
    if not path:
        return await cb.answer(t("file_stale"), show_alert=True)
    await cb.answer("…")
    folder = path.rsplit("/", 1)[0] if "/" in path else ""
    _, files = await dav_list_dir(folder)
    size = next((f["size"] for f in files if f["path"] == path), 0)
    await deliver_file(cb.message, path, size)

async def deliver_file(target: Message, path: str, size: int) -> None:
    name = path.rsplit("/", 1)[-1]
    if size > 49 * 1024 * 1024:
        return await target.reply(t(
            "file_too_big_out",
            name=html.escape(path), size=fmt_size(size), url=WEBDAV_URL,
        ))
    note = await target.reply(t("file_fetching"))
    try:
        data = await dav_download(path)
        await target.reply_document(
            BufferedInputFile(data, filename=name),
            caption=f"📁 {html.escape(path)}" if "/" in path else None,
        )
        await note.delete()
    except Exception as e:
        log.warning("deliver_file: %s", e)
        await note.edit_text(t("file_fail", err=html.escape(str(e))))

@dp.message(F.document | F.photo | F.video | F.audio | F.voice)
async def save_file(message: Message) -> None:
    if not is_admin(message.from_user.id):
        return await message.answer(t("private"))
    if not FILES_ENABLED:
        return await message.reply(t("files_disabled"))
    now = datetime.now(TZ)
    if message.document:
        file_id, size = message.document.file_id, message.document.file_size or 0
        name = message.document.file_name or f"doc_{now:%Y-%m-%d_%H%M%S}"
    elif message.photo:
        file_id, size = message.photo[-1].file_id, message.photo[-1].file_size or 0
        name = f"photo_{now:%Y-%m-%d_%H%M%S}.jpg"
    elif message.video:
        file_id, size = message.video.file_id, message.video.file_size or 0
        name = message.video.file_name or f"video_{now:%Y-%m-%d_%H%M%S}.mp4"
    elif message.audio:
        file_id, size = message.audio.file_id, message.audio.file_size or 0
        name = message.audio.file_name or f"audio_{now:%Y-%m-%d_%H%M%S}.mp3"
    else:
        file_id, size = message.voice.file_id, message.voice.file_size or 0
        name = f"voice_{now:%Y-%m-%d_%H%M%S}.ogg"

    if size > 20 * 1024 * 1024:
        return await message.reply(t("file_too_big_in"))
    note = await message.reply(t("file_saving"))
    try:
        buf = await bot.download(file_id)
        await dav_upload(name, buf.read())
        add_event("file", t("ev_file", name=name))
        await note.edit_text(t(
            "file_saved",
            folder=WEBDAV_FOLDER, name=html.escape(name),
            size=fmt_size(size), hint=html.escape(name.split(".")[0][:20]),
        ))
    except Exception as e:
        log.warning("save_file: %s", e)
        await note.edit_text(t("file_save_fail", err=html.escape(str(e))))

@dp.message(F.text)
async def any_message(message: Message) -> None:
    if not is_admin(message.from_user.id):
        return await message.answer(t("private"))
    text = (message.text or "").strip().lower()
    if FILES_ENABLED:
        for w in t("file_get_words").split("|"):
            if w and text.startswith(w):
                return await search_and_send(message, text.removeprefix(w).strip())
    await cmd_start(message)

async def search_and_send(message: Message, query: str) -> None:
    try:
        hits = await dav_search(query)
    except Exception as e:
        return await message.reply(t("dav_down", err=html.escape(str(e))))
    if not hits:
        return await message.reply(t("file_not_found", q=html.escape(query)))
    if len(hits) == 1:
        return await deliver_file(message, hits[0]["path"], hits[0]["size"])
    rows = [
        [InlineKeyboardButton(
            text=f"📄 …{f['path'][-36:]} ({fmt_size(f['size'])})"
            if len(f["path"]) > 36 else
            f"📄 {f['path']} ({fmt_size(f['size'])})",
            callback_data=f"file_{cache_path(f['path'])}",
        )]
        for f in hits[:10]
    ]
    await message.reply(
        t("file_pick", n=len(hits)),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )

# ------------------------------------------------------- background jobs ----

async def notify_admins(text: str) -> None:
    for uid in ADMIN_IDS:
        try:
            await bot.send_message(uid, text)
        except Exception as e:
            log.warning("notify %s: %s", uid, e)

async def monitor_loop() -> None:
    known: dict[str, dict] = {}
    first_run = True
    while True:
        try:
            nodes = await hs_nodes()
            current = {n["id"]: n for n in nodes}
            if not first_run:
                for nid, n in current.items():
                    name = n.get("givenName") or "?"
                    if nid not in known:
                        add_event(name, t("ev_node_new"))
                        await notify_admins(
                            t("notif_new_node",
                              name=html.escape(name), ip=node_ip(n))
                        )
                    elif n.get("online") != known[nid].get("online"):
                        add_event(name, t("ev_node_online") if n.get("online")
                                  else t("ev_node_offline"))
                for nid, n in known.items():
                    if nid not in current:
                        add_event(n.get("givenName") or "?", t("ev_kicked"))
            known = current
            first_run = False
        except Exception as e:
            log.warning("monitor_loop: %s", e)
        await asyncio.sleep(POLL_INTERVAL)

async def watchdog_loop() -> None:
    fails = 0
    last_restart = 0.0
    was_down = False
    while True:
        try:
            await hs_request("GET", "/health")
            if was_down:
                await notify_admins(t("wd_recovered"))
                add_event("headscale", t("ev_wd_recover"))
                was_down = False
            fails = 0
        except Exception:
            fails += 1
            log.warning("watchdog: health fail %d/%d", fails, WATCHDOG_FAILS)
            if fails >= WATCHDOG_FAILS:
                was_down = True
                now = asyncio.get_event_loop().time()
                if now - last_restart > RESTART_COOLDOWN:
                    last_restart = now
                    await run_cmd(HS_RESTART_CMD, timeout=60)
                    add_event("headscale", t("ev_wd_restart"))
                    await notify_admins(t("wd_restarted"))
                fails = 0
        await asyncio.sleep(WATCHDOG_INTERVAL)

# ----------------------------------------------------------------- main -----

async def main() -> None:
    db().close()
    asyncio.create_task(monitor_loop())
    if WATCHDOG_ENABLED:
        asyncio.create_task(watchdog_loop())
    await notify_admins(t("started"))
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
