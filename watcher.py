#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Spotify Watcher v5 — трей-утилита для Windows.

Следит за выбранными плейлистами Spotify, ведёт три текстовых файла
(«Новые песни.txt», «Старые песни.txt», «Скачанные песни.txt») и скачивает
новые песни через spotdown.org в папку:
    <download_dir>\\<плейлист>\\<Исполнитель - Название>.mp3

Логика проверки:
  1. Все песни выбранных плейлистов записываются в «Новые песни.txt».
  2. «Старые песни.txt» — список с предыдущей проверки (нужен для статистики
     «новых» песен). Если он пуст — это первый запуск.
  3. Скачивается каждая песня выбранных плейлистов, которой ещё нет в
     «Скачанные песни.txt» (на первом запуске — тоже: всё, чего нет на диске).
     После успешной загрузки песня дописывается в «Скачанные песни.txt».
  4. После проверки старые заменяются новыми.

Временные ошибки (сеть, HTTP 5xx, Cloudflare, лимит Spotdown) не «хоронят»
песню навсегда: она остаётся в очереди и пробуется в следующих проверках.
Навсегда помечаются только постоянные ошибки (трек слишком длинный, Spotdown
не знает такой трек) — их можно повторить из меню трея «Повторить неудачные».

Режимы запуска:
  python watcher.py --start              запустить утилиту (иконка в трее)
  python watcher.py --tray               трей-приложение (внутренний режим)
  python watcher.py --worker             одна проверка без окна (внутренний режим)
  python watcher.py --scan-once          одна проверка с выводом в консоль
  python watcher.py --choose             выбрать плейлисты в окне
  python watcher.py --install-autostart  включить автозапуск
  python watcher.py --uninstall          остановить и убрать из автозапуска
  python watcher.py --status             показать состояние
  python watcher.py --doctor             проверить окружение и доступность сервисов
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable, Optional

import requests

import app
from spotdown import (
    SpotdownClient,
    SpotdownError,
    SpotdownPermanentError,
    SpotdownRateLimited,
    SpotdownWindowClosed,
    any_download_window_visible,
    hide_any_download_window,
    is_valid_mp3_file,
    parse_retry_after,
    show_any_download_window,
)

# --------------------------------------------------------------------------
# Пути и константы
# --------------------------------------------------------------------------

BASE_DIR = app.BASE_DIR
SETTINGS_FILE = BASE_DIR / "settings.ini"
STATE_FILE = BASE_DIR / "watcher_state.json"

# Три пользовательских текстовых файла.
NEW_SONGS_FILE = BASE_DIR / "Новые песни.txt"
OLD_SONGS_FILE = BASE_DIR / "Старые песни.txt"
DOWNLOADED_SONGS_FILE = BASE_DIR / "Скачанные песни.txt"

# Служебные файлы.
LOG_FILE = BASE_DIR / "watcher.log"
CONSOLE_LOG_FILE = BASE_DIR / "watcher_console.log"  # сюда пишут print() из app.py/Playwright в pythonw
ACTIVITY_LOG_FILE = BASE_DIR / "logs.txt"       # понятный журнал: скачанные/удалённые песни
LOCK_FILE = BASE_DIR / "watcher.lock"            # PID трей-приложения
WORKER_LOCK_FILE = BASE_DIR / "worker.lock"      # PID текущей проверки
BROWSER_LOCK_FILE = BASE_DIR / "browser.lock"    # блокировка профиля .browser_profile
STATE_LOCK_FILE = BASE_DIR / "state.lock"        # межпроцессная блокировка watcher_state.json

AUTOSTART_NAME = "SpotifyWatcher"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"

DEFAULT_INTERVAL = 300  # 5 минут (у пользователя в settings.ini может быть 2700 = 45 минут)
MIN_INTERVAL = 30       # сек.
DOWNLOAD_PAUSE = 1.5    # пауза между песнями (сек.) в одном потоке
DONE_ICON_SECONDS = 120  # сколько секунд держать иконку «готово» (галочку) после загрузки
DEFAULT_DOWNLOAD_AT_ONCE = 2  # сколько песен скачивать одновременно (download_at_once)
MAX_DOWNLOAD_AT_ONCE = 4      # максимум одновременных загрузок

MAX_TRANSIENT_STREAK = 3      # столько временных ошибок подряд — и батч прерывается до следующего цикла
OFFLINE_RETRY_SECONDS = 90    # если интернета нет, повторяем чаще обычного интервала
RATE_LIMIT_DEFAULT_SECONDS = 900  # если Spotdown не написал, на сколько лимит, ждём 15 минут
TOKEN_TTL_SECONDS = 3000      # кэш токена/списка плейлистов Spotify (~50 минут, токен живёт ~час)
ACTIVITY_LOG_MAX_BYTES = 1_000_000

INTERNET_CHECK_URLS = (
    "https://open.spotify.com/",
    "https://spotdown.org/",
)

SETTINGS_HEADER = (
    "# Настройки Spotify Watcher.\n"
    "# allowed — номера плейлистов из списка, которые отслеживать и скачивать.\n"
    "#   Удобнее всего менять их через «Поменять песни.bat».\n"
    "#   Пример: allowed = 1, 2, 3   |   allowed = all — все плейлисты.\n"
    "# download_dir — куда скачивать музыку (внутри каждый плейлист — своя папка).\n"
    "# check_interval — как часто проверять новые песни, секунд (2700 = 45 минут).\n"
    "# download_at_once — сколько песен скачивать одновременно: 1, 2, 3 или 4.\n"
    "#   2–3 ускоряет загрузку; окна Chrome скрываются в трей и не мешают.\n"
)

ICON_COLORS = {
    "idle": (29, 185, 84),    # зелёный — работает, всё хорошо
    "busy": (245, 158, 11),   # оранжевый — идёт проверка
    "error": (220, 38, 38),   # красный — ошибка
    "paused": (107, 114, 128),  # серый — работа остановлена пользователем
    "waiting": (107, 114, 128),  # серый — жду выбора плейлистов / нет интернета / лимит
}


def default_download_dir() -> Path:
    home = os.environ.get("USERPROFILE") or str(Path.home())
    return Path(home) / "Music" / "Spotify"


def internet_available(timeout: float = 3.5) -> bool:
    """Быстрая проверка, есть ли интернет (до запуска Chrome и Spotdown).

    Стучимся в два адреса: если хотя бы один ответил (не 5xx), сеть есть.
    Любая сетевая ошибка/таймаут считаются отсутствием интернета.
    """
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) SpotifyWatcher/5"}
    for url in INTERNET_CHECK_URLS:
        try:
            response = requests.head(url, timeout=timeout, allow_redirects=True, headers=headers)
            if response.status_code < 500:
                return True
        except requests.RequestException:
            pass
        try:
            response = requests.get(url, timeout=timeout, stream=True, headers=headers)
            try:
                if response.status_code < 500:
                    return True
            finally:
                response.close()
        except requests.RequestException:
            continue
    return False


# --------------------------------------------------------------------------
# settings.ini
# --------------------------------------------------------------------------


def _settings_lines() -> list[str]:
    if not SETTINGS_FILE.exists():
        return []
    try:
        return SETTINGS_FILE.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return []


def ensure_settings_file() -> None:
    if SETTINGS_FILE.exists():
        return
    lines = SETTINGS_HEADER.rstrip("\n").splitlines()
    lines.extend(
        [
            "allowed =",
            f"download_dir = {default_download_dir()}",
            f"check_interval = {DEFAULT_INTERVAL}",
            f"download_at_once = {DEFAULT_DOWNLOAD_AT_ONCE}",
        ]
    )
    try:
        app.atomic_write_text(SETTINGS_FILE, "\n".join(lines) + "\n")
    except OSError:
        pass


def read_setting(key: str, default: str = "") -> str:
    """Читает значение ключа из settings.ini (терпимо к комментариям и кавычкам)."""
    pattern = re.compile(rf"^{re.escape(key)}\s*[:=]\s*(.*)$", re.IGNORECASE)
    value: Optional[str] = None
    for raw in _settings_lines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        match = pattern.match(line)
        if match:
            value = re.split(r"\s+[#;]", match.group(1), maxsplit=1)[0].strip()
    if value is None:
        return default
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1]
    return value


def write_setting(key: str, value: str) -> None:
    """Записывает key = value в settings.ini, сохраняя комментарии и остальные строки.

    Запись атомарная: планировщик в другом процессе никогда не увидит пустой
    или недописанный settings.ini.
    """
    ensure_settings_file()
    line = f"{key} = {value}".rstrip()
    lines = _settings_lines()
    pattern = re.compile(rf"^\s*{re.escape(key)}\s*[:=]", re.IGNORECASE)
    for index, raw in enumerate(lines):
        if pattern.match(raw):
            lines[index] = line
            break
    else:
        lines.append(line)
    app.atomic_write_text(SETTINGS_FILE, "\n".join(lines).rstrip("\n") + "\n")


@dataclass
class Config:
    allowed_raw: str
    download_dir: Path
    interval: int
    download_at_once: int = DEFAULT_DOWNLOAD_AT_ONCE


def load_config() -> Config:
    ensure_settings_file()
    allowed_raw = read_setting("allowed", "")
    raw_dir = read_setting("download_dir", "") or str(default_download_dir())
    download_dir = Path(os.path.expandvars(os.path.expanduser(raw_dir)))
    raw_interval = read_setting("check_interval", str(DEFAULT_INTERVAL))
    try:
        interval = int(float(raw_interval))
    except (TypeError, ValueError):
        interval = DEFAULT_INTERVAL
    interval = max(MIN_INTERVAL, interval)
    # Сколько песен качать одновременно. Понимает и старое имя download_in_one.
    raw_at_once = (
        read_setting("download_at_once", "")
        or read_setting("download_in_one", "")
        or str(DEFAULT_DOWNLOAD_AT_ONCE)
    )
    try:
        at_once = int(float(raw_at_once))
    except (TypeError, ValueError):
        at_once = DEFAULT_DOWNLOAD_AT_ONCE
    at_once = max(1, min(MAX_DOWNLOAD_AT_ONCE, at_once))
    return Config(allowed_raw=allowed_raw, download_dir=download_dir, interval=interval, download_at_once=at_once)


# --------------------------------------------------------------------------
# Служебный JSON состояния (выбранные плейлисты, папки, очередь, итог проверки)
# --------------------------------------------------------------------------


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    app.atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def read_state() -> dict:
    state = read_json(STATE_FILE, {})
    return state if isinstance(state, dict) else {}


_state_thread_lock = threading.RLock()


@contextlib.contextmanager
def _state_lock():
    """Межпроцессная блокировка watcher_state.json (трей, воркер, окно выбора)."""
    with _state_thread_lock:
        handle = None
        locked = False
        try:
            handle = open(STATE_LOCK_FILE, "a+b")
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                deadline = time.monotonic() + 15.0
                while True:
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.02)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                locked = True
        except OSError:
            # Не удалось открыть/заблокировать lock-файл — не роняем проверку,
            # просто работаем без межпроцессной блокировки.
            locked = False
        try:
            yield
        finally:
            if handle is not None:
                if locked:
                    try:
                        handle.seek(0)
                        if os.name == "nt":
                            import msvcrt

                            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl

                            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
                try:
                    handle.close()
                except OSError:
                    pass


def update_state(mutate: Callable[[dict], None]) -> dict:
    """Перечитывает watcher_state.json, применяет mutate и атомарно сохраняет.

    Всё чтение-изменение-запись идёт под межпроцессной блокировкой, поэтому
    трей, воркер и окно выбора плейлистов не затирают изменения друг друга.
    """
    with _state_lock():
        state = read_state()
        mutate(state)
        write_json(STATE_FILE, state)
    return state


# --------------------------------------------------------------------------
# Логирование
# --------------------------------------------------------------------------


def rotate_log_file(path: Path, max_bytes: int, keep_bytes: int = 250_000) -> None:
    """Аккуратно «прокручивает» лог: старый хвост — в .1, сам файл обнуляется.

    Не переименовывает файл (на Windows это мешает другим процессам, у которых
    лог открыт на дозапись), а копирует хвост в резервную копию и обрезает
    исходный файл. Открытые в режиме «a» обработчики продолжают писать с начала.
    """
    try:
        path = Path(path)
        if not path.is_file():
            return
        size = path.stat().st_size
        if size <= max_bytes:
            return
        with open(path, "rb") as fh:
            fh.seek(max(0, size - keep_bytes))
            tail = fh.read()
        first_newline = tail.find(b"\n")
        if first_newline != -1:
            tail = tail[first_newline + 1 :]
        backup = path.with_name(path.name + ".1")
        try:
            backup.write_bytes(tail)
        except OSError:
            pass
        with open(path, "r+b") as fh:
            fh.truncate(0)
    except OSError:
        pass


def get_logger(console: bool = True) -> logging.Logger:
    logger = logging.getLogger("spotify_watcher")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass
    rotate_log_file(LOG_FILE, ACTIVITY_LOG_MAX_BYTES * 2)
    try:
        file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
        file_handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%Y-%m-%d %H:%M:%S"))
        logger.addHandler(file_handler)
    except OSError:
        pass
    if console and sys.stdout is not None:
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(stream_handler)
    elif not logger.handlers:
        logger.addHandler(logging.NullHandler())
    return logger


_activity_lock = threading.Lock()


def log_activity(message: str) -> None:
    """Пишет понятную строку в logs.txt: что скачано, что удалено и когда."""
    line = f"{_now_text()}  {message}\n"
    try:
        with _activity_lock:
            rotate_log_file(ACTIVITY_LOG_FILE, ACTIVITY_LOG_MAX_BYTES, keep_bytes=120_000)
            with open(ACTIVITY_LOG_FILE, "a", encoding="utf-8") as fh:
                fh.write(line)
    except OSError:
        pass


def _downloaded_titles(path: Optional[Path] = None) -> dict[tuple[str, str], str]:
    """(папка, ссылка) -> исполнитель — название из «Скачанные песни.txt»."""
    path = path or DOWNLOADED_SONGS_FILE
    titles: dict[tuple[str, str], str] = {}
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return titles
    for raw in text.splitlines():
        entry = _parse_downloaded_line(raw)
        if entry is None:
            continue
        key = (entry["folder"], entry["url"])
        titles[key] = entry["title"] or key[1]
    return titles


def _mark_missing_logged(keys: dict[str, str]) -> None:
    def mutate(current: dict) -> None:
        missing = current.get("missing_logged")
        if not isinstance(missing, dict):
            missing = {}
            current["missing_logged"] = missing
        missing.update(keys)

    try:
        update_state(mutate)
    except OSError:
        pass


def _clear_missing_logged(pkey: str) -> None:
    def mutate(current: dict) -> None:
        missing = current.get("missing_logged")
        if isinstance(missing, dict):
            missing.pop(pkey, None)

    try:
        update_state(mutate)
    except OSError:
        pass


# --------------------------------------------------------------------------
# Вспомогательные функции для плейлистов и треков
# --------------------------------------------------------------------------


def playlist_key(playlist) -> str:
    return f"{playlist.kind}:{playlist.playlist_id or playlist.url}"


def track_title(track) -> str:
    return f"{track.artists} — {track.name}" if track.artists else track.name


# Добавки, которые сайт-загрузчик может приписывать к названию файла/трека.
_SITE_SUFFIX_RE = re.compile(
    r"(?:\s*[-–—|•·]\s*|\s+)"
    r"(?:[\(\[\{]\s*)?"
    r"(?:spotdown(?:\.org)?|spoddown(?:\.(?:org|com))?|spotify\s*watcher)"
    r"(?:\s*[\)\]\}])?"
    r"\s*$",
    re.IGNORECASE,
)
_SITE_BRACKET_SUFFIX_RE = re.compile(
    r"\s*[\(\[\{]\s*(?:spotdown(?:\.org)?|spoddown(?:\.(?:org|com))?|spotify\s*watcher)\s*[\)\]\}]\s*$",
    re.IGNORECASE,
)


def clean_track_title(text: str) -> str:
    """Убирает добавки вроде «spotdown», «spotdown.org», «spoddown» в конце названия."""
    value = str(text or "")
    previous = None
    while value != previous:
        previous = value
        value = _SITE_BRACKET_SUFFIX_RE.sub("", value)
        value = _SITE_SUFFIX_RE.sub("", value)
    # Если от названия ничего не осталось (трек назывался только «Spotdown») —
    # возвращаем исходный текст, чтобы не получить пустое имя.
    return value.strip() or str(text or "").strip()


def file_title(track) -> str:
    title = f"{track.artists} - {track.name}" if track.artists else track.name
    return clean_track_title(title)


