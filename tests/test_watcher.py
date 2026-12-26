# -*- coding: utf-8 -*-
"""Тесты Spotify Watcher: парсинг журнала, имена файлов, очередь загрузки, scan_once."""

import logging
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app
import spotdown
import watcher


def make_mp3(path: Path, size: int = 20000, header: bytes = b"ID3") -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + b"\x00" * max(0, size - len(header)))
    return path


class FakeDownloader:
    """Заглушка SpotdownClient: поведение задаётся по url."""

    def __init__(self, behavior=None):
        self.behavior = behavior or {}
        self.calls = []
        self.closed = 0

    def download_track(self, url, output, logger=None):
        self.calls.append(url)
        action = self.behavior.get(url, "ok")
        if callable(action):
            action = action(output)
        if isinstance(action, BaseException):
            raise action
        if action == "ok":
            make_mp3(Path(output))
            return Path(output)
        raise RuntimeError(str(action))

    def close(self):
        self.closed += 1


class TempEnvTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.music = self.tmp / "music"
        self.music.mkdir()
        self.state_file = self.tmp / "watcher_state.json"
        self.downloaded_file = self.tmp / "Скачанные песни.txt"
        self.new_file = self.tmp / "Новые песни.txt"
        self.old_file = self.tmp / "Старые песни.txt"
        self.activity_file = self.tmp / "logs.txt"
        self.log_file = self.tmp / "watcher.log"
        self.console_log = self.tmp / "watcher_console.log"
        self.lock_file = self.tmp / "state.lock"
        self.browser_lock = self.tmp / "browser.lock"
        self.patchers = [
            mock.patch.object(watcher, "STATE_FILE", self.state_file),
            mock.patch.object(watcher, "STATE_LOCK_FILE", self.lock_file),
            mock.patch.object(watcher, "DOWNLOADED_SONGS_FILE", self.downloaded_file),
            mock.patch.object(watcher, "NEW_SONGS_FILE", self.new_file),
            mock.patch.object(watcher, "OLD_SONGS_FILE", self.old_file),
            mock.patch.object(watcher, "ACTIVITY_LOG_FILE", self.activity_file),
            mock.patch.object(watcher, "LOG_FILE", self.log_file),
            mock.patch.object(watcher, "CONSOLE_LOG_FILE", self.console_log),
            mock.patch.object(watcher, "BROWSER_LOCK_FILE", self.browser_lock),
        ]
        for patcher in self.patchers:
            patcher.start()
        watcher._mp3_check_cache.clear()

    def tearDown(self):
        for patcher in reversed(self.patchers):
            patcher.stop()
        self._tmp.cleanup()

    def config(self, allowed="1", interval=2700, at_once=1):
        return watcher.Config(
            allowed_raw=allowed,
            download_dir=self.music,
            interval=interval,
            download_at_once=at_once,
        )

    def logger(self):
        lg = logging.getLogger("test_watcher")
        lg.handlers[:] = [logging.NullHandler()]
        lg.propagate = False
        return lg

    def run_scan(self, playlists, tracks_by_url, downloader, config=None, load_calls=None, token="token-123"):
        config = config or self.config()
        load_calls = load_calls if load_calls is not None else []
        tokens = [token] if isinstance(token, str) else list(token)

        def fake_load(on_login_required=None):
            load_calls.append(1)
            current = tokens[min(len(load_calls) - 1, len(tokens) - 1)]
            return list(playlists), current

        def fake_fetch(client, playlist):
            tracks = tracks_by_url.get(playlist.url, [])
            if callable(tracks):
                return tracks(client, playlist)
            return list(tracks)

        with mock.patch.object(watcher, "internet_available", return_value=True), mock.patch.object(
            watcher.app, "load_playlists", side_effect=fake_load
        ), mock.patch.object(watcher.app, "fetch_tracks_for_playlist", side_effect=fake_fetch), mock.patch.object(
            watcher.app, "SpotifyClient", side_effect=lambda value: value
        ):
            return watcher.scan_once(
                config=config,
                logger=self.logger(),
                client_factory=lambda lg, index=0: downloader,
            )


