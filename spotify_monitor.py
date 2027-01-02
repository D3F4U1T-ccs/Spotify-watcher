#!/usr/bin/env python3
"""SpotySync monitor: запуск утилиты вместе со Spotify.

Скрипт висит в фоне (задача "SpotySync Monitor" в Планировщике заданий
Windows, старт при входе пользователя) и раз в CHECK_INTERVAL секунд
проверяет, запущен ли процесс Spotify.exe:

- Spotify запущен, а SpotySync нет — запускает "watcher.py --tray"
  (дубликаты отсекаются через watcher.lock);
- Spotify закрыт — останавливает SpotySync.

Пока Spotify не запущен, утилита в фоне не работает.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent
WATCHER_SCRIPT = BASE_DIR / "watcher.py"
WATCHER_LOCK = BASE_DIR / "watcher.lock"
WORKER_LOCK = BASE_DIR / "worker.lock"
MONITOR_LOCK = BASE_DIR / "spotify_monitor.lock"
LOG_FILE = BASE_DIR / "spotify_monitor.log"

CHECK_INTERVAL = 20
# Сколько проверок подряд без Spotify должно пройти, прежде чем утилита
# будет остановлена (страховка от коротких перезапусков клиента).
SPOTIFY_GRACE_CHECKS = 3
SPOTIFY_PROCESS_NAME = "Spotify.exe"
LOG_MAX_BYTES = 256 * 1024


def log(message: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {message}\n"
    try:
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > LOG_MAX_BYTES:
            LOG_FILE.unlink()
        with open(LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def read_pid_file(path: Path) -> int:
    try:
        return int(Path(path).read_text(encoding="utf-8").strip().splitlines()[0])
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


def acquire_lock(path: Optional[Path] = None) -> bool:
    path = Path(path or MONITOR_LOCK)
    for _ in range(3):
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            pid = read_pid_file(path)
            if pid == os.getpid():
                return True
            if pid and is_pid_running(pid):
                return False
            try:
                path.unlink()
            except OSError:
                time.sleep(0.1)
            continue
        except OSError:
            return False
        try:
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        finally:
            os.close(fd)
        return True
    return False


def release_lock(path: Optional[Path] = None) -> None:
    path = Path(path or MONITOR_LOCK)
    if read_pid_file(path) == os.getpid():
        try:
            path.unlink()
        except OSError:
            pass


def python_for_background() -> Path:
    executable = Path(sys.executable)
    if os.name == "nt":
        pythonw = executable.with_name("pythonw.exe")
        if pythonw.exists():
            return pythonw
    return executable


def spotify_running() -> bool:
    if os.name == "nt":
        try:
            completed = subprocess.run(
                ["tasklist", "/NH", "/FI", f"IMAGENAME eq {SPOTIFY_PROCESS_NAME}"],
                capture_output=True,
                text=True,
                timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return SPOTIFY_PROCESS_NAME.lower() in (completed.stdout or "").lower()
    try:
        completed = subprocess.run(["pgrep", "-ix", "spotify"], capture_output=True, timeout=10)
        return completed.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def watcher_running() -> bool:
    return is_pid_running(read_pid_file(WATCHER_LOCK))


def start_watcher() -> None:
    command = [str(python_for_background()), str(WATCHER_SCRIPT), "--tray"]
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
        log("Spotify запущен — запускаю SpotySync (watcher.py --tray).")
    except OSError as exc:
        log(f"Не удалось запустить SpotySync: {exc}")


def stop_watcher() -> None:
    pids: list[int] = []
    for lock in (WATCHER_LOCK, WORKER_LOCK):
        pid = read_pid_file(lock)
        if pid and pid not in pids and is_pid_running(pid):
            pids.append(pid)
    if not pids:
        for lock in (WATCHER_LOCK, WORKER_LOCK):
            try:
                if lock.exists():
                    lock.unlink()
            except OSError:
                pass
        return
    for pid in pids:
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    timeout=20,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.SubprocessError):
                pass
        else:
            try:
                os.kill(pid, 15)
            except OSError:
                pass
    time.sleep(0.5)
    for lock in (WATCHER_LOCK, WORKER_LOCK):
        pid = read_pid_file(lock)
        if not pid or not is_pid_running(pid):
            try:
                lock.unlink()
            except OSError:
                pass
    log("Spotify закрыт — SpotySync остановлен.")


def main(argv: Optional[list[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--status" in argv:
        monitor_pid = read_pid_file(MONITOR_LOCK)
        tray_pid = read_pid_file(WATCHER_LOCK)
        monitor_text = "запущен (PID " + str(monitor_pid) + ")" if is_pid_running(monitor_pid) else "не запущен"
        tray_text = "запущен (PID " + str(tray_pid) + ")" if is_pid_running(tray_pid) else "не запущен"
        print(f"  Монитор Spotify: {monitor_text}")
        print(f"  SpotySync: {tray_text}")
        print(f"  Spotify: {'запущен' if spotify_running() else 'не запущен'}")
        return 0
    if not acquire_lock():
        log("Монитор уже запущен — второй экземпляр не нужен.")
        return 0
    log(f"Монитор запущен (PID {os.getpid()}).")
    missing = 0
    try:
        while True:
            try:
                if spotify_running():
                    missing = 0
                    if not watcher_running():
                        start_watcher()
                else:
                    missing += 1
                    if missing >= SPOTIFY_GRACE_CHECKS and watcher_running():
                        stop_watcher()
            except Exception as exc:
                log(f"Ошибка цикла: {exc}")
            time.sleep(CHECK_INTERVAL)
    except KeyboardInterrupt:
        return 0
    finally:
        release_lock()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
