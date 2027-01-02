#!/usr/bin/env python3

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote, urljoin

import requests
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
SPOTDOWN_BASE = "https://spotdown.org"
SPOTDOWN_PAGE = SPOTDOWN_BASE + "/en3/track"
SPOTDOWN_PROFILE_DIR = BASE_DIR / ".spotdown_profile"

DEFAULT_CF_TIMEOUT = 90
CF_USER_GRACE_SECONDS = 20
DOWNLOAD_TIMEOUT = (20, 240)
MIN_FILE_SIZE = 10_000
WINDOW_TITLE_PREFIX = "SpotySync — download"

CF_TOKEN_JS = """
() => {
    const el = document.querySelector('input[name="cf-turnstile-response"]');
    return el && el.value ? String(el.value) : '';
}
"""

CF_RESET_JS = """
() => {
    try {
        if (window.turnstile) {
            window.turnstile.reset('#cf-turnstile-container');
            return true;
        }
    } catch (e) {}
    return false;
}
"""

class SpotdownError(Exception):
    pass

class SpotdownPermanentError(SpotdownError):
    pass

class SpotdownRateLimited(SpotdownError):

    def __init__(self, message: str = "", retry_after: int = 0):
        super().__init__(message)
        try:
            self.retry_after = max(0, int(retry_after or 0))
        except (TypeError, ValueError):
            self.retry_after = 0

class SpotdownWindowClosed(SpotdownError):
    pass

class SpotdownCaptchaTimeout(SpotdownError):
    pass

def parse_retry_after(message: str, headers=None) -> int:
    text = str(message or "")
    match = re.search(
        r"(?:try again in|retry after|подождите|через)\s*(\d+)\s*"
        r"(seconds?|secs?|секунд[ыа]?|сек|s|minutes?|mins?|минут[ыа]?|мин|m|hours?|часов|часа|час|h)?",
        text,
        re.IGNORECASE,
    )
    if match:
        try:
            value = max(0, int(match.group(1)))
        except ValueError:
            value = 0
        unit = (match.group(2) or "s").lower()
        if unit.startswith(("hour", "час", "h")):
            value *= 3600
        elif unit.startswith(("min", "мин", "m")):
            value *= 60
        return value
    if headers is not None:
        try:
            raw = headers.get("retry-after") or headers.get("Retry-After") or ""
            if str(raw).strip().isdigit():
                return max(0, int(str(raw).strip()))
        except Exception:
            pass
    return 0

def find_window_by_title(title: str, exact: bool = True) -> int:
    if os.name != "nt" or not title:
        return 0
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        found: list[int] = []
        EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def callback(hwnd, _lparam):
            try:
                length = int(user32.GetWindowTextLengthW(hwnd))
                if length <= 0:
                    return True
                buffer = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buffer, length + 1)
                text = buffer.value
                if (text == title) if exact else (title in text):
                    found.append(int(hwnd))
                    return False
            except Exception:
                pass
            return True

        user32.EnumWindows(EnumWindowsProc(callback), 0)
        return found[0] if found else 0
    except Exception:
        return 0

def window_exists(hwnd: int) -> bool:
    if os.name != "nt" or not hwnd:
        return False
    try:
        import ctypes

        return bool(ctypes.windll.user32.IsWindow(int(hwnd)))
    except Exception:
        return False

def is_window_visible(hwnd: int) -> bool:
    if not window_exists(hwnd):
        return False
    try:
        import ctypes

        return bool(ctypes.windll.user32.IsWindowVisible(int(hwnd)))
    except Exception:
        return False

def hide_window(hwnd: int) -> bool:
    if not window_exists(hwnd):
        return False
    try:
        import ctypes

        ctypes.windll.user32.ShowWindow(int(hwnd), 0)
        return True
    except Exception:
        return False

def show_window(hwnd: int) -> bool:
    if not window_exists(hwnd):
        return False
    try:
        import ctypes

        user32 = ctypes.windll.user32
        user32.ShowWindow(int(hwnd), 9)
        user32.ShowWindow(int(hwnd), 5)
        try:
            user32.SetForegroundWindow(int(hwnd))
            user32.BringWindowToTop(int(hwnd))
        except Exception:
            pass
        return True
    except Exception:
        return False