_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def safe_name(text: str, max_len: int = 100, fallback: str = "Без названия") -> str:
    """Убирает символы, запрещённые в именах файлов/папок Windows."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = fallback
    cleaned = cleaned[:max_len].rstrip(" .")
    if not cleaned:
        return fallback
    # Зарезервированные имена Windows (CON, PRN, AUX, NUL, COM1…, LPT1…) —
    # с расширением или без — нельзя использовать как имя файла/папки.
    if cleaned.split(".", 1)[0].strip().upper() in _WINDOWS_RESERVED:
        cleaned = "_" + cleaned
    return cleaned[:max_len] or fallback


def folders_for(playlists, known_folders: Optional[dict] = None) -> dict[str, str]:
    """Возвращает {ключ плейлиста: уникальное имя папки}.

    Если плейлист уже получал папку раньше (она записана в watcher_state.json),
    имя папки сохраняется прежним — так скачанные файлы не расползаются по
    разным папкам при смене выбора или переименовании плейлиста.
    """
    known = known_folders if isinstance(known_folders, dict) else {}
    result: dict[str, str] = {}
    used: set[str] = set()
    for playlist in playlists:
        key = playlist_key(playlist)
        previous = known.get(key)
        base = safe_name(previous if isinstance(previous, str) and previous else playlist.name, 80, "Плейлист")
        name = base
        counter = 2
        while name.lower() in used:
            name = f"{base} ({counter})"
            counter += 1
        used.add(name.lower())
        result[key] = name
    return result


def resolve_selection(playlists, allowed_raw: str):
    """По значению allowed возвращает (выбранные, номера, неизвестные, флаг all)."""
    numbers, bad, all_flag = app.parse_allowed(allowed_raw, len(playlists))
    if all_flag:
        chosen = list(playlists)
    else:
        wanted = set(numbers)
        chosen = [playlist for playlist in playlists if playlist.number in wanted]
    return chosen, numbers, bad, all_flag


def prepare_selection(playlists, config: Config, state: dict, logger) -> tuple[list, str]:
    """Выбирает плейлисты для наблюдения с учётом сохранённых ключей.

    Номера в settings.ini могут сдвинуться, если в Spotify появился новый
    плейлист. Поэтому выбранные плейлисты запоминаются по их ID, и пока
    строка allowed не изменилась, наблюдаем именно за ними.
    """
    raw = (config.allowed_raw or "").strip()
    if not raw:
        return [], "плейлисты не выбраны (allowed в settings.ini пуст)"

    normalized = raw.lower().replace("ё", "е")
    all_flag = normalized in ("all", "все")
    if all_flag:
        chosen = list(playlists)
        state.update(
            allowed_signature=raw,
            all=True,
            selected={playlist_key(p): p.name for p in chosen},
        )
        return chosen, ""

    same_signature = state.get("allowed_signature") == raw and not state.get("all")
    if same_signature and state.get("selected"):
        keys = set(state["selected"].keys())
        chosen = [p for p in playlists if playlist_key(p) in keys]
        missing = keys - {playlist_key(p) for p in playlists}
        if missing:
            logger.warning(
                "  Часть выбранных плейлистов не найдена в списке Spotify: %s",
                ", ".join(sorted(missing)),
            )
        if not chosen:
            return [], "выбранные плейлисты не найдены в Spotify — запустите «Поменять песни.bat»"
        return chosen, ""

    chosen, _numbers, bad, _flag = resolve_selection(playlists, raw)
    if bad:
        logger.warning(
            "  В settings.ini пропущены неизвестные номера: %s (всего плейлистов: %s)",
            ", ".join(bad),
            len(playlists),
        )
    if not chosen:
        return [], "в settings.ini не осталось корректных номеров плейлистов"
    state.update(
        allowed_signature=raw,
        all=False,
        selected={playlist_key(p): p.name for p in chosen},
    )
    return chosen, ""


# --------------------------------------------------------------------------
# Три текстовых файла: «Новые песни», «Старые песни», «Скачанные песни»
# --------------------------------------------------------------------------

SECTION_RE = re.compile(r"^\[(.+)\](?:\s*\(\d+\))?\s*$")


def _atomic_write_text(path: Path, text: str) -> None:
    app.atomic_write_text(path, text)


def parse_songs_file(path: Path) -> dict[str, dict[str, str]]:
    """Читает файл песен. Возвращает {папка плейлиста: {ссылка: подпись}}.

    Формат:
        [Название плейлиста] (3)
        Исполнитель — Название | https://open.spotify.com/track/...
    """
    sections: dict[str, dict[str, str]] = {}
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return sections
    current: Optional[str] = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        # Строка песни: «Исполнитель — Название | https://...». Проверяем её раньше
        # комментариев: название может начинаться с «#» (например, «#SSdaRealest»).
        if current is not None and " | " in line:
            title, url = line.rsplit(" | ", 1)
            url = url.strip()
            if url.startswith("http"):
                sections[current][url] = title.strip()
                continue
        if line.startswith("#"):
            continue
        match = SECTION_RE.match(line)
        if match:
            current = match.group(1).strip()
            sections.setdefault(current, {})
            continue
    return sections


def write_songs_file(path: Path, sections: dict[str, dict[str, str]], header_lines: list[str]) -> None:
    total = sum(len(tracks) for tracks in sections.values())
    lines = [f"# {line}" for line in header_lines]
    lines.append(f"# Плейлистов: {len(sections)}, песен: {total}")
    lines.append("")
    for folder, tracks in sections.items():
        lines.append(f"[{folder}] ({len(tracks)})")
        for url, title in tracks.items():
            lines.append(f"{title} | {url}")
        lines.append("")
    _atomic_write_text(path, "\n".join(lines).rstrip("\n") + "\n")


def _parse_downloaded_line(line: str) -> Optional[dict]:
    """Разбирает строку «Скачанные песни.txt»: дата | плейлист | название | ссылка | файл.

    Название песни может само содержать « | » (например, «Song | Remix»),
    поэтому два последних поля (ссылку и файл) отделяем справа (rsplit), а не
    фиксированными индексами. Папка плейлиста « | » содержать не может (имя
    папки очищается safe_name), поэтому остаток после второго « | » — это
    название целиком.
    """
    line = (line or "").strip()
    if not line or line.startswith("#"):
        return None
    tail = line.rsplit(" | ", 2)
    if len(tail) != 3:
        return None
    prefix, url, file_path = tail[0], tail[1].strip(), tail[2].strip()
    if not url.startswith(("http://", "https://")) or " " in url:
        return None
    head = prefix.split(" | ", 2)
    if len(head) != 3:
        return None
    at, folder, title = head[0].strip(), head[1].strip(), head[2].strip()
    if not folder:
        return None
    return {"at": at, "folder": folder, "title": title, "url": url, "file": file_path}


def _downloaded_line_key(line: str) -> Optional[tuple[str, str]]:
    """(папка, ссылка) из строки «Скачанные песни.txt» или None."""
    entry = _parse_downloaded_line(line)
    if entry is None:
        return None
    return entry["folder"], entry["url"]


def read_downloaded_entries(path: Optional[Path] = None) -> dict[tuple[str, str], str]:
    """(папка плейлиста, ссылка) -> путь к файлу из «Скачанные песни.txt».

    Если для одной песни в файле несколько строк (например, файл перекачали
    в другое место), берётся последняя. Путь может быть как абсолютным (старые
    записи), так и относительным от download_dir (новые записи).
    """
    path = path or DOWNLOADED_SONGS_FILE
    entries: dict[tuple[str, str], str] = {}
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return entries
    for raw in text.splitlines():
        entry = _parse_downloaded_line(raw)
        if entry is None:
            continue
        entries[(entry["folder"], entry["url"])] = entry["file"]
    return entries


_mp3_check_cache: dict[tuple[str, int, int], bool] = {}
_mp3_cache_lock = threading.Lock()


def resolve_downloaded_path(file_path: str, download_dir: Optional[Path] = None) -> Optional[Path]:
    """Путь к скачанному файлу: абсолютный — как есть, относительный — от download_dir."""
    if not file_path:
        return None
    path = Path(file_path)
    if not path.is_absolute():
        if download_dir is None:
            return None
        path = Path(download_dir) / path
    return path


def downloaded_file_ok(file_path: str, download_dir: Optional[Path] = None) -> bool:
    """Файл из «Скачанные песни.txt» реально лежит на диске и является целым MP3.

    Проверяются минимальный размер и сигнатура MP3 (ID3 / frame sync), а не
    просто «размер > 0». Результат кэшируется по (путь, размер, mtime), чтобы
    не читать все файлы заново на каждой проверке.
    """
    path = resolve_downloaded_path(file_path, download_dir)
    if path is None:
        return False
    try:
        st = path.stat()
    except OSError:
        return False
    if not path.is_file():
        return False
    cache_key = (str(path).lower(), st.st_size, st.st_mtime_ns)
    with _mp3_cache_lock:
        cached = _mp3_check_cache.get(cache_key)
    if cached is not None:
        return cached
    valid = is_valid_mp3_file(path)
    with _mp3_cache_lock:
        if len(_mp3_check_cache) > 5000:
            _mp3_check_cache.clear()
        _mp3_check_cache[cache_key] = valid
    return valid


def read_downloaded_keys(path: Optional[Path] = None) -> set[tuple[str, str]]:
    """Множество (папка плейлиста, ссылка) уже скачанных песен."""
    return set(read_downloaded_entries(path))


DOWNLOADED_HEADER = (
    "# Скачанные песни — что уже скачано\n"
    "# Формат строки: дата | плейлист | исполнитель — название | ссылка | файл\n"
    "\n"
)


def stored_download_path(output: Path, download_dir: Path) -> str:
    """Путь для записи в журнал: относительный от download_dir, если возможно.

    Относительные пути позволяют перенести папку с музыкой (или поменять
    download_dir) без перекачивания всей библиотеки. Старые абсолютные записи
    продолжают работать.
    """
    try:
        return str(Path(output).resolve().relative_to(Path(download_dir).resolve()))
    except (ValueError, OSError):
        return str(output)


def append_downloaded(
    folder: str,
    title: str,
    url: str,
    file_path: str,
    at: Optional[str] = None,
    keys: Optional[set[tuple[str, str]]] = None,
) -> bool:
    """Дописывает песню в «Скачанные песни.txt» (O(1) на песню). Возвращает True, если добавили."""
    key = (folder, url)
    if keys is None:
        keys = read_downloaded_keys()
    if key in keys:
        return False
    at = at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    clean_title = re.sub(r"\s+", " ", str(title or "")).strip()
    clean_folder = re.sub(r"\s+", " ", str(folder or "")).strip()
    line = f"{at} | {clean_folder} | {clean_title} | {url} | {file_path}"
    try:
        target = DOWNLOADED_SONGS_FILE
        need_header = True
        needs_newline = False
        if target.exists() and target.stat().st_size > 0:
            need_header = False
            with open(target, "rb") as fh:
                fh.seek(-1, os.SEEK_END)
                needs_newline = fh.read(1) not in (b"\n", b"\r")
        with open(target, "a", encoding="utf-8", newline="\n") as fh:
            if need_header:
                fh.write(DOWNLOADED_HEADER)
            elif needs_newline:
                fh.write("\n")
            fh.write(line + "\n")
    except OSError:
        return False
    keys.add(key)
    return True


# --------------------------------------------------------------------------
# Процессы, PID-файлы, блокировки
# --------------------------------------------------------------------------


def read_pid_file(path: Path) -> int:
    try:
        return int(path.read_text(encoding="utf-8").strip().splitlines()[0])
    except (OSError, ValueError, IndexError):
        return 0


def is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            ERROR_ACCESS_DENIED = 5
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                # Процесс существует, но открыт с другими правами (например,
                # запущен от администратора) — это не «процесс не запущен».
                return ctypes.get_last_error() == ERROR_ACCESS_DENIED
            try:
                code = ctypes.c_ulong()
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
                return bool(ok) and code.value == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def is_running() -> bool:
    """Запущено ли трей-приложение (по watcher.lock)."""
    return is_pid_running(read_pid_file(LOCK_FILE))


def acquire_pid_lock(path: Path, logger=None, what: str = "Watcher") -> bool:
    """Атомарно создаёт PID-файл (O_CREAT|O_EXCL), чтобы два экземпляра не стартовали разом."""
    for _ in range(4):
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            pid = read_pid_file(path)
            if not pid:
                # Файл только что создан другим процессом и ещё не дописан.
                time.sleep(0.15)
                pid = read_pid_file(path)
            if pid == os.getpid():
                return True
            if pid and is_pid_running(pid):
                if logger is not None:
                    logger.warning("%s уже запущен (PID %s). Второй экземпляр не нужен.", what, pid)
                return False
            try:
                path.unlink()
            except OSError:
                time.sleep(0.05)
            continue
        except OSError as exc:
            if logger is not None:
                logger.error("Не удалось создать файл блокировки %s: %s", path.name, exc)
            return False
        try:
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            pass
        finally:
            os.close(fd)
        return True
    if logger is not None:
        logger.warning("%s: не удалось захватить файл блокировки %s.", what, path.name)
    return False


def release_pid_lock(path: Path) -> None:
    if read_pid_file(path) == os.getpid():
        try:
            path.unlink()
        except OSError:
            pass


def kill_process_tree(pid: int) -> bool:
    """Завершает процесс и все его дочерние процессы (Chrome, Playwright и т. п.)."""
    if pid <= 0 or not is_pid_running(pid):
        return False
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            return False
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return False
    return True


def _python_for_background() -> Path:
    executable = Path(sys.executable)
    if os.name == "nt":
        pythonw = executable.with_name("pythonw.exe")
        if pythonw.exists():
            return pythonw
    return executable


def _redirect_streams_to_log() -> None:
    """В pythonw у stdout/stderr нет консоли — направляем их в watcher_console.log.

    Отдельный файл нужен, чтобы не держать открытым watcher.log во время его
    «прокрутки» (rotate_log_file) и не терять строки из print().
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    rotate_log_file(CONSOLE_LOG_FILE, ACTIVITY_LOG_MAX_BYTES)
    try:
        stream = open(CONSOLE_LOG_FILE, "a", encoding="utf-8", buffering=1)
    except OSError:
        return
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


