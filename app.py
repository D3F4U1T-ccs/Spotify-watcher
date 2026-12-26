#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Exportify -> плейлисты Spotify в терминале и TXT-файле.

Что делает программа:
  1. В фоновом режиме (headless) открывает https://exportify.net/.
  2. Нажимает «Get Started». Если вход в Spotify ещё не выполнялся,
     один раз открывает обычное окно браузера для входа. Если в файле
     .env указаны SPOTIFY_EMAIL и SPOTIFY_PASSWORD, программа сначала
     попробует войти автоматически.
  3. Показывает пронумерованный список плейлистов: название, количество
     треков и ссылку на плейлист.
  4. Спрашивает: взять номера из settings.ini (allowed = 1, 2, 3)
     или выбрать вручную (свой вариант).
  5. Получает треки выбранных плейлистов и перезаписывает один и тот же
     файл playlists.txt рядом со скриптом: плейлист, внутри — песни
     (название и ссылка).
"""

from __future__ import annotations

import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

import requests
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

# --------------------------------------------------------------------------
# Константы
# --------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
PROFILE_DIR = BASE_DIR / ".browser_profile"

EXPORTIFY_URL = "https://exportify.net/"
SPOTIFY_API = "https://api.spotify.com/v1"

HEADLESS_WAIT_SECONDS = 25
try:
    LOGIN_WAIT_SECONDS = max(5, int(os.environ.get("EXPORTIFY_LOGIN_WAIT", "600")))  # 10 минут на вход вручную
except ValueError:
    LOGIN_WAIT_SECONDS = 600
HTTP_TIMEOUT = 30

# --------------------------------------------------------------------------
# Цвета и консоль
# --------------------------------------------------------------------------

if os.name == "nt":
    os.system("")  # включает ANSI-цвета в командной строке Windows
    try:
        import ctypes

        ctypes.windll.kernel32.SetConsoleTitleW("Exportify — плейлисты Spotify")
    except Exception:
        pass

USE_COLOR = bool(getattr(sys.stdout, "isatty", lambda: False)()) and not os.environ.get("NO_COLOR")


def paint(code: str, text: str) -> str:
    if not USE_COLOR:
        return text
    return f"\033[{code}m{text}\033[0m"


def bold(text: str) -> str:
    return paint("1", text)


def dim(text: str) -> str:
    return paint("2", text)


def red(text: str) -> str:
    return paint("31", text)


def green(text: str) -> str:
    return paint("32", text)


def yellow(text: str) -> str:
    return paint("33", text)


def cyan(text: str) -> str:
    return paint("36", text)


def setup_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def clear_screen() -> None:
    if sys.stdout.isatty():
        os.system("cls" if os.name == "nt" else "clear")


def plural(n: int, forms: tuple[str, str, str]) -> str:
    """plural(5, ('трек', 'трека', 'треков')) -> 'треков'"""
    n = abs(n) % 100
    n1 = n % 10
    if 11 <= n <= 19:
        return forms[2]
    if n1 == 1:
        return forms[0]
    if 2 <= n1 <= 4:
        return forms[1]
    return forms[2]


def tracks_word(n: int) -> str:
    return f"{n} {plural(n, ('трек', 'трека', 'треков'))}"


def playlists_word(n: int) -> str:
    return f"{n} {plural(n, ('плейлист', 'плейлиста', 'плейлистов'))}"


def songs_word(n: int) -> str:
    return f"{n} {plural(n, ('песня', 'песни', 'песен'))}"


# --------------------------------------------------------------------------
# Ошибки
# --------------------------------------------------------------------------


class UserCancelled(Exception):
    pass


class TokenExpired(Exception):
    pass


class ApiError(Exception):
    pass


# --------------------------------------------------------------------------
# Модели данных
# --------------------------------------------------------------------------


@dataclass
class Playlist:
    number: int          # номер в общем списке (с 1)
    name: str
    url: str
    tracks_total: int
    kind: str            # "playlist" | "liked" | "albums"
    playlist_id: str


@dataclass
class Track:
    name: str
    artists: str
    url: str


# --------------------------------------------------------------------------
# Браузер: открытие Exportify
# --------------------------------------------------------------------------


def launch_browser(playwright, headless: bool):
    """Запускает Chrome с отдельным профилем в папке проекта.

    Профиль хранит сессию Spotify, поэтому вход нужен только один раз.
    """
    options = dict(
        user_data_dir=str(PROFILE_DIR),
        headless=headless,
        locale="ru-RU",
        viewport={"width": 1280, "height": 860},
        args=[
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-blink-features=AutomationControlled",
            "--disable-features=Translate",
        ],
        ignore_default_args=["--enable-automation"],
    )
    try:
        return playwright.chromium.launch_persistent_context(channel="chrome", **options)
    except PlaywrightError as exc:
        message = str(exc)
        if (
            "is not found" in message
            or "Executable doesn't exist" in message
            or "Chromium distribution" in message
        ):
            # Chrome не установлен — пробуем встроенный Chromium от Playwright.
            return playwright.chromium.launch_persistent_context(**options)
        raise


def rows_count(page) -> int:
    try:
        return page.locator("#playlists tbody tr").count()
    except PlaywrightError:
        return 0


def click_get_started(page) -> bool:
    """Нажимает кнопку «Get Started», если она видна."""
    try:
        button = page.locator("#loginButton")
        if button.count() and button.first.is_visible():
            button.first.click()
            return True
    except PlaywrightError:
        pass
    try:
        fallback = page.get_by_role("button", name=re.compile("Get Started", re.I)).first
        if fallback.is_visible():
            fallback.click()
            return True
    except PlaywrightError:
        pass
    return False


def is_login_page(page) -> bool:
    """Определяет страницу входа Spotify."""
    try:
        url = page.url or ""
    except PlaywrightError:
        return False
    if "accounts.spotify.com" not in url:
        return False
    path = url.split("accounts.spotify.com", 1)[1].split("?", 1)[0].lower()
    return "/login" in path or "/signup" in path or "/error" in path


def error_text(page) -> str:
    try:
        block = page.locator("#error")
        if block.count():
            return block.first.inner_text().strip()
    except PlaywrightError:
        pass
    return ""


def wait_for_state(page, timeout_seconds: int, detect_login: bool) -> str:
    """Ждёт загрузки таблицы Exportify.

    Возвращает: "ready" | "login" | "error" | "closed" | "timeout".
    """
    deadline = time.monotonic() + timeout_seconds
    login_seen_at = 0.0
    while time.monotonic() < deadline:
        try:
            if page.is_closed():
                return "closed"
        except PlaywrightError:
            return "closed"
        try:
            if rows_count(page) > 0:
                page.wait_for_timeout(400)
                return "ready"
            if detect_login and is_login_page(page):
                # Не спешим: при живых cookie Spotify может на секунду
                # показать страницу accounts.spotify.com и сразу вернуть
                # на Exportify. Считаем вход нужным, только если страница
                # входа держится несколько секунд.
                now = time.monotonic()
                if login_seen_at == 0.0:
                    login_seen_at = now
                elif now - login_seen_at >= 2.5:
                    return "login"
            else:
                login_seen_at = 0.0
            if error_text(page):
                return "error"
        except PlaywrightError:
            pass  # страница сейчас переходит на другой адрес
        try:
            page.wait_for_timeout(350)
        except PlaywrightError:
            return "closed"
    return "timeout"


SCRAPE_JS = """
() => {
    const rows = Array.from(document.querySelectorAll('#playlists tbody tr'));
    return rows.map(tr => {
        const tds = tr.querySelectorAll('td');
        const link = tds[1] ? tds[1].querySelector('a') : null;
        return {
            name: link ? link.textContent.trim() : (tds[1] ? tds[1].textContent.trim() : ''),
            url: link ? link.href : '',
            tracks: tds[3] ? tds[3].textContent.trim() : ''
        };
    });
}
"""


def classify_playlist(url: str, name: str) -> tuple[str, str]:
    if "/collection/tracks" in url:
        return "liked", "liked_songs"
    if "/collection/albums" in url:
        return "albums", "saved_albums"
    match = re.search(r"/playlist/([A-Za-z0-9]+)", url)
    if match:
        return "playlist", match.group(1)
    return "playlist", ""


def scrape_playlists(page) -> list[Playlist]:
    raw = page.evaluate(SCRAPE_JS)
    playlists: list[Playlist] = []
    for index, item in enumerate(raw, start=1):
        name = (item.get("name") or "").strip() or "Без названия"
        url = (item.get("url") or "").strip()
        # «1,234 tracks» / «1 234» / «1.234» — убираем разделители разрядов,
        # иначе re.search(r"\d+") превращал 1,234 в 1.
        digits = re.sub(r"\D", "", item.get("tracks") or "")
        total = int(digits) if digits else 0
        kind, playlist_id = classify_playlist(url, name)
        playlists.append(
            Playlist(
                number=index,
                name=name,
                url=url,
                tracks_total=total,
                kind=kind,
                playlist_id=playlist_id,
            )
        )
    return playlists


def read_access_token(page) -> str:
    try:
        token = page.evaluate("() => localStorage.getItem('access_token')")
    except PlaywrightError:
        token = None
    return token or ""


# --------------------------------------------------------------------------
# Необязательный автоматический вход по логину/паролю из .env
# --------------------------------------------------------------------------


def load_env() -> dict[str, str]:
    """Читает KEY=VALUE из файла .env рядом со скриптом (плюс переменные окружения)."""
    values: dict[str, str] = {}
    env_path = BASE_DIR / ".env"
    try:
        if env_path.exists():
            for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.lower().startswith("export "):
                    line = line[7:].strip()
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                    value = value[1:-1]
                values[key] = value
    except OSError:
        pass
    for key in ("SPOTIFY_EMAIL", "SPOTIFY_PASSWORD"):
        if os.environ.get(key):
            values[key] = os.environ[key]
    return values


def _click_first_visible(page, selectors: list[str]) -> bool:
    for selector in selectors:
        try:
            locator = page.locator(selector)
            for index in range(min(locator.count(), 4)):
                candidate = locator.nth(index)
                if candidate.is_visible():
                    candidate.click()
                    return True
        except PlaywrightError:
            continue
    return False


EMAIL_INPUT_SELECTORS = (
    "input[data-testid='login-username'], input#username, input#login-username, "
    "input[name='username'], input[autocomplete='username'], input[type='email']"
)
PASSWORD_INPUT_SELECTORS = (
    "input#login-password, input[data-testid='login-password'], input[type='password'], "
    "input[name='password'], input[autocomplete='current-password']"
)
LOGIN_BUTTON_SELECTORS = [
    "button[data-testid='login-button']",
    "#login-btn",
    "button[type='submit']",
]


def is_challenge_page(page) -> bool:
    """True, если Spotify показывает проверку «я не робот» (reCAPTCHA и т. п.)."""
    try:
        url = (page.url or "").lower()
    except PlaywrightError:
        return False
    if "challenge.spotify.com" in url or "recaptcha" in url:
        return True
    try:
        frames = page.locator("iframe[src*='recaptcha'], iframe[src*='hcaptcha'], iframe[title*='recaptcha' i]")
        return frames.count() > 0
    except PlaywrightError:
        return False


def _password_input_visible(page) -> bool:
    try:
        locator = page.locator(PASSWORD_INPUT_SELECTORS).first
        return locator.count() > 0 and locator.is_visible()
    except PlaywrightError:
        return False


def _submit_password(page, password: str) -> bool:
    try:
        password_input = page.locator(PASSWORD_INPUT_SELECTORS).first
        password_input.fill(password)
        if not _click_first_visible(page, LOGIN_BUTTON_SELECTORS):
            password_input.press("Enter")
        return True
    except PlaywrightError:
        return False


def auto_login(page, email: str, password: str, allow_challenge_wait: bool = False) -> str:
    """Пробует войти в Spotify по email/паролю из .env.

    Возвращает статус:
      "submitted"          — пароль введён и отправлен;
      "challenge"          — Spotify показал проверку «я не робот»;
      "challenge_timeout"  — проверку не прошли за отведённое время;
      "no_password"        — поле пароля не появилось (например, вход через Google);
      "moved"              — открылась другая страница (Google, 2FA и т. п.);
      "no_form"            — форма входа не найдена.
    При allow_challenge_wait=True ждёт, пока пользователь пройдёт проверку
    в открытом окне, и затем сам подставляет пароль.
    """
    try:
        email_input = page.locator(EMAIL_INPUT_SELECTORS).first
        email_input.wait_for(state="visible", timeout=8000)
    except PlaywrightError:
        return "no_form"

    try:
        email_input.fill(email)
        if not _click_first_visible(page, LOGIN_BUTTON_SELECTORS):
            email_input.press("Enter")
    except PlaywrightError:
        return "no_form"

    if not password:
        return "no_password"

    # Ждём, что появится после ввода email: поле пароля, капча или другая страница.
    deadline = time.monotonic() + 10
    saw_challenge = False
    while time.monotonic() < deadline:
        try:
            if _password_input_visible(page):
                return "submitted" if _submit_password(page, password) else "no_password"
            if is_challenge_page(page):
                saw_challenge = True
                break
            url = page.url or ""
            if "accounts.spotify.com" not in url and "challenge.spotify.com" not in url:
                return "moved"
        except PlaywrightError:
            pass
        try:
            page.wait_for_timeout(400)
        except PlaywrightError:
            return "moved"

    if not saw_challenge:
        try:
            if _password_input_visible(page):
                return "submitted" if _submit_password(page, password) else "no_password"
            if is_challenge_page(page):
                saw_challenge = True
        except PlaywrightError:
            pass
    if not saw_challenge:
        return "no_password"
    if not allow_challenge_wait:
        return "challenge"

    # Пользователь проходит проверку в открытом окне; ждём поле пароля.
    print()
    print(yellow("      Spotify просит подтвердить, что вы не робот."))
    print(yellow("      Пройдите проверку в открытом окне — после неё пароль из .env"))
    print(yellow("      подставится автоматически (или завершите вход вручную)."))
    print()
    sys.stdout.flush()

    challenge_deadline = time.monotonic() + max(30, min(LOGIN_WAIT_SECONDS, 300))
    while time.monotonic() < challenge_deadline:
        try:
            if _password_input_visible(page):
                return "submitted" if _submit_password(page, password) else "no_password"
            if is_challenge_page(page):
                pass  # проверка ещё идёт
            else:
                url = page.url or ""
                if "accounts.spotify.com" in url and "/login" in url:
                    pass  # вернулись на форму входа — ждём поле пароля
                else:
                    return "moved"  # Google, 2FA, сразу Exportify и т. п.
        except PlaywrightError:
            pass
        try:
            page.wait_for_timeout(500)
        except PlaywrightError:
            return "moved"
    return "challenge_timeout"


def load_playlists(on_login_required: Optional[Callable[[], None]] = None) -> tuple[list[Playlist], str]:
    """Открывает Exportify и возвращает (плейлисты, access_token).

    on_login_required вызывается перед открытием видимого окна входа в Spotify
    (чтобы трей мог показать уведомление «нужен вход»).
    """
    with sync_playwright() as playwright:
        # ---------- Попытка 1: фоновый режим ----------
        print(bold("[1/3] Открываю Exportify в фоновом режиме..."))
        context = launch_browser(playwright, headless=True)
        state = "timeout"
        last_url = ""
        playlists: list[Playlist] = []
        token = ""
        auto_attempted = False
        auto_status = ""
        credentials = load_env()
        env_email = credentials.get("SPOTIFY_EMAIL", "").strip()
        env_password = credentials.get("SPOTIFY_PASSWORD", "")
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(EXPORTIFY_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(1500)
            if rows_count(page) == 0 and click_get_started(page):
                print("      Нажимаю «Get Started»...")
            state = wait_for_state(page, HEADLESS_WAIT_SECONDS, detect_login=True)

            # Если в .env есть логин/пароль — пробуем войти прямо в фоне, без окна.
            if state == "login" and env_email:
                print("      Пробую войти автоматически по данным из .env (без окна)...")
                sys.stdout.flush()
                auto_attempted = True
                auto_status = auto_login(page, env_email, env_password, allow_challenge_wait=False)
                if auto_status == "submitted":
                    deadline = time.monotonic() + 12
                    while time.monotonic() < deadline:
                        try:
                            if rows_count(page) > 0 or not is_login_page(page):
                                break
                            page.wait_for_timeout(400)
                        except PlaywrightError:
                            break
                    state = "ready" if rows_count(page) > 0 else wait_for_state(page, 15, detect_login=True)
                else:
                    state = "login"

            last_url = page.url
            if state == "ready":
                playlists = scrape_playlists(page)
                token = read_access_token(page)
        finally:
            context.close()

        if state == "ready":
            if not token:
                raise RuntimeError("Exportify загрузил плейлисты, но не удалось получить токен доступа.")
            print(green(f"      Готово: найдено {playlists_word(len(playlists))}."))
            return playlists, token

        if state == "closed":
            raise RuntimeError("Окно браузера было закрыто до завершения загрузки. Попробуйте ещё раз.")
        if state == "error":
            raise RuntimeError("Exportify вернул ошибку. Перезапустите программу чуть позже.")

        needs_login = (
            state == "login"
            or auto_attempted
            or (state == "timeout" and ("accounts.spotify.com" in last_url or "accounts.google.com" in last_url))
        )
        if not needs_login:
            raise RuntimeError(
                "Exportify не загрузил список плейлистов за отведённое время.\n"
                f"Адрес страницы: {last_url or 'неизвестно'}\n"
                "Проверьте подключение к интернету и попробуйте ещё раз."
            )

        # ---------- Попытка 2: вход в Spotify в обычном окне ----------
        if on_login_required is not None:
            try:
                on_login_required()
            except Exception:  # noqa: BLE001
                pass
        if auto_status == "challenge":
            print(yellow("      Spotify просит подтвердить, что вы не робот — открываю окно для входа."))
        elif auto_attempted:
            print(yellow("      Автоматический вход в фоне не удался — открываю окно для входа."))
        else:
            print(yellow("      Вход в Spotify ещё не выполнен — открываю окно браузера для входа."))
        context = launch_browser(playwright, headless=False)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(EXPORTIFY_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(1500)
            if rows_count(page) == 0:
                click_get_started(page)

            print()
            print(bold("=" * 70))
            print(bold("  ВХОД В SPOTIFY (нужен только один раз)"))
            print("=" * 70)
            print("  Если автоматический вход не сработает — войдите в открытом окне:")
            print("  по email/паролю или кнопкой «Continue with Google»")
            print("  («Google ile devam et»).")
            print()
            print("  Это нужно сделать только один раз — браузер запомнит вход.")
            print("  После входа окно закроется автоматически, а список")
            print("  плейлистов появится здесь, в командной строке.")
            print("=" * 70)
            print()

            if env_email:
                print("      Пробую войти автоматически с данными из .env...")
                sys.stdout.flush()
                status = auto_login(page, env_email, env_password, allow_challenge_wait=True)
                if status == "submitted":
                    for _ in range(16):
                        try:
                            page.wait_for_timeout(500)
                            if rows_count(page) > 0 or not is_login_page(page):
                                break
                        except PlaywrightError:
                            break
                    else:
                        print(yellow("      Автоматический вход не завершён: неверный пароль или 2FA."))
                        print(yellow("      Завершите вход вручную в открытом окне."))
                elif status == "challenge_timeout":
                    print(yellow("      Проверка «я не робот» не пройдена — завершите вход вручную в открытом окне."))
                elif status == "moved":
                    print(yellow("      Открылась другая страница входа (например, Google) — завершите вход вручную."))
                elif status == "no_password":
                    print(yellow("      Spotify не запросил пароль (возможно, аккаунт входит через Google)."))
                    print(yellow("      Войдите вручную в открытом окне."))
                else:
                    print(yellow("      Не удалось подставить логин/пароль — войдите вручную в открытом окне."))
            else:
                print(dim("  Подсказка: логин и пароль Spotify можно указать в файле .env —"))
                print(dim("  тогда программа попробует войти автоматически (необязательно)."))
            print()
            print(dim("  Ожидаю вход... (можно закрыть окно, чтобы отменить)"))
            sys.stdout.flush()

            state = wait_for_state(page, LOGIN_WAIT_SECONDS, detect_login=False)
            if state == "closed":
                raise UserCancelled("Окно входа закрыто — вход не выполнен.")
            if state == "error":
                raise RuntimeError("Exportify вернул ошибку после входа. Попробуйте ещё раз.")
            if state != "ready":
                minutes = max(1, LOGIN_WAIT_SECONDS // 60)
                raise RuntimeError(
                    f"Не дождался загрузки плейлистов после входа (прошло {minutes} мин.).\n"
                    "Запустите программу ещё раз — вход уже должен сохраниться."
                )
            playlists = scrape_playlists(page)
            token = read_access_token(page)
        finally:
            context.close()

        if not token:
            raise RuntimeError("Не удалось получить токен доступа Spotify. Запустите программу ещё раз.")
        print(green(f"      Вход выполнен. Найдено {playlists_word(len(playlists))}."))
        return playlists, token


# --------------------------------------------------------------------------
# Spotify API: треки выбранных плейлистов
# --------------------------------------------------------------------------


class SpotifyClient:
    def __init__(self, token: str):
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": "ExportifyTerminal/1.0",
            }
        )

    def get(self, url: str, params: Optional[dict] = None, retries: int = 6) -> dict:
        if url.startswith("/"):
            url = SPOTIFY_API + url
        last_error = "неизвестная ошибка"
        for attempt in range(retries):
            try:
                response = self.session.get(url, params=params, timeout=HTTP_TIMEOUT)
            except requests.RequestException as exc:
                last_error = f"сетевая ошибка: {exc.__class__.__name__}"
                time.sleep(1.5 * (attempt + 1))
                continue

            if response.status_code == 200:
                return response.json()
            if response.status_code == 401:
                raise TokenExpired()
            if response.status_code == 429:
                try:
                    wait = int(float(response.headers.get("Retry-After", "3")))
                except ValueError:
                    wait = 3
                time.sleep(min(max(wait, 1), 60))
                last_error = "слишком много запросов (429)"
                continue
            if response.status_code in (500, 502, 503, 504):
                last_error = f"сервер Spotify временно недоступен ({response.status_code})"
                time.sleep(1.5 * (attempt + 1))
                continue
            if response.status_code == 403:
                raise ApiError("доступ запрещён (403)")
            if response.status_code == 404:
                raise ApiError("не найдено (404)")
            raise ApiError(f"HTTP {response.status_code}")
        raise ApiError(last_error)


def make_track(obj: Optional[dict], fallback_url: str = "") -> Optional[Track]:
    """Преобразует объект трека Spotify в Track. Возвращает None для пустых записей."""
    if not obj:
        return None
    name = (obj.get("name") or "").strip() or "Без названия"
    artists = ", ".join(
        a.get("name", "").strip() for a in (obj.get("artists") or []) if a.get("name")
    )
    if not artists and obj.get("show"):
        artists = (obj["show"].get("publisher") or obj["show"].get("name") or "").strip()
    url = ((obj.get("external_urls") or {}).get("spotify") or "").strip()
    if not url and obj.get("id") and not obj.get("is_local"):
        kind = "episode" if obj.get("type") == "episode" else "track"
        url = f"https://open.spotify.com/{kind}/{obj['id']}"
    if not url:
        url = fallback_url
    return Track(name=name, artists=artists, url=url)


def fetch_paged_tracks(client: SpotifyClient, url: str, limit: int) -> list[Track]:
    """Загружает треки постранично: /playlists/{id}/tracks или /me/tracks."""
    tracks: list[Track] = []
    offset = 0
    total: Optional[int] = None
    while total is None or offset < total:
        data = client.get(url, params={"limit": limit, "offset": offset})
        total = int(data.get("total") or 0)
        items = data.get("items") or []
        if not items:
            break
        for item in items:
            if not item:
                continue
            if "track" in item:
                track_obj = item.get("track")
            elif "item" in item:
                track_obj = item.get("item")
            else:
                track_obj = item
            track = make_track(track_obj)
            if track:
                tracks.append(track)
        offset += len(items)
        if len(items) < limit and offset >= total:
            break
        time.sleep(0.12)
    return tracks


def fetch_liked_tracks(client: SpotifyClient) -> list[Track]:
    return fetch_paged_tracks(client, "/me/tracks", limit=50)


def fetch_saved_album_tracks(client: SpotifyClient) -> list[Track]:
    """Треки из сохранённых альбомов (псевдо-плейлист Exportify «Saved Albums»)."""
    tracks: list[Track] = []
    offset = 0
    limit = 50
    while True:
        data = client.get("/me/albums", params={"limit": limit, "offset": offset})
        items = data.get("items") or []
        total = int(data.get("total") or 0)
        if not items:
            break
        for saved in items:
            if not saved:
                continue
            album = saved.get("album") or {}
            album_tracks = album.get("tracks") or {}
            simple_tracks = list(album_tracks.get("items") or [])
            next_url = album_tracks.get("next")
            while next_url:
                page_data = client.get(next_url)
                simple_tracks.extend(page_data.get("items") or [])
                next_url = page_data.get("next")
                time.sleep(0.12)
            for simple in simple_tracks:
                if not simple:
                    continue
                track_id = simple.get("id")
                fallback = f"https://open.spotify.com/track/{track_id}" if track_id else ""
                track = make_track(simple, fallback_url=fallback)
                if track:
                    tracks.append(track)
            time.sleep(0.12)
        offset += len(items)
        if offset >= total:
            break
    return tracks


def fetch_tracks_for_playlist(client: SpotifyClient, playlist: Playlist) -> list[Track]:
    if playlist.kind == "liked":
        return fetch_liked_tracks(client)
    if playlist.kind == "albums":
        return fetch_saved_album_tracks(client)
    if not playlist.playlist_id:
        raise ApiError("не удалось определить ID плейлиста из ссылки")
    return fetch_paged_tracks(client, f"/playlists/{playlist.playlist_id}/tracks", limit=100)


# --------------------------------------------------------------------------
# Настройки (settings.ini) и выбор плейлистов
# --------------------------------------------------------------------------

SETTINGS_FILE = BASE_DIR / "settings.ini"


def atomic_write_text(path: Path, text: str, retries: int = 8) -> None:
    """Атомарно пишет текст: временный файл + os.replace (с повторами для Windows).

    Нужна, чтобы другие процессы никогда не увидели пустой или недописанный
    settings.ini / watcher_state.json.
    """
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    last_error: Optional[OSError] = None
    try:
        tmp.write_text(text, encoding="utf-8")
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    for attempt in range(retries):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:
            last_error = exc
            time.sleep(0.05 * (attempt + 1))
        except OSError as exc:
            last_error = exc
            break
    try:
        tmp.unlink()
    except OSError:
        pass
    if last_error is not None:
        raise last_error


SETTINGS_HEADER = (
    "# Настройки Exportify.\n"
    "# allowed — номера плейлистов из списка программы, которые сохранять в playlists.txt.\n"
    "# Пример: allowed = 1, 2, 3\n"
    "# Можно написать: allowed = all — тогда сохраняются все плейлисты.\n"
)


def ensure_settings_file() -> None:
    if not SETTINGS_FILE.exists():
        try:
            atomic_write_text(SETTINGS_FILE, SETTINGS_HEADER + "allowed =\n")
        except OSError:
            pass


def read_allowed_value() -> str:
    """Возвращает значение allowed из settings.ini (или пустую строку)."""
    if not SETTINGS_FILE.exists():
        return ""
    try:
        text = SETTINGS_FILE.read_text(encoding="utf-8-sig")
    except OSError:
        return ""
    value = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        match = re.match(r"^allowed\s*[:=]\s*(.*)$", line, re.IGNORECASE)
        if match:
            value = re.split(r"\s+[#;]", match.group(1), maxsplit=1)[0].strip()
    return value


def parse_number_specs(tokens: list[str], total: int) -> tuple[list[int], list[str]]:
    numbers: list[int] = []
    bad: list[str] = []
    for token in tokens:
        token = token.strip()
        if not token:
            continue
        range_match = re.fullmatch(r"(\d+)\s*[-–—.]{1,2}\s*(\d+)", token)
        if range_match:
            start, end = int(range_match.group(1)), int(range_match.group(2))
            if start > end:
                start, end = end, start
            if start < 1 or end > total:
                bad.append(token)
                continue
            numbers.extend(range(start, end + 1))
            continue
        if re.fullmatch(r"\d+", token):
            number = int(token)
            if 1 <= number <= total:
                numbers.append(number)
            else:
                bad.append(token)
            continue
        bad.append(token)
    # убираем повторы, сохраняя порядок
    unique: list[int] = []
    seen: set[int] = set()
    for number in numbers:
        if number not in seen:
            seen.add(number)
            unique.append(number)
    return unique, bad


def parse_allowed(value: str, total: int) -> tuple[list[int], list[str], bool]:
    """Разбирает значение allowed. Возвращает (номера, неизвестные токены, флаг all)."""
    cleaned = value.strip().lower().replace("ё", "е")
    if not cleaned:
        return [], [], False
    if cleaned in ("all", "все"):
        return list(range(1, total + 1)), [], True
    cleaned = cleaned.strip("[](){}")
    cleaned = cleaned.replace(",", " ").replace(";", " ")
    numbers, bad = parse_number_specs(cleaned.split(), total)
    return sorted(numbers), bad, False


def save_allowed(numbers: list[int]) -> None:
    """Записывает allowed = 1, 2, 3 в settings.ini (остальные строки сохраняются)."""
    line = "allowed = " + ", ".join(str(number) for number in numbers)
    lines: list[str] = []
    if SETTINGS_FILE.exists():
        try:
            lines = SETTINGS_FILE.read_text(encoding="utf-8-sig").splitlines()
        except OSError:
            lines = []
    replaced = False
    for index, raw_line in enumerate(lines):
        if re.match(r"^\s*allowed\s*[:=]", raw_line, re.IGNORECASE):
            lines[index] = line
            replaced = True
            break
    if not replaced:
        if not lines:
            lines = SETTINGS_HEADER.rstrip("\n").splitlines()
        lines.append(line)
    try:
        atomic_write_text(SETTINGS_FILE, "\n".join(lines).rstrip("\n") + "\n")
    except OSError as exc:
        print(yellow(f"  Не удалось сохранить settings.ini: {exc}"))


def render_playlists(playlists: list[Playlist]) -> None:
    clear_screen()
    print(bold("=" * 78))
    print(bold("  EXPORTIFY — ВАШИ ПЛЕЙЛИСТЫ SPOTIFY"))
    print(bold("=" * 78))
    print(f"  Найдено: {playlists_word(len(playlists))}")
    print()
    for playlist in playlists:
        count = dim(f"({tracks_word(playlist.tracks_total)})")
        print(f"  [{playlist.number:>3}] {bold(playlist.name)}  {count}")
        if playlist.url:
            print("        " + dim("Ссылка: ") + cyan(playlist.url))
    print()


def _shorten(text: str, limit: int = 70) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def ask_use_settings(configured: list[int], all_flag: bool) -> Optional[bool]:
    """Спрашивает: использовать список из settings.ini или выбрать вручную.

    True — из настроек, False — вручную, None — выход.
    """
    listing = _shorten(", ".join(str(number) for number in configured))
    print(bold("  В settings.ini выбраны плейлисты: ") + green(listing) + (dim("  (all)") if all_flag else ""))
    print()
    print("  " + bold("1") + " / Enter — использовать список из settings.ini")
    print("  " + bold("2") + "         — выбрать вручную (свой вариант)")
    print("  " + bold("q") + "         — выход")
    print()
    while True:
        try:
            raw = input(bold("Ваш выбор > ")).strip().lower().replace("ё", "е")
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        if raw in ("", "1", "да", "д", "y", "yes", "settings", "настройки"):
            return True
        if raw in ("2", "свой", "свой вариант", "вручную", "manual", "custom", "м"):
            return False
        if raw in ("q", "quit", "exit", "выход", "отмена"):
            return None
        print(yellow("  Введите 1 (из настроек), 2 (вручную) или q (выход)."))
        print()


def ask_manual(playlists: list[Playlist]) -> Optional[list[int]]:
    """Ручной выбор номеров плейлистов. Возвращает отсортированный список или None."""
    total = len(playlists)
    print()
    print(bold("  Свой вариант — какие плейлисты сохранить?"))
    print(dim("  Введите номера через пробел или запятую (например: 1 2 3 12)."))
    print(dim("  Можно диапазон: 3-7. «все» / «all» — все плейлисты. «q» — выход."))
    print()
    while True:
        try:
            raw = input(bold("Номера плейлистов > ")).strip().lower().replace("ё", "е")
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        if raw in ("q", "quit", "exit", "выход", "отмена"):
            return None
        if raw in ("все", "all"):
            return list(range(1, total + 1))
        cleaned = raw.replace(",", " ").replace(";", " ")
        tokens = cleaned.split()
        if not tokens:
            print(yellow("  Введите хотя бы один номер."))
            print()
            continue
        numbers, bad = parse_number_specs(tokens, total)
        if bad:
            print(yellow(f"  Не понял или нет таких номеров: {' '.join(bad)}. Всего плейлистов: {total}."))
            print()
            continue
        return sorted(numbers)


# --------------------------------------------------------------------------
# Сохранение TXT (один и тот же файл playlists.txt)
# --------------------------------------------------------------------------

EXPORT_FILE_NAME = "playlists.txt"


def build_export_data(
    chosen: list[Playlist],
    results: dict[int, tuple[list[Track], Optional[str]]],
) -> dict:
    """Собирает данные: { "Название плейлиста": [ {"name": ..., "url": ...}, ... ] }."""
    data: dict[str, list[dict[str, str]]] = {}
    name_counts: dict[str, int] = {}
    for playlist in chosen:
        key = playlist.name
        if key in data:
            count = name_counts.get(key, 1) + 1
            while f"{playlist.name} ({count})" in data:
                count += 1
            name_counts[key] = count
            key = f"{playlist.name} ({count})"
        else:
            name_counts.setdefault(key, 1)
        tracks, _error = results.get(playlist.number, ([], "данные не получены"))
        songs: list[dict[str, str]] = []
        for track in tracks:
            if not track.url:
                continue
            songs.append(
                {
                    "name": f"{track.artists} — {track.name}" if track.artists else track.name,
                    "url": track.url,
                }
            )
        data[key] = songs
    return data


def render_txt(data: dict) -> str:
    """Превращает данные в читаемый текст: [Плейлист], ниже песни и ссылки."""
    blocks: list[str] = []
    for playlist_name, songs in data.items():
        lines = [f"[{playlist_name}]"]
        for index, song in enumerate(songs, start=1):
            lines.append(f"{index}. {song['name']}")
            lines.append(f"   {song['url']}")
        blocks.append("\r\n".join(lines))
    if not blocks:
        return ""
    return "\r\n\r\n".join(blocks) + "\r\n"


def save_txt(data: dict) -> Path:
    """Всегда перезаписывает один и тот же файл playlists.txt рядом со скриптом."""
    path = BASE_DIR / EXPORT_FILE_NAME
    with open(path, "w", encoding="utf-8-sig", newline="") as handle:
        handle.write(render_txt(data))
    return path


# --------------------------------------------------------------------------
# Главная функция
# --------------------------------------------------------------------------


def print_intro() -> None:
    print()
    print(bold("=" * 78))
    print(bold("  Exportify → плейлисты Spotify в терминале и TXT"))
    print(bold("=" * 78))
    print()


def main() -> int:
    setup_console()
    print_intro()

    # 1. Получаем плейлисты через Exportify
    try:
        playlists, token = load_playlists()
    except UserCancelled as exc:
        print()
        print(yellow(f"Отменено: {exc}"))
        return 1
    except PlaywrightError as exc:
        message = str(exc)
        if "ProcessSingleton" in message or "already in use" in message.lower() or "user data directory is already in use" in message.lower():
            print(red("\nПрофиль браузера занят другим запуском программы. Закройте предыдущее окно и попробуйте снова."))
        else:
            print(red(f"\nОшибка браузера: {message}"))
        return 1
    except Exception as exc:
        print(red(f"\nОшибка: {exc}"))
        return 1

    if not playlists:
        print(yellow("Плейлистов не найдено — сохранять нечего."))
        return 0

    # 2. Выбор плейлистов: список из settings.ini или свой вариант
    ensure_settings_file()
    render_playlists(playlists)

    raw_allowed = read_allowed_value()
    allowed, bad_values, all_flag = parse_allowed(raw_allowed, len(playlists))
    if bad_values:
        print(yellow(f"  В settings.ini пропущены неизвестные значения: {', '.join(bad_values)}"))
        print()

    manual = False
    chosen_numbers: Optional[list[int]] = None
    if allowed:
        use_settings = ask_use_settings(allowed, all_flag)
        if use_settings is None:
            print()
            print(yellow("Выход без сохранения — TXT-файл не создан."))
            return 0
        if use_settings:
            chosen_numbers = allowed
        else:
            manual = True
            chosen_numbers = ask_manual(playlists)
    else:
        if raw_allowed.strip():
            print(yellow("  В settings.ini не осталось корректных номеров — выберите плейлисты вручную."))
        else:
            print(dim("  settings.ini пока пуст — выберите плейлисты вручную,"))
            print(dim("  и они автоматически запишутся в настройки."))
        manual = True
        chosen_numbers = ask_manual(playlists)

    if chosen_numbers is None:
        print()
        print(yellow("Выход без сохранения — TXT-файл не создан."))
        return 0

    if manual:
        save_allowed(chosen_numbers)
        print(green(f"  settings.ini обновлён: allowed = {', '.join(str(n) for n in chosen_numbers)}"))

    numbers_set = set(chosen_numbers)
    chosen = [playlist for playlist in playlists if playlist.number in numbers_set]
    if not chosen:
        print(yellow("Ничего не выбрано — TXT-файл не создан."))
        return 0

    print()
    print(bold(f"  Выбрано: {', '.join(str(p.number) for p in chosen)}") + dim(f"  ({playlists_word(len(chosen))})"))

    # 3. Загружаем треки выбранных плейлистов
    print()
    print(bold(f"[2/3] Получаю треки для выбранных плейлистов ({len(chosen)})..."))
    client = SpotifyClient(token)
    results: dict[int, tuple[list[Track], Optional[str]]] = {}
    token_dead = False

    for position, playlist in enumerate(chosen, start=1):
        label = f"  {position}/{len(chosen)}  [{playlist.number}] {playlist.name}"
        if len(label) > 74:
            label = label[:71] + "..."
        print(label + " ... ", end="", flush=True)

        if token_dead:
            results[playlist.number] = ([], "токен доступа истёк — перезапустите программу")
            print(red("пропущено (токен истёк)"))
            continue

        try:
            tracks = fetch_tracks_for_playlist(client, playlist)
            results[playlist.number] = (tracks, None)
            print(green(f"OK, {tracks_word(len(tracks))}"))
        except TokenExpired:
            token_dead = True
            results[playlist.number] = ([], "токен доступа истёк — перезапустите программу")
            print(red("токен доступа истёк"))
        except ApiError as exc:
            results[playlist.number] = ([], str(exc))
            print(red(f"ошибка: {exc}"))
        except Exception as exc:  # noqa: BLE001 — не роняем программу из-за одного плейлиста
            results[playlist.number] = ([], f"непредвиденная ошибка: {exc}")
            print(red(f"ошибка: {exc}"))

    # 4. Сохраняем TXT (всегда один и тот же файл playlists.txt)
    print()
    print(bold(f"[3/3] Сохраняю TXT-файл {EXPORT_FILE_NAME}..."))
    data = build_export_data(chosen, results)
    path = save_txt(data)

    total_songs = sum(len(songs) for songs in data.values())
    failed = sum(1 for _, error in results.values() if error)
    fetched_tracks = sum(len(tracks) for tracks, error in results.values() if not error)
    skipped_no_url = max(0, fetched_tracks - total_songs)

    print()
    print(bold("=" * 78))
    print(green("  ГОТОВО!"))
    print(f"  В TXT записано: {playlists_word(len(chosen))}, {songs_word(total_songs)}.")
    if failed:
        print(yellow(f"  С ошибками: {failed} (в TXT у этих плейлистов пустой список)."))
    if skipped_no_url > 0:
        print(dim(f"  Пропущено треков без ссылки: {skipped_no_url}."))
    print(f"  Файл: {cyan(str(path))}  {dim('(перезаписан)')}")
    print(bold("=" * 78))
    print()
    print("  Внутри: [Плейлист], ниже песни — название и ссылка. Только это.")
    print()

    try:
        input("Нажмите Enter, чтобы закрыть окно...")
    except (EOFError, KeyboardInterrupt):
        print()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nОтменено.")
        sys.exit(130)
