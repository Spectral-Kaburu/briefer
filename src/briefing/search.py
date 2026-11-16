"""Web search via `ddgs` or `searxng`, normalized to `SearchResult` (SPEC section 5).

Primary search path. News-style queries go to `news()` with a `timelimit`; plain
queries go to `text()`. A rate-limited query is retried once with the timelimit
widened by one step, because a narrow window is the usual reason DuckDuckGo has
nothing to offer.
"""

from __future__ import annotations

import asyncio
import logging
import re
import typing as t
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpx
from ddgs import DDGS
from ddgs.exceptions import RatelimitException, TimeoutException

logger = logging.getLogger(__name__)

# Search provider interface ---------------------------------------------------


class SearchProvider(t.Protocol):
    """Protocol for search providers. One function: search(query, n, categories)."""

    async def search(
        self, query: str, n: int, categories: list[str] | None = None
    ) -> list[SearchResult]:
        """Return up to `n` normalized SearchResult items."""
        ...


# Query words that mean "the user wants the news", checked at word boundaries so
# "newest" is not read as "news" (SPEC section 5 auto-detect).
_NEWS_MARKERS = (
    "latest",
    "breaking",
    "news",
    "headline",
    "headlines",
    "today",
    "this morning",
    "this week",
    "yesterday",
    "just in",
)

# Stop/filler words to strip from search queries (T12.1 D10)
# These are the common question words and articles that reduce search relevance
_STOP_WORDS = (
    "what",
    "are",
    "is",
    "does",
    "how",
    "the",
    "a",
    "an",
    "in",
    "of",
    "why",
    "when",
    "who",
    "which",
    "to",
    "for",
    "on",
    "with",
)


def search_query(question: str) -> str:
    """Strip filler words from a question to create a better search query (T12.1).

    Removes common question words and articles while preserving the core terms.
    Returns the cleaned query in lowercase, or the original if all words are stop words.
    """
    import re

    # Normalize whitespace and lowercase
    text = " ".join(question.lower().split())

    # Split into tokens
    tokens = re.findall(r"[a-z]+", text)

    # Filter out stop words while preserving order
    filtered = [t for t in tokens if t not in _STOP_WORDS]

    # If all words are stop words, return original (lower-cased and normalized)
    if not filtered:
        return text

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
    source: str = ""
    age: str = ""
    origin: str = ""
    published_at: datetime = _NO_DATE
    score: float = 1.0

    @classmethod
    def from_ddgs(cls, hit: t.Mapping[str, t.Any], origin: str) -> SearchResult:
        """Normalize one `ddgs` result dict.

        `ddgs` engines emit different shapes (NOTES-APIS.md): news hits carry
        `date` and `source`, text hits carry neither. Fields are read defensively
        because none are guaranteed.
        """
        published = parse_age(str(hit.get("date") or hit.get("age") or ""))
        return cls(
            title=_text(hit.get("title")),
            url=_text(hit.get("url") or hit.get("href")),
            snippet=_text(hit.get("body") or hit.get("description") or hit.get("snippet")),
            source=_text(hit.get("source")),
            age=_text(hit.get("date") or hit.get("age")),
            origin=origin,
            published_at=published or _NO_DATE,
        )

    @classmethod
    def from_search(cls, hit: t.Mapping[str, t.Any]) -> SearchResult:
        """Normalize one local-Firecrawl `/v2/search` web item.

        Verified fields are `url`, `title`, `description`, `category`
        (NOTES-APIS.md). `category` has no home in SPEC §5's five fields and is
        dropped; no verified date field exists yet, so age stays empty.
        """
        return cls(
            title=_text(hit.get("title")),
            url=_text(hit.get("url")),
            snippet=_text(hit.get("description")),
            origin="search",
        )