class DownloadedLogParsingTests(TempEnvTestCase):
    def test_parse_old_absolute_line(self):
        line = (
            "2026-12-23 08:03:07 | Liked Songs | Artist - Song | "
            "https://open.spotify.com/track/abc | C:\\Users\\x\\Music\\Spotify\\Liked Songs\\Artist - Song.mp3"
        )
        entry = watcher._parse_downloaded_line(line)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["folder"], "Liked Songs")
        self.assertEqual(entry["title"], "Artist - Song")
        self.assertEqual(entry["url"], "https://open.spotify.com/track/abc")
        self.assertTrue(entry["file"].endswith("Artist - Song.mp3"))

    def test_parse_title_with_pipes(self):
        line = (
            "2026-12-23 08:03:07 | Best | Artist - Song | Remix | Live | "
            "https://open.spotify.com/track/xyz | Best\\Artist - Song _ Remix _ Live.mp3"
        )
        entry = watcher._parse_downloaded_line(line)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["folder"], "Best")
        self.assertEqual(entry["title"], "Artist - Song | Remix | Live")
        self.assertEqual(entry["url"], "https://open.spotify.com/track/xyz")
        self.assertEqual(entry["file"], "Best\\Artist - Song _ Remix _ Live.mp3")

    def test_parse_invalid_lines(self):
        for line in ("", "# комментарий", "мусор", "a | b | c | d", "2026-01-01 | F | T | not-a-url | path"):
            self.assertIsNone(watcher._parse_downloaded_line(line), line)

    def test_read_entries_and_titles(self):
        self.downloaded_file.write_text(
            "# header\n"
            "2026-01-01 10:00:00 | Mix | A - One | https://open.spotify.com/track/1 | Mix\\A - One.mp3\n"
            "2026-01-01 10:00:01 | Mix | B - Two | https://open.spotify.com/track/2 | C:\\abs\\B - Two.mp3\n",
            encoding="utf-8",
        )
        entries = watcher.read_downloaded_entries()
        self.assertEqual(entries[("Mix", "https://open.spotify.com/track/1")], "Mix\\A - One.mp3")
        self.assertEqual(entries[("Mix", "https://open.spotify.com/track/2")], "C:\\abs\\B - Two.mp3")
        titles = watcher._downloaded_titles()
        self.assertEqual(titles[("Mix", "https://open.spotify.com/track/1")], "A - One")

    def test_append_downloaded_header_dedupe_and_pipe_title(self):
        keys = watcher.read_downloaded_keys()
        self.assertTrue(
            watcher.append_downloaded(
                "Mix", "Artist - Song | Remix", "https://open.spotify.com/track/1", "Mix\\file.mp3", keys=keys
            )
        )
        self.assertFalse(
            watcher.append_downloaded(
                "Mix", "Artist - Song | Remix", "https://open.spotify.com/track/1", "Mix\\file.mp3", keys=keys
            )
        )
        text = self.downloaded_file.read_text(encoding="utf-8")
        self.assertIn("# Скачанные песни", text)
        entries = watcher.read_downloaded_entries()
        self.assertEqual(entries[("Mix", "https://open.spotify.com/track/1")], "Mix\\file.mp3")
        self.assertEqual(watcher._downloaded_titles()[("Mix", "https://open.spotify.com/track/1")], "Artist - Song | Remix")


