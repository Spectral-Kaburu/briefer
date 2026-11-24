"""Tests for search.py (T2.1) and the local-Firecrawl backup (T2.2).

Normalized `SearchResult`, news/text auto-detection, timelimit widening,
rate-limit handling with backoff, and the `/search` fallback. Both dependencies
are injected, so nothing here hits the network.
"""

from __future__ import annotations

import asyncio
import logging
import typing as t
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from ddgs.exceptions import DDGSException, RatelimitException, TimeoutException

from briefing.fetch.local import FirecrawlSearch
from briefing.search import (
    _NEWS_MARKERS,
    _NO_DATE,
    DdgProvider,
    PreferredSite,
    Searcher,
    SearchProviderChain,
    SearchResult,
    SearxngProvider,
    _rerank_results,
    detect_mode,
    looks_technical,
    parse_age,
    widen_timelimit,
)

# A ddgs news() hit: title/url/body/date/source (per NOTES-APIS.md).
NEWS_HIT: dict[str, t.Any] = {
    "title": "Bank raises lending rate",
    "url": "https://example.com/a",
    "body": "The central bank raised rates by fifty basis points.",
    "date": "2026-10-30T06:00:00+00:00",
    "source": "Reuters",
}
# A ddgs text() hit: title/url/body only, no date, no source.
TEXT_HIT: dict[str, t.Any] = {
    "title": "Lending rates explained",
    "url": "https://example.com/b",
    "body": "A primer on what lending rates mean.",
}


# --- SearchResult normalization -------------------------------------------


def test_result_is_a_normalized_record() -> None:
    result = SearchResult.from_ddgs(NEWS_HIT, origin="news")
    assert result.title == "Bank raises lending rate"
    assert result.url == "https://example.com/a"
    assert result.snippet == NEWS_HIT["body"]
    assert result.source == "Reuters"
    assert result.origin == "news"


def test_text_hit_has_no_age_or_source() -> None:
    """Verified: text() emits no date/source fields (NOTES-APIS.md)."""
    result = SearchResult.from_ddgs(TEXT_HIT, origin="text")
    assert result.age == ""
    assert result.source == ""
    assert result.snippet == TEXT_HIT["body"]


def test_missing_fields_do_not_raise() -> None:
    """A hit with only a url must still normalize; be defensive per NOTES-APIS."""
    result = SearchResult.from_ddgs({"url": "https://example.com/c"}, origin="text")
    assert result.url == "https://example.com/c"
    assert result.title == ""
    assert result.snippet == ""


def test_result_drops_whitespace() -> None:
    hit = {"title": "  spaced  ", "url": " https://example.com/d ", "body": " text "}
    result = SearchResult.from_ddgs(hit, origin="text")
    assert result.title == "spaced"
    assert result.snippet == "text"


def test_result_can_be_ranked_by_recency() -> None:
    older = SearchResult.from_ddgs(NEWS_HIT, origin="news")
    newer = SearchResult.from_ddgs({**NEWS_HIT, "date": "2026-10-31T06:00:00+00:00"}, origin="news")
    assert older.published_at < newer.published_at


def test_result_without_a_date_sorts_last() -> None:
    dated = SearchResult.from_ddgs(NEWS_HIT, origin="news")
    undated = SearchResult.from_ddgs(TEXT_HIT, origin="text")
    assert sorted([undated, dated], key=lambda r: r.published_at) == [dated, undated]


# --- age parsing ----------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-10-30T06:00:00+00:00", datetime(2026, 10, 30, 6, tzinfo=UTC)),
        ("2026-10-30 06:00:00", datetime(2026, 10, 30, 6, tzinfo=UTC)),
        ("2026-10-30", datetime(2026, 10, 30, tzinfo=UTC)),
    ],
)
def test_parse_age_accepts_common_shapes(raw: str, expected: datetime) -> None:
    assert parse_age(raw) == expected


def test_parse_age_returns_none_for_junk() -> None:
    assert parse_age("not a date") is None
    assert parse_age("") is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # No timezone: some engines omit it, and dropping the hit silently loses
        # a real result from the recency ranking.
        ("2026-10-30T06:00:00", datetime(2026, 10, 30, 6, tzinfo=UTC)),
        ("2026-10-30 06:00:00 UTC", datetime(2026, 10, 30, 6, tzinfo=UTC)),
        ("2026-10-30T06:00:00.123456+00:00", datetime(2026, 10, 30, 6, tzinfo=UTC)),
    ],
)
def test_parse_age_accepts_timezone_less_and_fractional_forms(raw: str, expected: datetime) -> None:
    assert parse_age(raw) == expected


def test_parse_age_handles_relative_forms() -> None:
    """ddgs news engines sometimes emit relative strings rather than ISO dates."""
    before = datetime.now(UTC) - timedelta(hours=3)
    parsed = parse_age("3 hours ago")
    assert parsed is not None
    assert before <= parsed <= datetime.now(UTC)


# --- mode detection -------------------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "latest flooding in Nairobi",
        "breaking news on the rail strike",
        "today's headlines",
        "news about the election",
        "what happened this morning",
    ],
)
def test_news_queries_are_detected(query: str) -> None:
    assert detect_mode(query) == "news"


@pytest.mark.parametrize(
    "query",
    [
        "how does a lending rate work",
        "difference between fiscal and monetary policy",
        "explain the structure of the senate",
        "what is the latest version of python",
    ],
)
def test_plain_queries_are_detected(query: str) -> None:
    assert detect_mode(query) == "text"


def test_detection_is_case_insensitive() -> None:
    assert detect_mode("LATEST flooding") == "news"


# --- technical and update queries are not news queries (2026-11-23) ----------


@pytest.mark.parametrize(
    "query",
    [
        # The owner's failing query: "alert" and "TLS" are technical, not news.
        "ERROR 2026 (HY000): TLS/SSL error: tlsv1 alert internal error",
        "how do I fix a kubernetes alert",
        # "update" is a system-administration verb here, not a news cue.
        "error after apt update",
        "how do I install a windows update",
        # "latest" is a version cue, not a news cue.
        "is 2.5 the latest release",
        "what is the latest version of python",
    ],
)
def test_technical_and_update_queries_are_text(query: str) -> None:
    assert detect_mode(query) == "text"


@pytest.mark.parametrize(
    "query",
    [
        "latest breaking news in kenya",
        "what happened today in nairobi",
        "breaking story about the rail strike",
        "news about the election",
    ],
)
def test_real_news_queries_stay_news(query: str) -> None:
    """The genuine-news class must not regress to text."""
    assert detect_mode(query) == "news"


@pytest.mark.parametrize(
    "query",
    [
        # A common-English verb is not enough to make a query technical.
        "news update on the rail strike",
        "storm update in mombasa",
        "virus update today",
        "covid update this morning",
        # A news event is not a stack trace.
        "plane crash today",
        "market crash news today",
        # A brand in a story is not an operational question.
        "docker outage news today",
        "kubernetes company news today",
        # An official statement is not a software release.
        "the latest release from the government",
        "latest news release from the red cross",
    ],
)
def test_news_cues_are_not_technical_false_positives(query: str) -> None:
    """A news query that merely contains a technical word stays a news query.

    The first cut of `looks_technical` matched bare `update`/`install`/`build`,
    bare `crash`, and bare brand names, so every one of these lost its recency
    filter and was answered by the text endpoint instead of the news feed.
    2026-11-24: found by the whole-branch review, then fixed.
    """
    assert looks_technical(query) is False
    assert detect_mode(query) == "news"


