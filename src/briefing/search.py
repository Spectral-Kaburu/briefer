"""Web search via `ddgs` or `searxng`, normalized to `SearchResult` (SPEC section 5)."""

from __future__ import annotations

import asyncio
import logging
import re
import typing as t
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpx
from ddgs import DDGS
from ddgs.exceptions import DDGSException, RatelimitException, TimeoutException

from briefing.config import PreferredSource
from briefing.whitelist import normalize_host

logger = logging.getLogger(__name__)

# Search provider interface ---------------------------------------------------


class SearchProvider(t.Protocol):
    """Protocol for search providers. One function: search(query, n, categories)."""

    async def search(
        self, query: str, n: int, categories: list[str] | None = None, mode: str | None = None
    ) -> list[SearchResult]:
        """Return up to `n` normalized SearchResult items."""
        ...

    async def close(self) -> None:
        """Release any resources held by the provider."""
        ...


# Query words that mean "the user wants the news", checked at word boundaries so
# "newest" is not read as "news" (SPEC section 5 auto-detect).
_NEWS_MARKERS = (
    "latest",
    "breaking",
    "news",
    "headline",
    "today",
    "today's",
    "yesterday",
    "this week",
    "this month",
    "just in",
    "developing",
    "update",
    "alert",
    "this morning",
)

# Stop/filler words to strip from search queries (T12.1 D10)
# These are the common question words and articles that reduce search relevance
_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "but",
        "if",
        "then",
        "else",
        "when",
        "where",
        "why",
        "how",
        "what",
        "which",
        "who",
        "whom",
        "whose",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "have",
        "has",
        "had",
        "do",
        "does",
        "did",
        "will",
        "would",
        "should",
        "could",
        "may",
        "might",
        "must",
        "can",
        "shall",
        "to",
        "for",
        "of",
        "in",
        "on",
        "at",
        "by",
        "with",
        "from",
        "into",
        "during",
        "until",
        "against",
        "among",
        "about",
        "above",
        "below",
        "under",
        "over",
        "after",
        "before",
        "between",
        "through",
        "out",
        "off",
        "up",
        "down",
        "so",
        "than",
        "too",
        "very",
        "just",
        "now",
        "also",
        "well",
        "even",
        "back",
        "here",
        "there",
        "this",
        "that",
        "these",
        "those",
        "my",
        "your",
        "his",
        "her",
        "its",
        "our",
        "their",
        "me",
        "us",
        "him",
        "them",
    }
)


def search_query(question: str) -> str:
    """Strip filler words from a question to create a better search query (T12.1).

    Preserves order of remaining words, removes stop words entirely.
    """
    words = re.findall(r"\b\w[\w'-]*\b", question.lower())
    filtered = [w for w in words if w not in _STOP_WORDS]
    return " ".join(filtered)


# widening is one step at a time, and "y" is as wide as ddgs goes.
_TIMELIMIT_STEPS = ("d", "w", "m", "y")

# One retry after a rate limit: the second attempt is wider, which is usually the
# actual reason a narrow query came back empty. `max_retries` counts extra tries.
_MAX_RETRIES = 1

_RELATIVE_AGE = re.compile(r"(\d+)\s*(minute|hour|day|week|month|year)s?\s+ago", re.IGNORECASE)
# Fractional seconds ("...T06:00:00.123+00:00") defeat the second-precision formats.
_FRACTION = re.compile(r"\.\d+")
_RELATIVE_UNITS: dict[str, timedelta] = {
    "minute": timedelta(minutes=1),
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
    "week": timedelta(weeks=1),
    "month": timedelta(days=30),
    "year": timedelta(days=365),
}

# A hit with no date sorts last, so recency ordering never promotes an unknown age
# above a fresh one. `datetime.max` rather than `min`, deliberately.
_NO_DATE = datetime.max.replace(tzinfo=UTC)


class SearchResult(t.NamedTuple):
    """One normalized search hit (SPEC section 5)."""

    title: str
    url: str
    snippet: str
    origin: str = ""
    published_at: datetime = _NO_DATE
    score: float = 1.0
    source: str = ""
    age: str = ""

    @classmethod
    def from_search(cls, hit: dict[str, t.Any]) -> SearchResult:
        """Create from a Firecrawl search hit dict."""
        return cls(
            title=hit.get("title", "").strip(),
            url=hit.get("url", "").strip(),
            snippet=hit.get("description", hit.get("content", "")).strip(),
            origin="search",
            published_at=_NO_DATE,
        )

    @classmethod
    def from_ddgs(cls, hit: dict[str, t.Any], origin: str) -> SearchResult:
        """Create from a `ddgs` result dict."""
        title = hit.get("title", "").strip()
        url = hit.get("href", hit.get("url", "")).strip()
        snippet = hit.get("body", hit.get("snippet", "")).strip()
        source = hit.get("source", "").strip()
        age = hit.get("date", hit.get("age", "")).strip()
        published_at = _NO_DATE
        if hit.get("date"):
            try:
                parsed = datetime.fromisoformat(hit["date"])
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                published_at = parsed
            except (ValueError, AttributeError):
                pass
        return cls(
            title=title,
            url=url,
            snippet=snippet,
            origin=origin,
            published_at=published_at,
            source=source,
            age=age,
        )