class TitleAndNameTests(unittest.TestCase):
    def test_clean_track_title_strips_site_suffixes(self):
        self.assertEqual(watcher.clean_track_title("Artist - Song (spotdown.org)"), "Artist - Song")
        self.assertEqual(watcher.clean_track_title("Artist - Song - Spotdown"), "Artist - Song")
        self.assertEqual(watcher.clean_track_title("Artist - Song [spoddown]"), "Artist - Song")
        self.assertEqual(watcher.clean_track_title("Artist - Song spotdown"), "Artist - Song")
        self.assertEqual(watcher.clean_track_title("Artist - Song (Spotdown.org) (spotdown)"), "Artist - Song")
        self.assertEqual(watcher.clean_track_title("Artist - Song"), "Artist - Song")
        self.assertEqual(watcher.clean_track_title("Spotdown"), "Spotdown")

    def test_filename_for_candidate(self):
        self.assertEqual(watcher.filename_for_candidate("Artist - Song (spotdown.org)"), "Artist - Song.mp3")
        self.assertEqual(watcher.filename_for_candidate("AC/DC - Back: In Black"), "AC_DC - Back_ In Black.mp3")

    def test_safe_name(self):
        self.assertEqual(watcher.safe_name("CON"), "_CON")
        self.assertEqual(watcher.safe_name("nul.txt"), "_nul.txt")
        self.assertEqual(watcher.safe_name("a/b:c*d?"), "a_b_c_d_")
        self.assertEqual(watcher.safe_name("   "), "Без названия")
        self.assertEqual(watcher.safe_name("..."), "Без названия")

    def test_is_permanent_error(self):
        self.assertTrue(watcher.is_permanent_error("Spotdown ответил HTTP 404: No songs found"))
        self.assertTrue(watcher.is_permanent_error("Трек слишком длинный"))
        self.assertFalse(watcher.is_permanent_error("Spotdown ответил HTTP 500"))
        self.assertFalse(watcher.is_permanent_error("таймаут сети"))


class FileIntegrityTests(TempEnvTestCase):
    def test_downloaded_file_ok(self):
        good = make_mp3(self.music / "Mix" / "good.mp3")
        small = self.music / "Mix" / "small.mp3"
        small.write_bytes(b"ID3" + b"\x00" * 10)
        html = self.music / "Mix" / "html.mp3"
        html.write_bytes(b"<html>" + b" " * 20000)
        self.assertTrue(watcher.downloaded_file_ok(str(good)))
        self.assertTrue(watcher.downloaded_file_ok("Mix/good.mp3", self.music))
        self.assertTrue(watcher.downloaded_file_ok("Mix\\good.mp3", self.music))
        self.assertFalse(watcher.downloaded_file_ok(str(small)))
        self.assertFalse(watcher.downloaded_file_ok(str(html)))
        self.assertFalse(watcher.downloaded_file_ok("Mix/missing.mp3", self.music))
        self.assertFalse(watcher.downloaded_file_ok("Mix/good.mp3"))  # без download_dir относительный путь не найти
        self.assertFalse(watcher.downloaded_file_ok(""))

    def test_stored_download_path_relative(self):
        output = self.music / "Mix" / "Artist - Song.mp3"
        self.assertEqual(watcher.stored_download_path(output, self.music), "Mix\\Artist - Song.mp3")
        outside = self.tmp / "other" / "x.mp3"
        self.assertEqual(watcher.stored_download_path(outside, self.music), str(outside))

    def test_remove_partial_files_only_own(self):
        own = self.music / "Mix" / "own.mp3.part"
        pending_part = self.music / "Mix" / "Artist - Song.mp3.part"
        foreign = self.music / "Mix" / "foreign.part"
        for path in (own, pending_part, foreign):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
        watcher.write_json(
            self.state_file,
            {
                "progress": {"partials": [str(own)]},
                "pending": {
                    "Mix|https://open.spotify.com/track/1": {
                        "folder": "Mix",
                        "url": "https://open.spotify.com/track/1",
                        "title": "Artist - Song",
                        "file_title": "Artist - Song",
                    }
                },
            },
        )
        watcher._remove_partial_files(self.music)
        self.assertFalse(own.exists())
        self.assertFalse(pending_part.exists())
        self.assertTrue(foreign.exists())


class LogRotationTests(TempEnvTestCase):
    def test_rotate_log_file(self):
        path = self.tmp / "big.log"
        path.write_bytes(b"line\n" * 1000)
        watcher.rotate_log_file(path, max_bytes=1000, keep_bytes=200)
        self.assertEqual(path.stat().st_size, 0)
        backup = path.with_name(path.name + ".1")
        self.assertTrue(backup.exists())
        self.assertLessEqual(backup.stat().st_size, 200)

    def test_small_file_not_rotated(self):
        path = self.tmp / "small.log"
        path.write_text("hello\n", encoding="utf-8")
        watcher.rotate_log_file(path, max_bytes=1000)
        self.assertEqual(path.read_text(encoding="utf-8"), "hello\n")
        self.assertFalse(path.with_name(path.name + ".1").exists())