@pytest.mark.parametrize(
    "query",
    [
        "build momentum after the summit",
        "update the community on the resumption",
        "compile a report on the strike",
        "upgrade the experience",
    ],
)
def test_english_uses_of_the_build_verbs_are_not_technical(query: str) -> None:
    """The ambiguous verbs need a technical object to mean anything.

    These carry no news cue, so `detect_mode` says `text` for them either way —
    what matters is that `looks_technical` does not claim them.
    """
    assert looks_technical(query) is False


def test_detection_needs_a_word_boundary() -> None:
    """'newest' contains 'news' but is not a news query."""
    assert detect_mode("the newest lending rates") == "text"


@pytest.mark.parametrize(
    ("marker", "punct"),
    [
        ("news", ":"),
        ("news", ","),
        ("news", "."),
        ("news", ";"),
        ("news", "!"),
        ("latest", ","),
        ("just in", ":"),
    ],
)
def test_a_marker_survives_punctuation_after_it(marker: str, punct: str) -> None:
    """A colon, comma, full stop or exclamation mark is not part of the marker.

    "news, the border has reopened" is a news query. Before 2026-11-24 the check
    was `" news " in " news the "`, which could not see past the comma, so it
    fell through to the text endpoint and lost the recency filter.
    """
    assert detect_mode(f"{marker}{punct} the border has reopened") == "news"


# --- every marker must still be able to reach the news endpoint ------------


@pytest.mark.parametrize("marker", sorted(_NEWS_MARKERS))
def test_every_news_marker_can_still_reach_news(marker: str) -> None:
    """Each marker drives `detect_mode` to news in at least one realistic query.

    This is the test that catches the regression this class already produced
    once: `update` sat in `_NEWS_MARKERS` while `_TECHNICAL_RE`'s bare verb form
    claimed every realistic "update" question, so the marker was dead in
    production while its own test still passed. A marker that no realistic query
    can reach is a lie in the code, and this test names each one.

    Deliberately not asserted: that a *specific* sentence is news. Only that the
    marker is not unreachable.
    """
    sentences = [
        # A subject either side of the marker, in both capitalisations.
        f"{marker} report from nairobi",
        f"the {marker} announcement yesterday",
        f"what is the {marker} story",
        f"latest {marker} in kenya",
        f"{marker.title()} from the ministry",
    ]
    assert any(detect_mode(s) == "news" for s in sentences), (
        f"news marker {marker!r} is unreachable: every realistic phrasing of it"
        " classifies as text, so the marker is dead in production"
    )


# --- one representative per marker, pinned as news ------------------------


@pytest.mark.parametrize(
    ("marker", "query"),
    [
        ("latest", "latest rainfall in nairobi"),
        ("breaking", "breaking rain alert in nairobi"),
        ("news", "rainfall news from the met department"),
        ("headline", "the main headline in the morning papers"),
        ("today", "rain in nairobi today"),
        ("today's", "today's transport plan announced"),
        ("yesterday", "yesterday the talks collapsed in vienna"),
        ("this week", "this week the council meets"),
        ("this month", "this month the census closes"),
        ("just in", "just in: the border has reopened"),
        ("developing", "developing situation on the coast road"),
        ("update", "update on the rail strike in the city"),
        ("alert", "traffic alert on the highway this morning"),
        ("this morning", "early rain this morning delayed the trains"),
    ],
)
def test_one_realistic_query_per_marker_is_news(marker: str, query: str) -> None:
    """The sentence a person would actually type for each marker.

    Paired with the reachability test above: this one pins a *specific* query per
    marker, so a change that keeps `update` reachable only through a contorted
    phrasing still fails here.
    """
    assert detect_mode(query) == "news", f"expected news for {marker!r}: {query!r}"


def test_query_is_trimmed() -> None:
    assert detect_mode("  latest flooding  ") == "news"


# --- timelimit widening ---------------------------------------------------


@pytest.mark.parametrize(
    ("limit", "expected"),
    [
        (None, None),
        ("d", "w"),
        ("w", "m"),
        ("m", "y"),
        ("y", "y"),
    ],
)
def test_widen_timelimit_widens_by_one_step(limit: str | None, expected: str | None) -> None:
    assert widen_timelimit(limit) == expected


def test_widening_never_wraps_around() -> None:
    assert widen_timelimit("y") == "y"


# --- the searcher ---------------------------------------------------------


class FakeDDGS:
    """Stands in for `ddgs.DDGS`, recording the call it was given."""

    def __init__(
        self,
        *,
        news: list[dict[str, t.Any]] | None = None,
        text: list[dict[str, t.Any]] | None = None,
        news_raises: Exception | None = None,
        news_failures: int | None = None,
        text_raises: Exception | None = None,
    ) -> None:
        # Default: raise on every call, so a "never succeeds" case needs no count.
        self._news_failures = news_failures if news_failures is not None else 1 << 30
        self._news = news if news is not None else []
        self._text = text if text is not None else []
        self._news_raises = news_raises
        self._text_raises = text_raises
        self.news_calls: list[dict[str, t.Any]] = []
        self.text_calls: list[dict[str, t.Any]] = []
        self._news_calls = 0

    def news(self, query: str, **kwargs: t.Any) -> list[dict[str, t.Any]]:
        self.news_calls.append({"query": query, **kwargs})
        self._news_calls += 1
        if self._news_raises is not None and self._news_calls <= self._news_failures:
            raise self._news_raises
        return self._news

    def text(self, query: str, **kwargs: t.Any) -> list[dict[str, t.Any]]:
        self.text_calls.append({"query": query, **kwargs})
        if self._text_raises is not None:
            raise self._text_raises
        return self._text

    def __enter__(self) -> t.Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None


@pytest.fixture
def fake() -> FakeDDGS:
    return FakeDDGS(news=[NEWS_HIT, {**NEWS_HIT, "url": "https://example.com/2"}])


def _searcher(**kwargs: t.Any) -> Searcher:
    return Searcher(**kwargs)


def test_news_query_uses_news_endpoint(fake: FakeDDGS) -> None:
    searcher = _searcher(ddgs_factory=lambda: fake)
    results = asyncio.run(searcher.search("latest flooding"))
    assert [r.origin for r in results] == ["news", "news"]
    assert len(fake.news_calls) == 1
    assert fake.text_calls == []


def test_forced_news_mode_beats_a_plain_query() -> None:
    """SPEC section 3's --news: the flag decides, not the query's words."""
    fake = FakeDDGS(news=[NEWS_HIT])
    searcher = _searcher(ddgs_factory=lambda: fake, mode="news")
    results = asyncio.run(searcher.search("how does a lending rate work"))
    assert [r.origin for r in results] == ["news"]
    assert len(fake.news_calls) == 1
    assert fake.text_calls == []


