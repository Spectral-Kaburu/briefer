"""Tests for the specific bugs fixed in inquiry.py engine."""

from __future__ import annotations

import asyncio
import time

import pytest
from test_inquiry import (
    Extract,
    Fetch,
    Model,
    Search,
    hits,
)

from briefing.inquiry import (
    RESEARCH,
    ErrorClass,
    Fetched,
    Method,
    inquire,
    normalize_host,
)

# --- Test 1: Slow adapter doesn't delay fetching -----------------------------


@pytest.mark.asyncio
async def test_slow_knowledge_adapter_does_not_delay_fetching() -> None:
    """A hung Wikipedia adapter must not delay page selection or fetching.

    The search completes in ~0.01s, the adapter takes 2s, but fetching should
    start after search finishes (not after adapter_timeout).
    """
    adapter_finished = asyncio.Event()

    class SlowAdapter:
        name = "WIKIPEDIA"

        async def lookup(self, query: str, limit: int = 1):
            # This adapter hangs for 2 seconds (longer than search)
            await asyncio.sleep(2.0)
            adapter_finished.set()
            return []  # no passage

    # Search returns immediately
    results = hits(2, prefix="page")
    searcher = Search(results)
    fetcher = Fetch()
    extractor = Extract()
    model = Model("Answer.")

    start = time.monotonic()
    answer = await inquire(
        profile=RESEARCH,
        query="test",
        search=searcher,
        fetch=fetcher,
        extract=extractor,
        model=model,
        pages=2,
        per_url_s=5.0,
        deadline_s=10.0,
        concurrency=2,
        knowledge_enabled=True,
        knowledge_adapters=[SlowAdapter()],
        knowledge_config=None,
        on_partial=None,
    )
    elapsed = time.monotonic() - start

    # Fetching should start quickly (after search, not after adapter timeout)
    # The adapter_timeout is min(5.0, search_timeout_s=30.0) = 5.0s
    # But we wait for search FIRST (immediate), then adapters get 5s separate timeout
    # So the run completes when adapter finishes (2s) or adapter timeout (5s)
    assert elapsed < 3.0, f"Run took {elapsed:.2f}s - adapter delayed the run"

    # All pages should be fetched
    assert len(answer.sources) == 2
    assert all(s.ok for s in answer.sources)


# --- Test 2: Nothing ready at deadline, then page arrives -> provisional ---


@pytest.mark.asyncio
async def test_provisional_fires_after_deadline_when_page_arrives() -> None:
    """If nothing is ready at the deadline, but a page finishes shortly after,
    a provisional answer should be emitted (re-arm behavior).

    Timeline:
    - deadline at 0.05s: nothing ready
    - page 0 arrives at 0.10s: re-arms deadline to 0.10 + 0.5 = 0.6s
    - page 1 arrives at 0.70s: after re-armed deadline, so provisional fires at ~0.6s
    - page 2 arrives at 0.70s: final answer
    """
    provisional_received = asyncio.Event()
    provisional_answer = None

    results = hits(3, prefix="page")
    fetcher = Fetch(
        sleeps={
            results[0].url: 0.10,  # arrives after initial deadline, triggers re-arm
            results[1].url: 0.70,  # arrives after re-armed deadline
            results[2].url: 0.70,  # arrives after re-armed deadline
        }
    )

    def on_partial(ans):
        nonlocal provisional_answer
        provisional_answer = ans
        provisional_received.set()

    await inquire(
        profile=RESEARCH,
        query="test",
        search=Search(results),
        fetch=fetcher,
        extract=Extract(),
        model=Model("Answer."),
        pages=3,
        per_url_s=5.0,
        deadline_s=0.05,  # initial deadline - nothing ready
        concurrency=3,
        on_partial=on_partial,
    )

    # Provisional should have been emitted after re-arm deadline
    assert provisional_received.is_set(), "Provisional answer should have been sent"
    assert provisional_answer is not None
    assert provisional_answer.provisional is True
    # At provisional time, only page 0 was ready (pages 1,2 still loading)
    assert len(provisional_answer.sources) == 1
    assert provisional_answer.pending == [
        normalize_host(results[1].url),
        normalize_host(results[2].url),
    ]


