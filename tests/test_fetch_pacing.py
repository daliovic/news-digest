"""Per-host pacing and the one retry of feed requests (W1). Fake clock and sleep: no test really waits."""

import itertools
import threading
from datetime import UTC, datetime

import pytest

from news_digest.config import FetchConfig
from news_digest.pipeline import collect as collect_step
from news_digest.pipeline import fetch
from news_digest.pipeline.fetch import Source, fetch_feeds, parse_retry_after, plan_tasks, retry_delay
from tests.fake_http import FakeTransport, http_error

NOW = datetime(2026, 11, 28, 7, 0, tzinfo=UTC)
SINCE = datetime(2026, 11, 27, 7, 0, tzinfo=UTC)
GNEWS = "https://news.google.com/rss/search?q="


def src(name: str, url: str) -> Source:
    return Source(section="tech", name=name, type="rss", url=url)


def gnews(n: int) -> list[Source]:
    return [src(f"G{i}", f"{GNEWS}{i}") for i in range(n)]


class Clock:
    """A fake monotonic clock: `sleep` moves it forward and records the wait."""

    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []
        self.lock = threading.Lock()

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        with self.lock:
            self.sleeps.append(round(seconds, 6))
            self.now += seconds


class Timed(FakeTransport):
    """A FakeTransport that also records the clock time of each request."""

    def __init__(self, clock: Clock, routes: dict) -> None:
        super().__init__(routes)
        self.clock = clock
        self.times: list[tuple[str, float]] = []

    def __call__(self, req):
        self.times.append((req.url, self.clock()))
        return super().__call__(req)


def run(sources, transport, clock, pacing=None, cancel=None):
    return fetch_feeds(sources, SINCE, NOW, transport, cancel, pacing=pacing, sleep=clock.sleep, clock=clock)