def test_forced_web_mode_beats_a_news_query() -> None:
    """SPEC section 3's --web: ditto, in the other direction."""
    fake = FakeDDGS(text=[TEXT_HIT])
    searcher = _searcher(ddgs_factory=lambda: fake, mode="text")
    results = asyncio.run(searcher.search("latest breaking flooding"))
    assert [r.origin for r in results] == ["text"]
    assert len(fake.text_calls) == 1
    assert fake.news_calls == []


def test_no_forced_mode_auto_detects_from_the_query(fake: FakeDDGS) -> None:
    """The default stays SPEC section 2's auto-detect."""
    searcher = _searcher(ddgs_factory=lambda: fake)
    assert searcher.mode_for("latest flooding") == "news"
    assert searcher.mode_for("how a lending rate works") == "text"
    assert searcher.mode_for("latest flooding") == "news"


def test_plain_query_uses_text_endpoint() -> None:
    fake = FakeDDGS(text=[TEXT_HIT])
    searcher = _searcher(ddgs_factory=lambda: fake)
    results = asyncio.run(searcher.search("how does a lending rate work"))
    assert [r.origin for r in results] == ["text"]
    assert len(fake.text_calls) == 1
    assert fake.news_calls == []


def test_results_are_normalized_from_news(fake: FakeDDGS) -> None:
    searcher = _searcher(ddgs_factory=lambda: fake)
    results = asyncio.run(searcher.search("latest flooding"))
    assert results[0].title == "Bank raises lending rate"
    assert results[0].source == "Reuters"


def test_timelimit_is_passed_through(fake: FakeDDGS) -> None:
    searcher = _searcher(ddgs_factory=lambda: fake, timelimit="d", region="ke-en")
    asyncio.run(searcher.search("latest flooding"))
    assert fake.news_calls[0]["timelimit"] == "d"
    assert fake.news_calls[0]["region"] == "ke-en"


def test_max_results_is_passed_through(fake: FakeDDGS) -> None:
    searcher = _searcher(ddgs_factory=lambda: fake, max_results=3)
    asyncio.run(searcher.search("latest flooding"))
    assert fake.news_calls[0]["max_results"] == 3


def test_empty_results_do_not_raise(fake: FakeDDGS) -> None:
    empty = FakeDDGS()
    searcher = _searcher(ddgs_factory=lambda: empty)
    assert asyncio.run(searcher.search("latest flooding")) == []


# --- rate limiting --------------------------------------------------------


def test_rate_limit_retries_then_succeeds() -> None:
    fake = FakeDDGS(news=[NEWS_HIT], news_raises=RatelimitException("slow down"), news_failures=1)
    searcher = _searcher(ddgs_factory=lambda: fake, backoff_s=0)
    results = asyncio.run(searcher.search("latest flooding"))
    assert [r.title for r in results] == ["Bank raises lending rate"]
    assert len(fake.news_calls) == 2  # one failure, one success


def test_rate_limit_gives_up_after_the_retry_budget() -> None:
    fake = FakeDDGS(news=[], news_raises=RatelimitException("slow down"))
    searcher = _searcher(ddgs_factory=lambda: fake, backoff_s=0, max_retries=2)
    results = asyncio.run(searcher.search("latest flooding"))
    assert results == []
    assert len(fake.news_calls) == 3  # the try plus two retries


def test_timeout_is_retried_once() -> None:
    fake = FakeDDGS(news=[NEWS_HIT], news_raises=TimeoutException("too slow"), news_failures=1)
    searcher = _searcher(ddgs_factory=lambda: fake, backoff_s=0)
    results = asyncio.run(searcher.search("latest flooding"))
    assert len(results) == 1
    assert len(fake.news_calls) == 2


def test_retry_uses_the_widened_timelimit() -> None:
    """A rate-limited narrow query is retried wider, per SPEC section 5."""
    fake = FakeDDGS(news=[NEWS_HIT], news_raises=RatelimitException("slow down"), news_failures=1)
    searcher = _searcher(ddgs_factory=lambda: fake, backoff_s=0, timelimit="d")
    asyncio.run(searcher.search("latest flooding"))
    assert fake.news_calls[0]["timelimit"] == "d"
    assert fake.news_calls[1]["timelimit"] == "w"


def test_widening_stops_at_the_top_of_the_scale() -> None:
    fake = FakeDDGS(news=[NEWS_HIT], news_raises=RatelimitException("slow down"), news_failures=1)
    searcher = _searcher(ddgs_factory=lambda: fake, backoff_s=0, timelimit="y")
    asyncio.run(searcher.search("latest flooding"))
    assert [c["timelimit"] for c in fake.news_calls] == ["y", "y"]


def test_other_errors_propagate_as_a_search_failure() -> None:
    fake = FakeDDGS(news=[], news_raises=RuntimeError("boom"))
    searcher = _searcher(ddgs_factory=lambda: fake, backoff_s=0)
    results = asyncio.run(searcher.search("latest flooding"))
    assert results == []
    assert len(fake.news_calls) == 1  # not retried, not a rate limit


# --- backup search via local Firecrawl /search (T2.2) ----------------------

# A /v2/search web item, per NOTES-APIS.md: url, title, description, category.
BASE = "http://localhost:3002"
SEARCH_HIT: dict[str, t.Any] = {
    "url": "https://example.com/e",
    "title": "Bank raises lending rate",
    "description": "The central bank raised rates by fifty basis points.",
    "category": "finance",
}


class FakeFirecrawlSearch:
    """Stands in for local Firecrawl `/search`, recording what it was asked."""

    def __init__(
        self,
        *,
        results: list[dict[str, t.Any]] | None = None,
        raises: Exception | None = None,
    ) -> None:
        self._results = results if results is not None else []
        self._raises = raises
        self.calls: list[dict[str, t.Any]] = []

    async def search(self, query: str, limit: int, mode: str = "web") -> list[SearchResult]:
        # Takes raw item dicts like the old `LocalFirecrawl.search` did and
        # normalizes them, so these tests keep asserting on the *mapping* while
        # matching the return type `Searcher` now expects from a backup.
        self.calls.append({"query": query, "limit": limit, "mode": mode})
        if self._raises is not None:
            raise self._raises
        return [SearchResult.from_search(hit) for hit in self._results]


def test_ddgs_success_never_touches_the_backup(fake: FakeDDGS) -> None:
    """SPEC section 5: the backup is a fallback, not a second opinion."""
    backup = FakeFirecrawlSearch(results=[SEARCH_HIT])
    searcher = _searcher(ddgs_factory=lambda: fake, backup=backup, backoff_s=0)
    results = asyncio.run(searcher.search("latest flooding"))
    assert [r.origin for r in results] == ["news", "news"]
    assert backup.calls == []  # never consulted


def test_ddgs_failure_falls_back_to_local_search() -> None:
    fake = FakeDDGS(news=[], news_raises=RuntimeError("boom"))
    backup = FakeFirecrawlSearch(results=[SEARCH_HIT])
    searcher = _searcher(ddgs_factory=lambda: fake, backup=backup, backoff_s=0)
    results = asyncio.run(searcher.search("latest flooding"))
    assert [r.title for r in results] == ["Bank raises lending rate"]
    assert backup.calls == [{"query": "latest flooding", "limit": 10, "mode": "news"}]