class _BrowserLock:
    """Файловая блокировка профиля .browser_profile.

    Профиль одновременно используют проверка (--worker) и окно выбора
    плейлистов (--choose). Блокировка не даёт им открыть один и тот же
    профиль Chrome одновременно.
    """

    def __init__(self, wait: float = 0.0):
        self.wait = wait
        self.acquired = False

    def try_acquire(self) -> bool:
        for _ in range(3):
            try:
                fd = os.open(str(BROWSER_LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                pid = read_pid_file(BROWSER_LOCK_FILE)
                if not pid:
                    time.sleep(0.1)
                    pid = read_pid_file(BROWSER_LOCK_FILE)
                if pid and pid != os.getpid() and is_pid_running(pid):
                    return False
                try:
                    BROWSER_LOCK_FILE.unlink()
                except OSError:
                    return False
                continue
            except OSError:
                return False
            try:
                os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            finally:
                os.close(fd)
            self.acquired = True
            return True
        return False

    def acquire(self) -> bool:
        deadline = time.monotonic() + max(0.0, self.wait)
        while True:
            if self.try_acquire():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.25)

    def release(self) -> None:
        if self.acquired and read_pid_file(BROWSER_LOCK_FILE) == os.getpid():
            try:
                BROWSER_LOCK_FILE.unlink()
            except OSError:
                pass
        self.acquired = False

    def __enter__(self) -> "_BrowserLock":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


# --------------------------------------------------------------------------
# Очередь, состояние и скачивание
# --------------------------------------------------------------------------


def _save_pending(pending: dict) -> None:
    try:
        update_state(lambda state: state.__setitem__("pending", pending))
    except OSError:
        pass


def _save_failed(failed: dict) -> None:
    """Песни, которые скачать нельзя (например, слишком длинные)."""
    try:
        update_state(lambda state: state.__setitem__("failed", failed))
    except OSError:
        pass


def _save_last_result(summary: dict, checked_at: str) -> None:
    result = {
        "at": checked_at,
        "new": summary.get("new", 0),
        "to_download": summary.get("to_download", 0),
        "downloaded": summary.get("downloaded", 0),
        "failed": summary.get("failed", 0),
        "skipped": summary.get("skipped", 0),
        "pending": summary.get("pending", 0),
        "unavailable": summary.get("unavailable", 0),
        "playlists": summary.get("playlists", 0),
        "total": summary.get("total", 0),
        "error": summary.get("error", ""),
        "message": summary.get("message", ""),
        "baseline": bool(summary.get("baseline")),
        "rate_limited": bool(summary.get("rate_limited")),
        "rate_limited_until": int(summary.get("rate_limited_until") or 0),
        "window_closed": bool(summary.get("window_closed")),
        "offline": bool(summary.get("offline")),
        "waiting": bool(summary.get("waiting")),
        "needs_login": bool(summary.get("needs_login")),
        "duplicates": int(summary.get("duplicates") or 0),
    }

    def mutate(state: dict) -> None:
        state["last_result"] = result

    try:
        update_state(mutate)
    except OSError:
        pass


def _save_selection_state(state: dict, folders: dict, config: Config) -> None:
    """Сохраняет выбранные плейлисты и папки, не затирая чужие изменения."""
    signature = (config.allowed_raw or "").strip()

    def mutate(current: dict) -> None:
        # Если пользователь уже успел поменять выбор в другом окне — не затираем его.
        if current.get("allowed_signature") in (None, "", state.get("allowed_signature")):
            current["allowed_signature"] = state.get("allowed_signature", signature)
            current["all"] = bool(state.get("all"))
            current["selected"] = state.get("selected") or {}
        merged = dict(current.get("folders") or {})
        for key, folder in (folders or {}).items():
            merged[key] = folder
        current["folders"] = merged

    try:
        update_state(mutate)
    except OSError:
        pass


def _record_user_action(reason: str) -> None:
    """Загрузчику нужен пользователь (например, галочка «я не робот») — пишем в state.

    Трей видит этот флаг и показывает уведомление; окно загрузчика к этому
    моменту уже показано.
    """

    def mutate(state: dict) -> None:
        state["needs_user_action"] = {"reason": reason, "at": _now_text()}

    try:
        update_state(mutate)
    except OSError:
        pass


def _default_client_factory(logger, index: int = 0, on_user_action: Optional[Callable[[str], None]] = None) -> SpotdownClient:
    """Загрузчик Spotdown для потока index: у каждого потока свой профиль и окно.

    Окно запускается в режиме --app (отдельное окно с нашим заголовком и
    иконкой, без вкладок) и сразу скрывается в трей. Если Cloudflare просит
    подтверждение «я не робот», окно само покажется, а после проверки снова
    скроется.
    """
    profile_dir = None
    if index > 0:
        profile_dir = BASE_DIR / f".spotdown_profile_{index + 1}"
    title = "Spotify Watcher — загрузка"
    if index > 0:
        title += f" ({index + 1})"
    client = SpotdownClient(
        logger=logger,
        profile_dir=profile_dir,
        window_title=title,
        keep_hidden=True,
        app_mode=True,
        on_user_action=on_user_action,
    )
    client.start()
    return client


def _candidate(folder: str, track) -> dict:
    return {
        "folder": folder,
        "url": track.url,
        "title": track_title(track),
        "file_title": file_title(track),
        "name": track.name,
        "artists": track.artists,
    }


def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def filename_for_candidate(file_title_value: str) -> str:
    """Имя mp3-файла для песни: «Исполнитель - Название.mp3» без добавок сайта."""
    cleaned = clean_track_title(file_title_value or "")
    return f"{safe_name(cleaned, 120, 'track')}.mp3"


_PERMANENT_ERROR_MARKERS = (
    "слишком длинный",
    "too long",
    "no songs found",
    "not found for the specified",
    "song not found",
    "track not found",
    "не смог распознать",
    "нельзя скачать",
    "unsupported",
    "invalid url",
    "доступ запрещён",
)


def is_permanent_error(message: str) -> bool:
    """Похоже ли сообщение об ошибке на постоянную (трек нельзя получить через Spotdown)."""
    text = str(message or "").lower()
    return any(marker in text for marker in _PERMANENT_ERROR_MARKERS)


# --------------------------------------------------------------------------
# Кэш токена и списка плейлистов Spotify (чтобы не запускать Chrome каждую проверку)
# --------------------------------------------------------------------------


def serialize_playlists(playlists) -> list[dict]:
    result: list[dict] = []
    for playlist in playlists or []:
        try:
            result.append(
                {
                    "number": int(playlist.number),
                    "name": str(playlist.name),
                    "url": str(playlist.url),
                    "tracks_total": int(playlist.tracks_total or 0),
                    "kind": str(playlist.kind),
                    "playlist_id": str(playlist.playlist_id or ""),
                }
            )
        except Exception:  # noqa: BLE001
            continue
    return result


def deserialize_playlists(items) -> list:
    playlists = []
    if not isinstance(items, list):
        return playlists
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            playlists.append(
                app.Playlist(
                    number=int(item.get("number") or 0),
                    name=str(item.get("name") or "Без названия"),
                    url=str(item.get("url") or ""),
                    tracks_total=int(item.get("tracks_total") or 0),
                    kind=str(item.get("kind") or "playlist"),
                    playlist_id=str(item.get("playlist_id") or ""),
                )
            )
        except (TypeError, ValueError):
            continue
    return playlists


def save_spotify_cache(playlists, token: str) -> None:
    """Сохраняет токен и список плейлистов Spotify в watcher_state.json."""
    if not token:
        return

    def mutate(state: dict) -> None:
        state["spotify_cache"] = {
            "token": str(token),
            "saved_at": time.time(),
            "playlists": serialize_playlists(playlists),
        }

    try:
        update_state(mutate)
    except OSError:
        pass


def load_spotify_cache(max_age: float = TOKEN_TTL_SECONDS) -> Optional[tuple[list, str]]:
    """Возвращает (плейлисты, token) из кэша, если он ещё свежий, иначе None."""
    cache = read_state().get("spotify_cache")
    if not isinstance(cache, dict):
        return None
    token = str(cache.get("token") or "")
    if not token:
        return None
    try:
        saved_at = float(cache.get("saved_at") or 0)
    except (TypeError, ValueError):
        return None
    if saved_at <= 0 or time.time() - saved_at > max_age or time.time() < saved_at - 300:
        return None
    playlists = deserialize_playlists(cache.get("playlists"))
    if not playlists:
        return None
    return playlists, token


def _new_progress(total: int, started_at: str) -> dict:
    """Состояние текущей загрузки — его читает трей, чтобы показать прогресс."""
    return {
        "active": True,
        "total": total,
        "done": 0,
        "downloaded": 0,
        "skipped": 0,
        "failed": 0,
        "current": "",
        "folder": "",
        "last_downloaded": "",
        "started_at": started_at,
        "updated_at": started_at,
        "avg_seconds": 0.0,
        "eta_seconds": 0,
        "rate_limited": False,
        "workers": 1,
        "partials": [],
    }


def _save_progress(progress: dict) -> None:
    try:
        update_state(lambda state: state.__setitem__("progress", progress))
    except OSError:
        pass


def _deactivate_progress() -> None:
    """Помечает прогресс как неактивный (проверка закончилась или прервалась)."""

    def mutate(state: dict) -> None:
        progress = state.get("progress")
        if isinstance(progress, dict) and progress.get("active"):
            progress["active"] = False
            progress["current"] = ""
            progress["eta_seconds"] = 0
            progress["updated_at"] = _now_text()

    try:
        update_state(mutate)
    except OSError:
        pass


def _remove_partial_files(download_dir: Optional[Path] = None) -> None:
    """Удаляет только «свои» недокачанные .part после остановки или перезапуска.

    Раньше здесь был rglob("*.part") по всей папке музыки: это могло задеть
    чужие .part и подвисало на большой библиотеке. Теперь удаляются только
    файлы, которые текущая/прерванная проверка реально создавала: активные
    .part из progress.partials и .part для песен из очереди pending.
    """
    try:
        if download_dir is None:
            download_dir = load_config().download_dir
        base = Path(download_dir).resolve()
        state = read_state()
        targets: set[Path] = set()
        progress = state.get("progress")
        if isinstance(progress, dict):
            for raw in progress.get("partials") or []:
                try:
                    candidate = Path(str(raw)).resolve()
                except (OSError, ValueError):
                    continue
                if candidate.is_relative_to(base):
                    targets.add(candidate)
        pending = state.get("pending")
        if isinstance(pending, dict):
            for entry in pending.values():
                if not isinstance(entry, dict):
                    continue
                folder = str(entry.get("folder") or "").strip()
                if not folder:
                    continue
                file_title = str(entry.get("file_title") or entry.get("title") or "track")
                output = Path(download_dir) / folder / filename_for_candidate(file_title)
                try:
                    candidate = output.with_name(output.name + ".part").resolve()
                except (OSError, ValueError):
                    continue
                if candidate.is_relative_to(base):
                    targets.add(candidate)
        for path in targets:
            try:
                if path.is_file():
                    path.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _download_candidates(
    config: Config,
    candidates: list[dict],
    pending: dict,
    downloaded_entries: dict[tuple[str, str], str],
    logger,
    client_factory: Callable,
    save_pending: Callable[[dict], None],
    progress: Optional[dict] = None,
    save_progress: Optional[Callable[[dict], None]] = None,
    failed_state: Optional[dict] = None,
    save_failed: Optional[Callable[[dict], None]] = None,
    stats: Optional[dict] = None,
) -> tuple[dict, int, int, int, bool]:
    """Скачивает кандидатов в порядке очереди, по одной или по несколько сразу.

    Сколько песен качать одновременно, задаёт настройка download_at_once
    в settings.ini (1–4). Для каждой параллельной загрузки запускается свой
    загрузчик Spotdown, поэтому потоки не мешают друг другу.
    Песня считается скачанной только после того, как файл целиком сохранён
    и добавлен в «Скачанные песни.txt». Недокачанное не засчитывается:
    временный .part удаляется, песня остаётся в очереди и качается заново.
    Если файл с таким именем уже лежит в папке, но записи о нём в
    «Скачанные» нет — он заменяется новой загрузкой.

    Возвращает (pending, ok, failed, already, rate_limited).
    Если передан progress, после каждого шага обновляет его и сохраняет —
    так трей видит, какая песня качается и сколько осталось.
    Если передан stats, в него пишутся подробности: rate_limit_seconds,
    window_closed (окно Spotdown закрыли), abort_message.

    Временные ошибки (5xx, сеть, Cloudflare) НЕ снимают песню с очереди
    навсегда: она остаётся в pending и пробуется в следующем цикле. После
    MAX_TRANSIENT_STREAK временных ошибок подряд батч прерывается до
    следующего цикла (оставшиеся песни возвращаются в очередь без штрафа).
    Закрытое окно Spotdown прерывает батч сразу и тоже не тратит попытки.
    """
    stats = stats if isinstance(stats, dict) else {}
    now = _now_text()
    ok = failed = already = 0
    rate_limited = False
    rate_limit_seconds = 0
    window_closed = False
    abort_message = ""
    transient_streak = 0
    progress = progress if isinstance(progress, dict) else _new_progress(len(candidates), now)
    save_progress = save_progress or _save_progress
    failed_state = failed_state if isinstance(failed_state, dict) else {}
    save_failed = save_failed or _save_failed
    downloaded_ok = {
        key for key, fp in downloaded_entries.items() if downloaded_file_ok(fp, config.download_dir)
    }
    downloaded_keys = set(downloaded_ok)
    total = max(int(progress.get("total") or len(candidates)), 1)
    run_started = time.monotonic()
    try:
        workers = int(getattr(config, "download_at_once", 1) or 1)
    except (TypeError, ValueError):
        workers = 1
    workers = max(1, min(workers, MAX_DOWNLOAD_AT_ONCE, max(len(candidates), 1)))
    progress["workers"] = workers
    lock = threading.RLock()
    next_index = 0

    def drop_pending(pkey: str) -> None:
        with lock:
            if pending.pop(pkey, None) is not None:
                save_pending(pending)

    def unlink_partial(output: Path) -> None:
        for path in (output.with_name(output.name + ".part"),):
            try:
                if path.exists():
                    path.unlink()
            except OSError:
                pass

    def mark_transient(cand: dict, message: str) -> str:
        """Временная ошибка: файл не засчитан, песня остаётся в очереди.

        В failed_state такие песни НЕ переносятся: 5xx/сеть/Cloudflare — это
        не «нельзя скачать навсегда». Песня просто пропускается до следующего
        цикла. После MAX_TRANSIENT_STREAK ошибок подряд батч прерывается,
        чтобы не долбить упавший сервис десятками запросов.
        """
        nonlocal failed, transient_streak, abort_message
        folder = cand["folder"]
        url = cand["url"]
        pkey = f"{folder}|{url}"
        with lock:
            failed += 1
            transient_streak += 1
            entry = pending.setdefault(pkey, dict(cand))
            entry["attempts"] = int(entry.get("attempts") or 0) + 1
            entry["transient_failures"] = int(entry.get("transient_failures") or 0) + 1
            entry["last_error"] = message
            entry["added_at"] = entry.get("added_at") or now
            entry.pop("retry_after", None)
            cand["status"] = f"pending: {message}"
            cand["file"] = ""
            if transient_streak >= MAX_TRANSIENT_STREAK and not abort_message:
                abort_message = (
                    f"временные ошибки подряд ({transient_streak}: {message}) — "
                    "остальное повторю в следующем цикле"
                )
                logger.warning("  %s", abort_message)
            save_pending(pending)
        return "failed"

    def mark_window_closed(cand: dict, output: Optional[Path] = None) -> str:
        """Окно загрузчика закрыли: прерываем весь батч, попытки не тратим."""
        nonlocal abort_message, window_closed
        if output is not None:
            unlink_partial(output)
        folder = cand["folder"]
        url = cand["url"]
        pkey = f"{folder}|{url}"
        reason = "окно загрузчика Spotdown закрыто — проверка прервана, песни остались в очереди"
        with lock:
            window_closed = True
            abort_message = reason
            cand["status"] = "pending: окно загрузчика Spotdown закрыто"
            cand["file"] = ""
            entry = pending.setdefault(pkey, dict(cand))
            entry.setdefault("attempts", 0)
            entry["last_error"] = reason
            save_pending(pending)
        logger.warning("    Окно загрузчика Spotdown закрыто — прерываю проверку, песни остались в очереди.")
        return "abort"

    def download_step(cand: dict, client, output: Path) -> str:
        """Скачивает одну песню и записывает результат (вызывается под partial-флагом)."""
        nonlocal rate_limited, rate_limit_seconds, ok, failed, transient_streak, window_closed, abort_message
        folder = cand["folder"]
        url = cand["url"]
        pkey = f"{folder}|{url}"
        key = (folder, url)
        title = cand.get("title") or url

        # 4. Скачиваем (у каждого потока свой загрузчик Spotdown).
        logger.info("  Скачиваю [%s] %s", folder, title)
        try:
            produced = client.download_track(url, output, logger=logger)
            produced = Path(produced) if produced else output
        except SpotdownRateLimited as exc:
            unlink_partial(output)
            wait_seconds = int(getattr(exc, "retry_after", 0) or 0)
            if wait_seconds <= 0:
                wait_seconds = parse_retry_after(str(exc)) or RATE_LIMIT_DEFAULT_SECONDS
            wait_seconds = min(max(wait_seconds, 60), 7 * 24 * 3600)
            message = f"лимит Spotdown: {exc}"
            with lock:
                rate_limited = True
                rate_limit_seconds = max(rate_limit_seconds, wait_seconds)
                failed += 1
                logger.warning(
                    "  %s — остальные песни подождут следующего цикла (лимит снимется примерно через %s сек.).",
                    message,
                    wait_seconds,
                )
                cand["status"] = "pending: лимит Spotdown, попробую позже"
                cand["file"] = ""
                entry = pending.setdefault(pkey, dict(cand))
                entry.setdefault("attempts", 0)
                entry["last_error"] = message
                entry["retry_after"] = wait_seconds
                save_pending(pending)
            return "limited"
        except SpotdownWindowClosed:
            return mark_window_closed(cand, output)
        except SpotdownPermanentError as exc:
            unlink_partial(output)
            message = str(exc)
            with lock:
                failed += 1
                logger.error("    Нельзя скачать: %s", message)
                cand["status"] = f"error: {message}"
                cand["file"] = ""
                prev_entry = pending.pop(pkey, None)
                attempts = int((prev_entry or {}).get("attempts") or 0) + 1
                save_pending(pending)
                failed_state[pkey] = {
                    "folder": folder,
                    "url": url,
                    "title": title,
                    "error": message,
                    "at": now,
                    "kind": "permanent",
                    "attempts": attempts,
                }
                save_failed(failed_state)
            return "failed"
        except Exception as exc:  # noqa: BLE001
            unlink_partial(output)
            message = str(exc) or exc.__class__.__name__
            if "окно загрузчика spotdown закрыто" in message.lower():
                return mark_window_closed(cand)
            logger.error("    Ошибка: %s — файл не засчитан, перекачаю в следующий раз", message)
            return mark_transient(cand, message)

        # 5. Файл должен быть целиком на диске: download_track пишет во временный
        #    .part и заменяет им старый файл только после полной загрузки.
        if produced != output:
            try:
                os.replace(produced, output)
            except OSError as exc:
                unlink_partial(output)
                message = f"не удалось сохранить файл: {exc}"
                logger.error("    %s", message)
                return mark_transient(cand, message)
        try:
            size = output.stat().st_size
        except OSError:
            size = 0
        if size <= 0 or not is_valid_mp3_file(output):
            unlink_partial(output)
            message = "файл получился пустым или повреждённым"
            logger.error("    %s — перекачаю в следующий раз", message)
            return mark_transient(cand, message)

        # 6. Обязательно после успешной загрузки — запись в «Скачанные песни.txt».
        stored_path = stored_download_path(output, config.download_dir)
        with lock:
            appended = append_downloaded(folder, title, url, stored_path, at=now, keys=downloaded_keys)
            if not appended and key not in downloaded_keys:
                message = "не удалось записать в «Скачанные песни.txt»"
                logger.error("    Файл скачан, но %s — перекачаю в следующий раз", message)
                return mark_transient(cand, message)
            downloaded_ok.add(key)
            downloaded_entries[key] = stored_path
            cand["status"] = "ok"
            cand["file"] = str(output)
            ok += 1
            transient_streak = 0
            progress["last_downloaded"] = title
            pending.pop(pkey, None)
            save_pending(pending)
            _clear_missing_logged(pkey)
        log_activity(f"Скачана песня: [{folder}] {title} → {output}")
        logger.info("    Сохранено: %s (%.1f МБ)", output, size / 1024 / 1024)
        return "ok"

    def attempt(cand: dict, client) -> str:
        """Одна песня. Возвращает ok / already / failed / limited / abort / pending."""
        nonlocal already, transient_streak, abort_message
        folder = cand["folder"]
        url = cand["url"]
        pkey = f"{folder}|{url}"
        key = (folder, url)
        title = cand.get("title") or url
        file_title_value = cand.get("file_title") or title

        # 1. Песня уже записана в «Скачанные песни.txt», и файл на месте?
        with lock:
            if key in downloaded_ok:
                cand["status"] = "already"
                cand["file"] = downloaded_entries.get(key, "")
                already += 1
                transient_streak = 0
                pending.pop(pkey, None)
                save_pending(pending)
                return "already"

        # 2. Папка плейлиста.
        folder_path = config.download_dir / folder
        try:
            folder_path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            message = f"не удалось создать папку {folder_path}: {exc}"
            logger.error("    %s", message)
            return mark_transient(cand, message)

        output = folder_path / filename_for_candidate(file_title_value)
        if output.exists():
            logger.info(
                "  [%s] %s — файл уже есть в папке, но не записан в «Скачанные» — перекачиваю и заменю",
                folder,
                title,
            )

        # 3. Лимит Spotdown (429) или батч уже прерван — остальные треки ждут следующего цикла.
        with lock:
            if rate_limited or abort_message:
                reason = "лимит Spotdown, попробую в следующем цикле" if rate_limited else abort_message
                cand["status"] = f"pending: {reason}"
                cand["file"] = ""
                entry = pending.setdefault(pkey, dict(cand))
                entry.setdefault("attempts", 0)
                save_pending(pending)
                return "pending"

        if client is None:
            with lock:
                abort_message = "не удалось запустить загрузчик Spotdown"
            logger.error("  %s", abort_message)
            return "abort"

        # Помечаем .part как активный, чтобы «Остановить»/«Перезапустить» удалили
        # только наши недокачанные файлы, а не все .part в папке музыки.
        partial_key = str(output.with_name(output.name + ".part"))
        with lock:
            partials = progress.setdefault("partials", [])
            if partial_key not in partials:
                partials.append(partial_key)
            progress["updated_at"] = _now_text()
            save_progress(progress)
        try:
            return download_step(cand, client, output)
        finally:
            with lock:
                partials = progress.get("partials")
                if isinstance(partials, list) and partial_key in partials:
                    partials.remove(partial_key)
                progress["updated_at"] = _now_text()
                save_progress(progress)

    def finish_progress() -> None:
        with lock:
            done = int(progress.get("done") or 0)
            elapsed = max(time.monotonic() - run_started, 0.0)
            # При нескольких потоках за elapsed обработано done песен, то есть
            # на одну песню в среднем ушло elapsed * workers / done (а не elapsed / done).
            average = (elapsed * workers / done) if done else 0.0
            remaining = max(total - done, 0)
            progress["avg_seconds"] = round(average, 1)
            progress["eta_seconds"] = int(round(average * remaining)) if not rate_limited else 0
            progress["rate_limited"] = bool(rate_limited)
            progress["current"] = ""
            progress["updated_at"] = _now_text()
            save_progress(progress)

    def queue_remaining(remaining_items: list[dict], reason: str) -> None:
        with lock:
            for rest in remaining_items:
                rest_key = f"{rest['folder']}|{rest['url']}"
                rest["status"] = f"pending: {reason}"
                rest["file"] = ""
                entry = pending.setdefault(rest_key, dict(rest))
                entry.setdefault("attempts", 0)
                entry["last_error"] = reason
            save_pending(pending)

    def bump_progress(status: str) -> None:
        with lock:
            if status == "abort":
                return
            progress["done"] = int(progress.get("done") or 0) + 1
            if status == "ok":
                progress["downloaded"] = int(progress.get("downloaded") or 0) + 1
            elif status == "already":
                progress["skipped"] = int(progress.get("skipped") or 0) + 1
            elif status in ("failed", "limited"):
                progress["failed"] = int(progress.get("failed") or 0) + 1
            finish_progress()

    def next_candidate():
        nonlocal next_index
        with lock:
            if rate_limited or abort_message or next_index >= len(candidates):
                return None
            cand = candidates[next_index]
            next_index += 1
            return cand

    def has_more() -> bool:
        with lock:
            return not (rate_limited or abort_message) and next_index < len(candidates)

    def worker(index: int) -> None:
        nonlocal abort_message
        client = None
        try:
            while True:
                cand = next_candidate()
                if cand is None:
                    return
                title = cand.get("title") or cand.get("url") or ""
                with lock:
                    progress["current"] = title
                    progress["folder"] = cand.get("folder") or ""
                    progress["updated_at"] = _now_text()
                    save_progress(progress)
                if client is None:
                    try:
                        try:
                            client = client_factory(logger, index)
                        except TypeError:
                            client = client_factory(logger)
                    except Exception as exc:  # noqa: BLE001
                        message = f"не удалось запустить загрузчик Spotdown: {exc}"
                        logger.error("  %s", message)
                        with lock:
                            if not abort_message:
                                abort_message = message
                            queue_remaining([cand], abort_message)
                        finish_progress()
                        return
                status = attempt(cand, client)
                bump_progress(status)
                with lock:
                    if rate_limited or abort_message:
                        return
                if status == "abort":
                    return
                if has_more():
                    time.sleep(DOWNLOAD_PAUSE)
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass

    threads: list[threading.Thread] = []
    if workers == 1:
        worker(0)
    else:
        for index in range(workers):
            thread = threading.Thread(target=worker, args=(index,), name=f"spotdown-dl-{index + 1}", daemon=True)
            thread.start()
            threads.append(thread)
        for thread in threads:
            thread.join()

    with lock:
        remaining_items = candidates[next_index:]
        if rate_limited:
            if remaining_items:
                queue_remaining(remaining_items, "лимит Spotdown, попробую в следующем цикле")
        elif abort_message:
            if remaining_items:
                queue_remaining(remaining_items, abort_message)
        stats["rate_limit_seconds"] = rate_limit_seconds
        stats["window_closed"] = window_closed
        stats["abort_message"] = abort_message
        finish_progress()
    return pending, ok, failed, already, rate_limited

# --------------------------------------------------------------------------
# Одна проверка: три txt-файла, сравнение, скачивание
# --------------------------------------------------------------------------


def _clear_runtime_flags() -> None:
    """Убирает временные флаги «нужен вход»/«нужна проверка» из state."""

    def mutate(state: dict) -> None:
        state.pop("needs_login", None)
        state.pop("needs_user_action", None)

    try:
        update_state(mutate)
    except OSError:
        pass


def scan_once(
    config: Optional[Config] = None,
    logger: Optional[logging.Logger] = None,
    client_factory: Optional[Callable] = None,
) -> dict:
    """Проверяет выбранные плейлисты, обновляет txt-файлы и скачивает новое."""
    config = config or load_config()
    logger = logger or get_logger()
    if client_factory is None:

        def client_factory(lg, index=0):
            return _default_client_factory(lg, index, on_user_action=_record_user_action)

    checked_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    summary = {
        "new": 0,
        "to_download": 0,
        "downloaded": 0,
        "failed": 0,
        "skipped": 0,
        "pending": 0,
        "unavailable": 0,
        "playlists": 0,
        "total": 0,
        "error": "",
        "message": "",
        "warnings": [],
        "rate_limited": False,
        "rate_limited_until": 0,
        "baseline": False,
        "busy": False,
        "window_closed": False,
        "offline": False,
        "waiting": False,
        "needs_login": False,
        "duplicates": 0,
    }
    logger.info("Проверяю Spotify (allowed = %s, папка %s)...", config.allowed_raw or "—", config.download_dir)
    _deactivate_progress()

    def finish() -> dict:
        _deactivate_progress()
        _clear_runtime_flags()
        _save_last_result(summary, checked_at)
        return summary

    # 0. Пустой allowed — это не ошибка, а ожидание выбора плейлистов.
    if not (config.allowed_raw or "").strip():
        summary["waiting"] = True
        summary["message"] = "плейлисты не выбраны (allowed в settings.ini пуст)"
        logger.warning("  %s — запустите «Поменять песни.bat».", summary["message"])
        return finish()

    # 1. Действующий лимит Spotdown — не дёргаем сервис раньше времени.
    state = read_state()
    now_ts = time.time()
    rate_until = int(state.get("rate_limited_until") or 0)
    if rate_until > now_ts:
        summary["rate_limited"] = True
        summary["rate_limited_until"] = rate_until
        summary["pending"] = len(state.get("pending") or {}) if isinstance(state.get("pending"), dict) else 0
        until_text = datetime.fromtimestamp(rate_until).strftime("%H:%M")
        summary["message"] = f"Spotdown временно ограничил загрузки — повторю после {until_text}"
        logger.warning("  %s", summary["message"])
        return finish()

    # 2. Сначала проверяем интернет: без сети Chrome и Spotdown не запускаем.
    if not internet_available():
        summary["offline"] = True
        summary["pending"] = len(state.get("pending") or {}) if isinstance(state.get("pending"), dict) else 0
        summary["message"] = "нет подключения к интернету — проверю позже"
        logger.warning("  %s", summary["message"])
        return finish()

    class _SpotifyBusy(Exception):
        pass

    def request_playlists(force_browser: bool = False):
        """Возвращает (playlists, token, from_cache)."""
        if not force_browser:
            cached = load_spotify_cache()
            if cached is not None:
                return cached[0], cached[1], True
        lock = _BrowserLock()
        if not lock.try_acquire():
            raise _SpotifyBusy()

        def on_login_required() -> None:
            summary["needs_login"] = True

            def mutate(current: dict) -> None:
                current["needs_login"] = {"at": _now_text()}

            try:
                update_state(mutate)
            except OSError:
                pass

        try:
            loaded_playlists, loaded_token = app.load_playlists(on_login_required=on_login_required)
        finally:
            lock.release()
        save_spotify_cache(loaded_playlists, loaded_token)
        return loaded_playlists, loaded_token, False

    try:
        playlists, token, from_cache = request_playlists()
    except _SpotifyBusy:
        summary["busy"] = True
        summary["error"] = "Spotify сейчас занят (открыто окно выбора плейлистов)"
        logger.info("  %s — проверка повторится чуть позже.", summary["error"])
        return summary
    except app.UserCancelled as exc:
        summary["error"] = f"вход отменён: {exc}"
        logger.warning("  %s", summary["error"])
        return finish()
    except Exception as exc:  # noqa: BLE001
        summary["error"] = f"не удалось получить список плейлистов: {exc}"
        logger.error("  %s", summary["error"])
        return finish()

    if from_cache:
        logger.info("  Использую сохранённый токен Spotify (без запуска браузера).")

    if not playlists:
        summary["error"] = "плейлистов не найдено"
        logger.warning("  %s", summary["error"])
        return finish()

    state = read_state()
    chosen, selection_error = prepare_selection(playlists, config, state, logger)
    if selection_error or not chosen:
        _save_selection_state(state, {}, config)
        summary["error"] = selection_error or "плейлисты не выбраны"
        logger.warning("  %s", summary["error"])
        return finish()

    known_folders = state.get("folders") if isinstance(state.get("folders"), dict) else {}
    folders = folders_for(chosen, known_folders)
    _save_selection_state(state, folders, config)

    old_sections = parse_songs_file(OLD_SONGS_FILE)
    baseline = not old_sections  # «Старые песни» пусты/отсутствуют — самый первый запуск

    # Что уже скачано — смотрим в «Скачанные песни.txt» и проверяем, что файл на месте.
    downloaded_entries = read_downloaded_entries(DOWNLOADED_SONGS_FILE)
    downloaded_ok = {
        key for key, fp in downloaded_entries.items() if downloaded_file_ok(fp, config.download_dir)
    }
    # Если записанный файл пропал с диска (песню удалили вручную) — один раз пишем в logs.txt.
    state = read_state()
    missing_logged = state.get("missing_logged") if isinstance(state.get("missing_logged"), dict) else {}
    missing_now: dict[str, str] = {}
    if downloaded_entries:
        downloaded_titles = _downloaded_titles()
        for key, fp in downloaded_entries.items():
            if key in downloaded_ok:
                continue
            pkey = f"{key[0]}|{key[1]}"
            if pkey in missing_logged:
                continue
            title = downloaded_titles.get(key, key[1])
            log_activity(f"Удалена песня: [{key[0]}] {title} — файл пропал с диска ({fp or 'путь не указан'})")
            logger.info("  [%s] %s — файл пропал с диска, перекачаю", key[0], title)
            missing_now[pkey] = fp
    if missing_now:
        _mark_missing_logged(missing_now)

    # Постоянные и временные ошибки. Раньше ЛЮБАЯ ошибка после 5 попыток
    # навсегда попадала в failed; теперь временные (HTTP 500 и т. п.) из
    # старых записей возвращаются в очередь, а в failed остаются только
    # действительно постоянные (слишком длинный трек, «No songs found»).
    failed_state = state.get("failed") if isinstance(state.get("failed"), dict) else {}
    failed_state = {k: v for k, v in failed_state.items() if isinstance(v, dict)}
    failed_before = dict(failed_state)
    migrated_to_queue = 0
    for pkey, entry in list(failed_state.items()):
        error_text = str(entry.get("error") or "")
        if str(entry.get("kind") or "") != "permanent" and not is_permanent_error(error_text):
            failed_state.pop(pkey, None)
            migrated_to_queue += 1
    if migrated_to_queue:
        logger.info(
            "  Возвращаю в очередь %s трек(ов) с временными ошибками (раньше они ошибочно считались «нельзя скачать»).",
            migrated_to_queue,
        )
    for pkey, entry in failed_state.items():
        entry["kind"] = "permanent"

    # Имена файлов, уже занятые скачанными треками в каждой папке:
    # {папка: {имя_файла_в_нижнем_регистре: url}}.
    claimed_names: dict[str, dict[str, str]] = {}
    for key in downloaded_ok:
        folder_key, url_key = key
        fp = downloaded_entries.get(key, "")
        name = Path(fp.replace("\\", "/")).name.lower() if fp else ""
        if name:
            claimed_names.setdefault(folder_key, {})[name] = url_key

    def collect(token_value: str, allow_refresh: bool) -> dict:
        """Получает треки выбранных плейлистов и планирует, что качать.

        allow_refresh=True — при TokenExpired не помечаем плейлисты упавшими,
        а возвращаем refresh_needed, чтобы перезапросить токен через браузер.
        """
        client = app.SpotifyClient(token_value)
        new_sections_local: dict[str, dict[str, str]] = {}
        failed_keys_local: set[str] = set()
        fresh_local: list[dict] = []
        missing_local: list[dict] = []
        warnings_local: list[str] = []
        duplicates_local: dict[str, dict] = {}
        for playlist in chosen:
            key = playlist_key(playlist)
            folder = folders[key]
            try:
                tracks = app.fetch_tracks_for_playlist(client, playlist)
            except app.TokenExpired:
                if allow_refresh:
                    return {"refresh_needed": True}
                failed_keys_local.add(key)
                warnings_local.append(f"[{playlist.name}] токен доступа истёк")
                logger.error("  [%s] токен доступа истёк", playlist.name)
                continue
            except Exception as exc:  # noqa: BLE001
                failed_keys_local.add(key)
                warnings_local.append(f"[{playlist.name}] не удалось получить треки: {exc}")
                logger.error("  [%s] не удалось получить треки: %s", playlist.name, exc)
                continue

            track_map: dict[str, str] = {}
            old_tracks = old_sections.get(folder, {})
            folder_claims = claimed_names.setdefault(folder, {})
            fresh_count = 0
            missing_count = 0
            for track in tracks:
                if not track.url or track.url in track_map:
                    continue
                track_map[track.url] = track_title(track)
                if not baseline and track.url not in old_tracks:
                    fresh_local.append(_candidate(folder, track))
                    fresh_count += 1
                # Скачанным считается только то, что есть в «Скачанные песни.txt»
                # (и файл на месте). Всё остальное — к скачиванию, даже если
                # в папке уже лежит файл с таким именем: он будет заменён.
                if (folder, track.url) in downloaded_ok:
                    continue
                pkey = f"{folder}|{track.url}"
                if pkey in failed_state:
                    continue
                cand = _candidate(folder, track)
                # Дубликат имени внутри одной папки/плейлиста: если такой файл
                # уже занят другим треком (или его занял предыдущий трек из
                # этого же списка) — второй раз не скачиваем.
                fname = filename_for_candidate(cand["file_title"]).lower()
                existing_url = folder_claims.get(fname)
                if existing_url and existing_url != track.url:
                    duplicates_local[pkey] = {
                        "folder": folder,
                        "url": track.url,
                        "title": cand["title"],
                        "file": fname,
                        "same_as": existing_url,
                    }
                    continue
                folder_claims.setdefault(fname, track.url)
                missing_local.append(cand)
                missing_count += 1
            new_sections_local[folder] = track_map
            if fresh_count:
                logger.info("  [%s] новых треков: %s", playlist.name, fresh_count)
            if missing_count:
                logger.info(
                    "  [%s] к скачиванию (ещё нет в «Скачанные песни.txt»): %s", playlist.name, missing_count
                )
        return {
            "refresh_needed": False,
            "new_sections": new_sections_local,
            "failed_keys": failed_keys_local,
            "fresh_candidates": fresh_local,
            "missing_candidates": missing_local,
            "warnings": warnings_local,
            "duplicates": duplicates_local,
        }

    collected = collect(token, allow_refresh=from_cache)
    if collected.get("refresh_needed"):
        logger.warning("  Сохранённый токен Spotify устарел — получаю новый через браузер...")
        try:
            playlists, token, from_cache = request_playlists(force_browser=True)
        except _SpotifyBusy:
            summary["busy"] = True
            summary["error"] = "Spotify сейчас занят (открыто окно выбора плейлистов)"
            logger.info("  %s — проверка повторится чуть позже.", summary["error"])
            return summary
        except app.UserCancelled as exc:
            summary["error"] = f"вход отменён: {exc}"
            logger.warning("  %s", summary["error"])
            return finish()
        except Exception as exc:  # noqa: BLE001
            summary["error"] = f"не удалось обновить токен Spotify: {exc}"
            logger.error("  %s", summary["error"])
            return finish()
        collected = collect(token, allow_refresh=False)

    new_sections: dict[str, dict[str, str]] = collected["new_sections"]
    failed_keys: set[str] = collected["failed_keys"]
    fresh_candidates: list[dict] = collected["fresh_candidates"]
    missing_candidates: list[dict] = collected["missing_candidates"]
    warnings: list[str] = collected["warnings"]
    duplicates: dict[str, dict] = collected["duplicates"]

    # Ни один плейлист не удалось получить — файлы не трогаем.
    if failed_keys and len(failed_keys) == len(chosen):
        summary["error"] = warnings[0] if warnings else "не удалось получить треки выбранных плейлистов"
        summary["warnings"] = warnings
        logger.error("  %s", summary["error"])
        return finish()

    # Упавшие плейлисты оставляем как было (из «Старых песен»),
    # чтобы в следующем цикле их треки не считались новыми.
    for playlist in chosen:
        key = playlist_key(playlist)
        if key in failed_keys:
            folder = folders[key]
            if folder in old_sections:
                new_sections[folder] = old_sections[folder]

    # Песни, которые были в плейлисте на прошлой проверке и исчезли из него, — в logs.txt.
    if not baseline:
        for folder, old_tracks in old_sections.items():
            current_tracks = new_sections.get(folder)
            if current_tracks is None:
                continue
            for url, title in old_tracks.items():
                if url not in current_tracks:
                    log_activity(f"Удалена из плейлиста песня: [{folder}] {title} | {url}")
                    logger.info("  [%s] песня убрана из плейлиста: %s", folder, title)

    # Чистим «нельзя скачать» для плейлистов, которые удалось получить:
    # если трек убрали из плейлиста или он уже скачан — забываем о нём.
    fetched_folders = {folders[playlist_key(pl)] for pl in chosen if playlist_key(pl) not in failed_keys}
    for pkey in list(failed_state):
        entry = failed_state[pkey]
        folder = str(entry.get("folder") or pkey.split("|", 1)[0])
        url = str(entry.get("url") or (pkey.split("|", 1)[1] if "|" in pkey else ""))
        if (folder, url) in downloaded_ok:
            failed_state.pop(pkey, None)
        elif folder in fetched_folders and url not in new_sections.get(folder, {}):
            failed_state.pop(pkey, None)

    for pkey, info in duplicates.items():
        logger.info(
            "  [%s] %s — в этой папке уже есть трек с таким именем (%s), дубликат не скачиваю",
            info["folder"],
            info["title"],
            info["file"],
        )

    summary["warnings"] = warnings
    total_tracks = sum(len(tracks) for tracks in new_sections.values())
    summary["playlists"] = len(chosen)
    summary["total"] = total_tracks
    summary["new"] = len(fresh_candidates)
    summary["to_download"] = len(missing_candidates)
    summary["unavailable"] = len(failed_state)
    summary["duplicates"] = len(duplicates)

    # 1. Все найденные песни — в «Новые песни.txt».
    write_songs_file(
        NEW_SONGS_FILE,
        new_sections,
        ["Новые песни — все песни из отслеживаемых плейлистов Spotify", f"Проверено: {checked_at}"],
    )

    old_header = [
        "Старые песни — список с предыдущей проверки (с ним сравниваются новые песни)",
        f"Обновлено: {checked_at}",
    ]

    if baseline:
        summary["baseline"] = True
        logger.info("  Первая проверка: запомнил текущие песни (%s).", total_tracks)

    # 2. Очередь: все песни, которых ещё нет в «Скачанные песни.txt»
    #    (плюс оставшиеся с прошлых попыток из упавших плейлистов).
    state = read_state()
    old_pending = state.get("pending") if isinstance(state.get("pending"), dict) else {}
    failed_folders = {folders[playlist_key(pl)] for pl in chosen if playlist_key(pl) in failed_keys}
    pending: dict = {}
    candidates: list[dict] = []
    for cand in missing_candidates:
        pkey = f"{cand['folder']}|{cand['url']}"
        entry = old_pending.get(pkey)
        if not isinstance(entry, dict):
            entry = dict(cand)
            entry.setdefault("attempts", 0)
            entry.setdefault("added_at", checked_at)
        else:
            # Освежаем название/исполнителя, чтобы .part после «Остановить»
            # вычислялся по актуальному имени файла.
            entry["title"] = cand.get("title") or entry.get("title") or ""
            entry["file_title"] = cand.get("file_title") or entry.get("file_title") or entry.get("title") or ""
            entry["name"] = cand.get("name") or entry.get("name") or ""
            entry["artists"] = cand.get("artists") or entry.get("artists") or ""
        pending[pkey] = entry
        candidates.append(cand)
    # Треки из плейлистов, которые сейчас не удалось получить, не теряем:
    # если они были в очереди — оставляем и пробуем скачать.
    for pkey, entry in old_pending.items():
        if pkey in pending or not isinstance(entry, dict) or not entry.get("url"):
            continue
        folder = entry.get("folder") or ""
        if folder not in failed_folders:
            continue
        pending[pkey] = entry
        candidates.append(
            {
                "folder": folder or "Плейлист",
                "url": entry["url"],
                "title": entry.get("title") or entry["url"],
                "file_title": entry.get("file_title") or entry.get("title") or entry["url"],
                "name": entry.get("name") or "",
                "artists": entry.get("artists") or "",
            }
        )
    _save_pending(pending)
    if failed_state != failed_before:
        _save_failed(failed_state)

    def save_meta(current: dict) -> None:
        current["duplicates"] = duplicates
        if rate_until and rate_until <= time.time():
            current.pop("rate_limited_until", None)

    try:
        update_state(save_meta)
    except OSError:
        pass

    rate_limited = False
    if not candidates:
        summary["pending"] = len(pending)
        logger.info("  Скачивать нечего: все песни уже в «Скачанные песни.txt».")
    else:
        progress = _new_progress(len(candidates), checked_at)
        _save_progress(progress)
        logger.info(
            "  К скачиванию: %s (одновременно до %s).",
            len(candidates),
            max(1, min(MAX_DOWNLOAD_AT_ONCE, config.download_at_once)),
        )
        stats: dict = {}
        pending, ok, failed, already, rate_limited = _download_candidates(
            config,
            candidates,
            pending,
            downloaded_entries,
            logger,
            client_factory,
            _save_pending,
            progress=progress,
            save_progress=_save_progress,
            failed_state=failed_state,
            save_failed=_save_failed,
            stats=stats,
        )
        summary.update(
            downloaded=ok,
            failed=failed,
            skipped=already,
            pending=len(pending),
            rate_limited=rate_limited,
            unavailable=len(failed_state),
        )
        if rate_limited:
            seconds = int(stats.get("rate_limit_seconds") or RATE_LIMIT_DEFAULT_SECONDS)
            seconds = min(max(seconds, 60), 7 * 24 * 3600)
            until = int(time.time()) + seconds
            summary["rate_limited_until"] = until

            def save_rate_limit(current: dict) -> None:
                current["rate_limited_until"] = until

            try:
                update_state(save_rate_limit)
            except OSError:
                pass
            summary["message"] = (
                "Spotdown временно ограничил загрузки — повторю после "
                + datetime.fromtimestamp(until).strftime("%H:%M")
            )
        if stats.get("window_closed"):
            summary["window_closed"] = True
            summary["message"] = (
                "окно загрузчика Spotdown закрыто — проверка прервана, песни остались в очереди"
            )
        elif stats.get("abort_message") and not rate_limited:
            summary["message"] = str(stats["abort_message"])
        progress.update(active=False, current="", eta_seconds=0, updated_at=_now_text())
        _save_progress(progress)

    # 3. После проверки старые заменяются новыми: в следующий раз сравниваем
    #    со свежим списком.
    write_songs_file(OLD_SONGS_FILE, new_sections, old_header)

    if rate_limited:
        logger.warning(
            "  Spotdown временно ограничил загрузки — %s трек(ов) осталось в очереди, %s.",
            summary["pending"],
            summary.get("message") or "попробую в следующем цикле",
        )
    elif summary.get("message"):
        logger.warning("  %s", summary["message"])
    logger.info(
        "Проверка завершена: новых %s, к скачиванию %s, скачано %s, уже было %s, ошибок %s, осталось скачать %s.",
        summary["new"],
        summary["to_download"],
        summary["downloaded"],
        summary["skipped"],
        summary["failed"],
        summary["pending"],
    )
    return finish()

# --------------------------------------------------------------------------
# Трей-приложение
# --------------------------------------------------------------------------


def make_tray_icon(color: tuple[int, int, int]):
    """Рисует иконку для трея: цветной круг с белой музыкальной нотой."""
    from PIL import Image, ImageDraw

    size = 64
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((2, 2, size - 3, size - 3), fill=color + (255,))
    white = (255, 255, 255, 255)
    draw.ellipse((15, 36, 34, 55), fill=white)
    draw.rectangle((29, 12, 35, 46), fill=white)
    draw.polygon([(35, 12), (52, 18), (52, 27), (35, 21)], fill=white)
    draw.polygon([(35, 21), (48, 25), (48, 34), (35, 30)], fill=white)
    return image


def _icon_font(size: int):
    from PIL import ImageFont

    for name in ("segoeuib.ttf", "arialbd.ttf", "seguisb.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:  # noqa: BLE001
            continue
    try:
        return ImageFont.load_default(size=size)
    except Exception:  # noqa: BLE001
        return ImageFont.load_default()


def make_progress_icon(done: int, total: int):
    """Иконка загрузки: кольцо прогресса и число оставшихся песен в центре."""
    from PIL import Image, ImageDraw

    size = 64
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    background = (24, 32, 46, 255)
    ring = (100, 116, 139, 255)
    green = (29, 185, 84, 255)
    white = (255, 255, 255, 255)
    pad = 3
    width = 9
    bbox = (pad, pad, size - 1 - pad, size - 1 - pad)
    draw.ellipse(bbox, fill=background)
    total = max(int(total or 0), 1)
    done = max(0, min(int(done or 0), total))
    draw.arc(bbox, 0, 360, fill=ring, width=width)
    if done >= total:
        draw.ellipse(bbox, outline=green, width=width)
    elif done > 0:
        draw.arc(bbox, -90, -90 + int(360 * done / total), fill=green, width=width)
    remaining = max(total - done, 0)
    text = str(remaining) if remaining <= 99 else "99"
    font = _icon_font(30 if len(text) == 1 else 24)
    box = draw.textbbox((0, 0), text, font=font)
    tw, th = box[2] - box[0], box[3] - box[1]
    draw.text(((size - tw) / 2 - box[0], (size - th) / 2 - box[1]), text, font=font, fill=white)
    return image


def make_done_icon():
    """Иконка «готово»: зелёный круг с белой галочкой."""
    from PIL import Image, ImageDraw

    size = 64
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((2, 2, size - 3, size - 3), fill=(29, 185, 84, 255))
    draw.line([(15, 34), (27, 46), (49, 20)], fill=(255, 255, 255, 255), width=8, joint="curve")
    return image


def _short(text, limit: int = 80) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _format_duration(seconds) -> str:
    """«40 сек», «5 мин», «1 ч 20 мин»."""
    try:
        value = int(round(float(seconds)))
    except (TypeError, ValueError):
        return ""
    if value < 60:
        return f"{max(value, 1)} сек"
    minutes = (value + 59) // 60
    if minutes < 60:
        return f"{minutes} мин"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} ч {minutes} мин"


def _format_eta(seconds) -> str:
    try:
        value = float(seconds or 0)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    text = _format_duration(value)
    return f"~{text}" if text else ""


class TrayApp:
    """Иконка в системном трее. ПКМ: «Показать состояние», «Сейчас проверить»,
    «Остановить», «Перезапустить» и «Закрыть». ЛКМ открывает окно состояния
    с полным текстом (подсказка у иконки — короткая).

    Сама иконка живёт в главном потоке (pystray), а планировщик в отдельном
    потоке запускает проверку как дочерний процесс (watcher.py --worker).
    Благодаря этому окно не подвисает, а «Закрыть» завершает и проверку
    вместе с её Chrome.
    """

    def __init__(self, logger: logging.Logger):
        self.logger = logger
        self.icon = None
        self._pystray = None
        self._icons: dict = {}
        self._lock = threading.Lock()
        self._worker = None
        self._stop = threading.Event()
        self._paused = False
        self._force = False
        self._next_check = 0.0
        self._last_allowed: Optional[str] = None
        # Состояние иконки: idle / checking / downloading / done / error / waiting.
        self._mode = "idle"
        self._last: dict = {}
        self._last_downloaded = ""
        self._error_text = ""
        self._done_until = 0.0
        self._ui_key = None
        self._progress_icons: dict = {}
        self._status_window_open = False
        self._notified_total_key = None
        self._notified_error = ""
        self._notified_baseline = False
        self._notified_waiting = False
        self._notified_offline = False
        self._notified_login = False
        self._notified_user_action = ""
        self._notified_rate_limit_until = 0
        self._notified_window_closed = False
        self._allowed_changed_at = 0.0
        self._last_interval: Optional[int] = None
        self._last_finish = 0.0

    # -------------------------- меню и жизненный цикл --------------------------

    def run(self) -> int:
        import pystray

        self._pystray = pystray
        self._icons = {name: make_tray_icon(color) for name, color in ICON_COLORS.items()}
        self._icons["done"] = make_done_icon()
        menu = pystray.Menu(
            pystray.MenuItem("Показать состояние", self._on_show_status, default=True),
            pystray.MenuItem("Сейчас проверить", self._on_check_now, enabled=self._can_check),
            pystray.MenuItem("Повторить неудачные", self._on_retry_failed, enabled=self._can_retry_failed),
            pystray.MenuItem("Остановить", self._on_pause, enabled=self._can_pause),
            pystray.MenuItem("Перезапустить", self._on_restart),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Показать окно загрузки", self._on_show_download_window),
            pystray.MenuItem("Скрыть окно загрузки", self._on_hide_download_window),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Открыть папку с музыкой", self._on_open_music_folder),
            pystray.MenuItem("Открыть журнал", self._on_open_log),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Закрыть", self._on_close),
        )
        self.icon = pystray.Icon("SpotifyWatcher", self._icons["idle"], "Spotify Watcher — запуск…", menu)
        threading.Thread(target=self._schedule_loop, name="spotify-watcher-scheduler", daemon=True).start()
        self.logger.info("Трей-приложение запущено (PID %s).", os.getpid())
        try:
            self.icon.run()
        finally:
            self._stop.set()
            self._kill_worker()
            self.logger.info("Трей-приложение остановлено.")
        return 0

    def _can_check(self, item=None) -> bool:
        with self._lock:
            return self._worker is None or self._worker.poll() is not None

    def _can_pause(self, item=None) -> bool:
        with self._lock:
            return self._worker is not None and self._worker.poll() is None

    def _can_retry_failed(self, item=None) -> bool:
        failed_map = read_state().get("failed")
        return isinstance(failed_map, dict) and bool(failed_map)

    def _on_retry_failed(self, icon=None, item=None) -> None:
        """Возвращает «нельзя скачать» обратно в очередь и запускает проверку."""
        moved = 0

        def mutate(state: dict) -> None:
            nonlocal moved
            failed_map = state.get("failed")
            if not isinstance(failed_map, dict) or not failed_map:
                return
            pending = state.get("pending") if isinstance(state.get("pending"), dict) else {}
            for pkey, entry in list(failed_map.items()):
                if not isinstance(entry, dict):
                    failed_map.pop(pkey, None)
                    continue
                folder = str(entry.get("folder") or pkey.split("|", 1)[0])
                url = str(entry.get("url") or (pkey.split("|", 1)[1] if "|" in pkey else ""))
                if not url:
                    failed_map.pop(pkey, None)
                    continue
                pending[pkey] = {
                    "folder": folder,
                    "url": url,
                    "title": entry.get("title") or url,
                    "file_title": entry.get("file_title") or entry.get("title") or url,
                    "name": entry.get("name") or "",
                    "artists": entry.get("artists") or "",
                    "attempts": 0,
                    "transient_failures": 0,
                    "added_at": _now_text(),
                    "retry_requested": True,
                }
                failed_map.pop(pkey, None)
                moved += 1
            state["pending"] = pending
            state["failed"] = failed_map

        try:
            update_state(mutate)
        except OSError as exc:
            self.logger.error("Не удалось вернуть неудачные песни в очередь: %s", exc)
            return
        if not moved:
            self._notify("Неудачных песен нет.")
            return
        self.logger.info("Меню: «Повторить неудачные» — вернул в очередь %s песн(и).", moved)
        with self._lock:
            self._paused = False
            self._force = True
            self._next_check = 0.0
        self._mode = "idle"
        self._error_text = ""
        self._notified_error = ""
        self._refresh_ui()
        self._update_menu()
        self._notify(f"Вернул в очередь неудачных песен: {moved}. Проверяю…")

    def _on_show_download_window(self, icon=None, item=None) -> None:
        self.logger.info("Меню: «Показать окно загрузки».")
        hwnd = show_any_download_window()
        if not hwnd:
            self._notify("Окно загрузки сейчас не открыто — оно появляется во время скачивания.")

    def _on_hide_download_window(self, icon=None, item=None) -> None:
        self.logger.info("Меню: «Скрыть окно загрузки».")
        hide_any_download_window()

    def _on_open_music_folder(self, icon=None, item=None) -> None:
        folder = load_config().download_dir
        try:
            folder.mkdir(parents=True, exist_ok=True)
            os.startfile(str(folder))  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            self.logger.error("Не удалось открыть папку с музыкой: %s", exc)
            self._notify(f"Не удалось открыть папку: {exc}")

    def _on_open_log(self, icon=None, item=None) -> None:
        target = LOG_FILE if LOG_FILE.exists() else ACTIVITY_LOG_FILE
        try:
            if not target.exists():
                self._notify("Журнал пока пуст.")
                return
            os.startfile(str(target))  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            self.logger.error("Не удалось открыть журнал: %s", exc)
            self._notify(f"Не удалось открыть журнал: {exc}")

    def _update_menu(self) -> None:
        if self.icon is not None:
            try:
                self.icon.update_menu()
            except Exception:  # noqa: BLE001
                pass

    def _notify(self, message: str, title: str = "Spotify Watcher") -> None:
        """Всплывающее уведомление Windows (если иконка уже создана)."""
        if self.icon is None:
            return
        try:
            self.icon.notify(message, title)
        except Exception:  # noqa: BLE001
            pass

    def _notify_error(self, text: str) -> None:
        """Уведомление об ошибке — не повторяет одно и то же сообщение подряд."""
        if text == self._notified_error:
            return
        self._notified_error = text
        self._notify(f"Ошибка: {text}", "Spotify Watcher — ошибка")

    def _on_check_now(self, icon=None, item=None) -> None:
        with self._lock:
            was_paused = self._paused
            self._paused = False
            self._force = True
            self._next_check = 0.0
        if was_paused:
            self._mode = "idle"
            self._notified_error = ""
            self.logger.info("Меню: «Сейчас проверить» — продолжаю работу после остановки.")
            self._notify("Продолжаю работу — проверяю Spotify.")
        else:
            self.logger.info("Меню: «Сейчас проверить».")
        self._update_menu()

    def _on_pause(self, icon=None, item=None) -> None:
        self.logger.info("Меню: «Остановить».")
        with self._lock:
            self._paused = True
            self._force = False
        self._kill_worker()
        _deactivate_progress()
        _remove_partial_files(load_config().download_dir)
        self._mode = "paused"
        self._error_text = ""
        self._refresh_ui()
        self._update_menu()
        self._notify("Работа остановлена. Нажмите «Сейчас проверить», чтобы продолжить.", "Spotify Watcher — остановлено")

    def _on_restart(self, icon=None, item=None) -> None:
        self.logger.info("Меню: «Перезапустить».")
        self._kill_worker()
        _deactivate_progress()
        _remove_partial_files(load_config().download_dir)
        with self._lock:
            self._paused = False
            self._force = True
            self._next_check = 0.0
        self._mode = "idle"
        self._error_text = ""
        self._notified_error = ""
        self._refresh_ui()
        self._update_menu()
        self._notify("Проверка перезапущена.")

    # -------------------------- окно состояния (ЛКМ по иконке) --------------------------

    def _status_snapshot(self) -> tuple[str, float]:
        """(полный текст состояния для окна, доля прогресса 0..1)."""
        with self._lock:
            worker = self._worker
            running = worker is not None and worker.poll() is None
            paused = self._paused
        state = read_state()
        progress = state.get("progress") if isinstance(state.get("progress"), dict) else {}
        last = state.get("last_result") if isinstance(state.get("last_result"), dict) else {}
        pending = state.get("pending") if isinstance(state.get("pending"), dict) else {}
        failed_map = state.get("failed") if isinstance(state.get("failed"), dict) else {}
        needs_login = state.get("needs_login")
        needs_user = state.get("needs_user_action")
        lines: list[str] = []
        fraction = 0.0
        if paused:
            lines.append("Статус: остановлено")
            lines.append("Нажмите «Сейчас проверить», чтобы продолжить работу.")
        elif running and progress.get("active"):
            total = max(int(progress.get("total") or 0), 1)
            done = max(0, min(int(progress.get("done") or 0), total))
            fraction = done / total
            lines.append(f"Статус: скачиваю песни — {done} из {total}")
            downloaded = int(progress.get("downloaded") or 0)
            skipped = int(progress.get("skipped") or 0)
            failed = int(progress.get("failed") or 0)
            lines.append(f"Скачано новых: {downloaded} · пропущено: {skipped} · ошибок: {failed}")
            current = str(progress.get("current") or "")
            if current:
                lines.append(f"Сейчас: {current}")
            if progress.get("rate_limited"):
                lines.append("Spotdown временно ограничил загрузки — остальное в следующем цикле.")
            else:
                eta = _format_eta(progress.get("eta_seconds") or 0)
                if eta:
                    lines.append(f"Осталось примерно: {eta}")
            workers = int(progress.get("workers") or 1)
            if workers > 1:
                lines.append(f"Скачиваю одновременно: до {workers} песен")
            if needs_user:
                lines.append("Нужно подтверждение «я не робот» в окне загрузчика — оно уже открыто.")
        elif running:
            lines.append("Статус: проверяю Spotify…")
            if needs_login:
                lines.append("Нужен вход в Spotify — откройте окно входа и войдите в аккаунт.")
            else:
                lines.append("Получаю список плейлистов и сравниваю песни.")
        else:
            lines.append("Статус: ожидаю следующую проверку")
            lines.append(self._next_check_text().capitalize() + ".")
        if last:
            lines.append("")
            lines.append(f"Последняя проверка: {last.get('at', '—')}")
            lines.append(
                f"Новых: {last.get('new', 0)} · к скачиванию: {last.get('to_download', 0)} · "
                f"скачано: {last.get('downloaded', 0)} · ошибок: {last.get('failed', 0)}"
            )
            if last.get("duplicates"):
                lines.append(f"Дубликатов в папке (не скачивались): {last['duplicates']}")
            if last.get("message"):
                lines.append(str(last["message"]))
            if last.get("error"):
                lines.append(f"Ошибка: {last['error']}")
            if last.get("baseline"):
                lines.append("Это был первый запуск: список песен запомнен.")
        lines.append("")
        lines.append(f"В очереди на скачивание: {len(pending)}")
        if failed_map:
            lines.append(f"Нельзя скачать (пропущено): {len(failed_map)}")
            lines.append("Повторить их можно из меню трея: «Повторить неудачные».")
        return "\n".join(lines), fraction

    def _on_show_status(self, icon=None, item=None) -> None:
        if self._status_window_open:
            return
        self._status_window_open = True
        threading.Thread(target=self._status_window, name="spotify-watcher-status", daemon=True).start()

    def _status_window(self) -> None:
        try:
            import tkinter as tk
            from tkinter import ttk
        except Exception:  # noqa: BLE001
            self._status_window_open = False
            return
        try:
            root = tk.Tk()
        except Exception:  # noqa: BLE001
            self._status_window_open = False
            return
        root.title("Spotify Watcher")
        root.geometry("560x460")
        root.minsize(460, 340)
        try:
            root.attributes("-topmost", True)
        except Exception:  # noqa: BLE001
            pass
        frame = ttk.Frame(root, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Spotify Watcher", font=("Segoe UI", 13, "bold")).pack(anchor="w")
        # Прокручиваемый текст состояния: длинные списки/сообщения не обрезаются.
        text_frame = ttk.Frame(frame)
        text_frame.pack(fill="both", expand=True, pady=(8, 8))
        body = tk.Text(
            text_frame,
            wrap="word",
            height=12,
            relief="flat",
            borderwidth=0,
            font=("Segoe UI", 10),
            background=root.cget("background"),
            cursor="arrow",
        )
        scroll = ttk.Scrollbar(text_frame, orient="vertical", command=body.yview)
        body.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        body.pack(side="left", fill="both", expand=True)
        bar = ttk.Progressbar(frame, mode="determinate", maximum=100)
        bar.pack(fill="x", pady=(0, 10))
        buttons = ttk.Frame(frame)
        buttons.pack(fill="x")
        closed = {"value": False}

        def close() -> None:
            if closed["value"]:
                return
            closed["value"] = True
            self._status_window_open = False
            try:
                root.destroy()
            except Exception:  # noqa: BLE001
                pass

        def refresh() -> None:
            if closed["value"]:
                return
            try:
                text, fraction = self._status_snapshot()
                body.configure(state="normal")
                body.delete("1.0", "end")
                body.insert("1.0", text)
                body.configure(state="disabled")
                bar.config(value=int(round(max(0.0, min(fraction, 1.0)) * 100)))
                root.after(1000, refresh)
            except Exception:  # noqa: BLE001
                close()

        def act(callback):
            def run_action() -> None:
                try:
                    callback()
                except Exception:  # noqa: BLE001
                    pass

            return run_action

        ttk.Button(buttons, text="Сейчас проверить", command=act(self._on_check_now)).pack(side="left")
        ttk.Button(buttons, text="Остановить", command=act(self._on_pause)).pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="Перезапустить", command=act(self._on_restart)).pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="Повторить неудачные", command=act(self._on_retry_failed)).pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="Закрыть окно", command=close).pack(side="right")
        root.protocol("WM_DELETE_WINDOW", close)
        refresh()
        root.mainloop()
        self._status_window_open = False

    def _on_close(self, icon=None, item=None) -> None:
        self.logger.info("Меню: «Закрыть».")
        self._stop.set()
        self._kill_worker()
        _deactivate_progress()
        _remove_partial_files(load_config().download_dir)
        if self.icon is not None:
            try:
                self.icon.stop()
            except Exception:  # noqa: BLE001
                pass

    # -------------------------- дочерний процесс проверки --------------------------

    def _spawn_worker(self):
        command = [str(_python_for_background()), str(BASE_DIR / "watcher.py"), "--worker"]
        kwargs = dict(
            cwd=str(BASE_DIR),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
        try:
            return subprocess.Popen(command, **kwargs)
        except OSError as exc:
            self.logger.error("Не удалось запустить проверку: %s", exc)
            return None

    def _kill_worker(self) -> None:
        with self._lock:
            proc = self._worker
            self._worker = None
        pids: list[int] = []
        if proc is not None and proc.poll() is None:
            pids.append(proc.pid)
        lock_pid = read_pid_file(WORKER_LOCK_FILE)
        if lock_pid and lock_pid not in pids and is_pid_running(lock_pid):
            pids.append(lock_pid)
        for pid in pids:
            kill_process_tree(pid)
        if proc is not None:
            try:
                proc.wait(timeout=3)
            except Exception:  # noqa: BLE001
                pass
        if lock_pid and not is_pid_running(lock_pid):
            try:
                WORKER_LOCK_FILE.unlink()
            except OSError:
                pass

    # -------------------------- планировщик --------------------------

    def _apply_ui(self, mode: str, image, tooltip: str, icon_sig=None) -> None:
        """Меняет иконку/подсказку, только если она реально изменилась."""
        if self.icon is None:
            return
        title = _short(tooltip, 120)
        key = (mode, icon_sig, title)
        if key == self._ui_key:
            return
        self._ui_key = key
        try:
            self.icon.icon = image
            self.icon.title = title
            self.icon.update_menu()
        except Exception:  # noqa: BLE001
            pass

    def _next_check_text(self) -> str:
        seconds = int(self._next_check - time.monotonic())
        if seconds <= 0:
            return "проверяю…"
        return f"следующая проверка через {_format_duration(seconds)}"

    def _show_idle(self) -> None:
        last = self._last or {}
        next_text = self._next_check_text()
        if last.get("baseline") and not last.get("to_download") and not last.get("downloaded"):
            text = f"Spotify Watcher — запомнил {last.get('total', 0)} песен · {next_text}"
        elif last:
            text = f"Spotify Watcher — новых {last.get('new', 0)}, скачано {last.get('downloaded', 0)}"
            if last.get("pending"):
                text += f", осталось {last['pending']}"
            text += f" · {next_text}"
        else:
            text = f"Spotify Watcher — работает · {next_text}"
        self._apply_ui("idle", self._icons["idle"], text, "idle")

    def _show_done(self) -> None:
        last = self._last or {}
        downloaded = int(last.get("downloaded") or 0)
        pending = int(last.get("pending") or 0)
        parts = []
        if downloaded:
            parts.append(f"скачано {downloaded}")
        if pending:
            parts.append(f"осталось {pending}")
        text = "Spotify Watcher — готово: " + ", ".join(parts or ["0"])
        text += f" · {self._next_check_text()}"
        self._apply_ui("done", self._icons["done"], text, "done")

    def _show_error(self) -> None:
        text = f"Spotify Watcher — ошибка: {_short(self._error_text, 45)}"
        self._apply_ui("error", self._icons["error"], text, "error")

    def _show_waiting(self) -> None:
        last = self._last or {}
        message = str(last.get("message") or "").strip()
        if message:
            text = f"Spotify Watcher — {_short(message, 80)}"
        else:
            text = "Spotify Watcher — жду выбора плейлистов…"
        self._apply_ui("waiting", self._icons["waiting"], text, ("waiting", text))

    def _show_paused(self) -> None:
        self._apply_ui(
            "paused",
            self._icons["paused"],
            "Spotify Watcher — остановлено (нажмите — подробности)",
            "paused",
        )

    def _refresh_ui(self) -> None:
        """Обновляет иконку и подсказку по текущему состоянию проверки/загрузки."""
        if self.icon is None:
            return
        now = time.monotonic()
        with self._lock:
            worker = self._worker
            running = worker is not None and worker.poll() is None
            paused = self._paused

        if running:
            state = read_state()
            self._check_runtime_flags(state)
            progress = state.get("progress")
            progress = progress if isinstance(progress, dict) else {}
            if progress.get("active"):
                total = max(int(progress.get("total") or 0), 1)
                done = max(0, min(int(progress.get("done") or 0), total))
                remaining = max(total - done, 0)
                current = str(progress.get("current") or "")
                eta = _format_eta(progress.get("eta_seconds") or 0)
                number = min(done + 1, total) if current else done
                parts = [f"Скачиваю {number}/{total}"]
                downloaded = int(progress.get("downloaded") or 0)
                if downloaded:
                    parts.append(f"готово {downloaded}")
                if eta and not progress.get("rate_limited"):
                    parts.append(f"осталось {eta}")
                key = (done, total)
                image = self._progress_icons.get(key)
                if image is None:
                    if len(self._progress_icons) > 40:
                        self._progress_icons.clear()
                    image = make_progress_icon(done, total)
                    self._progress_icons[key] = image
                self._mode = "downloading"
                self._apply_ui(
                    "downloading", image, "Spotify Watcher — " + " · ".join(parts), ("progress", done, total)
                )
                # Уведомление о начале новой загрузки (один раз на партию песен).
                batch_key = (str(progress.get("started_at") or ""), total)
                if self._notified_total_key != batch_key:
                    self._notified_total_key = batch_key
                    self._notify(f"Начинаю скачивать песни: {total} шт.")
                return
            self._mode = "checking"
            self._apply_ui("checking", self._icons["busy"], "Spotify Watcher — проверяю Spotify…", "checking")
            return

        if paused:
            self._mode = "paused"
            self._show_paused()
            return

        if self._mode == "checking" or self._mode == "downloading":
            # Процесс проверки уже завершился, а итог ещё не обработан — покажем «проверяю».
            self._apply_ui("checking", self._icons["busy"], "Spotify Watcher — проверяю Spotify…", "checking")
        elif self._mode == "error":
            self._show_error()
        elif self._mode == "waiting":
            self._show_waiting()
        elif self._mode == "done" and now < self._done_until:
            self._show_done()
        else:
            if self._mode == "done":
                self._mode = "idle"
            self._show_idle()

    def _check_runtime_flags(self, state: dict) -> None:
        """Уведомления о том, что загрузчику/входу нужен пользователь (во время проверки)."""
        if state.get("needs_login") and not self._notified_login:
            self._notified_login = True
            self._notify(
                "Нужен вход в Spotify: откройте окно входа и войдите в аккаунт.",
                "Spotify Watcher — нужен вход",
            )
        user_action = state.get("needs_user_action")
        if isinstance(user_action, dict):
            stamp = f"{user_action.get('at', '')}|{user_action.get('reason', '')}"
            if stamp != self._notified_user_action:
                self._notified_user_action = stamp
                self._notify(
                    "Spotdown просит подтвердить, что вы не робот. Окно загрузчика уже открыто — поставьте галочку.",
                    "Spotify Watcher — нужна проверка",
                )

    def _on_worker_finished(self, returncode: int) -> None:
        config = load_config()
        now = time.monotonic()
        interval = max(int(config.interval or DEFAULT_INTERVAL), MIN_INTERVAL)
        self._last_finish = now
        if returncode == 2:
            # Профиль Spotify занят окном «Поменять песни» — попробуем чуть позже.
            self._next_check = now + 10
            self._mode = "waiting"
            self._error_text = ""
            self.logger.info("Проверка отложена: открыто окно выбора плейлистов.")
            self._refresh_ui()
            return

        state = read_state()
        last = state.get("last_result")
        last = last if isinstance(last, dict) else {}
        self._last = last
        progress = state.get("progress")
        progress = progress if isinstance(progress, dict) else {}
        self._last_downloaded = str(progress.get("last_downloaded") or "")
        self._next_check = now + interval
        self._notified_login = False
        self._notified_user_action = ""
        error_text = str(last.get("error") or "")
        message = str(last.get("message") or "")

        if returncode != 0 and not error_text:
            self._mode = "error"
            self._error_text = f"ошибка проверки (код {returncode}), смотрите watcher.log"
            self._next_check = now + min(interval, 300)
            self._notify_error(self._error_text)
        elif error_text:
            self._mode = "error"
            self._error_text = error_text
            self._notify_error(self._error_text)
        elif last.get("waiting"):
            # allowed пуст — это не ошибка, просто ждём выбора плейлистов.
            self._mode = "waiting"
            self._error_text = ""
            self._notified_error = ""
            if not self._notified_waiting:
                self._notified_waiting = True
                self._notify(
                    "Плейлисты не выбраны. Запустите «Поменять песни.bat», чтобы выбрать, что отслеживать.",
                    "Spotify Watcher — жду выбора плейлистов",
                )
        elif last.get("offline"):
            self._mode = "waiting"
            self._error_text = ""
            self._notified_error = ""
            self._next_check = now + min(interval, OFFLINE_RETRY_SECONDS)
            if not self._notified_offline:
                self._notified_offline = True
                self._notify("Нет подключения к интернету — проверю позже.", "Spotify Watcher — нет сети")
        elif last.get("rate_limited"):
            self._mode = "waiting"
            self._error_text = ""
            self._notified_error = ""
            until = int(last.get("rate_limited_until") or 0)
            if until > time.time():
                delay = max(60, int(until - time.time()) + 10)
                self._next_check = now + min(interval, delay)
            if until and until != self._notified_rate_limit_until:
                self._notified_rate_limit_until = until
                self._notify(
                    message or "Spotdown временно ограничил загрузки — попробую позже.",
                    "Spotify Watcher — лимит Spotdown",
                )
        else:
            self._notified_waiting = False
            self._notified_offline = False
            self._notified_rate_limit_until = 0
            self._error_text = ""
            self._notified_error = ""
            downloaded = int(last.get("downloaded") or 0)
            skipped = int(last.get("skipped") or 0)
            pending = int(last.get("pending") or 0)
            failed = int(last.get("failed") or 0)
            duplicates = int(last.get("duplicates") or 0)
            window_closed = bool(last.get("window_closed"))
            if window_closed and not self._notified_window_closed:
                self._notified_window_closed = True
                self._notify(
                    "Окно загрузчика Spotdown было закрыто — проверка прервана. "
                    "Песни остались в очереди, попробую в следующий раз.",
                    "Spotify Watcher — окно загрузки закрыто",
                )
            if not window_closed:
                self._notified_window_closed = False
            if last.get("baseline") and not self._notified_baseline:
                self._notified_baseline = True
                tail = " Скачиваю то, чего ещё нет на диске." if int(last.get("to_download") or 0) else ""
                self._notify(
                    f"Первый запуск: запомнил {last.get('total', 0)} песен.{tail}",
                    "Spotify Watcher — первый запуск",
                )
            if downloaded > 0 or skipped > 0:
                self._mode = "done"
                self._done_until = now + DONE_ICON_SECONDS
                pieces = []
                if downloaded > 0:
                    pieces.append(f"скачано новых песен: {downloaded}")
                if skipped > 0:
                    pieces.append(f"уже было на диске: {skipped}")
                if duplicates > 0:
                    pieces.append(f"дубликатов пропущено: {duplicates}")
                if pending > 0:
                    pieces.append(f"осталось скачать: {pending}")
                if failed > 0:
                    pieces.append(f"не скачалось: {failed}")
                if window_closed:
                    pieces.append("окно загрузки было закрыто")
                if downloaded > 0 and pending == 0 and failed == 0:
                    title = "Spotify Watcher — всё скачано"
                elif pending > 0:
                    title = "Spotify Watcher — загрузка завершена"
                else:
                    title = "Spotify Watcher"
                self._notify(", ".join(pieces), title)
            elif pending > 0 and failed > 0 and not window_closed:
                self._mode = "idle"
                self._notify(
                    f"Не удалось скачать песни (осталось {pending}). Попробую в следующем цикле.",
                    "Spotify Watcher — ошибка загрузки",
                )
            else:
                self._mode = "idle"
        self._refresh_ui()
        self.logger.info(
            "Проверка завершена (код %s), следующая через %s сек.",
            returncode,
            max(0, int(self._next_check - time.monotonic())),
        )

    def _schedule_loop(self) -> None:
        while not self._stop.is_set():
            try:
                now = time.monotonic()
                config = load_config()
                interval = max(int(config.interval or DEFAULT_INTERVAL), MIN_INTERVAL)

                # Если в settings.ini поменяли интервал — пересчитываем ближайшую проверку.
                if self._last_interval is None:
                    self._last_interval = interval
                elif interval != self._last_interval:
                    self._last_interval = interval
                    with self._lock:
                        if self._last_finish:
                            self._next_check = self._last_finish + interval
                        elif not self._force:
                            self._next_check = now + interval
                    self.logger.info("Интервал проверки изменён: %s сек.", interval)

                # Если в settings.ini поменяли allowed (например, через «Поменять песни.bat») —
                # проверяем сразу, но с небольшой задержкой: файл могут переписывать
                # в несколько приёмов, и не хочется запускать проверку на полпути.
                if self._last_allowed is None:
                    self._last_allowed = config.allowed_raw
                elif config.allowed_raw != self._last_allowed:
                    self._last_allowed = config.allowed_raw
                    self._allowed_changed_at = now
                if self._allowed_changed_at and now - self._allowed_changed_at >= 1.5:
                    self._allowed_changed_at = 0.0
                    if not self._paused:
                        with self._lock:
                            self._force = True
                        self.logger.info("Настройки изменены (allowed = %s) — запускаю проверку.", config.allowed_raw or "—")

                finished = None
                with self._lock:
                    if self._worker is not None and self._worker.poll() is not None:
                        finished = self._worker
                        self._worker = None
                if finished is not None:
                    self._on_worker_finished(finished.returncode)

                should_start = False
                with self._lock:
                    if (
                        not self._paused
                        and self._worker is None
                        and (self._force or time.monotonic() >= self._next_check)
                    ):
                        self._force = False
                        proc = self._spawn_worker()
                        if proc is not None:
                            self._worker = proc
                            should_start = True
                        else:
                            self._next_check = time.monotonic() + 30
                if should_start:
                    self._mode = "checking"
                self._refresh_ui()
            except Exception as exc:  # noqa: BLE001
                self.logger.exception("Ошибка планировщика: %s", exc)
                time.sleep(2)
            self._stop.wait(0.5)


def run_tray() -> int:
    _redirect_streams_to_log()
    logger = get_logger(console=False)
    if not acquire_pid_lock(LOCK_FILE, logger, "Spotify Watcher"):
        return 0
    try:
        return TrayApp(logger).run()
    except Exception as exc:  # noqa: BLE001
        logger.exception("Трей-приложение не смогло запуститься: %s", exc)
        return 1
    finally:
        release_pid_lock(LOCK_FILE)


def run_worker() -> int:
    """Одна проверка в отдельном процессе (запускается трей-приложением)."""
    _redirect_streams_to_log()
    logger = get_logger(console=False)
    if not acquire_pid_lock(WORKER_LOCK_FILE, logger, "Проверка Spotify"):
        return 0
    try:
        try:
            summary = scan_once(logger=logger)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Непредвиденная ошибка проверки: %s", exc)
            return 1
        if summary.get("busy"):
            return 2
        return 1 if summary.get("error") else 0
    finally:
        release_pid_lock(WORKER_LOCK_FILE)


def start_tray_process() -> tuple[bool, str]:
    """Запускает трей-приложение в фоне (без окна) и ждёт появления watcher.lock."""
    if is_running():
        return True, f"уже запущено (PID {read_pid_file(LOCK_FILE)})"
    script = BASE_DIR / "watcher.py"
    if not script.exists():
        return False, f"не найден {script}"
    command = [str(_python_for_background()), str(script), "--tray"]
    kwargs = dict(
        cwd=str(BASE_DIR),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        kwargs["start_new_session"] = True
    try:
        subprocess.Popen(command, **kwargs)
    except OSError as exc:
        return False, f"не удалось запустить процесс: {exc}"
    for _ in range(100):
        time.sleep(0.1)
        if is_running():
            return True, f"запущено (PID {read_pid_file(LOCK_FILE)})"
    return False, "процесс запущен, но не отметился в watcher.lock — смотрите watcher.log"


def stop_running() -> tuple[bool, bool]:
    """Останавливает трей-приложение и текущую проверку. Возвращает (трей, проверка)."""
    tray_pid = read_pid_file(LOCK_FILE)
    worker_pid = read_pid_file(WORKER_LOCK_FILE)
    tray_was = bool(tray_pid and is_pid_running(tray_pid))
    worker_was = bool(worker_pid and is_pid_running(worker_pid))
    if tray_was:
        kill_process_tree(tray_pid)
        time.sleep(0.5)
    if worker_was and is_pid_running(worker_pid):
        kill_process_tree(worker_pid)
        time.sleep(0.3)
    for path in (LOCK_FILE, WORKER_LOCK_FILE, BROWSER_LOCK_FILE):
        pid = read_pid_file(path)
        if not pid or not is_pid_running(pid):
            try:
                path.unlink()
            except OSError:
                pass
    return tray_was, worker_was


# --------------------------------------------------------------------------
# Автозапуск Windows
# --------------------------------------------------------------------------


def autostart_command() -> str:
    return f'"{_python_for_background()}" "{BASE_DIR / "watcher.py"}" --tray'


def _clear_startup_approved_disabled() -> None:
    """Убирает флаг «отключено» из Диспетчера задач (StartupApproved\\Run).

    Windows хранит там отдельно от Run признак, включён ли автозапуск.
    Если стоит 03 00 00 00 — запись в Run есть, но при входе ничего не
    запускается. Удаление значения возвращает автозапуск в включённое состояние.
    """
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_APPROVED_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, AUTOSTART_NAME)
    except OSError:
        pass


def autostart_disabled_by_windows() -> bool:
    if os.name != "nt":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_APPROVED_KEY, 0, winreg.KEY_READ) as key:
            value, _kind = winreg.QueryValueEx(key, AUTOSTART_NAME)
    except OSError:
        return False
    return isinstance(value, (bytes, bytearray)) and len(value) >= 1 and value[0] == 3


