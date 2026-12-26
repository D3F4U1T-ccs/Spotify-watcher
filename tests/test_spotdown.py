# -*- coding: utf-8 -*-
"""Тесты вспомогательных функций spotdown.py (без запуска браузера)."""

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import spotdown


class ParseRetryAfterTests(unittest.TestCase):
    def test_seconds_from_message(self):
        self.assertEqual(spotdown.parse_retry_after("Rate limit, try again in 827 seconds"), 827)
        self.assertEqual(spotdown.parse_retry_after("Spotdown: слишком много запросов, попробуйте через 45 сек"), 45)

    def test_minutes_and_hours(self):
        self.assertEqual(spotdown.parse_retry_after("try again in 5 minutes"), 300)
        self.assertEqual(spotdown.parse_retry_after("подождите 2 минуты"), 120)
        self.assertEqual(spotdown.parse_retry_after("retry after 1 hour"), 3600)

    def test_headers(self):
        self.assertEqual(spotdown.parse_retry_after("Too Many Requests", {"Retry-After": "42"}), 42)
        self.assertEqual(spotdown.parse_retry_after("", {"retry-after": "7"}), 7)

    def test_nothing(self):
        self.assertEqual(spotdown.parse_retry_after(""), 0)
        self.assertEqual(spotdown.parse_retry_after("no limit info", {}), 0)


class ExceptionTests(unittest.TestCase):
    def test_rate_limited_retry_after(self):
        exc = spotdown.SpotdownRateLimited("limit", retry_after="120")
        self.assertEqual(exc.retry_after, 120)
        self.assertEqual(spotdown.SpotdownRateLimited("limit").retry_after, 0)

    def test_window_closed_is_spotdown_error(self):
        self.assertTrue(issubclass(spotdown.SpotdownWindowClosed, spotdown.SpotdownError))
        self.assertTrue(issubclass(spotdown.SpotdownPermanentError, spotdown.SpotdownError))
        self.assertTrue(issubclass(spotdown.SpotdownCaptchaTimeout, spotdown.SpotdownError))

    def test_captcha_timeout_is_not_retried_immediately(self):
        from unittest import mock

        client = object.__new__(spotdown.SpotdownClient)
        client._session_token = ""
        client._session_expires = 0.0
        with mock.patch.object(
            spotdown.SpotdownClient, "_issue_nonce", side_effect=spotdown.SpotdownCaptchaTimeout("нет токена")
        ) as issue:
            with self.assertRaises(spotdown.SpotdownCaptchaTimeout):
                client._ensure_session(force=True)
        self.assertEqual(issue.call_count, 1)


class Mp3ValidationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, name, data):
        path = self.tmp / name
        path.write_bytes(data)
        return path

    def test_id3_valid(self):
        path = self._write("id3.mp3", b"ID3" + b"\x00" * 20000)
        self.assertTrue(spotdown.is_valid_mp3_file(path))

    def test_frame_sync_valid(self):
        path = self._write("sync.mp3", b"\xff\xfb" + b"\x00" * 20000)
        self.assertTrue(spotdown.is_valid_mp3_file(path))

    def test_html_invalid(self):
        path = self._write("page.mp3", b"<!DOCTYPE html>" + b" " * 20000)
        self.assertFalse(spotdown.is_valid_mp3_file(path))

    def test_too_small_invalid(self):
        path = self._write("small.mp3", b"ID3" + b"\x00" * 100)
        self.assertFalse(spotdown.is_valid_mp3_file(path))

    def test_missing_invalid(self):
        self.assertFalse(spotdown.is_valid_mp3_file(self.tmp / "nope.mp3"))


if __name__ == "__main__":
    unittest.main()