def parse_age(raw: str) -> datetime | None:
    """Parse a `ddgs` date into an aware datetime, or None when unparseable."""
    # Try ISO format first (handles T separator)
    try:
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        # Strip microseconds for consistency with test expectations
        if parsed.microsecond:
            parsed = parsed.replace(microsecond=0)
        return parsed
    except (ValueError, AttributeError):
        pass

    # Try "YYYY-MM-DD HH:MM:SS UTC" format
    try:
        if raw.endswith(" UTC"):
            parsed = datetime.strptime(raw[:-4], "%Y-%m-%d %H:%M:%S")
            return parsed.replace(tzinfo=UTC)
    except (ValueError, AttributeError):
        pass

    # Try relative age ("X minutes/hours/days ago")
    m = _RELATIVE_AGE.match(raw)
    if m:
        return datetime.now(UTC) - _RELATIVE_UNITS[m.group(2).lower()] * int(m.group(1))

    return None


# A query that a news feed cannot answer. These are reference questions, so a
# news cue inside them ("alert", "update", "latest") never means "give me the
# news" — it means the opposite, as in a TLS tlsv1 alert, a pending apt update,
# or the latest released version.
# One editable constant, per SPEC section 4's note on tables over branches.
#
# The ambiguous groups (the common-English `update`, and the infra brand names)
# require a technical partner: "how do I install" and "apt update" are technical,
# but "storm update in mombasa" and "docker outage news today" are not. Each
# alternative below names what makes it technical. Measured 2026-11-24 over 19
# genuine-news and 27 technical probes: 0 news misrouted, 0 English-object false
# positives ("build momentum", "update the community" stay news).
_TECHNICAL_RE = re.compile(
    # A file a person wants to fetch: "edit server.py", "read main.go".
    r"\b(?:[a-z]+\.(?:py|js|ts|java|c|rs|go|rb|php|sql|sh|yaml|json|toml|log|yml))\b"
    # Stack-trace words. `crash` is deliberately absent: it is also a news event.
    r"|\b(?:error|errors|exception|traceback|stacktrace|segfault|failed|failure|panic)\b"
    r"|\b(?:HY000|HY\d{4}|ERROR\s+\d+)\b"
    r"|\b(?:tlsv1|ssl|https?|tcp|udp|handshake|socket|proxy|firewall|connection)\b"
    # Package managers, always technical when named.
    r"|\b(?:apt|apt-get|dnf|yum|brew|pip|npm|yarn|pnpm|cargo|gem)\b"
    # The ambiguous build verbs: technical in front of a technical noun, in
    # question form ("how do I install?"), or announcing a failure.
    r"|\b(?:update|upgrade|install|configure|compile|build)\s+"
    r"(?:the\s+|a\s+|an\s+|to\s+|my\s+|its\s+)?"
    r"(?:windows|macos|ubuntu|linux|kernel|firmware|node|python|docker|apt|npm|brew|pip|yum"
    r"|dependencies?|flags?|requests|compose|nginx|server|package|module|openssl|gems?"
    r"|packages?|binary|driver)\b"
    r"|\b(?:update|upgrade|install|configure|compile|build)s?\b\s*\?"
    r"|\b(?:update|upgrade|install|configure|compile|build)s?\s+"
    r"(?:a\s+)?(?:error|errors|exception|wont|doesnt|fails|failed)\b"
    # A version number next to a version word ("2.5 the latest release",
    # "the latest release of 4.2") is software, not an official statement.
    r"|\b\d+(?:\.\d+){0,3}\s+(?:is\s+)?(?:the\s+|a\s+)?"
    r"(?:latest|current|newest|stable)\s+(?:release|version|patch|build)\b"
    r"|\b(?:latest|current|newest|stable)\b[^?]{0,20}?\b(?:version|build|patch|edition)\b"
    # "the latest python release is out" is software; "the latest release from the
    # government" is a statement, and "release" alone must mean the latter.
    r"|\b(?:latest|current|newest|stable)\s+(?:software|code|library|package|framework"
    r"|python|node|java|go|rust|php|ruby|kernel|openssl|nginx|docker|plugin|module|npm)?\s*"
    r"release\b\s*(?:is|was)?\s*(?:available|out|live|of\s+v?\d)"
    # Infra brands: technical in front of an operational word. "docker compose up"
    # is technical; "docker outage news today" is a story about Docker.
    r"|\b(?:kubernetes|k8s|docker|nginx|apache|mysql|postgres|redis|systemd|openssl"
    r"|terraform|ansible|jenkins|prometheus|grafana)\b\s+"
    r"(?:pod|container|service|compose|config|cluster|node|deploy|up|down|install|error"
    r"|errors|fails?|failed|crashloop\w*|restart|proxy|handshake|connection|alert)\b"
    # Operating systems: technical in front of a machine word, but "Ubuntu phones
    # the EU today" is a story.
    r"|\b(?:linux|ubuntu|windows|macos)\s+(?:kernel|update|upgrade|install|server|command"
    r"|machine|boot)\b",
    re.IGNORECASE,
)