def install_autostart() -> bool:
    if os.name != "nt":
        return False
    import winreg

    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, AUTOSTART_NAME, 0, winreg.REG_SZ, autostart_command())
    except OSError:
        return False
    _clear_startup_approved_disabled()
    return autostart_installed()


def remove_autostart() -> bool:
    if os.name != "nt":
        return False
    import winreg

    removed = False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, AUTOSTART_NAME)
        removed = True
    except FileNotFoundError:
        removed = False
    except OSError:
        removed = False
    _clear_startup_approved_disabled()
    return removed


def autostart_installed() -> bool:
    if os.name != "nt":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as key:
            winreg.QueryValueEx(key, AUTOSTART_NAME)
        return True
    except FileNotFoundError:
        return False


# --------------------------------------------------------------------------
# «Поменять песни» — окно выбора плейлистов
# --------------------------------------------------------------------------


def _initial_selected_numbers(playlists, allowed_raw: str, state: dict) -> set[int]:
    """Какие плейлисты отметить в окне выбора при открытии."""
    raw = (allowed_raw or "").strip()
    if state.get("allowed_signature") == raw and state.get("selected") and not state.get("all"):
        keys = set(state["selected"].keys())
        return {p.number for p in playlists if playlist_key(p) in keys}
    numbers, _bad, all_flag = app.parse_allowed(raw, len(playlists))
    if all_flag:
        return {p.number for p in playlists}
    wanted = set(numbers)
    return {p.number for p in playlists if p.number in wanted}