class SpotifyCacheTests(TempEnvTestCase):
    def test_cache_roundtrip_and_expiry(self):
        playlists = [app.Playlist(1, "Mix", "https://open.spotify.com/playlist/pl1", 3, "playlist", "pl1")]
        self.assertIsNone(watcher.load_spotify_cache())
        watcher.save_spotify_cache(playlists, "tok")
        loaded = watcher.load_spotify_cache()
        self.assertIsNotNone(loaded)
        got_playlists, token = loaded
        self.assertEqual(token, "tok")
        self.assertEqual(len(got_playlists), 1)
        self.assertEqual(got_playlists[0].name, "Mix")
        self.assertEqual(got_playlists[0].playlist_id, "pl1")
        self.assertIsNone(watcher.load_spotify_cache(max_age=0))

    def test_atomic_write_text(self):
        target = self.tmp / "settings.ini"
        app.atomic_write_text(target, "allowed = 1\n")
        self.assertEqual(target.read_text(encoding="utf-8"), "allowed = 1\n")
        leftovers = [p.name for p in self.tmp.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])


class DownloadCandidatesTests(TempEnvTestCase):
    def _cand(self, folder, url, title):
        return {
            "folder": folder,
            "url": url,
            "title": title,
            "file_title": title,
            "name": title.split(" - ")[-1],
            "artists": title.split(" - ")[0],
        }

    def _run(self, candidates, downloader, at_once=1):
        pending = {f"{c['folder']}|{c['url']}": dict(c, attempts=0) for c in candidates}
        failed_state = {}
        stats = {}
        progress = watcher._new_progress(len(candidates), "2026-01-01 00:00:00")
        result = watcher._download_candidates(
            self.config(at_once=at_once),
            candidates,
            pending,
            {},
            self.logger(),
            lambda lg, index=0: downloader,
            lambda p: None,
            progress=progress,
            save_progress=lambda p: None,
            failed_state=failed_state,
            save_failed=lambda f: None,
            stats=stats,
        )
        return result, pending, failed_state, stats, progress

    def test_success_writes_relative_path(self):
        cand = self._cand("Mix", "https://open.spotify.com/track/1", "Artist - Song")
        downloader = FakeDownloader()
        (pending, ok, failed, already, rate_limited), pending_map, failed_state, stats, progress = self._run(
            [cand], downloader
        )
        self.assertEqual((ok, failed, already, rate_limited), (1, 0, 0, False))
        self.assertEqual(pending_map, {})
        self.assertEqual(failed_state, {})
        self.assertTrue((self.music / "Mix" / "Artist - Song.mp3").is_file())
        entries = watcher.read_downloaded_entries()
        self.assertEqual(entries[("Mix", "https://open.spotify.com/track/1")], "Mix\\Artist - Song.mp3")
        self.assertEqual(progress["downloaded"], 1)
        self.assertEqual(progress["partials"], [])
        self.assertEqual(downloader.closed, 1)

    def test_transient_error_stays_pending_not_failed(self):
        cand = self._cand("Mix", "https://open.spotify.com/track/1", "Artist - Song")
        downloader = FakeDownloader({"https://open.spotify.com/track/1": "Spotdown ответил HTTP 500"})
        (pending, ok, failed, already, rate_limited), pending_map, failed_state, stats, progress = self._run(
            [cand], downloader
        )
        self.assertEqual((ok, failed, already, rate_limited), (0, 1, 0, False))
        self.assertIn("Mix|https://open.spotify.com/track/1", pending_map)
        self.assertEqual(pending_map["Mix|https://open.spotify.com/track/1"]["attempts"], 1)
        self.assertEqual(failed_state, {})
        self.assertFalse((self.music / "Mix" / "Artist - Song.mp3").exists())
        self.assertEqual(progress["partials"], [])

    def test_permanent_error_goes_to_failed(self):
        cand = self._cand("Mix", "https://open.spotify.com/track/1", "Artist - Song")
        downloader = FakeDownloader(
            {"https://open.spotify.com/track/1": spotdown.SpotdownPermanentError("No songs found")}
        )
        (pending, ok, failed, already, rate_limited), pending_map, failed_state, stats, progress = self._run(
            [cand], downloader
        )
        self.assertEqual((ok, failed, already, rate_limited), (0, 1, 0, False))
        self.assertEqual(pending_map, {})
        self.assertIn("Mix|https://open.spotify.com/track/1", failed_state)
        self.assertEqual(failed_state["Mix|https://open.spotify.com/track/1"]["kind"], "permanent")

    def test_window_closed_aborts_without_spending_attempts(self):
        cands = [
            self._cand("Mix", "https://open.spotify.com/track/1", "Artist - One"),
            self._cand("Mix", "https://open.spotify.com/track/2", "Artist - Two"),
            self._cand("Mix", "https://open.spotify.com/track/3", "Artist - Three"),
        ]
        downloader = FakeDownloader(
            {"https://open.spotify.com/track/1": spotdown.SpotdownWindowClosed("окно загрузчика Spotdown закрыто")}
        )
        (pending, ok, failed, already, rate_limited), pending_map, failed_state, stats, progress = self._run(
            cands, downloader
        )
        self.assertTrue(stats["window_closed"])
        self.assertEqual(downloader.calls, ["https://open.spotify.com/track/1"])
        self.assertEqual(len(pending_map), 3)
        self.assertEqual(failed_state, {})
        self.assertEqual(ok, 0)
        for entry in pending_map.values():
            self.assertEqual(int(entry.get("attempts") or 0), 0)
        self.assertIn("окно загрузчика", stats["abort_message"])

    def test_rate_limit_sets_retry_after(self):
        cands = [
            self._cand("Mix", "https://open.spotify.com/track/1", "Artist - One"),
            self._cand("Mix", "https://open.spotify.com/track/2", "Artist - Two"),
        ]
        downloader = FakeDownloader(
            {"https://open.spotify.com/track/1": spotdown.SpotdownRateLimited("try again in 120 seconds", retry_after=120)}
        )
        (pending, ok, failed, already, rate_limited), pending_map, failed_state, stats, progress = self._run(
            cands, downloader
        )
        self.assertTrue(rate_limited)
        self.assertEqual(stats["rate_limit_seconds"], 120)
        self.assertEqual(downloader.calls, ["https://open.spotify.com/track/1"])
        self.assertEqual(len(pending_map), 2)
        self.assertEqual(pending_map["Mix|https://open.spotify.com/track/1"]["retry_after"], 120)

    def test_transient_streak_aborts_batch(self):
        cands = [
            self._cand("Mix", f"https://open.spotify.com/track/{i}", f"Artist - {i}") for i in range(1, 6)
        ]
        downloader = FakeDownloader({f"https://open.spotify.com/track/{i}": "HTTP 502" for i in range(1, 6)})
        (pending, ok, failed, already, rate_limited), pending_map, failed_state, stats, progress = self._run(
            cands, downloader
        )
        self.assertEqual(len(downloader.calls), watcher.MAX_TRANSIENT_STREAK)
        self.assertEqual(len(pending_map), 5)
        self.assertEqual(failed_state, {})
        self.assertIn("временные ошибки подряд", stats["abort_message"])

    def test_eta_accounts_for_parallel_workers(self):
        cands = [
            self._cand("Mix", f"https://open.spotify.com/track/{i}", f"Artist - {i}") for i in range(1, 5)
        ]

        def slow(output):
            time.sleep(0.05)
            return "ok"

        downloader = FakeDownloader({f"https://open.spotify.com/track/{i}": slow for i in range(1, 5)})
        (pending, ok, failed, already, rate_limited), pending_map, failed_state, stats, progress = self._run(
            cands, downloader, at_once=2
        )
        self.assertEqual(ok, 4)
        self.assertEqual(progress["workers"], 2)
        # При 2 потоках среднее на песню = elapsed * workers / done, т.е. примерно
        # время одной загрузки (~0.05 c), а не половина от него.
        self.assertGreaterEqual(progress["avg_seconds"], 0.04)