def find_download_windows(prefix: str = WINDOW_TITLE_PREFIX) -> list[int]:
    if os.name != "nt" or not prefix:
        return []
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        found: list[int] = []
        EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def callback(hwnd, _lparam):
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                length = int(user32.GetWindowTextLengthW(hwnd))
                if length <= 0:
                    return True
                buffer = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buffer, length + 1)
                if buffer.value.startswith(prefix):
                    found.append(int(hwnd))
            except Exception:
                pass
            return True

        user32.EnumWindows(EnumWindowsProc(callback), 0)
        return found
    except Exception:
        return []

def show_any_download_window() -> int:
    if os.name != "nt":
        return 0
    shown = 0
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def callback(hwnd, _lparam):
            nonlocal shown
            try:
                length = int(user32.GetWindowTextLengthW(hwnd))
                if length <= 0:
                    return True
                buffer = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buffer, length + 1)
                if buffer.value.startswith(WINDOW_TITLE_PREFIX):
                    if show_window(int(hwnd)):
                        shown += 1
            except Exception:
                pass
            return True

        user32.EnumWindows(EnumWindowsProc(callback), 0)
    except Exception:
        pass
    return shown

def hide_any_download_window() -> int:
    hidden = 0
    for hwnd in find_download_windows():
        if hide_window(hwnd):
            hidden += 1
    return hidden

def any_download_window_visible() -> bool:
    return bool(find_download_windows())