def save_playlist_choice(chosen) -> str:
    """Записывает выбранные плейлисты в settings.ini (allowed) и watcher_state.json."""
    chosen_sorted = sorted(chosen, key=lambda p: p.number)
    numbers = [p.number for p in chosen_sorted]
    raw = ", ".join(str(n) for n in numbers)
    write_setting("allowed", raw)

    state = read_state()
    known = state.get("folders") if isinstance(state.get("folders"), dict) else {}
    folders = folders_for(chosen_sorted, known)

    def mutate(current: dict) -> None:
        current["allowed_signature"] = raw
        current["all"] = False
        current["selected"] = {playlist_key(p): p.name for p in chosen_sorted}
        merged = dict(current.get("folders") or {})
        merged.update(folders)
        current["folders"] = merged

    update_state(mutate)
    return raw


def run_chooser() -> int:
    """Графическое окно: вход в Spotify, список плейлистов с галочками, «Далее»."""
    app.setup_console()
    ensure_settings_file()
    try:
        import tkinter as tk
        from tkinter import messagebox, ttk
    except Exception as exc:  # noqa: BLE001
        print(f"Не удалось открыть графическое окно (tkinter): {exc}")
        return 1

    try:
        root = tk.Tk()
    except Exception as exc:  # noqa: BLE001
        print(f"Не удалось открыть графическое окно: {exc}")
        return 1

    root.title("Spotify Watcher — поменять песни")
    root.geometry("680x640")
    root.minsize(560, 440)

    result = {"code": 1}
    load_queue: "queue.Queue[tuple[str, object]]" = queue.Queue()
    state = {"loading": True, "done": False, "playlists": [], "vars": {}}

    container = ttk.Frame(root, padding=16)
    container.pack(fill="both", expand=True)

    title = ttk.Label(container, text="Выбор плейлистов Spotify", font=("Segoe UI", 14, "bold"))
    title.pack(anchor="w")
    status = ttk.Label(container, text="Подключаюсь к Spotify…", wraplength=620, justify="left")
    status.pack(anchor="w", pady=(6, 10))

    list_frame = ttk.Frame(container)
    list_frame.pack(fill="both", expand=True)

    canvas = tk.Canvas(list_frame, highlightthickness=0, borderwidth=0)
    scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=canvas.yview)
    inner = ttk.Frame(canvas)
    inner_id = canvas.create_window((0, 0), window=inner, anchor="nw")
    canvas.configure(yscrollcommand=scrollbar.set)
    canvas.pack(side="left", fill="both", expand=True)
    scrollbar.pack(side="right", fill="y")

    inner.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
    canvas.bind("<Configure>", lambda e: canvas.itemconfigure(inner_id, width=e.width))

    def _on_mousewheel(event):
        try:
            canvas.yview_scroll(int(-event.delta / 120), "units")
        except Exception:  # noqa: BLE001
            pass

    root.bind_all("<MouseWheel>", _on_mousewheel)

    hint = ttk.Label(container, text="", wraplength=620, justify="left", foreground="#555555")
    hint.pack(anchor="w", pady=(8, 6))

    buttons = ttk.Frame(container)
    buttons.pack(fill="x", pady=(6, 0))

    btn_all = ttk.Button(buttons, text="Выбрать все", state="disabled")
    btn_none = ttk.Button(buttons, text="Снять все", state="disabled")
    btn_next = ttk.Button(buttons, text="Далее", state="disabled")
    btn_cancel = ttk.Button(buttons, text="Отмена")
    btn_all.pack(side="left")
    btn_none.pack(side="left", padx=(8, 0))
    btn_next.pack(side="right")
    btn_cancel.pack(side="right", padx=(0, 8))

    after_ids = {"poll": None, "topmost": None}

    def _cancel_after() -> None:
        for key in ("poll", "topmost"):
            pending_id = after_ids.get(key)
            if pending_id is not None:
                try:
                    root.after_cancel(pending_id)
                except Exception:  # noqa: BLE001
                    pass
                after_ids[key] = None

    def _close_window() -> None:
        _cancel_after()
        try:
            root.destroy()
        except Exception:  # noqa: BLE001
            pass

    def _update_hint() -> None:
        if not state["vars"]:
            hint.config(text="")
            return
        checked = sum(1 for var in state["vars"].values() if var.get())
        hint.config(
            text=f"Выбрано: {app.playlists_word(checked)}. Нажмите «Далее», чтобы сохранить выбор в settings.ini."
        )

    def _set_all(value: bool) -> None:
        if state["loading"] or state["done"]:
            return
        for var in state["vars"].values():
            var.set(value)
        _update_hint()

    btn_all.config(command=lambda: _set_all(True))
    btn_none.config(command=lambda: _set_all(False))

    def _on_cancel() -> None:
        if state["done"]:
            return
        if state["loading"]:
            status.config(
                text="Идёт подключение к Spotify — подождите немного. "
                "Если открылось окно входа, войдите в аккаунт (или закройте окно входа, чтобы отменить)."
            )
            return
        state["done"] = True
        result["code"] = 1
        _close_window()

    def _show_error(message: str) -> None:
        state["loading"] = False
        state["done"] = True
        status.config(text="Не удалось получить плейлисты Spotify.")
        hint.config(text="")
        result["code"] = 1
        _cancel_after()
        try:
            messagebox.showerror("Spotify Watcher", message, parent=root)
        except Exception:  # noqa: BLE001
            print(f"Ошибка: {message}")
        _close_window()

    def _show_playlists(playlists) -> None:
        state["loading"] = False
        state["playlists"] = list(playlists)
        if not playlists:
            _show_error("Плейлистов не найдено.")
            return
        config = load_config()
        selected_numbers = _initial_selected_numbers(playlists, config.allowed_raw, read_state())
        for playlist in playlists:
            var = tk.BooleanVar(value=playlist.number in selected_numbers)
            state["vars"][playlist.number] = var
            text = f"{playlist.number}. {playlist.name}  ({app.tracks_word(playlist.tracks_total)})"
            check = ttk.Checkbutton(inner, text=text, variable=var, command=_update_hint)
            check.pack(anchor="w", fill="x", padx=6, pady=3)
        status.config(
            text=f"Найдено {app.playlists_word(len(playlists))}. Отметьте те, которые нужно отслеживать и скачивать:"
        )
        btn_all.config(state="normal")
        btn_none.config(state="normal")
        btn_next.config(state="normal")
        _update_hint()
        root.update_idletasks()
        canvas.configure(scrollregion=canvas.bbox("all"))

    def _on_next() -> None:
        if state["loading"] or state["done"] or not state["vars"]:
            return
        chosen = [p for p in state["playlists"] if state["vars"][p.number].get()]
        if not chosen:
            messagebox.showwarning("Ничего не выбрано", "Отметьте хотя бы один плейлист.", parent=root)
            return
        try:
            raw = save_playlist_choice(chosen)
        except OSError as exc:
            messagebox.showerror("Ошибка", f"Не удалось сохранить настройки: {exc}", parent=root)
            return
        state["done"] = True
        result["code"] = 0
        print(f"  Сохранено: {app.playlists_word(len(chosen))} (allowed = {raw}).")
        print("  Если утилита запущена, она проверит выбранные плейлисты в ближайшее время.")
        try:
            messagebox.showinfo(
                "Готово",
                f"Сохранено: {app.playlists_word(len(chosen))}.\n\n"
                f"allowed = {raw}\n\n"
                "Изменения подхватятся автоматически: при следующей проверке "
                "или сразу, если утилита уже запущена.",
                parent=root,
            )
        except Exception:  # noqa: BLE001
            pass
        _close_window()

    btn_next.config(command=_on_next)
    btn_cancel.config(command=_on_cancel)
    root.protocol("WM_DELETE_WINDOW", _on_cancel)
    root.bind("<Return>", lambda _e: _on_next())
    root.bind("<Escape>", lambda _e: _on_cancel())

    def _load_worker() -> None:
        lock = _BrowserLock()
        announced = False
        while not lock.try_acquire():
            if not announced:
                load_queue.put(("waiting", None))
                announced = True
            time.sleep(0.3)
        try:
            playlists, _token = app.load_playlists()
            load_queue.put(("ok", playlists))
        except app.UserCancelled as exc:
            load_queue.put(("error", f"Вход отменён: {exc}"))
        except Exception as exc:  # noqa: BLE001
            load_queue.put(("error", str(exc)))
        finally:
            lock.release()

    def _poll() -> None:
        try:
            while True:
                kind, payload = load_queue.get_nowait()
                if kind == "ok":
                    _show_playlists(payload)
                elif kind == "error":
                    _show_error(str(payload))
                elif kind == "waiting" and state["loading"]:
                    status.config(text="Жду, пока утилита закончит текущую проверку Spotify…")
        except queue.Empty:
            pass
        after_ids["poll"] = None
        if not state["done"]:
            after_ids["poll"] = root.after(150, _poll)

    threading.Thread(target=_load_worker, name="spotify-chooser-loader", daemon=True).start()
    after_ids["poll"] = root.after(150, _poll)
    try:
        root.lift()
        root.attributes("-topmost", True)
        after_ids["topmost"] = root.after(600, lambda: root.attributes("-topmost", False))
    except Exception:  # noqa: BLE001
        pass
    try:
        root.mainloop()
    except KeyboardInterrupt:
        result["code"] = 1
    return result["code"]