class ScanOnceTests(TempEnvTestCase):
    def setUp(self):
        super().setUp()
        self.playlist = app.Playlist(1, "Mix", "https://open.spotify.com/playlist/pl1", 3, "playlist", "pl1")
        self.t1 = app.Track("Song One", "Artist A", "https://open.spotify.com/track/1")
        self.t2 = app.Track("Song One", "Artist A", "https://open.spotify.com/track/2")
        self.t3 = app.Track("Song Two", "Artist B", "https://open.spotify.com/track/3")
        self.tracks = {self.playlist.url: [self.t1, self.t2, self.t3]}

    def test_first_run_downloads_missing_and_skips_duplicates(self):
        downloader = FakeDownloader()
        load_calls = []
        summary = self.run_scan([self.playlist], self.tracks, downloader, load_calls=load_calls)
        self.assertTrue(summary["baseline"])
        self.assertEqual(summary["error"], "")
        self.assertEqual(summary["downloaded"], 2)
        self.assertEqual(summary["duplicates"], 1)
        self.assertEqual(summary["pending"], 0)
        self.assertEqual(len(downloader.calls), 2)
        self.assertNotIn(self.t2.url, downloader.calls)
        self.assertTrue((self.music / "Mix" / "Artist A - Song One.mp3").is_file())
        self.assertTrue((self.music / "Mix" / "Artist B - Song Two.mp3").is_file())
        self.assertEqual(len(watcher.read_downloaded_entries()), 2)
        self.assertTrue(self.new_file.exists())
        self.assertTrue(self.old_file.exists())

        # Вторая проверка: токен берётся из кэша, браузер не запускается,
        # уже скачанное не качается повторно.
        summary2 = self.run_scan([self.playlist], self.tracks, downloader, load_calls=load_calls)
        self.assertEqual(len(load_calls), 1)
        self.assertEqual(summary2["downloaded"], 0)
        self.assertEqual(summary2["duplicates"], 1)
        self.assertEqual(summary2["pending"], 0)
        self.assertEqual(len(downloader.calls), 2)

    def test_empty_allowed_is_waiting_not_error(self):
        downloader = FakeDownloader()
        summary = self.run_scan([self.playlist], self.tracks, downloader, config=self.config(allowed=""))
        self.assertTrue(summary["waiting"])
        self.assertEqual(summary["error"], "")
        self.assertEqual(downloader.calls, [])

    def test_offline_skips_browser(self):
        downloader = FakeDownloader()
        load_calls = []
        with mock.patch.object(watcher, "internet_available", return_value=False):
            summary = watcher.scan_once(
                config=self.config(),
                logger=self.logger(),
                client_factory=lambda lg, index=0: downloader,
            )
        self.assertTrue(summary["offline"])
        self.assertEqual(summary["error"], "")
        self.assertEqual(load_calls, [])
        self.assertEqual(downloader.calls, [])

    def test_transient_error_retried_next_cycle(self):
        downloader = FakeDownloader({self.t1.url: "Spotdown ответил HTTP 500"})
        summary = self.run_scan([self.playlist], {self.playlist.url: [self.t1]}, downloader)
        self.assertEqual(summary["downloaded"], 0)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["pending"], 1)
        self.assertEqual(summary["error"], "")
        state = watcher.read_state()
        self.assertEqual(state.get("failed") or {}, {})
        self.assertIn(f"Mix|{self.t1.url}", state.get("pending") or {})

        downloader.behavior.clear()
        summary2 = self.run_scan([self.playlist], {self.playlist.url: [self.t1]}, downloader)
        self.assertEqual(summary2["downloaded"], 1)
        self.assertEqual(summary2["pending"], 0)
        self.assertEqual(watcher.read_state().get("failed") or {}, {})

    def test_permanent_error_not_retried(self):
        downloader = FakeDownloader({self.t1.url: spotdown.SpotdownPermanentError("No songs found")})
        summary = self.run_scan([self.playlist], {self.playlist.url: [self.t1]}, downloader)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["pending"], 0)
        state = watcher.read_state()
        self.assertIn(f"Mix|{self.t1.url}", state.get("failed") or {})
        self.assertEqual(state["failed"][f"Mix|{self.t1.url}"]["kind"], "permanent")

        summary2 = self.run_scan([self.playlist], {self.playlist.url: [self.t1]}, downloader)
        self.assertEqual(len(downloader.calls), 1)
        self.assertEqual(summary2["downloaded"], 0)

    def test_legacy_transient_failed_entry_is_retried(self):
        watcher.write_json(
            self.state_file,
            {
                "allowed_signature": "1",
                "selected": {"playlist:pl1": "Mix"},
                "failed": {
                    f"Mix|{self.t1.url}": {
                        "folder": "Mix",
                        "url": self.t1.url,
                        "title": "Artist A — Song One",
                        "error": "Spotdown ответил HTTP 500",
                        "at": "2026-12-23 10:00:00",
                    }
                },
            },
        )
        downloader = FakeDownloader()
        summary = self.run_scan([self.playlist], {self.playlist.url: [self.t1]}, downloader)
        self.assertEqual(summary["downloaded"], 1)
        self.assertEqual(summary["unavailable"], 0)
        self.assertEqual(downloader.calls, [self.t1.url])
        self.assertEqual(watcher.read_state().get("failed") or {}, {})

    def test_legacy_transient_failed_entry_removed_even_if_download_fails(self):
        watcher.write_json(
            self.state_file,
            {
                "allowed_signature": "1",
                "selected": {"playlist:pl1": "Mix"},
                "failed": {
                    f"Mix|{self.t1.url}": {
                        "folder": "Mix",
                        "url": self.t1.url,
                        "title": "Artist A — Song One",
                        "error": "Spotdown ответил HTTP 500",
                        "at": "2026-12-23 10:00:00",
                    }
                },
            },
        )
        downloader = FakeDownloader({self.t1.url: "Spotdown ответил HTTP 500"})
        summary = self.run_scan([self.playlist], {self.playlist.url: [self.t1]}, downloader)
        self.assertEqual(summary["downloaded"], 0)
        self.assertEqual(summary["pending"], 1)
        state = watcher.read_state()
        self.assertEqual(state.get("failed") or {}, {})
        self.assertIn(f"Mix|{self.t1.url}", state.get("pending") or {})

    def test_window_closed_summary(self):
        downloader = FakeDownloader(
            {self.t1.url: spotdown.SpotdownWindowClosed("окно загрузчика Spotdown закрыто")}
        )
        summary = self.run_scan([self.playlist], {self.playlist.url: [self.t1, self.t3]}, downloader)
        self.assertTrue(summary["window_closed"])
        self.assertEqual(summary["error"], "")
        self.assertEqual(summary["pending"], 2)
        self.assertIn("окно загрузчика", summary["message"])
        self.assertEqual(len(downloader.calls), 1)

    def test_rate_limit_blocks_next_scan(self):
        downloader = FakeDownloader(
            {self.t1.url: spotdown.SpotdownRateLimited("try again in 120 seconds", retry_after=120)}
        )
        summary = self.run_scan([self.playlist], {self.playlist.url: [self.t1, self.t3]}, downloader)
        self.assertTrue(summary["rate_limited"])
        self.assertGreater(summary["rate_limited_until"], time.time())
        self.assertEqual(summary["pending"], 2)
        self.assertEqual(len(downloader.calls), 1)

        load_calls = []
        summary2 = self.run_scan(
            [self.playlist], {self.playlist.url: [self.t1, self.t3]}, downloader, load_calls=load_calls
        )
        self.assertTrue(summary2["rate_limited"])
        self.assertEqual(load_calls, [])
        self.assertEqual(len(downloader.calls), 1)
        self.assertIn("повторю после", summary2["message"])

    def test_token_expired_refreshes_via_browser(self):
        downloader = FakeDownloader()
        load_calls = []
        # В кэше лежит устаревший токен: первая попытка идёт без браузера,
        # получает TokenExpired и перезапрашивает токен через браузер.
        watcher.save_spotify_cache([self.playlist], "token-old")

        def fetch(client, playlist):
            if client == "token-old":
                raise app.TokenExpired()
            return [self.t1]

        summary = self.run_scan(
            [self.playlist],
            {self.playlist.url: fetch},
            downloader,
            load_calls=load_calls,
            token="token-new",
        )
        self.assertEqual(summary["downloaded"], 1)
        self.assertEqual(len(load_calls), 1)
        cache = watcher.read_state().get("spotify_cache") or {}
        self.assertEqual(cache.get("token"), "token-new")


if __name__ == "__main__":
    unittest.main()
