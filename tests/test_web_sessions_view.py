"""Session rows of the Account page: short times in the app time zone and a short device name per user agent."""

from zoneinfo import ZoneInfo

import pytest

from news_digest.web.sessions_view import device_label, short_time

TUNIS = ZoneInfo("Africa/Tunis")

CHROME_WINDOWS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def test_short_time_uses_the_app_time_zone_and_the_short_format():
    assert short_time("2026-12-02T10:38:04+00:00", TUNIS) == "Wed 2 Dec, 11:38"


def test_short_time_reads_a_time_without_zone_as_utc():
    assert short_time("2026-12-02T10:38:04", TUNIS) == "Wed 2 Dec, 11:38"


@pytest.mark.parametrize("value", ["", "not a date"])
def test_short_time_keeps_unreadable_text(value):
    assert short_time(value, TUNIS) == value


@pytest.mark.parametrize(
    ("ua", "label"),
    [
        (CHROME_WINDOWS, "Chrome on Windows"),
        (
            "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Mobile Safari/537.36",
            "Chrome on Android",
        ),
        (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
            "Version/18.1 Mobile/15E148 Safari/604.1",
            "Safari on iPhone",
        ),
        (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
            "CriOS/131.0.6778.73 Mobile/15E148 Safari/604.1",
            "Chrome on iPhone",
        ),
        (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
            "Version/18.1 Safari/605.1.15",
            "Safari on macOS",
        ),
        ("Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0", "Firefox on Linux"),
        (CHROME_WINDOWS + " Edg/131.0.0.0", "Edge on Windows"),
        (CHROME_WINDOWS + " OPR/115.0.0.0", "Opera on Windows"),
        (
            "Mozilla/5.0 (Linux; Android 14; SM-S921B) AppleWebKit/537.36 (KHTML, like Gecko) "
            "SamsungBrowser/26.0 Chrome/122.0.0.0 Mobile Safari/537.36",
            "Samsung Internet on Android",
        ),
        (
            "Mozilla/5.0 (X11; CrOS x86_64 14541.0.0) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            "Chrome on ChromeOS",
        ),
        ("Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "A browser on Windows"),
        ("curl/8.5.0", "curl"),
        ("", "Unknown browser"),
        ("   ", "Unknown browser"),
        ("(((", "Unknown browser"),
    ],
)
def test_device_label(ua, label):
    assert device_label(ua) == label