# --------------------------------------------------------------------------
# Команды
# --------------------------------------------------------------------------


def is_configured() -> bool:
    return bool(read_setting("allowed", "").strip())


def cmd_start() -> int:
    app.setup_console()
    try:
        import pystray  # noqa: F401
        from PIL import Image  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        print(f"  Не установлены зависимости для трея (pystray, Pillow): {exc}")
        print("  Запустите «Установка.bat» или выполните: pip install -r requirements.txt")
        return 1
    ok, message = start_tray_process()
    if ok:
        print(f"  Spotify Watcher запущен: {message}")
        print("  Иконка — в системном трее. ПКМ по ней: «Сейчас проверить», «Повторить неудачные»,")
        print("  «Остановить», «Перезапустить», «Показать/скрыть окно загрузки», «Открыть папку с музыкой», «Открыть журнал» и «Закрыть».")
        if not autostart_installed() or autostart_disabled_by_windows():
            print("  Автозапуск выключен. Чтобы включить его, запустите «Установка.bat».")
        return 0
    print(f"  Не удалось запустить Spotify Watcher: {message}")
    return 1


def cmd_choose() -> int:
    app.setup_console()
    ensure_settings_file()
    return run_chooser()


def cmd_install_autostart() -> int:
    app.setup_console()
    ok = install_autostart()
    if ok:
        print("  Автозапуск включён: утилита будет запускаться вместе с Windows.")
        print(f"  Команда: {autostart_command()}")
        return 0
    print("  Не удалось включить автозапуск (это возможно только в Windows).")
    return 1