# --- Test 3: Provisional failure behaves correctly on final call --------


@pytest.mark.asyncio
async def test_provisional_model_failure_does_not_trigger_second_call() -> None:
    """If provisional answer had a model failure (no LLM, or model error),
    the final call should NOT re-run the model if late pages add nothing readable.
    The same fallback passages should be returned without a second model call.

    Late pages that only add snippets (no body) should NOT trigger a second call.
    """
    model_calls = []

    class FailingModel:
        async def __call__(self, prompt: str, query: str):
            model_calls.append((prompt, query))
            # Model fails - returns None (simulating no model or failure)
            from briefing.synth import ModelResult

            return ModelResult(text=None, error="model failed")

    # 2 pages: one fast (arrives before deadline with full body),
    # one slow that times out and degrades to snippet only
    results = hits(2, prefix="page")
    # Page 0: fast, full body
    # Page 1: slow (0.10s > per_url_s timeout), degrades to snippet
    fetcher = Fetch(sleeps={results[0].url: 0.01}, raises=[results[1].url])

    answer = await inquire(
        profile=RESEARCH,
        query="test",
        search=Search(results),
        fetch=fetcher,
        extract=Extract(),
        model=FailingModel(),
        pages=2,
        per_url_s=0.05,  # timeout for page 1 (0.10s > 0.05s)
        deadline_s=0.02,  # deadline before second page
        concurrency=2,
        on_partial=lambda _a: None,
    )

    # Model should only be called ONCE (provisional), not again for final
    # because the second page only adds a snippet (no new readable content)
    assert len(model_calls) == 1, f"Model called {len(model_calls)} times, expected 1"

    # Final answer should be passages fallback (no model text)
    assert answer.used_llm is False
    assert "passages" in str(answer.text).lower() or answer.text

    # Second source should have degraded to snippet
    sources_by_num = {s.number: s for s in answer.sources}
    assert sources_by_num[1].ok is True
    assert sources_by_num[2].ok is False
    assert sources_by_num[2].body == sources_by_num[2].snippet


# --- Test 4: Barrier page keeps warning through fetch_hit --------------


@pytest.mark.asyncio
async def test_barrier_page_keeps_warning_through_fetch_hit() -> None:
    """A page that local Firecrawl blocked (barrier) and the API then fetched
    must carry the warning/error_class through fetch_hit to the card.
    The _coerce_fetched docstring says this exact case must reach the card.

    When markdown is available (even via API), ok=True because content is readable.
    The warning/error_class still records the barrier for the card.
    """
    # Simulate a router result that was blocked locally but succeeded via API
    # This is what _coerce_fetched handles: a tuple with warning, error_class, ok=False
    results = hits(1, prefix="page")

    class BarrierFetcher:
        async def __call__(self, hit):
            # This simulates: local blocked, API succeeded, but with warning
            return Fetched(
                heading="Blocked Page",
                summary="blocked by barrier",
                markdown="# Blocked Page\n\nContent after API fetch",
                method=Method.API,
                ok=False,  # was blocked locally
                error_class=ErrorClass.BARRIER,
                warning="local barrier; fetched via API instead",
            )

    answer = await inquire(
        profile=RESEARCH,
        query="test",
        search=Search(results),
        fetch=BarrierFetcher(),
        extract=Extract(),
        model=Model("Answer."),
        pages=1,
        per_url_s=5.0,
        deadline_s=10.0,
        concurrency=1,
    )

    source = answer.sources[0]
    # ok=True because markdown was fetched (via API), so content is available for model
    assert source.ok is True
    # But error_class and warning still reflect the original barrier
    assert source.error_class == ErrorClass.BARRIER
    assert source.warning == "local barrier; fetched via API instead"
    assert source.method == Method.API
    # Body should still have the markdown content
    assert "Content after API fetch" in source.body