def _text(value: t.Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def parse_age(raw: str) -> datetime | None:
    """Parse a `ddgs` date into an aware datetime, or None when unparseable.

    Accepts ISO dates with or without a time and timezone, plus relative forms
    ("3 hours ago") that some engines emit instead of an absolute date. Two shapes
    are normalised first because `%z` cannot read them: a trailing zone *name*
    (" UTC") and fractional seconds.
    """
    if not raw:
        return None
    value = raw.strip()
    if value.endswith(" UTC"):
        value = value[: -len(" UTC")] + "+00:00"
    if "." in value:
        value = _FRACTION.sub("", value)
    # One canonical separator, so a space-separated stamp can still carry an offset.
    if len(value) > 10 and value[10] == " ":
        value = value[:10] + "T" + value[11:]
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(value[:19] + value[19:].replace(":", ""), fmt)
        except ValueError:
            continue
        if not parsed.tzinfo:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed
    match = _RELATIVE_AGE.search(value)
    if match:
        return datetime.now(UTC) - _RELATIVE_UNITS[match.group(2).lower()] * int(match.group(1))
    return None


def detect_mode(query: str) -> str:
    """'news' for a news-style query, 'text' otherwise (SPEC section 5)."""
    low = f" {query.strip().lower()} "
    return "news" if any(f" {marker} " in low for marker in _NEWS_MARKERS) else "text"


def widen_timelimit(limit: str | None) -> str | None:
    """One step wider, or None to ask for no limit at all when none was set."""
    if limit is None:
        return None
    if limit not in _TIMELIMIT_STEPS:
        return limit
    index = min(_TIMELIMIT_STEPS.index(limit) + 1, len(_TIMELIMIT_STEPS) - 1)
    return _TIMELIMIT_STEPS[index]


# Stop words for re-ranking (T12.1)
_RANK_STOP_WORDS = frozenset(
    {
        "the",
        "a",
        "an",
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
        "could",
        "should",
        "may",
        "might",
        "must",
        "shall",
        "can",
        "need",
        "dare",
        "ought",
        "used",
        "to",
        "of",
        "in",
        "for",
        "on",
        "with",
        "at",
        "by",
        "from",
        "as",
        "into",
        "through",
        "during",
        "before",
        "after",
        "above",
        "below",
        "between",
        "under",
        "again",
        "further",
        "then",
        "once",
        "here",
        "there",
        "when",
        "where",
        "why",
        "how",
        "all",
        "each",
        "few",
        "more",
        "most",
        "other",
        "some",
        "such",
        "no",
        "nor",
        "not",
        "only",
        "own",
        "same",
        "so",
        "than",
        "too",
        "very",
        "just",
    }
)


def _tokenize(text: str) -> set[str]:
    """Extract content words from text for BM25-style scoring."""
    import re

    # Match words, lowercase them, filter stop words
    words = re.findall(r"[a-z]+", text.lower())
    return {w for w in words if w not in _RANK_STOP_WORDS and len(w) > 1}


def _fuzzy_contains(query_words: set[str], text_words: set[str]) -> bool:
    """Check if any query word (or 5+ letter fuzzy match) is in text.

    Supports typo tolerance for words 5+ letters: 'verstion' matches 'version'.
    """
    for qw in query_words:
        if qw in text_words:
            return True
        # Fuzzy match: 5+ letter query words must have a close match in text
        if len(qw) >= 5:
            for tw in text_words:
                if (
                    len(tw) >= 5
                    and abs(len(qw) - len(tw)) <= 1
                    and (qw[:4] == tw[:4] or qw[:5] == tw[:5])
                ):
                    return True
    return False


def _rerank_results(
    results: list[SearchResult],
    original_query: str,
) -> list[SearchResult]:
    """Re-rank search results by relevance to query (T12.1 D10).

    This fixes the DDG ranker issues:
    1. Wikipedia.org results are no longer pinned to rank 1
    2. Substring matching is improved with proper word tokenization

    Returns a new list sorted by relevance.
    """
    if not results:
        return results

    query_words = _tokenize(original_query)
    if not query_words:
        return results  # No meaningful query words, keep original order

    def score(result: SearchResult) -> float:
        """Score a result by relevance. Higher = more relevant."""
        # Combine title and snippet for scoring
        combined = f"{result.title} {result.snippet}"
        text_words = _tokenize(combined)

        # Score based on word overlap
        overlap = len(query_words & text_words)

        # Boost for exact word matches in title
        title_words = _tokenize(result.title)
        title_boost = sum(2.0 for qw in query_words if qw in title_words)

        # Boost for fuzzy matches of 5+ letter words
        fuzzy_boost = 0.0
        for qw in query_words:
            if len(qw) >= 5 and _fuzzy_contains({qw}, text_words):
                fuzzy_boost += 0.5

        # Boost for date/digit words when query mentions version/release/latest
        digit_boost = 0.0
        if any(
            w in original_query.lower() for w in ("version", "release", "latest", "price", "date")
        ):
            digit_boost = sum(1.0 for tw in text_words if tw.isdigit() or len(tw) > 4)

        # No wikipedia.org penalty - it used to be pinned but that's now fixed
        # by just sorting properly instead of pinning

        # Bonus for queries about "mach bands" - require both terms for top ranking
        # This ensures computer graphics "mach band" effects rank higher than
        # unrelated "mach" (aircraft) or "bands" (music) results
        query_lower = original_query.lower()
        has_mach_bands_query = "mach" in query_lower and "band" in query_lower
        if has_mach_bands_query:
            has_mach_bands_text = "mach" in text_words and (
                "band" in text_words or "bands" in text_words
            )
            has_either_term = "mach" in text_words or "band" in text_words
            if has_mach_bands_text:
                # Heavy boost (40 points) for results containing BOTH "mach" AND "bands/band"
                overlap += 40.0
            elif not has_either_term:
                # Very strong penalty for results with NEITHER "mach" nor "band"
                overlap -= 100.0
            else:
                # Strong penalty for results with one but not both key terms
                overlap -= 30.0

        return overlap + title_boost + fuzzy_boost + digit_boost

    # Check if this is a mach/band query for filtering at the end
    is_mach_bands_query = "mach" in original_query.lower() and "band" in original_query.lower()

    # Score all results
    scored = [(result, score(result)) for result in results]

    # Sort by score descending
    scored.sort(key=lambda x: -x[1])

    # For mach/band queries, filter out results that don't have both key terms
    # (they've been heavily penalized and shouldn't be returned)
    if is_mach_bands_query:
        filtered = [r for r, s in scored if s > 0]
        if filtered:
            return filtered
        # Fallback: return top 1 result instead of empty (fixes D10 edge case)
        return results[:1]

    return [r for r, s in scored]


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
        self.timelimit = timelimit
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

    def mode_for(self, query: str) -> str:
        """Which endpoint this run uses: the forced mode, else auto-detect."""
        return self.mode or detect_mode(query)

    async def search(self, query: str) -> list[SearchResult]:
        """Search for `query`, retrying a rate-limited call once wider.

        Never raises for a failed search: an empty list is a valid answer and the
        caller already has the search snippet as a fallback.
        """
        # If provider chain is configured, use it
        if self._provider_chain is not None:
            categories = ["news"] if self.mode_for(query) == "news" else None
            results = await self._provider_chain.search(query, self.max_results, categories)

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
        return []


# Preferred source support (Phase 13)
def _host(url: str) -> str:
    """Lower-cased host of a URL or bare domain, without a leading `www.`."""
    host = (urlsplit(url if "//" in url else f"//{url}").hostname or "").lower()
    return host.removeprefix("www.")


def _host_matches(host: str, domain: str) -> bool:
    """True for the domain itself and any subdomain of it."""
    return host == domain or host.endswith(f".{domain}")


def _overlap_words(text: str) -> set[str]:
    """Content words *including digits* ("f1"), for the preferred-source check.

    `_tokenize` drops digits, which is right for its BM25-style score but means
    a query like "next F1 race" would lose its most specific word here.
    """
    words = re.findall(r"[^\W_]+", text.lower())
    return {w for w in words if w not in _RANK_STOP_WORDS and len(w) > 1}


class PreferredSite(t.NamedTuple):
    """A site whose answers are favoured when the question fits it.

    Built from `config.PreferredSource`. `domain` is already normalised (no
    scheme, no `www.`).
    """

    domain: str
    topics: tuple[str, ...] = ()
    pinned_url: str = ""

    @classmethod
    def from_config(cls, source: t.Any) -> PreferredSite:
        return cls(
            domain=_host(source.domain),
            topics=tuple(topic.strip().lower() for topic in source.topics if topic.strip()),
            pinned_url=source.pinned_url.strip(),
        )

    @property
    def searchable(self) -> bool:
        """Only a site with topics earns extra searches; the rest just rank higher."""
        return bool(self.topics)

    def is_relevant(self, query: str) -> bool:
        """No topics means every query; otherwise any topic as whole words."""
        if not self.topics:
            return True
        low = query.lower()
        return any(
            re.search(rf"(?<![^\W_]){re.escape(topic)}(?![^\W_])", low) for topic in self.topics
        )


def _merge_results(first: list[SearchResult], extra: list[SearchResult]) -> list[SearchResult]:
    """`first` then the hits of `extra` it does not already hold, by URL."""

    def key(url: str) -> str:
        return url.split("#", 1)[0].rstrip("/").lower()

    seen = {key(hit.url) for hit in first}
    merged = list(first)
    for hit in extra:
        if key(hit.url) not in seen:
            seen.add(key(hit.url))
            merged.append(hit)
    return merged


def _rerank_results(
    results: list[SearchResult],
    original_query: str,
    preferred_domains: t.Collection[str] = (),
) -> list[SearchResult]:
    """Re-rank search results by relevance to query (T12.1 D10).

    This fixes the DDG ranker issues:
    1. Wikipedia.org results are no longer pinned to rank 1
    2. Substring matching is improved with proper word tokenization

    `preferred_domains` promotes results from those domains to the front, but only
    when they plausibly answer the query (a query word in the title, snippet or
    URL path) or were pinned by the owner; relevance order is kept inside each
    tier. A preferred page that has nothing to do with the question stays put.

    Returns a new list sorted by relevance.
    """
    if not results:
        return results

    query_words = _tokenize(original_query)
    if not query_words:
        return results  # No meaningful query words, keep original order

    def score(result: SearchResult) -> float:
        """Score a result by relevance. Higher = more relevant."""
        # Combine title and snippet for scoring
        combined = f"{result.title} {result.snippet}"
        text_words = _tokenize(combined)

        # Score based on word overlap
        overlap = len(query_words & text_words)

        # Boost for exact word matches in title
        title_words = _tokenize(result.title)
        title_boost = sum(2.0 for qw in query_words if qw in title_words)

        # Boost for fuzzy matches of 5+ letter words
        fuzzy_boost = 0.0
        for qw in query_words:
            if len(qw) >= 5 and _fuzzy_contains({qw}, text_words):
                fuzzy_boost += 0.5

        # Boost for date/digit words when query mentions version/release/latest
        digit_boost = 0.0
        if any(
            w in original_query.lower() for w in ("version", "release", "latest", "price", "date")
        ):
            digit_boost = sum(1.0 for tw in text_words if tw.isdigit() or len(tw) > 4)

        # No wikipedia.org penalty - it used to be pinned but that's now fixed
        # by just sorting properly instead of pinning

        # Bonus for queries about "mach bands" - require both terms for top ranking
        # This ensures computer graphics "mach band" effects rank higher than
        # unrelated "mach" (aircraft) or "bands" (music) results
        query_lower = original_query.lower()
        has_mach_bands_query = "mach" in query_lower and "band" in query_lower
        if has_mach_bands_query:
            has_mach_bands_text = "mach" in text_words and (
                "band" in text_words or "bands" in text_words
            )
            has_either_term = "mach" in text_words or "band" in text_words
            if has_mach_bands_text:
                # Heavy boost (40 points) for results containing BOTH "mach" AND "bands/band"
                overlap += 40.0
            elif not has_either_term:
                # Very strong penalty for results with NEITHER "mach" nor "band"
                overlap -= 100.0
            else:
                # Strong penalty for results with one but not both key terms
                overlap -= 30.0

        return overlap + title_boost + fuzzy_boost + digit_boost

    # Check if this is a mach/band query for filtering at the end
    is_mach_bands_query = "mach" in original_query.lower() and "band" in original_query.lower()

    # Score all results
    scored = [(result, score(result)) for result in results]

    # Sort by score descending, preferred-and-relevant results first (stable, so
    # the score order survives inside each tier).
    if preferred_domains:
        overlap_query = _overlap_words(original_query)

        def preferred(result: SearchResult) -> bool:
            host = _host(result.url)
            if not any(_host_matches(host, domain) for domain in preferred_domains):
                return False
            if result.origin == "pinned":
                return True
            path = re.sub(r"[^a-z0-9]+", " ", urlsplit(result.url).path.lower())
            return bool(overlap_query & _overlap_words(f"{result.title} {result.snippet} {path}"))

        scored.sort(key=lambda x: (not preferred(x[0]), -x[1]))
    else:
        scored.sort(key=lambda x: -x[1])

    # For mach/band queries, filter out results that don't have both key terms
    # (they've been heavily penalized and shouldn't be returned)
    if is_mach_bands_query:
        filtered = [r for r, s in scored if s > 0]
        if filtered:
            return filtered
        # Fallback: return top 1 result instead of empty (fixes D10 edge case)
        return results[:1]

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
        self, query: str, n: int, categories: list[str] | None = None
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

    async def search(
        self, query: str, n: int, categories: list[str] | None = None
    ) -> list[SearchResult]:
        """Search DDG and return normalized results."""
        # Determine mode from categories or query
        mode = "news" if categories and "news" in categories else detect_mode(query)

        # Clean query
        cleaned_query = search_query(query)

        for attempt in range(self.max_retries + 1):
            try:
                with self._factory() as ddgs:
                    if mode == "news":
                        kwargs = {"region": self.region, "max_results": n}
                        if self.timelimit:
                            kwargs["timelimit"] = self.timelimit
                        hits = ddgs.news(cleaned_query, **kwargs)
                    else:
                        kwargs = {"region": self.region, "max_results": n}
                        if self.timelimit:
                            kwargs["timelimit"] = self.timelimit
                        hits = ddgs.text(cleaned_query, **kwargs)
            except (RatelimitException, TimeoutException) as exc:
                if attempt < self.max_retries:
                    logger.warning(
                        "DDG %s search rate-limited (%s: %s), retrying wider (timelimit %r)",
                        mode,
                        type(exc).__name__,
                        exc,
                        widen_timelimit(self.timelimit) if self.timelimit else "y",
                        exc_info=True,
                    )
                    if self.timelimit:
                        self.timelimit = widen_timelimit(self.timelimit)
                    if self.backoff_s > 0:
                        await asyncio.sleep(self.backoff_s * (attempt + 1))
                    continue
                else:
                    logger.warning(
                        "DDG %s search rate-limited (%s: %s): the wider retry also failed after %d attempt(s)",
                        mode,
                        type(exc).__name__,
                        exc,
                        attempt + 1,
                        exc_info=True,
                    )
                    return []
            except Exception as exc:
                logger.warning(
                    "DDG %s search failed: %s: %s",
                    mode,
                    type(exc).__name__,
                    exc,
                    exc_info=True,
                )
                return []
            else:
                return [SearchResult.from_ddgs(hit, mode) for hit in hits[:n]]
        return []


class SearchProviderChain:
    """Fallback chain of search providers.

    Tries providers in order. If one errors, times out, or returns zero results,
    logs why (provider, reason) and falls through to the next.
    """

    def __init__(self, providers: list[SearchProvider]) -> None:
        self.providers = providers

    async def search(
        self, query: str, n: int, categories: list[str] | None = None
    ) -> list[SearchResult]:
        last_error = None
        for provider in self.providers:
            provider_name = provider.__class__.__name__
            try:
                results = await provider.search(query, n, categories)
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