def cmd_uninstall() -> int:
    app.setup_console()
    tray_was, worker_was = stop_running()
    removed = remove_autostart()
    print()
    print("  Удаление Spotify Watcher")
    print(f"  Автозапуск: {'удалён' if removed else 'не был установлен'}")
    print(f"  Трей-приложение: {'остановлено' if tray_was else 'не запущено'}")
    if worker_was:
        print("  Текущая проверка: остановлена")
    print("  Настройки, текстовые файлы, скачанная музыка и сессия Spotify не удалялись.")
    print()
    return 0


def cmd_status() -> int:
    app.setup_console()
    config = load_config()
    state = read_state()
    selected = state.get("selected", {}) if isinstance(state.get("selected"), dict) else {}
    new_songs = parse_songs_file(NEW_SONGS_FILE)
    old_songs = parse_songs_file(OLD_SONGS_FILE)
    downloaded_entries = read_downloaded_entries(DOWNLOADED_SONGS_FILE)
    downloaded = {key for key, fp in downloaded_entries.items() if downloaded_file_ok(fp, config.download_dir)}
    pending = state.get("pending") if isinstance(state.get("pending"), dict) else {}
    failed_state = state.get("failed") if isinstance(state.get("failed"), dict) else {}
    last = state.get("last_result") if isinstance(state.get("last_result"), dict) else {}

    def count(sections: dict) -> int:
        return sum(len(tracks) for tracks in sections.values())

    tray_pid = read_pid_file(LOCK_FILE)
    worker_pid = read_pid_file(WORKER_LOCK_FILE)
    print()
    print("  Spotify Watcher — состояние")
    print(f"  Настроен: {'да' if is_configured() else 'нет'}")
    print(f"  allowed: {config.allowed_raw or '(пусто)'}")
    print(f"  Плейлистов выбрано: {len(selected) if selected else ('все' if state.get('all') else 0)}")
    print(f"  Папка для музыки: {config.download_dir}")
    print(f"  Интервал проверки: {config.interval} сек.")
    print(
        f"  «Новые песни»: {count(new_songs)}; «Старые песни»: {count(old_songs)}; "
        f"«Скачанные песни»: {len(downloaded)} (из {len(downloaded_entries)} записей)"
    )
    print(f"  Осталось скачать (в очереди): {len(pending)}")
    if failed_state:
        print(f"  Нельзя скачать (пропущено): {len(failed_state)} (повторить: меню трея «Повторить неудачные»)")
    rate_until = int(state.get("rate_limited_until") or 0)
    if rate_until > time.time():
        print(f"  Лимит Spotdown до: {datetime.fromtimestamp(rate_until).strftime('%Y-%m-%d %H:%M')}")
    cache = state.get("spotify_cache")
    if isinstance(cache, dict) and cache.get("saved_at"):
        try:
            age = max(0, int(time.time() - float(cache["saved_at"])))
            print(f"  Кэш Spotify: сохранён {_format_duration(age)} назад")
        except (TypeError, ValueError):
            pass
    if last:
        if last.get("error"):
            print(f"  Последняя проверка: {last.get('at', '—')} — ошибка: {last.get('error')}")
        else:
            line = (
                f"  Последняя проверка: {last.get('at', '—')} — новых {last.get('new', 0)}, "
                f"скачано {last.get('downloaded', 0)}, осталось скачать {last.get('pending', 0)}"
            )
            if last.get("duplicates"):
                line += f", дубликатов пропущено {last.get('duplicates')}"
            print(line)
            if last.get("message"):
                print(f"  Примечание: {last['message']}")
    print(f"  Трей-приложение: {'работает (PID ' + str(tray_pid) + ')' if is_pid_running(tray_pid) else 'не запущено'}")
    print(f"  Проверка сейчас: {'идёт (PID ' + str(worker_pid) + ')' if is_pid_running(worker_pid) else 'не идёт'}")
    if autostart_installed() and not autostart_disabled_by_windows():
        autostart_text = "включён"
    elif autostart_installed():
        autostart_text = "выключен (отключён в Диспетчере задач — запустите «Установка.bat»)"
    else:
        autostart_text = "выключен"
    print(f"  Автозапуск: {autostart_text}")
    print(f"  Лог: {LOG_FILE}")
    print(f"  Журнал песен: {ACTIVITY_LOG_FILE}")
    print()
    return 0