def _looks_like_closed(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(
        marker in text
        for marker in (
            "target page, context or browser has been closed",
            "target closed",
            "browser has been closed",
            "browser closed",
            "page crashed",
            "context or browser has been closed",
            "downloader window spotdown closed",
            "has been closed",
        )
    )

MP3_MIN_FILE_SIZE = 10_000

def is_valid_mp3_file(path) -> bool:
    try:
        file_path = Path(path)
        if not file_path.is_file() or file_path.stat().st_size < MP3_MIN_FILE_SIZE:
            return False
        with open(file_path, "rb") as handle:
            head = handle.read(16)
    except OSError:
        return False
    if len(head) < 4:
        return False
    if head[:3] == b"ID3":
        return True
    for index in range(0, min(len(head) - 1, 4)):
        if head[index] == 0xFF and (head[index + 1] & 0xE0) == 0xE0:
            return True
    return False

DEFAULT_WINDOW_TITLE = "SpotySync — download"

WATCHER_BANNER_JS = """
([title, hideLabel]) => {
    const install = () => {
        try {
            if (!document.body) return;
            let banner = document.getElementById('__spotysync_banner');
            if (!banner) {
                banner = document.createElement('div');
                banner.id = '__spotysync_banner';
                banner.style.cssText = 'position:fixed;left:12px;bottom:12px;z-index:2147483647;background:#1db954;color:#fff;font:13px/1.35 "Segoe UI",Arial,sans-serif;padding:10px 12px;border-radius:10px;box-shadow:0 4px 16px rgba(0,0,0,.35);max-width:380px;text-align:left;';
                const text = document.createElement('div');
                text.textContent = 'SpotySync: download window. Не закрывайте его — после downloads оно закроется само.';
                text.style.marginBottom = '8px';
                const hide = document.createElement('button');
                hide.type = 'button';
                hide.textContent = hideLabel || 'Скрыть в трей';
                hide.style.cssText = 'background:#fff;color:#0b3d1f;border:0;border-radius:6px;padding:5px 10px;font-weight:600;cursor:pointer;';
                hide.onclick = (e) => {
                    e.preventDefault();
                    e.stopPropagation();
                    try {
                        window.__spotysyncHideRequested = true;
                    } catch (_) {}
                };
                banner.appendChild(text);
                banner.appendChild(hide);
                (document.documentElement || document.body).appendChild(banner);
            }
        } catch (_) {}
    };
    install();
    if (!window.__spotysyncGuard) {
        window.__spotysyncGuard = setInterval(install, 1500);
        window.addEventListener('beforeunload', (e) => {
            e.preventDefault();
            e.returnValue = '';
        });
    }
}
"""

BRAND_PAGE_JS = """
([title, icon]) => {
    const apply = () => {
        try {
            if (document.title !== title) document.title = title;
            if (icon) {
                let link = document.querySelector('link[rel~="icon"]');
                if (!link) {
                    link = document.createElement('link');
                    link.rel = 'icon';
                    (document.head || document.documentElement).appendChild(link);
                }
                if (link.href !== icon) link.href = icon;
            }
        } catch (e) {}
    };
    apply();
    if (!window.__spotysyncBrand) {
        window.__spotysyncBrand = setInterval(apply, 1000);
    }
}
"""

_BRAND_ICON_CACHE = ""

def brand_icon_data_url() -> str:
    global _BRAND_ICON_CACHE
    if _BRAND_ICON_CACHE:
        return _BRAND_ICON_CACHE
    try:
        import base64
        import io

        from PIL import Image, ImageDraw

        size = 64
        image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        draw.ellipse((2, 2, size - 3, size - 3), fill=(29, 185, 84, 255))
        white = (255, 255, 255, 255)
        draw.ellipse((15, 36, 34, 55), fill=white)
        draw.rectangle((29, 12, 35, 46), fill=white)
        draw.polygon([(35, 12), (52, 18), (52, 27), (35, 21)], fill=white)
        draw.polygon([(35, 21), (48, 25), (48, 34), (35, 30)], fill=white)
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        _BRAND_ICON_CACHE = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")
    except Exception:
        _BRAND_ICON_CACHE = ""
    return _BRAND_ICON_CACHE

def launch_spotdown_browser(
    playwright,
    profile_dir: Path,
    headless: bool = False,
    app_mode: bool = True,
    start_url: str = SPOTDOWN_PAGE,
):
    args = [
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-blink-features=AutomationControlled",
        "--disable-features=Translate",
        "--window-size=1100,800",
        "--mute-audio",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
    ]
    if app_mode and not headless:
        args.append(f"--app={start_url}")
    options = dict(
        user_data_dir=str(profile_dir),
        headless=headless,
        locale="en-US",
        viewport={"width": 1100, "height": 800},
        args=args,
        ignore_default_args=["--enable-automation"],
        chromium_sandbox=True,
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
            return playwright.chromium.launch_persistent_context(**options)
        raise

def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass

class SpotdownClient:

    def __init__(
        self,
        profile_dir: Optional[Path] = None,
        headless: bool = False,
        cf_timeout: int = DEFAULT_CF_TIMEOUT,
        logger: Optional[logging.Logger] = None,
        page_url: str = SPOTDOWN_PAGE,
        window_title: str = DEFAULT_WINDOW_TITLE,
        keep_hidden: bool = True,
        app_mode: bool = True,
        on_user_action: Optional[Callable[[str], None]] = None,
    ):
        self.profile_dir = Path(profile_dir or SPOTDOWN_PROFILE_DIR)
        self.headless = headless
        self.keep_hidden = bool(keep_hidden) and not headless
        self.app_mode = bool(app_mode)
        self.cf_timeout = cf_timeout
        self.logger = logger or logging.getLogger("spotysync")
        self.page_url = page_url
        self.window_title = window_title
        self.on_user_action = on_user_action
        self._pw = None
        self._context = None
        self._page = None
        self._hwnd = 0
        self._session_token = ""
        self._session_expires = 0.0
        self._used_cf_token = ""
        self._http = requests.Session()
        self._http.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
                "Accept": "*/*",
            }
        )

    def start(self) -> "SpotdownClient":
        if self._context is not None:
            return self
        self._pw = sync_playwright().start()
        try:
            self._context = launch_spotdown_browser(
                self._pw,
                self.profile_dir,
                self.headless,
                app_mode=self.app_mode,
                start_url=self.page_url,
            )
            self._page = self._context.pages[0] if self._context.pages else self._context.new_page()
            try:
                self._page.goto(self.page_url, wait_until="domcontentloaded", timeout=60000)
            except PlaywrightError as exc:
                if _looks_like_closed(exc):
                    raise SpotdownWindowClosed("downloader window Spotdown closed") from exc
                raise SpotdownError(f"failed открыть Spotdown: {exc}") from exc
            self._brand_page()
            self._install_banner()
        except Exception:
            self.close()
            raise
        return self

    def _consume_hide_request(self) -> bool:
        if not self._alive():
            return False
        try:
            return bool(
                self._page.evaluate(
                    "() => { const v = !!window.__spotysyncHideRequested;"
                    " if (v) window.__spotysyncHideRequested = false; return v; }"
                )
            )
        except PlaywrightError:
            return False

    def _brand_page(self) -> None:
        if self._page is None:
            return
        try:
            self._page.evaluate(BRAND_PAGE_JS, [self.window_title, brand_icon_data_url()])
        except Exception:
            pass

    def _install_banner(self) -> None:
        if self._page is None:
            return
        try:
            self._page.evaluate(WATCHER_BANNER_JS, [self.window_title, "Скрыть в трей"])
        except Exception:
            pass

    def _find_own_window(self) -> int:
        if self.headless:
            return 0
        if self._hwnd and window_exists(self._hwnd):
            return self._hwnd
        hwnd = find_window_by_title(self.window_title, exact=True)
        if not hwnd:
            for candidate in find_download_windows():
                try:
                    import ctypes

                    length = int(ctypes.windll.user32.GetWindowTextLengthW(candidate))
                    buffer = ctypes.create_unicode_buffer(length + 1)
                    ctypes.windll.user32.GetWindowTextW(candidate, buffer, length + 1)
                    if buffer.value.startswith(self.window_title):
                        hwnd = candidate
                        break
                except Exception:
                    continue
        if not hwnd:
            hwnd = find_window_by_title(self.window_title, exact=False)
        self._hwnd = hwnd or 0
        return self._hwnd

    def _cf_auto_phase(self) -> bool:
        if not self._alive():
            return False
        try:
            frames = list(self._page.frames)
        except PlaywrightError:
            return False
        for frame in frames:
            url = frame.url or ""
            if "challenges.cloudflare.com" in url and "/api/" in url:
                return True
        return False

    def _hide_own_window(self, wait: float = 0.0) -> bool:
        if self.headless or not self.keep_hidden:
            return False
        deadline = time.monotonic() + max(0.0, wait)
        while True:
            hwnd = self._find_own_window()
            if hwnd and hide_window(hwnd):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.15)

    def show_own_window(self) -> bool:
        hwnd = self._find_own_window()
        if not hwnd:
            return False
        return show_window(hwnd)

    def _ask_user(self, reason: str) -> None:
        self.show_own_window()
        if self.on_user_action is not None:
            try:
                self.on_user_action(reason)
            except Exception:
                pass

    def __enter__(self) -> "SpotdownClient":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        context, pw = self._context, self._pw
        self._context = None
        self._page = None
        self._pw = None
        self._hwnd = 0
        self._session_token = ""
        self._session_expires = 0.0
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        if pw is not None:
            try:
                pw.stop()
            except Exception:
                pass

    def _alive(self) -> bool:
        if self._context is None or self._page is None:
            return False
        try:
            if self._page.is_closed():
                return False
        except PlaywrightError:
            return False
        return True

    def _require_alive(self) -> None:
        if not self._alive():
            raise SpotdownWindowClosed("downloader window Spotdown closed")

    def _read_cf_token(self) -> str:
        try:
            return str(self._page.evaluate(CF_TOKEN_JS) or "")
        except PlaywrightError as exc:
            if _looks_like_closed(exc):
                raise SpotdownWindowClosed("downloader window Spotdown closed") from exc
            raise SpotdownError(f"страница Spotdown unavailable: {exc}") from exc

    def _try_click_turnstile(self) -> bool:
        if not self._alive():
            return False
        try:
            frames = list(self._page.frames)
        except PlaywrightError:
            return False
        for frame in frames:
            try:
                if frame.is_detached():
                    continue
            except Exception:
                pass
            try:
                url = (frame.url or "").lower()
            except Exception:
                url = ""
            if "challenges.cloudflare.com" not in url and "turnstile" not in url:
                continue
            try:
                checkbox = frame.locator('input[type="checkbox"]')
                if not checkbox.count():
                    continue
                if not checkbox.first.is_visible():
                    continue
                checkbox.first.click(timeout=1200, force=True)
                return True
            except Exception:
                pass
        return False

    def _wait_cf_token(self, timeout: float, fresh: bool = False) -> str:
        self._require_alive()
        if fresh:
            try:
                self._page.evaluate(CF_RESET_JS)
            except PlaywrightError as exc:
                if _looks_like_closed(exc):
                    raise SpotdownWindowClosed("downloader window Spotdown closed") from exc
        started = time.monotonic()
        deadline = started + timeout
        user_asked = False
        click_attempted = False
        phase_hidden = False
        while time.monotonic() < deadline:
            if not self._alive():
                raise SpotdownWindowClosed("downloader window Spotdown closed")
            token = self._read_cf_token()
            if token and (not fresh or token != self._used_cf_token):
                if self.keep_hidden:
                    self._hide_own_window(wait=1.5)
                return token
            if self.keep_hidden and self._consume_hide_request():
                self._hide_own_window(wait=0.6)
            now = time.monotonic()
            if self.keep_hidden and not user_asked and not phase_hidden and self._cf_auto_phase():
                phase_hidden = True
                self._hide_own_window(wait=0.5)
            if not user_asked and now - started >= min(CF_USER_GRACE_SECONDS, max(timeout / 2, 1.0)):
                user_asked = True
                self.logger.info("    Нужно подтверждение «я не робот» — показываю downloader window")
                self._ask_user("captcha")
            if user_asked and not click_attempted:
                click_attempted = True
                if self._try_click_turnstile():
                    self.logger.info("    Нажал галочку «я не робот» автоматически")
            time.sleep(0.25)
        raise SpotdownCaptchaTimeout(
            "Spotdown не прошёл проверку Cloudflare (нет токена). "
            "Проверьте internet и попробуйте ещё раз позже."
        )

    def _issue_nonce(self, fresh: bool) -> None:
        cf_token = self._wait_cf_token(self.cf_timeout, fresh=fresh)
        headers = {
            "Content-Type": "application/json",
            "Origin": SPOTDOWN_BASE,
            "Referer": self.page_url,
        }
        try:
            response = self._context.request.post(
                SPOTDOWN_BASE + "/apinew/issue-nonce",
                data=json.dumps({"cfToken": cf_token}),
                headers=headers,
                timeout=30000,
            )
        except PlaywrightError as exc:
            if _looks_like_closed(exc):
                raise SpotdownWindowClosed("downloader window Spotdown closed") from exc
            raise SpotdownError(f"error connection с Spotdown: {exc}") from exc
        if response.status == 429:
            detail = self._message(response, "Spotdown: слишком много запросов")
            raise SpotdownRateLimited(detail, retry_after=parse_retry_after(detail, response.headers))
        if response.status != 200:
            raise SpotdownError(f"Spotdown (issue-nonce) ответил HTTP {response.status}")
        try:
            data = response.json()
        except Exception as exc:
            raise SpotdownError("Spotdown вернул некорректный ответ (issue-nonce)") from exc
        token = (data or {}).get("token")
        if not token:
            raise SpotdownError("Spotdown не выдал сессионный токен")
        self._session_token = str(token)
        try:
            self._session_expires = float((data or {}).get("expires") or 0)
        except (TypeError, ValueError):
            self._session_expires = 0.0
        self._used_cf_token = cf_token

    def _ensure_session(self, force: bool = False) -> None:
        now_ms = time.time() * 1000
        if (
            not force
            and self._session_token
            and (not self._session_expires or now_ms + 180_000 < self._session_expires)
        ):
            return
        last_error: Optional[Exception] = None
        for attempt in range(2):
            try:
                fresh = attempt > 0 or force or bool(self._session_token)
                self._issue_nonce(fresh=fresh)
                return
            except (SpotdownRateLimited, SpotdownWindowClosed, SpotdownCaptchaTimeout):
                raise
            except SpotdownError as exc:
                last_error = exc
                if attempt == 0:
                    time.sleep(1.5)
        raise last_error or SpotdownError("failed получить сессионный токен Spotdown")

    @staticmethod
    def _message(response, default: str = "") -> str:
        try:
            data = response.json()
            if isinstance(data, dict) and data.get("message"):
                return str(data["message"])
        except Exception:
            pass
        return default

    def _raw_request(self, method: str, path: str, payload: Optional[dict]):
        url = SPOTDOWN_BASE + path
        headers = {
            "X-Session-Token": self._session_token,
            "Origin": SPOTDOWN_BASE,
            "Referer": self.page_url,
            "Accept": "application/json",
        }
        last_error: Optional[Exception] = None
        for attempt in range(3):
            self._require_alive()
            try:
                if method == "GET":
                    response = self._context.request.get(url, headers=headers, timeout=60000)
                else:
                    headers["Content-Type"] = "application/json"
                    response = self._context.request.post(
                        url, data=json.dumps(payload or {}), headers=headers, timeout=60000
                    )
            except PlaywrightError as exc:
                if _looks_like_closed(exc):
                    raise SpotdownWindowClosed("downloader window Spotdown closed") from exc
                raise SpotdownError(f"error connection с Spotdown: {exc}") from exc
            if response.status >= 500:
                last_error = SpotdownError(f"Spotdown ответил HTTP {response.status}")
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise last_error
            return response
        raise last_error or SpotdownError("Spotdown не ответил")

    def _request(self, method: str, path: str, payload: Optional[dict] = None) -> dict:
        self._ensure_session()
        response = self._raw_request(method, path, payload)
        if response.status == 403:
            self._ensure_session(force=True)
            response = self._raw_request(method, path, payload)
        if response.status == 429:
            detail = self._message(response, "Spotdown: лимит запросов, попробуйте позже")
            raise SpotdownRateLimited(detail, retry_after=parse_retry_after(detail, response.headers))
        if response.status != 200:
            detail = self._message(response, "")
            lowered = detail.lower()
            if response.status == 404 or any(
                marker in lowered
                for marker in (
                    "no songs found",
                    "song not found",
                    "track not found",
                    "not found for the specified",
                    "unsupported",
                    "invalid url",
                )
            ):
                suffix = f": {detail}" if detail else ""
                raise SpotdownPermanentError(f"Spotdown ответил HTTP {response.status}{suffix}")
            suffix = f": {detail}" if detail else ""
            raise SpotdownError(f"Spotdown ответил HTTP {response.status}{suffix}")
        try:
            data = response.json()
        except Exception as exc:
            raise SpotdownError("Spotdown вернул некорректный ответ") from exc
        if not isinstance(data, dict):
            raise SpotdownError("Spotdown вернул неожиданный ответ")
        return data

    def song_details(self, url: str) -> dict:
        return self._request("GET", "/apinew/song-details?url=" + quote(url, safe=""))

    def download_track(self, url: str, output: Path, logger: Optional[logging.Logger] = None) -> Path:
        log = logger or self.logger
        output = Path(output)
        output.parent.mkdir(parents=True, exist_ok=True)

        details = self.song_details(url)
        if details.get("success") is False:
            message = str(details.get("message") or "Spotdown could not recognize track")
            if "limit" in message.lower():
                raise SpotdownRateLimited(message, retry_after=parse_retry_after(message))
            raise SpotdownPermanentError(message)

        songs = details.get("songs") or []
        resolved = url
        if isinstance(songs, list) and songs:
            chosen = next(
                (s for s in songs if isinstance(s, dict) and (s.get("url") or "").strip() == url),
                None,
            )
            if chosen is None and len(songs) == 1 and isinstance(songs[0], dict):
                chosen = songs[0]
            if chosen is not None:
                if chosen.get("tooLong"):
                    raise SpotdownPermanentError("track too long для Spotdown")
                resolved = (chosen.get("url") or "").strip() or url

        data = self._request("POST", "/apinew/download", {"url": resolved})
        download_url = str(data.get("downloadUrl") or "").strip()
        if not download_url:
            raise SpotdownError("Spotdown не вернул ссылку на file")

        full_url = urljoin(SPOTDOWN_BASE + "/", download_url)
        tmp = output.with_name(output.name + ".part")
        try:
            with self._http.get(full_url, stream=True, timeout=DOWNLOAD_TIMEOUT) as response:
                if response.status_code != 200:
                    raise SpotdownError(f"failed скачать file (HTTP {response.status_code})")
                content_type = (response.headers.get("content-type") or "").lower()
                if "text/html" in content_type or "application/json" in content_type:
                    raise SpotdownError("Spotdown вернул не аудиоfile")
                size = 0
                with open(tmp, "wb") as handle:
                    for chunk in response.iter_content(chunk_size=128 * 1024):
                        if self.keep_hidden and self._consume_hide_request():
                            self._hide_own_window(wait=0.5)
                        if chunk:
                            handle.write(chunk)
                            size += len(chunk)
            expected_header = response.headers.get("content-length") or ""
            if str(expected_header).isdigit():
                expected = int(expected_header)
                if expected > 0 and size != expected:
                    raise SpotdownError(
                        f"file скачался не полностью ({size} из {expected} байт) — перекачаю заново"
                    )
            if size < MIN_FILE_SIZE:
                raise SpotdownError(f"file получился слишком маленьким ({size} байт)")
            if not is_valid_mp3_file(tmp):
                raise SpotdownError("Spotdown вернул file, не похожий на MP3 — перекачаю позже")
            os.replace(tmp, output)
        except SpotdownError:
            _unlink(tmp)
            raise
        except requests.RequestException as exc:
            _unlink(tmp)
            raise SpotdownError(f"error скачивания fileа: {exc}") from exc
        except OSError as exc:
            _unlink(tmp)
            raise SpotdownError(f"failed сохранить file: {exc}") from exc

        if log is not None:
            log.info("    File received: %s (%.1f МБ)", output.name, size / 1024 / 1024)
        return output