def test_backup_results_are_normalized() -> None:
    """`description` maps to `snippet`; `category` has no SPEC §5 home and drops."""
    fake = FakeDDGS(news=[], news_raises=RuntimeError("boom"))
    backup = FakeFirecrawlSearch(results=[SEARCH_HIT])
    searcher = _searcher(ddgs_factory=lambda: fake, backup=backup, backoff_s=0)
    result = asyncio.run(searcher.search("latest flooding"))[0]
    assert result.url == "https://example.com/e"
    assert result.snippet == "The central bank raised rates by fifty basis points."
    assert result.source == ""
    assert result.origin == "search"


def test_backup_carries_no_date_so_it_sorts_last() -> None:
    """A /search web item has no verified date field (NOTES-APIS.md)."""
    fake = FakeDDGS(news=[], news_raises=RuntimeError("boom"))
    backup = FakeFirecrawlSearch(results=[SEARCH_HIT])
    searcher = _searcher(ddgs_factory=lambda: fake, backup=backup, backoff_s=0)
    result = asyncio.run(searcher.search("latest flooding"))[0]
    assert result.age == ""
    assert result.published_at == _NO_DATE


def test_rate_limit_also_falls_back() -> None:
    """SPEC section 5: the backup exists for when ddgs is rate-limited."""
    fake = FakeDDGS(news=[], news_raises=RatelimitException("slow down"))
    backup = FakeFirecrawlSearch(results=[SEARCH_HIT])
    searcher = _searcher(ddgs_factory=lambda: fake, backup=backup, backoff_s=0)
    results = asyncio.run(searcher.search("latest flooding"))
    assert len(results) == 1
    assert len(backup.calls) == 1


def test_timeout_also_falls_back() -> None:
    """SPEC section 5: the backup exists for when ddgs times out.

    Distinct from `test_timeout_is_retried_once` (no backup configured, so the
    retry is all that can happen) and from `test_rate_limit_also_falls_back`
    above. A timeout retries once, then exhausts the budget, and the *exhausted*
    timeout is what reaches the backup — so this is the gap that hid T2.2's
    missing adapter.
    """
    fake = FakeDDGS(news=[], news_raises=TimeoutException("too slow"))
    backup = FakeFirecrawlSearch(results=[SEARCH_HIT])
    searcher = _searcher(ddgs_factory=lambda: fake, backup=backup, backoff_s=0)
    results = asyncio.run(searcher.search("latest flooding"))
    assert len(results) == 1
    assert results[0].origin == "search"
    assert backup.calls == [{"query": "latest flooding", "limit": 10, "mode": "news"}]


def test_an_empty_ddgs_answer_says_at_info_that_it_is_trying_the_backup(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An empty answer is a fallback too, and T8.2 decided it says so at INFO.

    A silent `[]` from ddgs is indistinguishable from a dead adapter in the
    output, so the log is the only place the reason survives. Only the *trigger*
    is INFO; a backup that then fails stays at DEBUG, because that is expected
    often enough not to be worth waking up for.
    """
    backup = FakeFirecrawlSearch(results=[SEARCH_HIT])
    searcher = _searcher(ddgs_factory=lambda: FakeDDGS(news=[]), backup=backup, backoff_s=0)
    with caplog.at_level(logging.INFO, logger="briefing.search"):
        results = asyncio.run(searcher.search("latest flooding"))
    assert len(results) == 1
    assert backup.calls, "the empty answer must really reach the backup"
    triggers = [
        record
        for record in caplog.records
        if record.levelno == logging.INFO and "ddgs returned nothing" in record.message
    ]
    assert triggers, [r.message for r in caplog.records]


def test_no_backup_configured_logs_nothing_about_trying_one(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No backup configured: nothing may be logged about trying one.

    The INFO line is a claim about what happens next. With `backup=None` the
    empty answer is the whole result, and logging an attempt that never happens
    would send whoever reads the log chasing a service that is not in play.
    """
    searcher = _searcher(ddgs_factory=lambda: FakeDDGS(news=[]), backoff_s=0)
    with caplog.at_level(logging.INFO, logger="briefing.search"):
        assert asyncio.run(searcher.search("latest flooding")) == []
    assert not [r for r in caplog.records if r.levelno == logging.INFO], [
        r.message for r in caplog.records
    ]


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.message for r in caplog.records if r.levelno == logging.WARNING]


# --- every swallow path now says what and why ----------------------------