# --- Retry-After -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("7", 7.0),
        (" 0 ", 0.0),
        ("Sat, 28 Nov 2026 07:00:30 GMT", 30.0),
        ("Sat, 28 Nov 2026 06:59:00 GMT", 0.0),  # a date in the past: no wait
        ("soon", None),
        ("-5", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_retry_after(value, expected):
    assert parse_retry_after(value, NOW) == expected


def test_retry_delay_rules():
    url = GNEWS + "x"
    assert retry_delay(http_error(url, 429)) == fetch.DEFAULT_BACKOFF_S
    assert retry_delay(http_error(url, 429, {"Retry-After": "soon"})) == fetch.DEFAULT_BACKOFF_S
    assert retry_delay(http_error(url, 429, {"Retry-After": "3"})) == 3.0
    assert retry_delay(http_error(url, 429, {"Retry-After": "60"})) == 60.0
    assert retry_delay(http_error(url, 429, {"Retry-After": "61"})) is None  # over the cap: no retry
    assert retry_delay(http_error(url, 503)) is None  # a 503 needs a Retry-After
    assert retry_delay(http_error(url, 503, {"Retry-After": "2"})) == 2.0
    assert retry_delay(http_error(url, 500, {"Retry-After": "2"})) is None
    assert retry_delay(http_error(url, 404)) is None


def test_retry_after_date_counts_from_the_server_date():
    headers = {"Retry-After": "Sat, 28 Nov 2026 07:00:20 GMT", "Date": "Sat, 28 Nov 2026 07:00:00 GMT"}
    # The local clock is an hour off; the server's own Date header is used.
    assert retry_delay(http_error(GNEWS, 429, headers), datetime(2026, 11, 28, 8, 0, tzinfo=UTC)) == 20.0
    no_date = {"Retry-After": "Sat, 28 Nov 2026 07:00:20 GMT"}
    assert retry_delay(http_error(GNEWS, 429, no_date), NOW) == 20.0


# --- pacing ------------------------------------------------------------------------------------------------


def test_google_news_requests_are_spaced_by_the_default_interval():
    clock = Clock()
    other = src("Blog", "https://blog.example.org/atom.xml")
    transport = Timed(clock, {GNEWS: "gnews.xml", "https://blog.example.org/": "atom.xml"})
    results = run([*gnews(3), other], transport, clock)
    assert [error for _, _, error in results] == [None] * 4
    starts = [t for url, t in transport.times if url.startswith(GNEWS)]
    assert [round(b - a, 6) for a, b in itertools.pairwise(starts)] == [2.5, 2.5]
    assert clock.sleeps == [2.5, 2.5]  # the other host never waits


def test_default_intervals_and_overrides():
    default = FetchConfig()
    assert default.interval_for("news.google.com") == 2.5
    assert default.interval_for("blog.example.org") == 0.0
    assert default.interval_for(None) == 0.0
    custom = FetchConfig(1.0, {"news.google.com": 0.0})
    assert custom.interval_for("news.google.com") == 0.0 and custom.interval_for("x.example.com") == 1.0


def test_plan_tasks_groups_only_hosts_with_an_interval():
    sources = [
        src("A1", "https://a.example.com/1"),
        src("G1", GNEWS + "1"),
        src("A2", "https://a.example.com/2"),
        src("G2", GNEWS + "2"),
        src("B1", "https://b.example.com/1"),
        src("B2", "https://b.example.com/2"),
    ]
    assert plan_tasks(sources, FetchConfig()) == [[0], [1, 3], [2], [4], [5]]
    by_host = FetchConfig(0.0, {"a.example.com": 1.0, "b.example.com": 2.0})
    assert plan_tasks(sources, by_host) == [[0, 2], [1], [3], [4, 5]]
    assert plan_tasks(sources, FetchConfig(1.0, {})) == [[0, 2], [1, 3], [4, 5]]


def test_results_keep_the_order_of_sources():
    clock = Clock()
    sources = [src("A", "https://a.example.com/x"), *gnews(2), src("B", "https://b.example.com/x")]
    results = run(sources, Timed(clock, {GNEWS: "gnews.xml"}), clock)
    assert [s.name for s, _, _ in results] == ["A", "G0", "G1", "B"]
    assert [e is None for _, _, e in results] == [False, True, True, False]  # a and b answer 404


# --- one retry ---------------------------------------------------------------------------------------------


def test_429_is_retried_once_after_retry_after():
    clock = Clock()
    transport = Timed(clock, {GNEWS: [http_error(GNEWS, 429, {"Retry-After": "7"}), "gnews.xml"]})
    [(_, items, error)] = run(gnews(1), transport, clock)
    assert error is None and items
    assert clock.sleeps == [7.0] and len(transport.requests) == 2


def test_retry_keeps_the_host_interval_when_retry_after_is_shorter():
    clock = Clock()
    transport = Timed(clock, {GNEWS: [http_error(GNEWS, 429, {"Retry-After": "1"}), "gnews.xml"]})
    run(gnews(1), transport, clock)
    assert clock.sleeps == [2.5]


def test_429_without_retry_after_uses_the_default_backoff():
    clock = Clock()
    transport = Timed(clock, {GNEWS: [http_error(GNEWS, 429), "gnews.xml"]})
    [(_, _, error)] = run(gnews(1), transport, clock)
    assert error is None and clock.sleeps == [fetch.DEFAULT_BACKOFF_S]


def test_never_more_than_one_retry():
    clock = Clock()
    transport = Timed(clock, {GNEWS: http_error(GNEWS, 429, {"Retry-After": "1"})})
    [(_, items, error)] = run(gnews(1), transport, clock)
    assert items == [] and "429" in error
    assert len(transport.requests) == 2


def test_a_host_that_keeps_refusing_is_not_asked_again_in_the_run():
    clock = Clock()
    transport = Timed(clock, {GNEWS: http_error(GNEWS, 429, {"Retry-After": "1"})})
    results = run(gnews(3), transport, clock)
    assert len(transport.requests) == 2  # the first source and its one retry only
    errors = [error for _, _, error in results]
    assert "429" in errors[0]
    assert errors[1:] == ["G1: news.google.com asked to wait, not sent", "G2: news.google.com asked to wait, not sent"]
    assert clock.sleeps == [2.5]


@pytest.mark.parametrize(
    "reply",
    [
        http_error(GNEWS, 429, {"Retry-After": "3600"}),  # over the cap: not retried
        http_error(GNEWS, 503, {"Retry-After": "3600"}),
    ],
)
def test_a_long_retry_after_stops_the_host_for_the_run(reply):
    clock = Clock()
    transport = Timed(clock, {GNEWS: [reply, "gnews.xml"]})
    results = run(gnews(3), transport, clock)
    assert len(transport.requests) == 1 and clock.sleeps == []
    assert [e.endswith("asked to wait, not sent") for _, _, e in results[1:]] == [True, True]


def test_other_errors_do_not_stop_the_host():
    clock = Clock()
    transport = Timed(clock, {GNEWS: [http_error(GNEWS, 503), http_error(GNEWS, 404), "gnews.xml"]})
    results = run(gnews(3), transport, clock)
    assert len(transport.requests) == 3
    assert [e is None for _, _, e in results] == [False, False, True]


def test_a_refused_host_does_not_stop_other_hosts():
    clock = Clock()
    other = src("Blog", "https://blog.example.org/atom.xml")
    transport = Timed(clock, {GNEWS: http_error(GNEWS, 429), "https://blog.example.org/": "atom.xml"})
    results = run([*gnews(2), other], transport, clock)
    assert results[2][2] is None and results[1][2].endswith("asked to wait, not sent")


@pytest.mark.parametrize(
    ("code", "headers"),
    [(429, {"Retry-After": "3600"}), (503, {}), (500, {"Retry-After": "1"}), (404, {})],
)
def test_no_retry(code, headers):
    clock = Clock()
    transport = Timed(clock, {GNEWS: [http_error(GNEWS, code, headers), "gnews.xml"]})
    [(_, _, error)] = run(gnews(1), transport, clock)
    assert str(code) in error and len(transport.requests) == 1 and clock.sleeps == []


def test_503_with_retry_after_is_retried():
    clock = Clock()
    transport = Timed(clock, {GNEWS: [http_error(GNEWS, 503, {"Retry-After": "4"}), "gnews.xml"]})
    [(_, _, error)] = run(gnews(1), transport, clock)
    assert error is None and clock.sleeps == [4.0] and len(transport.requests) == 2


def test_network_errors_are_not_retried():
    clock = Clock()
    transport = Timed(clock, {GNEWS: [TimeoutError("slow"), "gnews.xml"]})
    [(_, _, error)] = run(gnews(1), transport, clock)
    assert "TimeoutError" in error and len(transport.requests) == 1


# --- cancel ------------------------------------------------------------------------------------------------


def test_cancel_during_the_host_wait_skips_the_rest():
    cancel = threading.Event()
    clock = Clock()

    def sleep(seconds):
        clock.sleep(seconds)
        cancel.set()

    transport = Timed(clock, {GNEWS: "gnews.xml"})
    results = fetch_feeds(gnews(3), SINCE, NOW, transport, cancel, sleep=sleep, clock=clock)
    assert len(transport.requests) == 1
    assert [(len(items) > 0, error) for _, items, error in results] == [(True, None), (False, None), (False, None)]


def test_cancel_during_the_retry_wait_reports_the_first_error():
    cancel = threading.Event()
    clock = Clock()

    def sleep(seconds):
        clock.sleep(seconds)
        cancel.set()

    transport = Timed(clock, {GNEWS: [http_error(GNEWS, 429), "gnews.xml"]})
    [(_, _, error)] = fetch_feeds(gnews(1), SINCE, NOW, transport, cancel, sleep=sleep, clock=clock)
    assert "429" in error and len(transport.requests) == 1


# --- wiring ------------------------------------------------------------------------------------------------


def test_collect_passes_fetch_options_to_fetch_feeds(monkeypatch, fixtures):
    seen = {}

    def fake_fetch_feeds(sources, since, now, transport, cancel=None, **kw):
        seen.update(kw)
        return [(s, [], None) for s in sources]

    monkeypatch.setattr(collect_step, "fetch_feeds", fake_fetch_feeds)
    pacing = FetchConfig(1.0, {})
    collect_step.collect(
        fetch.load_sources(fixtures / "sources.json"),
        now=NOW,
        window_hours=24,
        timezone="UTC",
        muted=set(),
        reddit_cfg=None,
        transport=FakeTransport(),
        fetch_options={"pacing": pacing},
    )
    assert seen == {"pacing": pacing}