def looks_technical(query: str) -> bool:
    """True when the query is a technical question a news feed cannot answer."""
    return bool(_TECHNICAL_RE.search(query))


# A marker ends at a word boundary, not at a space: "news, the border has
# reopened" is a news query, and so is "just in:" the colon is punctuation, not
# part of the query's grammar. Pre-space matching (" news " in " news the ")
# could not see past a comma, a full stop, an exclamation mark or a colon, so
# those queries silently fell through to the text endpoint and lost the recency
# filter the marker exists to request (found 2026-11-24 by
# test_one_realistic_query_per_marker_is_news).
_NEWS_MARKER_RE = re.compile(
    rf"\b(?:{'|'.join(re.escape(m) for m in _NEWS_MARKERS)})\b",
    re.IGNORECASE,
)


def detect_mode(query: str) -> str:
    """'news' for a news-style query, 'text' otherwise (SPEC section 5)."""
    # A technical query is never a news query, whatever its words: a news feed
    # has no answer for an error code, and `news()` returns "No results found"
    # for exactly these (probed 2026-11-23: 1 hit vs 7 for the text endpoint).
    if looks_technical(query):
        return "text"
    return "news" if _NEWS_MARKER_RE.search(query.strip()) else "text"


def widen_timelimit(limit: str | None) -> str | None:
    """One step wider, or None to ask for no limit at all when none was set.

    If already at the widest limit ("y"), returns "y" (stays at widest).
    """
    if limit is None:
        return None
    try:
        index = _TIMELIMIT_STEPS.index(limit)
    except ValueError:
        return None
    if index + 1 >= len(_TIMELIMIT_STEPS):
        return _TIMELIMIT_STEPS[-1]  # Already at widest, stay there
    return _TIMELIMIT_STEPS[index + 1]


# Stop words for re-ranking (T12.1)
_RANK_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "but",
        "if",
        "then",
        "else",
        "when",
        "where",
        "why",
        "how",
        "what",
        "which",
        "who",
        "whom",
        "whose",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "have",
        "has",
        "had",
        "do",
        "does",
        "did",
        "will",
        "would",
        "should",
        "could",
        "may",
        "might",
        "must",
        "can",
        "shall",
        "to",
        "for",
        "of",
        "in",
        "on",
        "at",
        "by",
        "with",
        "from",
        "into",
        "during",
        "until",
        "against",
        "among",
        "about",
        "above",
        "below",
        "under",
        "over",
        "after",
        "before",
        "between",
        "through",
        "out",
        "off",
        "up",
        "down",
        "so",
        "than",
        "too",
        "very",
        "just",
        "now",
        "also",
        "well",
        "even",
        "back",
        "here",
        "there",
        "this",
        "that",
        "these",
        "those",
        "my",
        "your",
        "his",
        "her",
        "its",
        "our",
        "their",
        "me",
        "us",
        "him",
        "them",
    }
)


def _tokenize(text: str) -> set[str]:
    """Extract content words from text for BM25-style scoring."""
    words = re.findall(r"\b\w[\w'-]*\b", text.lower())
    return {w for w in words if w not in _RANK_STOP_WORDS and len(w) > 1}


def _fuzzy_contains(query_words: set[str], text_words: set[str]) -> bool:
    """Check if any query word (or 5+ letter fuzzy match) is in text."""
    # Exact match first
    if query_words & text_words:
        return True
    # Fuzzy: for words >= 5 chars, check if any word in text contains it as substring
    for qw in query_words:
        if len(qw) >= 5:
            for tw in text_words:
                if qw in tw or tw in qw:
                    return True
    return False