def test_a_rate_limited_ddgs_warns_that_the_wider_retry_follows(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A swallowed RatelimitException was invisible: the reader had no way to
    tell a rate limit from an empty answer. The warning names the exception and
    says a wider retry follows, so the widening is not a mystery either.
    """
    fake = FakeDDGS(news=[NEWS_HIT], news_raises=RatelimitException("slow down"), news_failures=1)
    searcher = _searcher(ddgs_factory=lambda: fake, backoff_s=0)
    with caplog.at_level(logging.WARNING, logger="briefing.search"):
        assert asyncio.run(searcher.search("latest flooding"))
    assert [r.exc_info for r in caplog.records if r.levelno == logging.WARNING]
    assert "RatelimitException" in _warnings(caplog)[0]


def test_an_exhausted_retry_budget_says_the_wider_attempt_also_failed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When the wider retry is spent, the log must say both attempts failed, not
    just repeat the first rate limit as if it were the only thing that happened.
    """
    fake = FakeDDGS(news=[], news_raises=RatelimitException("slow down"))
    backup = FakeFirecrawlSearch(results=[SEARCH_HIT])
    searcher = _searcher(ddgs_factory=lambda: fake, backup=backup, backoff_s=0, max_retries=2)
    with caplog.at_level(logging.WARNING, logger="briefing.search"):
        assert asyncio.run(searcher.search("latest flooding"))
    exhausted = [m for m in _warnings(caplog) if "also failed" in m]
    assert exhausted, _warnings(caplog)


def test_an_unexpected_ddgs_error_names_the_class_and_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The generic except swallowed the class and message, so a mis-wired ddgs
    and a genuine outage looked identical (empty search, no reason).
    """
    fake = FakeDDGS(news=[], news_raises=RuntimeError("boom"))
    searcher = _searcher(ddgs_factory=lambda: fake, backoff_s=0)
    with caplog.at_level(logging.WARNING, logger="briefing.search"):
        assert asyncio.run(searcher.search("latest flooding")) == []
    warning = _warnings(caplog)[0]
    assert "RuntimeError" in warning
    assert "boom" in warning
    assert "ddgs" in warning


def test_a_failed_backup_search_warns_naming_the_exception(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed backup was DEBUG, so the last resort of an already-failed
    search vanished from any log the user would think to read.
    """
    fake = FakeDDGS(news=[], news_raises=RuntimeError("boom"))
    backup = FakeFirecrawlSearch(raises=httpx.ConnectError("refused"))
    searcher = _searcher(ddgs_factory=lambda: fake, backup=backup, backoff_s=0)
    with caplog.at_level(logging.WARNING, logger="briefing.search"):
        assert asyncio.run(searcher.search("latest flooding")) == []
    assert any(
        "ConnectError" in warning and "backup" in warning for warning in _warnings(caplog)
    ), _warnings(caplog)
    assert any(r.exc_info for r in caplog.records if r.levelno == logging.WARNING)


def test_zero_results_from_both_sources_warns_with_the_query(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Both paths returning nothing used to hand ask/research an empty list with
    no trace of why; the log must name the query that came up dry.
    """
    empty = FakeDDGS(news=[])
    searcher = _searcher(ddgs_factory=lambda: empty, backup=FakeFirecrawlSearch(), backoff_s=0)
    with caplog.at_level(logging.WARNING, logger="briefing.search"):
        assert asyncio.run(searcher.search("latest flooding")) == []
    warnings = _warnings(caplog)
    assert "latest flooding" in warnings[-1]


def test_a_successful_retry_warns_only_about_the_swallowed_rate_limit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A search that succeeded on the wider retry must not also claim it failed."""
    fake = FakeDDGS(news=[NEWS_HIT], news_raises=RatelimitException("slow down"), news_failures=1)
    searcher = _searcher(ddgs_factory=lambda: fake, backoff_s=0)
    with caplog.at_level(logging.WARNING, logger="briefing.search"):
        assert asyncio.run(searcher.search("latest flooding"))
    assert len(_warnings(caplog)) == 1


def test_a_failed_site_search_still_debugs_but_names_the_class(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A preferred-source miss is not a failure, so it stays DEBUG — but the
    message names the exception so a broken seam is distinguishable.
    """
    site = PreferredSite(domain="python.org", topics=("python",))
    fake = FakeDDGS(text=[], text_raises=RatelimitException("slow down"))
    searcher = _searcher(ddgs_factory=lambda: fake, backoff_s=0, preferred=[site])
    with caplog.at_level(logging.DEBUG, logger="briefing.search"):
        asyncio.run(searcher.search("python programming"))
    debug = [r.message for r in caplog.records if r.levelno == logging.DEBUG]
    assert [m for m in debug if "RatelimitException" in m], debug


def test_a_successful_search_emits_no_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Only visibility is added: the happy path stays quiet."""
    fake = FakeDDGS(news=[NEWS_HIT])
    searcher = _searcher(ddgs_factory=lambda: fake, backoff_s=0)
    with caplog.at_level(logging.WARNING, logger="briefing.search"):
        assert asyncio.run(searcher.search("latest flooding"))
    assert not _warnings(caplog), _warnings(caplog)


def test_both_fail_returns_empty(fake: FakeDDGS) -> None:
    backup = FakeFirecrawlSearch(raises=httpx.ConnectError("refused"))
    searcher = _searcher(
        ddgs_factory=lambda: FakeDDGS(news=[], news_raises=RuntimeError("boom")),
        backup=backup,
        backoff_s=0,
    )
    assert asyncio.run(searcher.search("latest flooding")) == []


def test_backup_receives_the_original_query_not_a_widened_one() -> None:
    fake = FakeDDGS(news=[], news_raises=RuntimeError("boom"))
    backup = FakeFirecrawlSearch(results=[SEARCH_HIT])
    searcher = _searcher(ddgs_factory=lambda: fake, backup=backup, backoff_s=0)
    asyncio.run(searcher.search("latest flooding"))
    assert backup.calls[0]["query"] == "latest flooding"


def test_no_backup_configured_still_returns_empty() -> None:
    fake = FakeDDGS(news=[], news_raises=RuntimeError("boom"))
    searcher = _searcher(ddgs_factory=lambda: fake, backoff_s=0)
    assert asyncio.run(searcher.search("latest flooding")) == []


def test_plain_query_falls_back_too() -> None:
    """The backup covers `text()` queries, not just news ones."""
    fake = FakeDDGS(text=[], text_raises=RuntimeError("boom"))
    backup = FakeFirecrawlSearch(results=[SEARCH_HIT])
    searcher = _searcher(ddgs_factory=lambda: fake, backup=backup, backoff_s=0)
    results = asyncio.run(searcher.search("how does a lending rate work"))
    assert [r.origin for r in results] == ["search"]
    assert backup.calls[0]["query"] == "how does a lending rate work"


@respx.mock
def test_a_rate_limited_ddgs_is_really_rescued_by_local_firecrawl() -> None:
    """The T2.2 gap as a wiring test, not a shape test.

    Every test above injects `FakeFirecrawlSearch`, which is shaped the way
    `cli._searcher` passes its backup. Production passes a real
    `FirecrawlSearch`, which for a while had no adapter behind it at all — so
    `_backup_search`'s broad `except` ate the `AttributeError` and a
    rate-limited run returned zero results with nothing to say why. This test
    drives the real adapter through the real `Searcher`, so losing the wiring
    fails here instead of silently in production.
    """
    respx.post(f"{BASE}/v2/search").mock(
        return_value=httpx.Response(200, json={"success": True, "data": {"web": [SEARCH_HIT]}})
    )
    searcher = Searcher(
        ddgs_factory=lambda: FakeDDGS(news_raises=RatelimitException("429 too many")),
        region="ke-en",
        max_results=5,
        backup=FirecrawlSearch(base_url=BASE),
        backoff_s=0,
    )

    results = asyncio.run(searcher.search("latest flooding in kenya"))

    assert [r.title for r in results] == [SEARCH_HIT["title"]]
    assert [r.url for r in results] == [SEARCH_HIT["url"]]
    assert results[0].snippet == SEARCH_HIT["description"]
    assert results[0].origin == "search"


# --- Preferred sources (Phase 13) ------------------------------------------------


class FakeDDGSWithPreferred(FakeDDGS):
    """Fake DDGS that supports `site:` queries for preferred sources."""

    def text(self, query: str, **kwargs: t.Any) -> list[dict[str, t.Any]]:
        if "site:" in query:
            # Extract domain from query like "query site:example.com"
            site = query.split("site:")[-1].strip()
            site_hits = [
                {
                    "title": f"Site result for {site}",
                    "url": f"https://{site}/site-result",
                    "body": f"Content from {site}",
                }
            ]
            return site_hits[: kwargs.get("max_results", 3)]
        return super().text(query, **kwargs)

    def __enter__(self) -> t.Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None


def test_preferred_source_is_relevant_when_topic_matches() -> None:
    """A site with matching topics is relevant to the query."""
    site = PreferredSite(domain="example.com", topics=("python", "programming"))
    assert site.is_relevant("What is Python programming language?")
    assert site.is_relevant("How to learn Python for programming?")


def test_preferred_source_is_not_relevant_when_topic_does_not_match() -> None:
    """A site is not relevant when no topic is mentioned in the query."""
    site = PreferredSite(domain="python.org", topics=("python", "programming"))
    assert not site.is_relevant("latest flooding in kenya")
    assert not site.is_relevant("news about the election")


def test_preferred_source_with_no_topics_is_always_relevant() -> None:
    """A site with no topics applies to every query, but only for ranking."""
    site = PreferredSite(domain="example.com")
    assert site.is_relevant("anything goes here")
    assert site.is_relevant("latest flooding")


def test_preferred_site_normalizes_domain_via_from_config() -> None:
    """Domain is normalized when built from config: lowercased, www. stripped."""
    from briefing.config import PreferredSource

    config_source = PreferredSource(domain="https://WWW.Python.org/articles", topics=("python",))
    site = PreferredSite.from_config(config_source)
    assert site.domain == "python.org"


def test_preferred_site_from_config() -> None:
    """PreferredSite is built from config.PreferredSource."""
    from briefing.config import PreferredSource

    config_source = PreferredSource(
        domain="https://WWW.Python.org/articles",
        topics=["Python", " Programming "],
        pinned_url="https://python.org/",
    )
    site = PreferredSite.from_config(config_source)
    assert site.domain == "python.org"
    assert site.topics == ("python", "programming")
    assert site.pinned_url == "https://python.org/"


def test_preferred_site_searchable_property() -> None:
    """Only sites with topics are searchable (earn extra site: hits)."""
    with_topics = PreferredSite(domain="example.com", topics=("python",))
    without_topics = PreferredSite(domain="example.com")

    assert with_topics.searchable is True
    assert without_topics.searchable is False


def test_pinned_url_is_added_to_results() -> None:
    """A pinned URL is added as a result when the site is relevant."""
    site = PreferredSite(
        domain="python.org",
        topics=("python",),
        pinned_url="https://python.org/getting-started",
    )

    fake = FakeDDGSWithPreferred(news=[], text=[])
    preferred = [site]
    searcher = Searcher(
        ddgs_factory=lambda: fake,
        preferred=preferred,
        preferred_extra=3,
        backoff_s=0,
    )

    results = asyncio.run(searcher.search("python programming"))

    # Should include the pinned URL result
    assert any(r.origin == "pinned" for r in results)
    assert any("python.org/getting-started" in r.url for r in results)


def test_site_search_is_performed_for_searchable_sites() -> None:
    """Extra site: search is done for sites with topics."""
    site = PreferredSite(domain="python.org", topics=("python",), pinned_url="")
    preferred = [site]

    fake = FakeDDGSWithPreferred(news=[], text=[])
    searcher = Searcher(
        ddgs_factory=lambda: fake,
        preferred=preferred,
        preferred_extra=3,
        backoff_s=0,
    )

    results = asyncio.run(searcher.search("python programming"))

    # Should have results from the site: search
    assert len(results) >= 1
    assert "site-result" in results[0].url


def test_preferred_domains_promote_in_reranking() -> None:
    """Results from preferred domains are promoted when they match the query."""
    results = [
        SearchResult(
            title="Python basics",
            url="https://python.org/basics",
            snippet="Intro to Python",
            origin="text",
        ),
        SearchResult(
            title="Flood in Kenya",
            url="https://news.com/flood",
            snippet="Rain in Kenya",
            origin="text",
        ),
        SearchResult(
            title="Another article",
            url="https://other.com/article",
            snippet="Random content",
            origin="text",
        ),
    ]

    ranked = _rerank_results(results, "python programming", preferred_domains=["python.org"])

    # The python.org result should be first
    assert ranked[0].url == "https://python.org/basics"


def test_pinned_results_promote_when_in_preferred_domains() -> None:
    """Pinned results from preferred domains are always promoted to the front."""
    from briefing.search import _rerank_results

    results = [
        SearchResult(
            title="Regular result",
            url="https://example.com/page",
            snippet="Some text",
            origin="text",
        ),
        SearchResult(
            title="Pinned article",
            url="https://python.org/pinned",
            snippet="Important content",
            origin="pinned",
        ),
        SearchResult(
            title="Another regular",
            url="https://other.com/page",
            snippet="More text",
            origin="text",
        ),
    ]

    ranked = _rerank_results(results, "python programming", preferred_domains=["python.org"])

    # The pinned result from python.org should be first
    assert ranked[0].origin == "pinned"
    assert "python.org/pinned" in ranked[0].url


# --- SearXNG Provider Tests ----------------------------------------------------


class FakeSearxngResponse:
    """Fake SearXNG JSON response."""

    def __init__(
        self,
        results: list[dict[str, t.Any]] | None = None,
        unresponsive_engines: list[list[str]] | None = None,
        status_code: int = 200,
    ):
        self._results = results or []
        self._unresponsive = unresponsive_engines or []
        self.status_code = status_code

    def json(self) -> dict[str, t.Any]:
        return {
            "results": self._results,
            "unresponsive_engines": self._unresponsive,
        }

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(f"{self.status_code} error", request=None, response=self)


class FakeHttpxClient:
    """Fake httpx.AsyncClient for testing SearxngProvider."""

    def __init__(self, response: FakeSearxngResponse | Exception | None = None):
        self._response = response or FakeSearxngResponse()
        self.last_params: dict[str, t.Any] | None = None

    async def get(self, url: str, params: dict[str, t.Any] | None = None) -> FakeSearxngResponse:
        self.last_params = params
        if isinstance(self._response, Exception):
            raise self._response
        return self._response

    async def aclose(self) -> None:
        pass


def test_searxng_provider_normalizes_results() -> None:
    """SearxngProvider returns SearchResult with correct fields."""
    searxng_results = [
        {
            "url": "https://example.com/page1",
            "title": "Test Result 1",
            "content": "This is a test snippet",
            "engine": "duckduckgo",
            "score": 1.0,
        },
        {
            "url": "https://example.com/page2",
            "title": "Test Result 2",
            "snippet": "Another test snippet",
            "engine": "brave",
            "score": 0.8,
        },
    ]
    fake_client = FakeHttpxClient(FakeSearxngResponse(results=searxng_results))
    provider = SearxngProvider(base_url="http://localhost:8888", timeout_s=8.0, client=fake_client)

    results = asyncio.run(provider.search("test query", n=5, categories=None))

    assert len(results) == 2
    assert results[0].title == "Test Result 1"
    assert results[0].url == "https://example.com/page1"
    assert results[0].snippet == "This is a test snippet"
    assert results[0].origin == "searxng:duckduckgo"
    assert results[0].score == 1.0
    assert results[1].origin == "searxng:brave"
    assert results[1].score == 0.8


def test_searxng_provider_handles_missing_fields() -> None:
    """SearxngProvider handles results with missing optional fields."""
    searxng_results = [
        {
            "url": "https://example.com/page",
            "title": "Minimal Result",
            # No content/snippet, no engine, no score
        },
    ]
    fake_client = FakeHttpxClient(FakeSearxngResponse(results=searxng_results))
    provider = SearxngProvider(base_url="http://localhost:8888", timeout_s=8.0, client=fake_client)

    results = asyncio.run(provider.search("test query", n=5, categories=None))

    assert len(results) == 1
    assert results[0].title == "Minimal Result"
    assert results[0].url == "https://example.com/page"
    assert results[0].snippet == ""
    assert results[0].origin == "searxng:searxng"  # default engine
    assert results[0].score == 1.0  # default score


def test_searxng_provider_logs_unresponsive_engines(caplog: pytest.LogCaptureFixture) -> None:
    """SearxngProvider logs unresponsive engines at WARNING."""
    searxng_results = [{"url": "https://example.com/", "title": "OK", "content": "ok"}]
    unresponsive = [["brave", "timeout"], ["duckduckgo", "timeout"]]
    fake_client = FakeHttpxClient(
        FakeSearxngResponse(results=searxng_results, unresponsive_engines=unresponsive)
    )
    provider = SearxngProvider(base_url="http://localhost:8888", timeout_s=8.0, client=fake_client)

    with caplog.at_level(logging.WARNING, logger="briefing.search"):
        results = asyncio.run(provider.search("test query", n=5, categories=None))

    assert len(results) == 1
    assert any("unresponsive engines" in r.message for r in caplog.records)
    assert any("brave" in r.message and "duckduckgo" in r.message for r in caplog.records)


def test_searxng_provider_handles_timeout(caplog: pytest.LogCaptureFixture) -> None:
    """SearxngProvider returns empty list and logs on timeout."""
    fake_client = FakeHttpxClient(httpx.TimeoutException("timeout"))
    provider = SearxngProvider(base_url="http://localhost:8888", timeout_s=8.0, client=fake_client)

    with caplog.at_level(logging.WARNING, logger="briefing.search"):
        results = asyncio.run(provider.search("test query", n=5, categories=None))

    assert results == []
    assert any("timeout" in r.message.lower() for r in caplog.records)


def test_searxng_provider_handles_http_error(caplog: pytest.LogCaptureFixture) -> None:
    """SearxngProvider returns empty list and logs on HTTP error."""
    fake_client = FakeHttpxClient(httpx.HTTPStatusError("404", request=None, response=None))
    provider = SearxngProvider(base_url="http://localhost:8888", timeout_s=8.0, client=fake_client)

    with caplog.at_level(logging.WARNING, logger="briefing.search"):
        results = asyncio.run(provider.search("test query", n=5, categories=None))

    assert results == []
    assert any("HTTP error" in r.message for r in caplog.records)


# --- DdgProvider Tests ---------------------------------------------------------


class FakeDDGSForProvider:
    """Fake DDGS for testing DdgProvider."""

    def __init__(
        self, results: list[dict[str, t.Any]] | None = None, raises: Exception | None = None
    ):
        self._results = results or []
        self._raises = raises
        self.calls: list[dict[str, t.Any]] = []

    def news(self, query: str, **kwargs: t.Any) -> list[dict[str, t.Any]]:
        self.calls.append({"query": query, "mode": "news", **kwargs})
        if self._raises:
            raise self._raises
        return self._results

    def text(self, query: str, **kwargs: t.Any) -> list[dict[str, t.Any]]:
        self.calls.append({"query": query, "mode": "text", **kwargs})
        if self._raises:
            raise self._raises
        return self._results

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


def test_ddg_provider_news_mode() -> None:
    """DdgProvider uses news() for news categories."""
    fake = FakeDDGSForProvider(results=[NEWS_HIT, {**NEWS_HIT, "url": "https://example.com/2"}])
    provider = DdgProvider(ddgs_factory=lambda: fake, region="us-en", timelimit="w")

    results = asyncio.run(provider.search("latest flooding", n=10, categories=["news"]))

    assert len(results) == 2
    assert all(r.origin == "news" for r in results)
    assert len(fake.calls) == 1
    assert fake.calls[0]["mode"] == "news"


def test_ddg_provider_text_mode() -> None:
    """DdgProvider uses text() for web categories."""
    fake = FakeDDGSForProvider(results=[TEXT_HIT])
    provider = DdgProvider(ddgs_factory=lambda: fake, region="us-en")

    results = asyncio.run(provider.search("how does python work", n=10, categories=["general"]))

    assert len(results) == 1
    assert results[0].origin == "text"
    assert len(fake.calls) == 1
    assert fake.calls[0]["mode"] == "text"


def test_ddg_provider_auto_detects_news() -> None:
    """DdgProvider auto-detects news from query when no categories given."""
    fake = FakeDDGSForProvider(results=[NEWS_HIT])
    provider = DdgProvider(ddgs_factory=lambda: fake, region="us-en")

    results = asyncio.run(provider.search("latest breaking news", n=10, categories=None))

    assert len(results) == 1
    assert results[0].origin == "news"


def test_ddg_provider_handles_rate_limit(caplog: pytest.LogCaptureFixture) -> None:
    """DdgProvider retries with widened timelimit on rate limit."""
    # First call raises, second succeeds
    call_count = [0]

    def raising_news(query, **kwargs):
        call_count[0] += 1
        if call_count[0] == 1:
            raise RatelimitException("rate limited")
        return [NEWS_HIT]

    fake2 = FakeDDGSForProvider()
    fake2.news = raising_news
    provider = DdgProvider(
        ddgs_factory=lambda: fake2, region="us-en", timelimit="d", max_retries=1, backoff_s=0
    )

    with caplog.at_level(logging.WARNING, logger="briefing.search"):
        results = asyncio.run(provider.search("latest flooding", n=10, categories=["news"]))

    assert len(results) == 1
    assert call_count[0] == 2
    assert any(
        "rate-limited" in r.message and "retrying wider" in r.message for r in caplog.records
    )


# --- SearchProviderChain Tests -------------------------------------------------


def test_ddg_provider_news_no_results_falls_back_to_text() -> None:
    """A news query that DDG has no news hits for still gets text hits.

    An owner-reported `ERROR 2026 (HY000): ... tlsv1 alert internal error` was
    routed to `news()`, answered "No results found", and the run died. Two
    separate fixes landed: Task 1 (2026-11-23) stops technical queries being
    news at all, and this fallback covers what remains — a *genuine* news query
    whose news feed is empty (a local story, or ddgs's throttling) must still
    answer from `text()` rather than reporting nothing.
    """
    fake = FakeDDGSForProvider(results=[TEXT_HIT])
    calls = {"n": 0}

    def news(query: str, **kwargs: t.Any) -> list[dict[str, t.Any]]:
        calls["n"] += 1
        raise DDGSException("No results found.")

    fake.news = news
    provider = DdgProvider(ddgs_factory=lambda: fake, region="us-en", timelimit="w", backoff_s=0)

    results = asyncio.run(provider.search("latest breaking flooding in Nairobi", n=10))

    assert [r.origin for r in results] == ["text"]
    assert calls["n"] == 1
    assert len(fake.calls) == 1  # only the text call
    assert fake.calls[0]["mode"] == "text"


def test_ddg_provider_mode_fallback_does_not_consume_the_retry_budget() -> None:
    """The news→text fallback is free; the timelimit widening still gets its turn.

    In A/B terms: the fallback consumes an `attempt`, so with `max_retries=1` the
    wider retry never runs and a query whose narrow window is empty still fails.
    The recorded sequence is `news(w) → text(w) → text(m)`: the fallback itself
    takes no retry, so `text(w)` is asked once, widens once, and succeeds.

    The query must be genuinely news-shaped: 2026-11-23's version used
    "what are mach band effects", which `detect_mode` says `text` for, so
    `news()` was never called and this test named a path it did not take.
    """
    fake = FakeDDGSForProvider()
    calls: list[tuple[str, str | None]] = []

    def news(query: str, **kwargs: t.Any) -> list[dict[str, t.Any]]:
        calls.append(("news", kwargs.get("timelimit")))
        raise DDGSException("No results found.")

    def text(query: str, **kwargs: t.Any) -> list[dict[str, t.Any]]:
        calls.append(("text", kwargs.get("timelimit")))
        if kwargs.get("timelimit") == "w":
            raise DDGSException("No results found.")
        return [TEXT_HIT]

    fake.news = news
    fake.text = text
    provider = DdgProvider(ddgs_factory=lambda: fake, region="us-en", timelimit="w", backoff_s=0)

    results = asyncio.run(provider.search("latest breaking flooding in Nairobi", n=10))

    assert [r.origin for r in results] == ["text"]
    assert calls == [("news", "w"), ("text", "w"), ("text", "m")]


def test_ddg_provider_text_query_widens_timelimit_on_no_results() -> None:
    """A text query whose narrow window is empty widens it and asks again.

    This is the path the test above also walks through after its fallback; it is
    separated so each test names only the behaviour it proves.
    """
    fake = FakeDDGSForProvider()
    timelimits: list[str | None] = []

    def text(query: str, **kwargs: t.Any) -> list[dict[str, t.Any]]:
        timelimits.append(kwargs.get("timelimit"))
        if kwargs.get("timelimit") == "w":
            raise DDGSException("No results found.")
        return [TEXT_HIT]

    fake.text = text
    provider = DdgProvider(ddgs_factory=lambda: fake, region="us-en", timelimit="w", backoff_s=0)

    results = asyncio.run(provider.search("what are mach band effects", n=10))

    assert [r.origin for r in results] == ["text"]
    # text(w) fails → widened to m → text(m) succeeds. `news` is never called:
    # this query is not news-shaped (recorded by the budget test's shape).
    assert timelimits == ["w", "m"]


def test_ddg_provider_respects_an_explicit_mode_over_keyword_detection() -> None:
    """`mode=` wins over the query's own news words: `--web` means `--web`.

    The word "alert" made `detect_mode` say news; a forced mode must not be
    overridden by the query's keywords.
    """
    fake = FakeDDGSForProvider(results=[TEXT_HIT])
    provider = DdgProvider(ddgs_factory=lambda: fake, region="us-en")

    results = asyncio.run(
        provider.search("TLS/SSL error tlsv1 alert internal error", n=10, mode="text")
    )

    assert [r.origin for r in results] == ["text"]
    assert len(fake.calls) == 1
    assert fake.calls[0]["mode"] == "text"


def test_searcher_timelimit_reaches_the_provider_chain() -> None:
    """`--time` must change what every provider is asked, not just the searcher's field."""
    fake = FakeDDGSForProvider(results=[NEWS_HIT])
    chain = SearchProviderChain([DdgProvider(ddgs_factory=lambda: fake, region="us-en")])
    searcher = Searcher(ddgs_factory=lambda: fake, provider_chain=chain, timelimit="w")
    assert chain.providers[0].timelimit == "w"  # propagated on construction

    searcher.timelimit = "d"  # as `_inquire_command` does for `--time day`
    asyncio.run(searcher.search("latest flooding"))

    assert searcher.timelimit == "d"
    assert chain.providers[0].timelimit == "d"  # propagated on assignment
    assert fake.calls[0]["timelimit"] == "d"


def test_provider_chain_uses_first_successful() -> None:
    """SearchProviderChain returns results from first provider that succeeds."""
    searxng_results = [
        {
            "url": "https://searxng.com/1",
            "title": "SearXNG",
            "content": "from searxng",
            "engine": "ddg",
        }
    ]
    fake_searxng = FakeHttpxClient(FakeSearxngResponse(results=searxng_results))
    provider1 = SearxngProvider(base_url="http://localhost:8888", client=fake_searxng)

    # This provider should never be called
    fake_ddg = FakeDDGSForProvider(results=[NEWS_HIT])
    provider2 = DdgProvider(ddgs_factory=lambda: fake_ddg)

    chain = SearchProviderChain([provider1, provider2])
    results = asyncio.run(chain.search("test query", n=5, categories=None))

    assert len(results) == 1
    assert results[0].title == "SearXNG"
    assert len(fake_ddg.calls) == 0  # Second provider never called


def test_provider_chain_falls_back_on_empty_results() -> None:
    """SearchProviderChain falls back when first provider returns empty."""
    # First provider returns empty
    fake_searxng = FakeHttpxClient(FakeSearxngResponse(results=[]))
    provider1 = SearxngProvider(base_url="http://localhost:8888", client=fake_searxng)

    # Second provider returns results
    fake_ddg = FakeDDGSForProvider(results=[NEWS_HIT])
    provider2 = DdgProvider(ddgs_factory=lambda: fake_ddg)

    chain = SearchProviderChain([provider1, provider2])
    results = asyncio.run(chain.search("test query", n=5, categories=None))

    assert len(results) == 1
    assert results[0].title == "Bank raises lending rate"
    assert len(fake_ddg.calls) == 1  # Second provider called


def test_provider_chain_falls_back_on_exception() -> None:
    """SearchProviderChain falls back when first provider raises exception."""
    # First provider raises
    fake_searxng = FakeHttpxClient(httpx.ConnectError("connection refused"))
    provider1 = SearxngProvider(base_url="http://localhost:8888", client=fake_searxng)

    # Second provider returns results
    fake_ddg = FakeDDGSForProvider(results=[NEWS_HIT])
    provider2 = DdgProvider(ddgs_factory=lambda: fake_ddg)

    chain = SearchProviderChain([provider1, provider2])
    results = asyncio.run(chain.search("test query", n=5, categories=None))

    assert len(results) == 1
    assert results[0].title == "Bank raises lending rate"
    assert len(fake_ddg.calls) == 1


def test_provider_chain_logs_fallback_reason(caplog: pytest.LogCaptureFixture) -> None:
    """SearchProviderChain logs why it fell back."""
    fake_searxng = FakeHttpxClient(FakeSearxngResponse(results=[]))
    provider1 = SearxngProvider(base_url="http://localhost:8888", client=fake_searxng)

    fake_ddg = FakeDDGSForProvider(results=[NEWS_HIT])
    provider2 = DdgProvider(ddgs_factory=lambda: fake_ddg)

    chain = SearchProviderChain([provider1, provider2])

    with caplog.at_level(logging.WARNING, logger="briefing.search"):
        results = asyncio.run(chain.search("test query", n=5, categories=None))

    assert len(results) == 1
    assert any(
        "zero results" in r.message and "SearxngProvider" in r.message for r in caplog.records
    )


def test_provider_chain_returns_empty_when_all_fail(caplog: pytest.LogCaptureFixture) -> None:
    """SearchProviderChain returns empty when all providers fail."""
    fake_searxng = FakeHttpxClient(FakeSearxngResponse(results=[]))
    provider1 = SearxngProvider(base_url="http://localhost:8888", client=fake_searxng)

    fake_ddg = FakeDDGSForProvider(results=[])
    provider2 = DdgProvider(ddgs_factory=lambda: fake_ddg)

    chain = SearchProviderChain([provider1, provider2])

    with caplog.at_level(logging.WARNING, logger="briefing.search"):
        results = asyncio.run(chain.search("test query", n=5, categories=None))

    assert results == []
    assert any("exhausted" in r.message.lower() for r in caplog.records)


def test_empty_preferred_sources_works() -> None:
    """When no preferred sources are configured, search works normally."""
    fake = FakeDDGS(news=[NEWS_HIT])
    searcher = Searcher(ddgs_factory=lambda: fake, preferred=[], backoff_s=0)
    results = asyncio.run(searcher.search("latest flooding"))
    assert len(results) == 1
    assert results[0].title == "Bank raises lending rate"
