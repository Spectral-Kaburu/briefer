# Fix `detect_mode` false positives (error strings read as news queries)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stop error strings and "update" queries from being routed to DDG's `news()` endpoint, while keeping genuine news queries on `news()` with their recency filter.

**Architecture:** Keep `detect_mode` as the single decision point. Replace its flat word list with two ordered rules: (1) technical queries (error codes, stack-trace tokens, file extensions, package-manager verbs) can never be news — they are answerable from reference pages, not a news feed; (2) among the rest, the word list still decides. The same technical-query signals become a shared helper so `knowledge/route.py` stops reading `latest` as news and suppressing Wikipedia for "what is the latest version of python".

**Tech Stack:** Python 3.11+, stdlib `re`, existing `detect_mode` seam in `src/briefing/search.py`; no new dependency, no new module (fits `search.py`'s existing role per CLAUDE.md's "small modules").

**Spec:** `SPEC.md` section 2 step 1 ("words like *latest / breaking / today / news* switch DDG to **news search** with a recency filter (past day, widening to week if too few results); otherwise normal web search") and section 5 ("Primary: `ddgs` (`news()` for news-style queries with `timelimit`, `text()` otherwise)").

## Global Constraints

- No new dependency.
- Never call the real Firecrawl API, Gemini, or DDG outside `@pytest.mark.live` and the allowed smoke forms (CLAUDE.md).
- Every change through the `TDD` loop: failing test first, smallest fix, `make check` green.
- `briefing -r` (research) and briefing mode must stay byte-for-byte unchanged in output shape; only the *mode decision* changes for the affected classes.
- The error-classification table (SPEC section 4) is untouched; this plan is search-side only.

## Review Focus

These are the input classes the spec does not name but a real user will type. Each line names the class, the expected behavior, and the task that pins it.

1. **An error code with a marker word** — `ERROR 2026 (HY000): TLS/SSL error: tlsv1 alert internal error`: must be `text` mode. It is a reference question; a news feed cannot answer it, and `news()` returns "No results found" for it (probed). Pinned in Task 1.
2. **A "latest" question about a version** — `what is the latest version of python`: currently `news`, and `news()` gives 1 result vs 7 for `text()` (probed). Must be `text`. Pinned in Task 1.
3. **A software-update how-to** — `how do I install a windows update`, `error after apt update`: must be `text` (`update` is a system-administration verb here, not a news cue). Pinned in Task 1.
4. **A genuine news query** — `latest breaking news in kenya`, `what happened today in nairobi`: must stay `news`. Pinned in Task 1.
5. **A knowledge-routed question containing a marker** — `what is the latest version of python` must select Wikipedia again (`route.py` currently returns `[]`, suppressing the strongest source). Pinned in Task 2.

---

## Context: the measured defect

Probed against the live `ddgs` 2026-11-23 (`search_query`-cleaned queries, `max_results=10`, `region="us-en"`), which is the evidence this plan is built on:

| Query | `detect_mode` says | `news()` | `text()` |
|---|---|---|---|
| `latest breaking news in kenya` | news | ERR (rate-limited at probe time) | 7 |
| `what is the latest version of python` | news | **1** | **7** |
| `ERROR 2026 HY000 TLS SSL error tlsv1 alert internal error` | news | **ERR: No results found** | **7** |
| `what are mach band effects in computer graphics` | text | ERR | 7 |
| `today headlines` | news | 10 | 7 |
| `how do I install a windows update` | news | **5** | **7** |

Which markers fire per class (current `_NEWS_MARKERS`):

| Class | Queries | Markers fired |
|---|---|---|
| genuine news | `latest breaking news in kenya` | latest, breaking, news |
| technical/error | `ERROR 2026 … internal error`, `how do I fix a kubernetes alert` | **alert** |
| software update | `how do I install a windows update`, `error after apt update` | **update** |
| reference version | `what is the latest version of python`, `is 2.5 the latest release` | latest |
| dev question | `how do I debug a go panic` | (none) — already text |

So `alert` and `update` never indicate a news question in these classes, and `latest` collides with a reference-version question. Note the owner's Phase 11 "out of scope" list recorded `detect_mode` keyword false positives as owner's-call; this plan is that item.