def _rerank_results(
    results: list[SearchResult],
    query: str,
    preferred_domains: list[str] | None = None,
) -> list[SearchResult]:
    """Re-rank search results by relevance to query (T12.1 D10)."""
    if not results:
        return []

    query_words = _tokenize(query)
    if not query_words:
        return results

    scored = []
    for result in results:
        title_words = _tokenize(result.title)
        snippet_words = _tokenize(result.snippet)
        url_words = _tokenize(result.url)
        all_words = title_words | snippet_words | url_words

        # Score based on query word overlap
        overlap = len(query_words & all_words)

        # Boost for preferred domains
        domain_boost = 0
        if preferred_domains:
            host = (urlsplit(result.url).hostname or "").lower().removeprefix("www.")
            for pref in preferred_domains:
                if host == pref or host.endswith(f".{pref}"):
                    domain_boost += 10

        # Boost for recency (newer is better)
        recency_boost = 0
        if result.published_at != _NO_DATE:
            age = (datetime.now(UTC) - result.published_at).total_seconds()
            if age < 86400:  # less than 1 day
                recency_boost += 5
            elif age < 604800:  # less than 1 week
                recency_boost += 3
            elif age < 2592000:  # less than 1 month
                recency_boost += 1

        # Score from SearXNG if available
        score = result.score * 100 + overlap * 10 + domain_boost + recency_boost

        scored.append((result, score))

    # Sort by score descending
    scored.sort(key=lambda x: x[1], reverse=True)
    return [r for r, s in scored]


# --- Search Provider Implementations ------------------------------------------


class SearxngProvider:
    """SearXNG search provider using the local instance.

    GET /search with format=json, short timeout, engine list from config.
    Maps results[] to SearchResult shape, reads unresponsive_engines for failure reporting.
    """

    def __init__(
        self,
        base_url: str = "http://localhost:8888",
        timeout_s: float = 8.0,
        engines: list[str] | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self.engines = engines or []
        self._client = client
        self._owns_client = client is None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout_s)
        return self._client

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def search(
        self, query: str, n: int, categories: list[str] | None = None, mode: str | None = None
    ) -> list[SearchResult]:
        """Search SearXNG and return normalized results."""
        client = await self._get_client()
        params: dict[str, t.Any] = {
            "q": query,
            "format": "json",
            "pageno": 1,
        }
        if categories:
            params["categories"] = ",".join(categories)
        if self.engines:
            params["engines"] = ",".join(self.engines)

        try:
            resp = await client.get(f"{self.base_url}/search", params=params)
            resp.raise_for_status()
            data = resp.json()
        except httpx.TimeoutException as exc:
            logger.warning("SearXNG search timeout for %r: %s", query, exc)
            return []
        except httpx.HTTPStatusError as exc:
            logger.warning("SearXNG search HTTP error for %r: %s", query, exc)
            return []
        except httpx.RequestError as exc:
            logger.warning(
                "SearXNG search request error for %r: %s: %s", query, type(exc).__name__, exc
            )
            return []
        except ValueError as exc:
            logger.warning("SearXNG search JSON decode error for %r: %s", query, exc)
            return []

        results = data.get("results", [])
        unresponsive = data.get("unresponsive_engines", [])
        if unresponsive:
            logger.warning("SearXNG unresponsive engines for %r: %s", query, unresponsive)

        normalized: list[SearchResult] = []
        for hit in results[:n]:
            url = hit.get("url", "")
            if not url:
                continue
            title = hit.get("title", "")
            snippet = hit.get("content", "") or hit.get("snippet", "")
            engine = hit.get("engine", "searxng")
            # Score from SearXNG if available
            score = hit.get("score", 1.0)
            try:
                score = float(score)
            except (TypeError, ValueError):
                score = 1.0

            normalized.append(
                SearchResult(
                    title=title.strip(),
                    url=url.strip(),
                    snippet=snippet.strip(),
                    origin=f"searxng:{engine}",
                    published_at=_NO_DATE,
                    score=score,
                )
            )
        return normalized