def cmd_scan_once() -> int:
    app.setup_console()
    logger = get_logger(console=True)
    summary = scan_once(logger=logger)
    if summary.get("error"):
        return 1
    return 0


def cmd_doctor() -> int:
    """Проверяет окружение, настройки, файлы и доступность сервисов."""
    app.setup_console()
    config = load_config()
    state = read_state()
    problems = 0

    def ok(text: str) -> None:
        print(f"  [OK]   {text}")

    def warn(text: str) -> None:
        print(f"  [!!]   {text}")

    def bad(text: str) -> None:
        nonlocal problems
        problems += 1
        print(f"  [FAIL] {text}")

    print()
    print("  Spotify Watcher — диагностика")
    print(f"  Python: {sys.version.split()[0]} ({sys.executable})")
    for module_name, package in (("playwright", "playwright"), ("requests", "requests"), ("pystray", "pystray"), ("PIL", "Pillow")):
        try:
            __import__(module_name)
            ok(f"Модуль {package} установлен")
        except Exception as exc:  # noqa: BLE001
            bad(f"Модуль {package} не установлен: {exc}")

    if SETTINGS_FILE.exists():
        ok(f"settings.ini найден (allowed = {config.allowed_raw or '—'}, интервал {config.interval} сек., одновременно {config.download_at_once})")
    else:
        bad("settings.ini не найден — запустите «Поменять песни.bat»")
    if not config.allowed_raw.strip():
        warn("allowed пуст — утилита будет ждать выбора плейлистов (это не ошибка)")

    try:
        config.download_dir.mkdir(parents=True, exist_ok=True)
        probe = config.download_dir / f".doctor_probe_{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        ok(f"Папка для музыки доступна для записи: {config.download_dir}")
    except OSError as exc:
        bad(f"Нет доступа на запись в папку музыки {config.download_dir}: {exc}")

    try:
        state_ok = isinstance(read_json(STATE_FILE, {}), dict)
    except Exception as exc:  # noqa: BLE001
        state_ok = False
        bad(f"watcher_state.json повреждён: {exc}")
    if state_ok:
        pending = state.get("pending") if isinstance(state.get("pending"), dict) else {}
        failed_map = state.get("failed") if isinstance(state.get("failed"), dict) else {}
        ok(f"watcher_state.json читается: в очереди {len(pending)}, нельзя скачать {len(failed_map)}")
    if not DOWNLOADED_SONGS_FILE.exists():
        warn("«Скачанные песни.txt» ещё не создан")

    entries = read_downloaded_entries(DOWNLOADED_SONGS_FILE)
    broken = [key for key, fp in entries.items() if not downloaded_file_ok(fp, config.download_dir)]
    if broken:
        warn(f"В «Скачанные песни.txt» {len(broken)} записей без целого mp3 на диске — они будут перекачаны")
    else:
        ok(f"Все записи «Скачанные песни.txt» указывают на целые mp3 ({len(entries)})")

    if internet_available():
        ok("Интернет доступен (Spotify/Spotdown отвечают)")
    else:
        warn("Интернет недоступен или сервисы не отвечают — проверка будет отложена")

    tray_pid = read_pid_file(LOCK_FILE)
    worker_pid = read_pid_file(WORKER_LOCK_FILE)
    browser_pid = read_pid_file(BROWSER_LOCK_FILE)
    print(f"  Трей: {'работает (PID ' + str(tray_pid) + ')' if is_pid_running(tray_pid) else 'не запущен'}")
    print(f"  Проверка: {'идёт (PID ' + str(worker_pid) + ')' if is_pid_running(worker_pid) else 'не идёт'}")
    print(f"  Браузер (выбор плейлистов): {'занят (PID ' + str(browser_pid) + ')' if is_pid_running(browser_pid) else 'свободен'}")
    for path in (LOG_FILE, CONSOLE_LOG_FILE, ACTIVITY_LOG_FILE):
        if path.exists():
            try:
                size_kb = path.stat().st_size / 1024
                print(f"  {path.name}: {size_kb:.0f} КБ")
            except OSError:
                pass
    print()
    if problems:
        print(f"  Найдено проблем: {problems}. Подробности — в watcher.log.")
    else:
        print("  Серьёзных проблем не найдено.")
    print()
    return 1 if problems else 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Spotify Watcher")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--start", action="store_true", help="запустить утилиту (иконка в трее)")
    group.add_argument("--tray", action="store_true", help="трей-приложение (внутренний режим)")
    group.add_argument("--worker", action="store_true", help="одна проверка без окна (внутренний режим)")
    group.add_argument("--scan-once", action="store_true", help="одна проверка с выводом в консоль")
    group.add_argument("--choose", action="store_true", help="выбрать плейлисты в графическом окне")
    group.add_argument("--install-autostart", action="store_true", help="включить автозапуск")
    group.add_argument("--uninstall", action="store_true", help="остановить и убрать из автозапуска")
    group.add_argument("--status", action="store_true", help="показать состояние")
    group.add_argument("--doctor", action="store_true", help="проверить окружение и доступность сервисов")
    args = parser.parse_args(argv)

    if args.tray:
        return run_tray()
    if args.worker:
        return run_worker()
    if args.scan_once:
        return cmd_scan_once()
    if args.choose:
        return cmd_choose()
    if args.install_autostart:
        return cmd_install_autostart()
    if args.uninstall:
        return cmd_uninstall()
    if args.status:
        return cmd_status()
    if args.doctor:
        return cmd_doctor()
    # --start или запуск без аргументов
    return cmd_start()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nОтменено.")
        sys.exit(130)