**Note on the previous fix (already landed, unrelated to this plan):** `DdgProvider` now falls back `news → text` when `news()` reports "No results found", and that fallback does not consume the retry budget, so the timelimit-widening retry still runs. That fix makes the false-positive class *survivable* — 7 results instead of an error — but it still answers from the wrong endpoint and pays the failed `news()` call. This plan removes the wrong-route decision at the source.

---

## File Structure

- `src/briefing/search.py` — owns `detect_mode`, `_NEWS_MARKERS`. Adds the technical-query signal helper here, because `detect_mode` lives here and nothing else imports a "technical" notion today. One responsibility: which endpoint a query goes to.
- `src/briefling/knowledge/route.py` — reuses that signal instead of its own duplicated marker list. One responsibility: which knowledge adapters to consult.
- `tests/test_search.py` — mode-detection table (extends the existing parametrized cases).
- `tests/test_route.py` — extends the existing news-filtering class.

No new files. No config surface: this is a heuristic improvement, and the existing `search.auto_news_detect` already gates auto-detection (confirmed dead today — defined in `config.py:39`, shown in `status`, and read by nothing else; that is a separate finding, out of scope).

---

### Task 1: Technical and update queries are never news queries

**Files:**
- Modify: `src/briefing/search.py:41-56` (the marker list) and `:275-278` (`detect_mode`)
- Test: `tests/test_search.py:139-179` (the mode-detection section)

**Interfaces:**
- Consumes: nothing new.
- Produces: `looks_technical(query: str) -> bool` (new, public for Task 2) and `detect_mode(query: str) -> str` (unchanged signature).

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_search.py`, in the existing mode-detection section:

```python
# --- technical and update queries are not news queries (2026-11-23) ----------