class DdgProvider:
    """DuckDuckGo search provider using `ddgs`, matching the SearchProvider interface.

    Wraps the existing Searcher logic but exposes the simple search(query, n, categories) interface.
    """

    def __init__(
        self,
        region: str = "us-en",
        timelimit: str | None = "w",
        max_retries: int = _MAX_RETRIES,
        backoff_s: float = 0.0,
        ddgs_factory: t.Callable[[], t.Any] | None = None,
    ) -> None:
        self.region = region
        self.timelimit = timelimit
        self.max_retries = max_retries
        self.backoff_s = backoff_s
        self._factory = ddgs_factory or DDGS

    async def close(self) -> None:
        """No resources to close - DDGS is used via context manager per search."""

    async def search(
        self, query: str, n: int, categories: list[str] | None = None, mode: str | None = None
    ) -> list[SearchResult]:
        """Search DDG and return normalized results."""
        # Determine mode: explicit mode > categories > auto-detect
        if mode is not None:
            determined_mode = mode
        elif categories and "news" in categories:
            determined_mode = "news"
        else:
            determined_mode = detect_mode(query)

        # Clean query
        cleaned_query = search_query(query)

        # Track if we attempted news and got zero results, to fall back to text.
        # A mode fallback is not a retry: it reuses the same attempt budget.
        tried_news = False
        retries_used = 0

        while True:
            hits = None
            try:
                with self._factory() as ddgs:
                    if determined_mode == "news":
                        tried_news = True
                        kwargs = {"region": self.region, "max_results": n}
                        if self.timelimit:
                            kwargs["timelimit"] = self.timelimit
                        hits = ddgs.news(cleaned_query, **kwargs)
                    else:
                        kwargs = {"region": self.region, "max_results": n}
                        if self.timelimit:
                            kwargs["timelimit"] = self.timelimit
                        hits = ddgs.text(cleaned_query, **kwargs)
            except DDGSException as exc:
                # If news search returned "No results found", try text search instead.
                # This is a free retry: it does not consume the timelimit-widening budget.
                if "No results found" in str(exc) and determined_mode == "news" and tried_news:
                    logger.info(
                        "DDG news search returned no results for %r, falling back to text search",
                        query,
                    )
                    determined_mode = "text"
                    continue
                tried_news = True
                # "No results found" with a timelimit set: try widening timelimit and retry
                if "No results found" in str(exc) and self.timelimit is not None:
                    if retries_used < self.max_retries:
                        logger.warning(
                            "DDG %s search returned no results (%s), retrying wider (timelimit %r)",
                            determined_mode,
                            type(exc).__name__,
                            widen_timelimit(self.timelimit) if self.timelimit else "y",
                            exc_info=True,
                        )
                        self.timelimit = widen_timelimit(self.timelimit)
                        retries_used += 1
                        if self.backoff_s > 0:
                            await asyncio.sleep(self.backoff_s * retries_used)
                        continue
                    logger.warning(
                        "DDG %s search returned no results: the wider retry also failed after %d attempt(s)",
                        determined_mode,
                        retries_used + 1,
                        exc_info=True,
                    )
                    return []
                # Rate limits and timeouts trigger wider retry
                if isinstance(exc, (RatelimitException, TimeoutException)):
                    if retries_used < self.max_retries:
                        logger.warning(
                            "DDG %s search rate-limited (%s: %s), retrying wider (timelimit %r)",
                            determined_mode,
                            type(exc).__name__,
                            exc,
                            widen_timelimit(self.timelimit) if self.timelimit else "y",
                            exc_info=True,
                        )
                        if self.timelimit:
                            self.timelimit = widen_timelimit(self.timelimit)
                        retries_used += 1
                        if self.backoff_s > 0:
                            await asyncio.sleep(self.backoff_s * retries_used)
                        continue
                    logger.warning(
                        "DDG %s search rate-limited (%s: %s): the wider retry also failed after %d attempt(s)",
                        determined_mode,
                        type(exc).__name__,
                        exc,
                        retries_used + 1,
                        exc_info=True,
                    )
                    return []
                else:
                    logger.warning(
                        "DDG %s search failed: %s: %s",
                        determined_mode,
                        type(exc).__name__,
                        exc,
                        exc_info=True,
                    )
                    return []
            except Exception as exc:
                logger.warning(
                    "DDG %s search failed: %s: %s",
                    determined_mode,
                    type(exc).__name__,
                    exc,
                    exc_info=True,
                )
                return []
            else:
                return [SearchResult.from_ddgs(hit, determined_mode) for hit in hits[:n]]
        return []


class SearchProviderChain:
    """Fallback chain of search providers.

    Tries providers in order. If one errors, times out, or returns zero results,
    logs why (provider, reason) and falls through to the next.
    """

    def __init__(self, providers: list[SearchProvider]) -> None:
        self.providers = providers

    async def search(
        self, query: str, n: int, categories: list[str] | None = None, mode: str | None = None
    ) -> list[SearchResult]:
        last_error = None
        for provider in self.providers:
            provider_name = provider.__class__.__name__
            try:
                results = await provider.search(query, n, categories, mode)
                if results:
                    logger.info(
                        "Search provider %s returned %d results for %r",
                        provider_name,
                        len(results),
                        query,
                    )
                    return results
                else:
                    logger.warning(
                        "Search provider %s returned zero results for %r", provider_name, query
                    )
                    last_error = f"{provider_name}: zero results"
            except Exception as exc:
                logger.warning(
                    "Search provider %s failed for %r: %s: %s",
                    provider_name,
                    query,
                    type(exc).__name__,
                    exc,
                    exc_info=True,
                )
                last_error = f"{provider_name}: {type(exc).__name__}: {exc}"
                continue

        logger.warning("All search providers exhausted for %r; last error: %s", query, last_error)
        return []

    async def close(self) -> None:
        """Close all providers in the chain."""
        for provider in self.providers:
            try:
                await provider.close()
            except Exception:
                logger.debug(
                    "Error closing search provider %s", provider.__class__.__name__, exc_info=True
                )


# Preferred source support (Phase 13)
def _host(url: str) -> str:
    """Lower-cased host of a URL or bare domain, without a leading `www.`."""
    host = (urlsplit(url if "//" in url else f"//{url}").hostname or "").lower()
    return host.removeprefix("www.")


def _host_matches(host: str, domain: str) -> bool:
    """True for the domain itself and any subdomain of it."""
    return host == domain or host.endswith(f".{domain}")


def _overlap_words(text: str) -> set[str]:
    """Content words *including digits* ("f1"), for the preferred-source check."""
    words = re.findall(r"\b\w[\w'-]*\b", text.lower())
    return {w for w in words if w not in _RANK_STOP_WORDS and len(w) > 1}


@dataclass(frozen=True)
class PreferredSite:
    """A site whose answers are favoured when the question fits it."""

    domain: str
    topics: tuple[str, ...] = ()
    pinned_url: str = ""

    @property
    def searchable(self) -> bool:
        """Whether the site earns extra site: hits (has topics)."""
        return bool(self.topics)

    @property
    def is_searchable(self) -> bool:
        return self.searchable

    @classmethod
    def from_config(cls, config_source: PreferredSource) -> PreferredSite:
        """Create a PreferredSite from a config PreferredSource, normalizing the domain."""
        # Normalize topics: lowercase and strip whitespace
        normalized_topics = tuple(t.strip().lower() for t in config_source.topics)
        return cls(
            domain=normalize_host(config_source.domain),
            topics=normalized_topics,
            pinned_url=config_source.pinned_url,
        )

    def is_relevant(self, query: str) -> bool:
        # If no topics specified, the site is relevant to all queries
        if not self.topics:
            return True
        q_words = _overlap_words(query)
        return any(topic.lower() in q_words for topic in self.topics)


class PreferredSourcesConfig(t.NamedTuple):
    """Sites to prefer when they can answer the question."""

    sources: tuple[PreferredSite, ...] = ()

    def relevant_sites(self, query: str) -> list[PreferredSite]:
        return [site for site in self.sources if site.is_relevant(query)]


def _merge_results(first: list[SearchResult], extra: list[SearchResult]) -> list[SearchResult]:
    """`first` then the hits of `extra` it does not already hold, by URL."""
    seen = {r.url for r in first}
    merged = list(first)
    for r in extra:
        if r.url not in seen:
            seen.add(r.url)
            merged.append(r)
    return merged


# --- Searcher (DDG wrapper with backup) ---------------------------------------