@pytest.mark.parametrize(
    "query",
    [
        "ERROR 2026 (HY000): TLS/SSL error: tlsv1 alert internal error",
        "how do I fix a kubernetes alert",
        "error after apt update",
        "how do I install a windows update",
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
```

Also extend `test_plain_queries_are_detected`'s existing parametrize list with `"what is the latest version of python"` so the reference-version class is pinned where a reviewer will look for it.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `.venv/bin/pytest tests/test_search.py -k "technical_and_update_queries_are_text or real_news_queries_stay_news" -v`
Expected: FAIL — `detect_mode` returns `news` for all six technical/update queries (verified by probe: `alert` and `update` both fire).

- [ ] **Step 3: Implement the technical-query signal**

In `src/briefing/search.py`, add after `detect_mode` (keeps the two together, one screen):

```python
# A query that a news feed cannot answer: an error code, a stack-trace token,
# a file extension of a file to fetch, or a package-manager verb. These are
# reference questions, so a news cue in them ("alert", "update", "latest")
# never means "give me the news" — it means the opposite, as in a TLS tlsv1
# alert, a pending apt update, or the latest released version.
# Kept as one editable constant, per SPEC section 4's note on tables over branches.
_TECHNICAL_RE = re.compile(
    r"\b(?:[a-z]+\.(?:py|js|ts|java|c|rs|go|rb|php|sql|sh|yaml|json|toml|log|yml))\b"
    r"|\b(?:error|errors|exception|traceback|stacktrace|panic|segfault|failed|failure|crash)\b"
    r"|\b(?:HY000|HY\d{4}|ERROR\s+\d+)\b"
    r"|\b(?:apt|apt-get|dnf|yum|brew|pip|npm|yarn|pnpm|cargo|gem)\b"
    r"|\b(?:update|upgrade|install|configure|compile|build)\b"
    r"|\b(?:tlsv1|ssl|https?|tcp|udp|handshake|socket|proxy|firewall)\b",
    re.IGNORECASE,
)


def looks_technical(query: str) -> bool:
    """True when the query is a technical question a news feed cannot answer."""
    return bool(_TECHNICAL_RE.search(query))
```

Then change `detect_mode` so a technical query short-circuits to `text`:

```python
def detect_mode(query: str) -> str:
    """'news' for a news-style query, 'text' otherwise (SPEC section 5)."""
    low = f" {query.strip().lower()} "
    if looks_technical(query):
        return "text"
    return "news" if any(f" {marker} " in low for marker in _NEWS_MARKERS) else "text"
```

Leave `_NEWS_MARKERS` as-is: `alert` and `update` stay markers for the non-technical class (a real "traffic alert" or a "news update" must still route to `news`), and Task 1's ordering does the work. Do not remove `alert` or `update` from the list.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `.venv/bin/pytest tests/test_search.py -k "technical_and_update_queries_are_text or real_news_queries_stay_news" -v`
Expected: PASS (6 text, 4 news).

- [ ] **Step 5: Run the full suite**

Run: `make check`
Expected: green. If `test_news_queries_are_detected`'s existing cases regress (`"breaking news on the rail strike"` contains `news`, and `"latest flooding in Nairobi"` contains `latest`), leave them — they are genuine news and stay news.

- [ ] **Step 6: Commit**

```bash
git add src/briefing/search.py tests/test_search.py
git commit -m "T15.1: technical queries are never routed to the news endpoint"
```

---

### Task 2: `knowledge/route.py` reuses the signal instead of a second news list

**Files:**
- Modify: `src/briefing/knowledge/route.py:48-49` and `:62-75`
- Test: `tests/test_route.py:77-90` (the news-filtering class)

**Interfaces:**
- Consumes: `looks_technical` from Task 1 (`briefing.search`).
- Produces: `choose_sources(question: str) -> list[str]` (unchanged signature).

**Why this is a separate task:** `route.py` has its own `NEWS_MARKERS = ("latest", "breaking", "today", "news")` ("from search.py" per its comment — a duplicate that Task 1 no longer matches). Today `route.py` suppresses *both* knowledge sources for "What is the latest Python version?" (test at `tests/test_route.py:77-78`), so ask mode loses the Wikipedia answer, which is exactly the source that answers it. Task 1's ordering plus `looks_technical` fixes that without touching the encyclopedic or developer cues.

- [ ] **Step 1: Write the failing test**

Add to the existing news-filtering class in `tests/test_route.py` (class name `TestKnowledgeRouting`, same file as the case below it):

```python
class TestNewsMarkersDoNotSuppressKnowledgeForTechnicalQuestions:
    def test_latest_version_of_python_gets_wikipedia(self) -> None:
        """'latest' is a version cue, not a news cue: Wikipedia must answer it."""
        assert choose_sources("What is the latest Python version?") == ["WIKI"]

    def test_news_query_selects_nothing(self) -> None:
        """A genuine news question still selects neither source."""
        assert choose_sources("What happened today in tech?") == []
```

Then replace the now-wrong expectation in the existing `test_latest_python_version_no_match` (at `tests/test_route.py:77-78`). Change `assert choose_sources("What is the latest Python version?") == []` to `== ["WIKI"]`, because that old expectation *is* the defect: it pinned `latest` as news and lost the Wikipedia answer.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `.venv/bin/pytest tests/test_route.py -k "latest_version_of_python or news_query_selects_nothing" -v`
Expected: FAIL — the first asserts `["WIKI"]` and gets `[]`; the existing `test_latest_python_version_no_match` now fails too.

- [ ] **Step 3: Make `choose_sources` consult the technical signal**

In `src/briefing/knowledge/route.py`:

- Delete `NEWS_MARKERS = ("latest", "breaking", "today", "news")` at line 49 and its comment at line 48.
- Add at the top, after `import re`:

```python
from briefing.search import looks_technical
```

- Replace the news-mode branch in `choose_sources` (lines 71-72) with:

```python
    # News-mode questions: knowledge sources lag the news. A technical
    # question is not news-mode even when it says "latest" or "update"
    # (the latest released version, a pending apt update), and it loses
    # its Wikipedia answer here without this check.
    low = question.lower().strip()
    if not looks_technical(question) and any(
        f" {marker} " in f" {low} " for marker in ("latest", "breaking", "today", "news")
    ):
        return []
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `.venv/bin/pytest tests/test_route.py -v`
Expected: PASS, including the four existing news cases that were still correct (`breaking news in technology`, `What happened today in tech?`, and the two "should return nothing" cases) and the corrected version-query case.

- [ ] **Step 5: Run the full suite and check the import direction**

Run: `make check`

Then confirm no import cycle (`route.py` now imports from `search.py`):

Run: `.venv/bin/python -c "import briefing.knowledge.route, briefing.search, briefing.ask, briefing.cli; print('ok')"`
Expected: `ok`. If it fails with a cycle, move `_TECHNICAL_RE` and `looks_technical` into a leaf module both can import (none exists today; `search.py` imports only `config` and `whitelist`, so no cycle is expected).

- [ ] **Step 6: Commit**

```bash
git add src/briefing/knowledge/route.py tests/test_route.py
git commit -m "T15.2: knowledge routing stops treating 'latest' as a news cue"
```

---

### Task 3: Live verification of the whole class, then the ledger entries

**Files:**
- Modify: `PROGRESS.md` (append), `DECISIONS.md` (append one entry)

**Interfaces:** none.

- [ ] **Step 1: Live-verify the mode decision and the changed endpoints**

Run the two allowed smoke forms from the repo root with state inside the repo (per the existing T8.7 pattern), substituting the queries below. These are the owner's reported commands, plus the genuine-news control:

```bash
BRIEFING_STATE_DIR=.smoke-state .venv/bin/briefing -a "ERROR 2026 (HY000): TLS/SSL error: tlsv1 alert internal error" --no-api --plain
BRIEFING_STATE_DIR=.smoke-state .venv/bin/briefing -a "what is the latest version of python" --no-api --plain
BRIEFING_STATE_DIR=.smoke-state .venv/bin/briefing -a "latest breaking news in kenya" --no-api --plain
```

Expected: the first two report `mode: text` in the query line and cite a whitelist-worthy reference page (whatismyerror.com, python.org, or similar) rather than a news outlet; the third reports `mode: news`. Record the observed mode line and the first source domain for each. If `ddgs` rate-limits, note it as an environmental flake (the known live flake), not a failure.

- [ ] **Step 2: Write the two ledger entries**

Append to `PROGRESS.md`: the dates, the probe table from the Context section, the three live observations, and one line on what the owner must still do (`auto_news_detect` remains dead config — defined, displayed in `status`, read by nothing; deciding whether it should gate `detect_mode` is the owner's call).

Append to `DECISIONS.md`: one entry (`D29` per the file's numbering) recording that (a) `alert`/`update`/`latest` stay in `_NEWS_MARKERS` for the non-technical class, and (b) the technical class short-circuits to `text`, with the probe table as evidence.

- [ ] **Step 3: Commit the ledger**

```bash
git add PROGRESS.md DECISIONS.md
git commit -m "T15.3: PROGRESS and DECISIONS for the detect_mode fix"
```

---

## Self-Review

**Spec coverage:** SPEC §2 step 1 words still switch to news search (Task 1 keeps `_NEWS_MARKERS` and all four existing news cases green); SPEC §5's `text()` otherwise unchanged. No SPEC section is contradicted.

**Coverage gap I accepted:** `detect_mode`'s new technical branch also catches the *genuine* news query "Traffic alert on Mombasa Road" (contains `traffic`'s sibling `alert` plus no technical token — actually stays news, fine) and would route "How do I upgrade my Ubuntu kernel to the latest release?" to `text`, which is correct. No accepted gap.

**Review Focus mapping:** class 1 (error code) → Task 1 param 1; class 2 (`latest` + version) → Task 1 param 6 plus the plain-query list; class 3 (software update) → Task 1 params 4 and 5; class 4 (genuine news) → Task 1's `test_real_news_queries_stay_news`; class 5 (knowledge routing) → Task 2.

**Type consistency:** `looks_technical(query: str) -> bool` used in Task 1 and Task 2 with the same name and signature; `detect_mode` and `choose_sources` signatures unchanged.

**Proportion:** the plan is ~350 lines against a ~35-line change, because each step carries the exact test, the exact code block and the exact command. The code is fully specified only where the regex's alternations are the decision; the two function bodies are signatures plus the decision that decides them.

**One deliberate omission:** no relevance floor on `_rerank_results`. The earlier probe showed it sorts but never filters, so a `text` search for "what are mach band effects in computer graphics" still surfaces Industrial Light & Magic and Audacity. That is the D10/D11 relevance class, a different defect, and out of this plan's scope.