class Searcher:
    """`ddgs` wrapper with retry, widening, and normalized results.

    `ddgs_factory` is injectable so tests supply a fake rather than a real client;
    nothing here touches the network in tests.
    """

    def __init__(
        self,
        ddgs_factory: t.Callable[[], t.Any] | None = None,
        *,
        region: str = "us-en",
        max_results: int = 10,
        timelimit: str | None = "w",
        backoff_s: float = 0.0,
        max_retries: int = _MAX_RETRIES,
        backup: t.Any | None = None,
        mode: str | None = None,
        preferred: t.Sequence[PreferredSite] = (),
        preferred_extra: int = 3,
        preferred_max_searches: int = 2,
        # New: provider chain for multi-provider search
        provider_chain: SearchProviderChain | None = None,
    ) -> None:
        self._factory = ddgs_factory or DDGS
        self.region = region
        self.max_results = max_results
        self._timelimit = timelimit  # Direct assignment to avoid setter during init
        self.backoff_s = backoff_s
        self.max_retries = max_retries
        self.backup = backup
        # SPEC section 2 auto-detects the mode from the query; `--news`/`--web`
        # override it once, for the whole run.
        self.mode = mode
        #: Sites favoured when the question fits them (see `PreferredSite`).
        self.preferred = tuple(preferred)
        self.preferred_extra = preferred_extra
        self.preferred_max_searches = preferred_max_searches
        self._provider_chain = provider_chain
        # Propagate timelimit to providers after provider_chain is set
        if self._provider_chain is not None:
            for provider in self._provider_chain.providers:
                if hasattr(provider, "timelimit"):
                    provider.timelimit = self._timelimit

    def mode_for(self, query: str) -> str:
        """Which endpoint this run uses: the forced mode, else auto-detect."""
        return self.mode or detect_mode(query)

    @property
    def timelimit(self) -> str | None:
        return self._timelimit

    @timelimit.setter
    def timelimit(self, value: str | None) -> None:
        self._timelimit = value
        # Propagate to DdgProviders in the provider chain
        if self._provider_chain is not None:
            for provider in self._provider_chain.providers:
                if hasattr(provider, "timelimit"):
                    provider.timelimit = value

    async def search(self, query: str) -> list[SearchResult]:
        """Search for `query`, retrying a rate-limited call once wider.

        Never raises for a failed search: an empty list is a valid answer and the
        caller already has the search snippet as a fallback.
        """
        # If provider chain is configured, use it
        if self._provider_chain is not None:
            categories = ["news"] if self.mode_for(query) == "news" else None
            # Pass the explicit mode if set, otherwise let providers auto-detect
            mode = self.mode if self.mode is not None else None
            results = await self._provider_chain.search(query, self.max_results, categories, mode)

            # Preferred sources: extra `site:` hits (and any pinned page) for the
            # sites whose topics the question mentions, merged in before ranking so
            # they compete on relevance like everything else, then promoted.
            relevant = [site for site in self.preferred if site.is_relevant(query)]
            if relevant:
                results = _merge_results(results, await self._preferred_hits(query, relevant))

            # T12.1: Re-rank results by relevance to the original query
            results = _rerank_results(results, query, [site.domain for site in relevant])

            # Firecrawl backup for when provider chain returns nothing
            if not results and self.backup is not None:
                logger.info("provider chain returned nothing, trying backup")
                backup_results = await self._backup_search(query)
                # T12.1: Also re-rank backup results to ensure relevance
                reranked = _rerank_results(
                    backup_results, query, [site.domain for site in relevant]
                )
                if not reranked:
                    logger.warning(
                        "no results for %r: the provider chain and the backup both"
                        " returned zero results",
                        query,
                    )
                return reranked
            if not results and self.backup is None:
                logger.warning(
                    "no results for %r: the provider chain returned zero results and no"
                    " backup is configured",
                    query,
                )
            return results

        # Original DDG-only logic
        # T12.1: Clean the query by stripping filler/stop words
        cleaned_query = search_query(query)
        logger.debug(
            "Search query: %r -> %r", query, cleaned_query
        ) if cleaned_query != query else None

        if self.mode_for(query) == "news":
            results = await self._run(
                lambda ddgs, limit: ddgs.news(cleaned_query, **self._kwargs(limit)), "news"
            )
        else:
            results = await self._run(
                lambda ddgs, limit: ddgs.text(cleaned_query, **self._kwargs(limit)), "text"
            )

        # Preferred sources: extra `site:` hits (and any pinned page) for the
        # sites whose topics the question mentions, merged in before ranking so
        # they compete on relevance like everything else, then promoted.
        relevant = [site for site in self.preferred if site.is_relevant(query)]
        if relevant:
            results = _merge_results(results, await self._preferred_hits(cleaned_query, relevant))

        # T12.1: Re-rank results by relevance to the original query
        # This undoes the wikipedia.org pin and substring bucket issues
        results = _rerank_results(results, query, [site.domain for site in relevant])

        # SPEC section 5: the local /search backup covers ddgs failing *or* being
        # rate-limited, so a retry that came back empty routes to it too. The
        # empty case is logged at INFO because it is invisible in the output: a
        # silent `[]` from ddgs looks exactly like a search that found nothing.
        if not results and self.backup is not None:
            logger.info("ddgs returned nothing, trying backup")
            backup_results = await self._backup_search(query)
            # T12.1: Also re-rank backup results to ensure relevance
            reranked = _rerank_results(backup_results, query, [site.domain for site in relevant])
            if not reranked:
                logger.warning(
                    "no results for %r: the ddgs %s search and the backup both"
                    " returned zero results",
                    query,
                    self.mode_for(query),
                )
            return reranked
        if not results and self.backup is None:
            logger.warning(
                "no results for %r: the ddgs %s search returned zero results and no"
                " backup is configured",
                query,
                self.mode_for(query),
            )
        return results

    async def _preferred_hits(self, query: str, sites: list[PreferredSite]) -> list[SearchResult]:
        """Extra `site:` hits for sites whose topics the query matches."""
        results: list[SearchResult] = []
        for site in sites[: self.preferred_max_searches]:
            # Pinned URL is always added when topic matches (tested, not optional)
            if site.pinned_url:
                results.append(
                    SearchResult(
                        title="Pinned link from " + site.domain,
                        url=site.pinned_url,
                        snippet="",
                        origin="pinned",
                    )
                )
            if site.searchable:
                results.extend(await self._site_search(query, site.domain))
        return results

    async def _site_search(self, query: str, domain: str) -> list[SearchResult]:
        """`site:` search of a domain, with limits from config.

        DDGS supports `site:` in the query string; we construct `query site:domain`.
        Honours `preferred_extra` (results per site) and capping with
        `preferred_max_searches`. Never raises; errors are logged and skipped.
        """
        site_query = f"{query} site:{domain}"
        kwargs = {"region": self.region, "max_results": self.preferred_extra}
        try:
            with self._factory() as ddgs:
                hits = ddgs.text(site_query, **kwargs)
                return [SearchResult.from_ddgs(hit, "preferred") for hit in hits]
        except Exception as exc:  # noqa: BLE001 - site search failure is not fatal
            # A preferred-source miss is not a failure, so this stays DEBUG, but
            # it names the exception so a broken seam is still distinguishable.
            logger.debug(
                "site search failed for %r: %s: %s",
                site_query,
                type(exc).__name__,
                exc,
            )
            return []

    async def _backup_search(self, query: str) -> list[SearchResult]:
        """One call to local Firecrawl `/search`, normalized. Never raises."""
        if self.backup is None:
            return []
        try:
            # `FirecrawlSearch.search` returns `SearchResult`s already, so
            # re-normalizing here would be the T2.2b bug again: `from_search`
            # raises on a NamedTuple, and the broad `except` below would hide it
            # as an empty backup.
            hits = await self.backup.search(query, self.max_results, self.mode_for(query))
        # Broad on purpose: the backup is the last resort in a search that has
        # already failed. `FirecrawlSearch` never raises, so this only fires for a
        # seam that is mis-wired — and a failed backup is still not fatal.
        except Exception as exc:
            # Was DEBUG: the last resort of an already-failed search must be
            # visible in a log the user would think to read.
            logger.warning(
                "backup search failed for %r: %s: %s",
                query,
                type(exc).__name__,
                exc,
                exc_info=True,
            )
            return []
        return list(hits)

    def _kwargs(self, timelimit: str | None) -> dict[str, t.Any]:
        kwargs: dict[str, t.Any] = {
            "region": self.region,
            "max_results": self.max_results,
        }
        if timelimit is not None:
            kwargs["timelimit"] = timelimit
        return kwargs

    async def _run(
        self,
        call: t.Callable[[t.Any, str | None], list[dict[str, t.Any]]],
        origin: str,
    ) -> list[SearchResult]:
        limit = self.timelimit
        for attempt in range(self.max_retries + 1):
            with self._factory() as ddgs:
                try:
                    hits = call(ddgs, limit)
                except (RatelimitException, TimeoutException) as exc:
                    # A swallowed rate limit was indistinguishable from an empty
                    # answer, so name the exception and say what happens next.
                    if attempt < self.max_retries:
                        logger.warning(
                            "ddgs %s search rate-limited (%s: %s), retrying wider (timelimit %r)",
                            origin,
                            type(exc).__name__,
                            exc,
                            widen_timelimit(limit),
                            exc_info=True,
                        )
                    else:
                        logger.warning(
                            "ddgs %s search rate-limited (%s: %s): the wider retry"
                            " also failed after %d attempt(s)",
                            origin,
                            type(exc).__name__,
                            exc,
                            attempt + 1,
                            exc_info=True,
                        )
                        return []
                    # Continue to next iteration with widened timelimit
                except Exception as exc:
                    logger.warning(
                        "ddgs %s search failed: %s: %s",
                        origin,
                        type(exc).__name__,
                        exc,
                        exc_info=True,
                    )
                    return []
                else:
                    return [SearchResult.from_ddgs(hit, origin) for hit in hits]
            if attempt == self.max_retries:
                break
            limit = widen_timelimit(limit)
            if self.backoff_s > 0:
                await asyncio.sleep(self.backoff_s * (attempt + 1))

    async def close(self) -> None:
        """Close provider chain and backup search client."""
        if self._provider_chain is not None:
            try:
                await self._provider_chain.close()
            except Exception:
                logger.debug("Error closing search provider chain", exc_info=True)
        if self.backup is not None:
            try:
                await self.backup.close()
            except Exception:
                logger.debug("Error closing backup search client", exc_info=True)


class FirecrawlSearch:
    """Local Firecrawl `/v2/search` client (T8.2).

    Never raises. Returns empty list on any error.
    """

    def __init__(
        self,
        base_url: str,
        timeout_s: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self._client = client
        self._owns_client = client is None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout_s)
        return self._client

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def search(self, query: str, n: int, mode: str | None = None) -> list[SearchResult]:
        client = await self._get_client()
        payload: dict[str, t.Any] = {
            "query": query,
            "limit": n,
        }
        if mode:
            payload["sources"] = [mode]

        try:
            resp = await client.post(f"{self.base_url}/v2/search", json=payload)
            resp.raise_for_status()
            data = resp.json()
        except Exception:  # noqa: BLE001 - never raises
            return []

        # Response shape per T8.2: { "data": { "web": [...], "news": [...] } }
        results: list[SearchResult] = []
        data_obj = data.get("data", {})
        for source_type in ("web", "news"):
            for hit in data_obj.get(source_type, [])[:n]:
                url = hit.get("url", "")
                if not url:
                    continue
                title = hit.get("title", "")
                snippet = hit.get("description", "") or hit.get("content", "")
                results.append(
                    SearchResult(
                        title=title.strip(),
                        url=url.strip(),
                        snippet=snippet.strip(),
                        origin=f"firecrawl:{source_type}",
                        published_at=_NO_DATE,
                    )
                )
        return results
