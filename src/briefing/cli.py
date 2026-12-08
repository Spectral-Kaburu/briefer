"""The `briefing` command-line interface (SPEC sections 3 and 7).

`research`, `run`, `whitelist`, `status` and `config` exist; `run` is the
scheduled morning briefing (T5.4). Everything below the argument parsing is
the dependency wiring, which lives in one place so a test can swap the pipeline
(or any collaborator) by name rather than reaching into a running event loop.

Help text uses plain Click (`rich_markup_mode=None`) rather than Rich's panel
help: Rich wraps against a detected console width, which makes help snapshots
depend on the terminal. Plain Click's help is stable everywhere.
"""

from __future__ import annotations

import asyncio
import json
import os
import typing as t
from datetime import UTC, datetime
from pathlib import Path

import typer
from rich.console import Console

from briefing.ask import NoSearchResultsError
from briefing.briefing import (
    DedupStore,
    FileAudioState,
    FileSessionSummary,
    Gate,
    TopicFilter,
    headline_hash,
)
from briefing.config import (
    Config,
    ConfigError,
    default_config_path,
    discover_config,
    load_config,
    resolve_api_key,
    resolve_gemini_key,
    resolve_openai_key,
)
from briefing.deliver import DeliveryError, SubprocessRunner, deliver
from briefing.extract import Extracted, extract
from briefing.fetch.api import ApiFirecrawl, usage_today
from briefing.fetch.errors import ErrorClass
from briefing.fetch.local import FirecrawlSearch, LocalFirecrawl
from briefing.fetch.router import Method, Router
from briefing.inquiry import (
    ASK,
    RESEARCH,
    Answer,
    EvidenceSource,
    Fetched,
    Profile,
    inquire,
)
from briefing.log import configure as configure_logging
from briefing.log import get_logger
from briefing.search import (
    DdgProvider,
    PreferredSite,
    Searcher,
    SearchProvider,
    SearchProviderChain,
    SearchResult,
    SearxngProvider,
)
from briefing.synth import Gemini, ModelResult, OpenAI, Speaker, call_model
from briefing.ui import UI
from briefing.whitelist import Whitelist, WhitelistEntry, normalize_host


class HeadlineSearch:
    """One news topic in, headlines out (SPEC section 6).

    The seam between `briefing run` and the search stack: brief mode never runs
    the research pipeline, it asks per topic and keeps only the titles.
    `Searcher.search` never raises — it answers [] on failure — so neither does
    this, and a topic that fails simply contributes nothing to the briefing.
    """

    def __init__(self, searcher: Searcher) -> None:
        self.searcher = searcher

    async def headlines(self, topic: str) -> list[str]:
        return [hit.title for hit in await self.searcher.search(topic)]


def _search(loaded: Config) -> HeadlineSearch:
    """Brief mode is a news briefing, so its searcher is forced to news."""
    return HeadlineSearch(_searcher(loaded, "news"))


def _dedup(loaded: Config) -> DedupStore:
    """Headline hashes and the 24h schedule gate, both driven by config."""
    return DedupStore(
        loaded.paths.seen_headlines,
        ttl_days=loaded.dedup.headline_ttl_days,
        window_hours=loaded.dedup.schedule_window_hours,
    )


def _audio(loaded: Config) -> FileAudioState:
    """Aether's recorded audio state, the gate's second condition."""
    return FileAudioState(loaded.paths.audio_state)


def _selected_llm(loaded: Config) -> tuple[t.Any | None, str | None]:
    """Select the LLM provider that has a valid key, built from its configured block.

    Returns (provider, provider_name) or (None, None) if no key is available.
    `preferred_provider` decides when both keys are present; empty means OpenAI
    first. A preferred provider without a key is skipped, not an error: the other
    one still has a key, and `briefing status` says which keys are missing.

    The caller decides what to do when no key is found (fallback behavior).
    """
    cfg = loaded.briefing
    available: dict[str, t.Callable[[], t.Any]] = {}
    if resolve_openai_key(loaded, os.environ):
        available["openai"] = lambda: OpenAI(
            model=cfg.openai.model,
            api_key_env=cfg.openai.api_key_env,
            base_url=cfg.openai.base_url,
        )
    if resolve_gemini_key(loaded, os.environ):
        available["gemini"] = lambda: Gemini(
            model=cfg.gemini.model,
            api_key_env=cfg.gemini.api_key_env,
        )
    order = ["gemini", "openai"] if cfg.preferred_provider == "gemini" else ["openai", "gemini"]
    for name in order:
        if name in available:
            return (available[name](), name)
    return (None, None)


def _speaker(loaded: Config, session_summary: str = "") -> Speaker:
    """The real speaker: configured LLM for the text, both names and the session."""
    provider, _ = _selected_llm(loaded)
    llm = provider if provider else Gemini()  # fallback with defaults if no key
    return Speaker(
        llm,
        name=loaded.briefing.name,
        user_name=loaded.briefing.user_name,
        session_summary=session_summary,
    )


def _has_llm(loaded: Config) -> bool:
    """True when any provider has a key. Checks keys only, builds no client."""
    return bool(resolve_openai_key(loaded, os.environ) or resolve_gemini_key(loaded, os.environ))


def _begin(config: str | None, verbose: bool, *, news: bool, web: bool) -> Config:
    """What `research` and `ask` both do first: check the flags, load config, set up logs."""
    if news and web:
        _fail(
            "--news and --web both set the search mode.",
            "Pick one: drop --news, or drop --web.",
        )
    loaded = _load(config)
    _configure_logging(loaded, verbose)
    return loaded


# The seams the tests patch by name, so a whole run's collaborator graph swaps
# without touching a running event loop. Real code uses the real things.
_RUNNER = SubprocessRunner
_SEARCH = _search
_SPEAKER = _speaker
_AUDIO = _audio
_DEDUP = _dedup

# _ASK is the ask implementation that can be swapped by tests.
# It accepts CLI parameters and returns an Answer.


# The engine seam the tests patch by name, so a whole run's collaborator graph
# swaps without touching a running event loop. Real code uses the real engine.
_INQUIRE = inquire

#: What the last `_inquire_command` wired up: the searcher, router and the
#: engine arguments. A registry rather than a return value because the command
#: hands the Answer back to its caller, and the wiring tests assert on this.
_LAST_BUILT: dict[str, t.Any] = {}


async def _inquire_command(
    profile: Profile,
    query: str,
    *,
    loaded: Config,
    pages: int,
    time: str | None,
    no_api: bool,
    no_knowledge: bool,
    results: int | None = None,
    news: bool = False,
    web: bool = False,
    plain: bool | None = None,
    json_out: bool = False,
    deadline: float | None = None,
    on_progress: t.Callable[[str, str], None] | None = None,
    on_source: t.Callable[[EvidenceSource], None] | None = None,
    on_partial: t.Callable[[Answer], None] | None = None,
) -> Answer:
    """Shared implementation for ask and research modes (Stream C refactoring).

    Builds collaborators and calls the inquiry engine with the given profile.
    """
    mode = _mode_for(news, web)  # None leaves the search to auto-detect

    # Create searcher
    searcher = _searcher(loaded, mode)
    if results is not None:
        searcher.max_results = results
    if time is not None:
        searcher.timelimit = _timelimit(time)

    # Build components
    whitelist = _whitelist(loaded)
    router = _router(loaded, no_api, whitelist)

    # What this run was wired with, recorded so a test can assert the config
    # reached the collaborators it was meant for.
    built: dict[str, t.Any] = {"searcher": searcher, "router": router}
    _LAST_BUILT.clear()
    _LAST_BUILT.update(built)

    async def fetch_hit(hit: SearchResult) -> Fetched:
        """One search hit through the router, returning a Fetched namedtuple."""
        result = await router.fetch(hit.url, hit.snippet or "")
        if result.markdown and result.ok:
            return Fetched(
                heading=result.heading,
                summary=result.summary,
                markdown=result.markdown,
                method=result.method,
                ok=True,
                error_class=ErrorClass.OK,
                warning="",
            )
        return Fetched(
            heading=result.heading,
            summary=result.summary,
            markdown="",
            method=Method.SNIPPET,
            ok=False,
            error_class=result.error_class,
            warning=result.warning,
        )

    async def search_hits(q: str) -> list[SearchResult]:
        return await searcher.search(q)

    # Build extractor
    extractor = Extractor(loaded.summary.sentences)

    # Resolve LLM for the model
    llm_result = _selected_llm(loaded)
    model: t.Callable[[str, str], t.Awaitable[t.Any]] | None = None

    if llm_result[0] is not None:
        llm, _provider_name = llm_result

        async def _model(prompt: str, query: str) -> ModelResult:
            """Call the LLM model and return ModelResult with metadata."""
            return await call_model(llm, prompt, max_output_tokens=profile.max_output_tokens)

        model = _model

    # Build knowledge adapters
    knowledge_adapters: list = []
    if loaded.knowledge.enabled and not no_knowledge:
        from briefing.knowledge.stackexchange import StackExchangeAdapter
        from briefing.knowledge.wikipedia import WikipediaAdapter

        if loaded.knowledge.wikipedia:
            wiki_adapter = WikipediaAdapter(loaded.knowledge)
            knowledge_adapters.append(wiki_adapter)

        if loaded.knowledge.stackexchange:
            se_adapter = StackExchangeAdapter(
                loaded.knowledge,
                key=loaded.knowledge.stackexchange_key_env
                and os.environ.get(loaded.knowledge.stackexchange_key_env),
            )
            knowledge_adapters.append(se_adapter)

    # The provisional answer and the per-page lines only make sense when a display
    # is there to receive them; a --json or --plain run must print nothing early.
    # The callers decide that and pass the callbacks; nothing is derived here.

    engine_kwargs: dict[str, t.Any] = {
        "profile": profile,
        "query": query,
        "search": search_hits,
        "fetch": fetch_hit,
        "extract": extractor.extract,
        "model": model,
        "pages": pages,
        "per_url_s": loaded.timeouts.per_url_s,
        "deadline_s": deadline if deadline is not None else loaded.ask.deadline_s,
        "concurrency": loaded.firecrawl.local.concurrency,
        "max_source_chars": loaded.ask.max_source_chars,
        "max_total_chars": loaded.ask.max_total_chars,
        "whitelist": whitelist,
        "on_progress": on_progress,
        "on_source": on_source,
        "on_partial": on_partial,
    }
    _LAST_BUILT.clear()
    _LAST_BUILT.update(built, **engine_kwargs)
    return await _INQUIRE(
        **engine_kwargs,
        knowledge_enabled=loaded.knowledge.enabled and not no_knowledge,
        knowledge_adapters=knowledge_adapters if knowledge_adapters else None,
        knowledge_config=loaded.knowledge,
    )


def _ask_impl(
    query: str,
    *,
    news: bool = False,
    web: bool = False,
    time: str | None = None,
    pages: int = 3,
    no_api: bool = False,
    no_knowledge: bool = False,
    config: str | None = None,
    deadline: float | None = None,
    loaded: Config | None = None,
    on_progress: t.Callable[[str, str], None] | None = None,
    on_source: t.Callable[[EvidenceSource], None] | None = None,
    on_partial: t.Callable[[Answer], None] | None = None,
) -> Answer:
    """Build collaborators and call inquire with ASK profile."""
    if loaded is None:
        loaded = _load(config)
    return _inquire_command(
        profile=ASK,
        query=query,
        loaded=loaded,
        pages=pages,
        time=time,
        no_api=no_api,
        no_knowledge=no_knowledge,
        news=news,
        web=web,
        deadline=deadline,
        on_progress=on_progress,
        on_source=on_source,
        on_partial=on_partial,
    )


# The seam the tests patch - points to the implementation wrapper.
_ASK = _ask_impl


def _ask(
    query: str,
    *,
    pages: int = 3,
    time: str | None = None,
    news: bool = False,
    web: bool = False,
    no_api: bool = False,
    no_knowledge: bool = False,
    deadline: float | None = None,
    json_out: bool = False,
    plain: bool | None = None,
    config: str | None = None,
    verbose: bool = False,
) -> None:
    """Ask a question and get an answer with numbered sources."""
    _begin(config, verbose, news=news, web=web)

    if json_out:
        try:
            result: Answer = asyncio.run(
                _ASK(
                    query=query,
                    pages=pages,
                    time=time,
                    news=news,
                    web=web,
                    no_api=no_api,
                    no_knowledge=no_knowledge,
                    config=config,
                    deadline=deadline,
                )
            )
        except NoSearchResultsError as exc:
            _fail(exc.message, exc.hint)
        except KeyboardInterrupt:  # pragma: no cover - interactive only
            _fail("Interrupted.", "Run the same command again; partial results were not saved.")
        searcher = _LAST_BUILT.get("searcher")
        mode = searcher.mode_for(query) if searcher is not None else None
        LOG.info(
            "ask %r via %s search: %d results, %d read ok, %.1fs",
            query,
            mode or "auto",
            result.found,
            sum(1 for s in result.sources if s.ok),
            sum(result.timings.values()) if result.timings else 0.0,
        )
        typer.echo(json.dumps(result.as_dict(), indent=2))
        return

    # A display is present: give it the live per-page lines and the provisional
    # answer. `--plain` still renders, just without decoration, so it counts.
    # But `--plain` or a piped run means no provisional answer should be shown
    # (it would print twice: provisional then final).
    with UI(plain=plain) as ui:
        ui.begin(query, ASK, _mode_for(news, web))
        try:
            result = asyncio.run(
                _ASK(
                    query=query,
                    pages=pages,
                    time=time,
                    news=news,
                    web=web,
                    no_api=no_api,
                    no_knowledge=no_knowledge,
                    config=config,
                    deadline=deadline,
                    on_progress=ui.on_progress,
                    on_source=ui.on_source,
                    on_partial=ui.on_partial if not ui.plain else None,
                )
            )
        except NoSearchResultsError as exc:
            ui.close()
            _fail(exc.message, exc.hint)
        except KeyboardInterrupt:  # pragma: no cover - interactive only
            ui.close()
            _fail("Interrupted.", "Run the same command again; partial results were not saved.")
        ui.show(result)

    searcher = _LAST_BUILT.get("searcher")
    mode = searcher.mode_for(query) if searcher is not None else None
    LOG.info(
        "ask %r via %s search: %d results, %d read ok, %.1fs",
        query,
        mode or "auto",
        result.found,
        sum(1 for s in result.sources if s.ok),
        sum(result.timings.values()) if result.timings else 0.0,
    )


def _STATE_DIR() -> Path:
    """Where the whitelist, dedup store and API call log live.

    Indirects `config._default_state_dir` so a test can point the whole CLI at a
    tmp dir with one `monkeypatch.setattr`, instead of setting `BRIEFING_STATE_DIR`
    and hoping no other test races it.
    """
    from briefing.config import _default_state_dir

    return _default_state_dir()


LOG = get_logger("briefing.cli")


def _configure_logging(loaded: Config, verbose: bool) -> None:
    """Turn the configured log file on, and stderr too when `--verbose`.

    The keys are resolved here because this is the one place that already has them:
    `log.configure` filters them out of every record, so a future log line holding
    the whole config (or an exception quoting a request) cannot leak them.
    """
    firecrawl_key = resolve_api_key(loaded, os.environ)
    gemini_key = resolve_gemini_key(loaded, os.environ)
    openai_key = resolve_openai_key(loaded, os.environ)
    # Stack Exchange key: read from env at call time (knowledge adapter pattern)
    stackexchange_key = os.environ.get(loaded.knowledge.stackexchange_key_env, "") or None
    configure_logging(
        log_file=loaded.paths.log_file,
        verbose=verbose,
        secrets=[k for k in (firecrawl_key, gemini_key, openai_key, stackexchange_key) if k],
    )


app = typer.Typer(
    help="Search the web, extract pages, and summarize the results.",
    no_args_is_help=True,
    add_completion=False,
    # `invoke_without_command` lets the callback run with no subcommand, which is
    # what `briefing -r "<query>"` needs: SPEC section 3 makes the shorthand
    # dispatch straight into research. Only the callback can see it, because with
    # two commands registered a bare positional would be read as a subcommand
    # name (a single-command Typer app collapses its command away, which is how
    # T0.1's skeleton accepted one).
    invoke_without_command=True,
    rich_markup_mode=None,
)

_SHORTHAND_OPTION_FLAGS = (
    ("results", "--results"),
    ("time", "--time"),
    ("news", "--news/--no-news"),
    ("web", "--web/--no-web"),
    ("llm", "--llm"),
    ("synth", "--synth"),
    ("no_api", "--no-api"),
    ("json_out", "--json"),
    ("plain", "--plain/--no-plain"),
    ("verbose", "--verbose"),
    ("config", "--config"),
    ("pages", "--pages"),
    ("no_knowledge", "--no-knowledge"),
    ("deadline", "--deadline"),
)

# `-n` is SPEC section 3's short flag for `--results`; `-r` is reserved for the
# `research` shorthand on the group, and `-a` is reserved for the `ask` shorthand.
# Typer rejects a duplicate short option.
# -a/--ask/--instant are the ask mode shorthands per D10.


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    # Research shorthand options
    research: str | None = typer.Option(
        None, "-r", "--research", metavar="QUERY", help="Shorthand for `briefing research`."
    ),
    results: int | None = typer.Option(None, "-n", "--results", help="How many results to fetch."),
    time: str | None = typer.Option(None, "--time", help="Recency window: day, week, month, any."),
    news: bool = typer.Option(
        False, "--news/--no-news", help="Force news search instead of auto-detect."
    ),
    web: bool = typer.Option(
        False, "--web/--no-web", help="Force web search instead of auto-detect."
    ),
    llm: bool = typer.Option(
        False,
        "--llm",
        help="Abstractive summaries via LLM (OpenAI or Gemini), instead of extractive.",
    ),
    synth: bool = typer.Option(False, "--synth", help="One overall answer from all summaries."),
    no_api: bool = typer.Option(False, "--no-api", help="Never call the Firecrawl API."),
    json_out: bool = typer.Option(False, "--json", help="Emit the report as JSON."),
    plain: bool | None = typer.Option(None, "--plain/--no-plain", help="Plain text, no color."),
    verbose: bool = typer.Option(False, "--verbose", help="Log each decision to stderr."),
    config: str | None = typer.Option(None, "--config", help="Path to a briefing.yaml to load."),
    # Ask shorthand options
    ask_query: str | None = typer.Option(
        None, "-a", "--ask", "--instant", metavar="QUERY", help="Shorthand for `briefing ask`."
    ),
    pages: int = typer.Option(3, "--pages", help="Maximum number of pages to fetch."),
    # time, news, web, no_api already defined above (shared)
    no_knowledge: bool = typer.Option(
        False, "--no-knowledge", help="Disable knowledge source adapters."
    ),
    deadline: float | None = typer.Option(
        None, "--deadline", help="Override the deadline from config (seconds)."
    ),
) -> None:
    """Research the web, or manage a briefing run."""
    # Check for mutually exclusive shorthand and subcommand (decision D12)
    # When invoked_subcommand is set, we're being called as part of a subcommand
    if ctx.invoked_subcommand is not None:
        if ask_query is not None:
            _fail(
                "Cannot use -a/--ask shorthand with 'briefing ask' subcommand.",
                "Use either -a 'question' or 'briefing ask question', not both.",
            )
        if research is not None:
            _fail(
                "Cannot use -r/--research shorthand with 'briefing research' subcommand.",
                "Use either -r 'question' or 'briefing research question', not both.",
            )
        misplaced = [
            flag
            for name, flag in _SHORTHAND_OPTION_FLAGS
            if ctx.get_parameter_source(name).name != "DEFAULT"
        ]
        if misplaced:
            _fail(
                f"{', '.join(misplaced)} cannot be used before '{ctx.invoked_subcommand}'.",
                "Use -r/-a shorthand, or put supported options after the subcommand.",
            )

    if research is not None:
        _research(
            research,
            results=results,
            time=time,
            news=news,
            web=web,
            no_api=no_api,
            json_out=json_out,
            plain=plain,
            config=config,
            verbose=verbose,
            llm=llm,
            synth=synth,
        )
        raise typer.Exit()
    if ask_query is not None:
        _ask(
            ask_query,
            pages=pages,
            time=time,
            news=news,
            web=web,
            no_api=no_api,
            no_knowledge=no_knowledge,
            json_out=json_out,
            plain=plain,
            verbose=verbose,
            config=config,
            deadline=deadline,
        )
        raise typer.Exit()
    if ctx.invoked_subcommand is None:
        # `no_args_is_help` handles a bare `briefing`; reaching here means the
        # callback ran with neither, which should not normally happen.
        raise typer.Exit(1)


@app.command()
def research(
    query: str = typer.Argument(..., metavar="QUERY", help="Question or topic to research."),
    results: int = typer.Option(None, "-n", "--results", help="How many results to fetch."),
    time: str = typer.Option(None, "--time", help="Recency window: day, week, month, any."),
    news: bool = typer.Option(False, help="Force news search instead of auto-detect."),
    web: bool = typer.Option(False, help="Force web search instead of auto-detect."),
    llm: bool = typer.Option(
        False,
        "--llm",
        help="Abstractive summaries via LLM (OpenAI or Gemini), instead of extractive.",
    ),
    synth: bool = typer.Option(False, "--synth", help="One overall answer from all summaries."),
    no_api: bool = typer.Option(False, "--no-api", help="Never call the Firecrawl API."),
    json_out: bool = typer.Option(False, "--json", help="Emit the report as JSON."),
    plain: bool | None = typer.Option(None, "--plain/--no-plain", help="Plain text, no color."),
    verbose: bool = typer.Option(False, "--verbose", help="Log each decision to stderr."),
    config: str = typer.Option(None, "--config", help="Path to a briefing.yaml to load."),
) -> None:
    """Search the web for QUERY, extract each page, and summarize what was found.

    DuckDuckGo finds roughly 10 results; every page is then fetched through local
    Firecrawl, falling back to the API only where SPEC section 4 allows it. News
    words in the query (latest, breaking, today) switch to news search; --news
    and --web force it either way.

    Examples:

        briefing research "latest breaking news in kenya"

        briefing research "kenya economy" --results 20 --time week

        briefing research "climate adaptation" --no-api --json
    """
    _research(
        query,
        results=results,
        time=time,
        news=news,
        web=web,
        no_api=no_api,
        json_out=json_out,
        plain=plain,
        config=config,
        verbose=verbose,
        llm=llm,
        synth=synth,
    )


@app.command()
def ask(
    query: str = typer.Argument(..., metavar="QUERY", help="Question to answer."),
    pages: int = typer.Option(3, "--pages", help="Maximum number of pages to fetch."),
    time: str | None = typer.Option(None, "--time", help="Recency window: day, week, month, any."),
    news: bool = typer.Option(False, "--news", help="Force news search mode."),
    web: bool = typer.Option(False, "--web", help="Force web search mode."),
    no_api: bool = typer.Option(False, "--no-api", help="Never call the Firecrawl API."),
    deadline: float | None = typer.Option(
        None, "--deadline", help="Override the deadline from config (seconds)."
    ),
    no_knowledge: bool = typer.Option(
        False, "--no-knowledge", help="Disable knowledge source adapters."
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit the answer as JSON."),
    plain: bool | None = typer.Option(None, "--plain/--no-plain", help="Plain text, no color."),
    verbose: bool = typer.Option(False, "--verbose", help="Log each decision to stderr."),
    config: str | None = typer.Option(None, "--config", help="Path to a briefing.yaml to load."),
) -> None:
    """Answer a question using web search results with numbered sources.

    Ask searches the web, extracts pages, and generates an answer based on the
    fetched content. Unlike research mode which shows all results, ask mode
    produces a concise answer with citations.

    Examples:

        briefing ask "what is the current python version?"

        briefing ask "latest news in kenya" --pages 5 --time day

        briefing ask "who won the election?" --news --json
    """
    _ask(
        query,
        pages=pages,
        time=time,
        news=news,
        web=web,
        no_api=no_api,
        deadline=deadline,
        no_knowledge=no_knowledge,
        json_out=json_out,
        plain=plain,
        config=config,
        verbose=verbose,
    )


# --- whitelist (T3.4) ------------------------------------------------------

whitelist_app = typer.Typer(
    help="Manage the domains the cloud API may fetch.", no_args_is_help=True
)


def _store() -> Whitelist:
    """The whitelist the config names, for the subcommands below."""
    return _whitelist(_load(None))


def _whitelist_line(entry: WhitelistEntry) -> str:
    """One entry as a row of `whitelist list`, with its state spelled out."""
    state = "verified" if entry.verified else "unverified"
    reason = f" · {entry.reason}" if entry.reason else ""
    return f"{entry.domain}  [{state} · {entry.source} · {entry.api_hits} api hits]{reason}"


@whitelist_app.command(name="list")
def whitelist_list() -> None:
    """List whitelisted domains, and why each is there."""
    entries = _store().list()
    if not entries:
        typer.echo("No domains whitelisted.")
        return
    for entry in entries:
        typer.echo(_whitelist_line(entry))


@whitelist_app.command(name="add")
def whitelist_add(
    domain: str = typer.Argument(..., help="Domain to allow via the API."),
    reason: str = typer.Option("", "--reason", "-R", help="Why it is whitelisted."),
) -> None:
    """Whitelist a domain so the cloud API may fetch it."""
    store = _store()
    store.add(domain, reason, source="manual")
    typer.echo(f"Whitelisted {normalize_host(domain)}.")


@whitelist_app.command(name="remove")
def whitelist_remove(
    domain: str = typer.Argument(..., help="Domain to remove."),
) -> None:
    """Remove a domain from the whitelist."""
    store = _store()
    store.remove(domain)
    typer.echo(f"Removed {normalize_host(domain)}.")


@whitelist_app.command(name="prune")
def whitelist_prune() -> None:
    """Drop unverified auto entries — the API could not get past those."""
    before = len(_store().list())
    _store().prune()
    dropped = before - len(_store().list())
    typer.echo(f"Pruned {dropped} entr{'y' if dropped == 1 else 'ies'}.")


app.add_typer(whitelist_app, name="whitelist")


# --- status (T3.4) ---------------------------------------------------------


def _ddgs_reachable() -> bool:
    """One real `text()` query: True when ddgs answers at all.

    Local Firecrawl is the backup search, so it is disabled here — otherwise a
    working local instance would mask a dead ddgs and the row would lie.
    """
    try:
        return bool(asyncio.run(_probe_ddgs()))
    except Exception:  # noqa: BLE001 - any failure is simply "unreachable"
        return False


async def _probe_ddgs() -> bool:
    from ddgs import DDGS

    searcher = Searcher(ddgs_factory=DDGS, max_results=1, backup=None)
    return bool(await searcher.search("briefing"))


async def _probe_searxng(base_url: str, timeout_s: float = 8.0) -> bool:
    """One real SearXNG query: True when SearXNG answers at all."""
    try:
        import httpx

        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.get(
                f"{base_url}/search", params={"q": "test", "format": "json", "pageno": 1}
            )
            resp.raise_for_status()
            data = resp.json()
            return "results" in data
    except Exception:  # noqa: BLE001 - any failure is simply "unreachable"
        return False


@app.command()
def status() -> None:
    """Health check: local Firecrawl, API key, ddgs, SearXNG, and today's API usage."""
    loaded = _load(None)
    firecrawl_key = resolve_api_key(loaded, os.environ)
    gemini_key = resolve_gemini_key(loaded, os.environ)
    openai_key = resolve_openai_key(loaded, os.environ)
    used = usage_today(loaded.paths.state_dir / "api-calls.jsonl")
    local_ok = asyncio.run(_local_firecrawl(loaded).health())
    ddgs_ok = _ddgs_reachable()
    searxng_ok = asyncio.run(
        _probe_searxng(loaded.search.searxng_url, loaded.search.searxng_timeout_s)
    )

    def row(label: str, ok: bool, detail: str) -> str:
        mark = "✔" if ok else "✘"
        return f"{mark} {label:<15} {detail}"

    lines = [
        row(
            "local firecrawl",
            local_ok,
            loaded.firecrawl.local.base_url
            if local_ok
            else f"{loaded.firecrawl.local.base_url} is unreachable. Run: docker compose up -d",
        ),
        row(
            "firecrawl key",
            firecrawl_key is not None,
            f"{loaded.firecrawl.api.key_env} is {'set' if firecrawl_key else 'not set'}"
            + ("" if firecrawl_key else ". Set it to use the cloud API."),
        ),
        row(
            "openai key",
            openai_key is not None,
            f"{loaded.briefing.openai.api_key_env} is {'set' if openai_key else 'not set'}"
            + ("" if openai_key else ". Set it to use --llm/--synth."),
        ),
        row(
            "gemini key",
            gemini_key is not None,
            f"{loaded.briefing.gemini.api_key_env} is {'set' if gemini_key else 'not set'}"
            + ("" if gemini_key else ". Set it to use --llm/--synth."),
        ),
        row("ddgs", ddgs_ok, "reachable" if ddgs_ok else "unreachable"),
        row(
            "searxng",
            searxng_ok,
            f"{loaded.search.searxng_url} reachable"
            if searxng_ok
            else f"{loaded.search.searxng_url} unreachable",
        ),
        row(
            "api usage",
            used < loaded.firecrawl.api.daily_limit,
            f"{used} of {loaded.firecrawl.api.daily_limit} calls today",
        ),
        # T6.2: naming the log file is what makes a bug report answerable.
        row("log file", True, str(loaded.paths.log_file)),
    ]
    for line in lines:
        typer.echo(line)


# --- config (T3.4) ---------------------------------------------------------


@app.command(name="config")
def show_config(
    config_file: str = typer.Option(None, "--config", help="Path to a briefing.yaml to load."),
) -> None:
    """Show the effective config and where it lives."""
    loaded = _load(config_file)
    in_force = _config_file(config_file)
    lines = [
        "config file " + (str(in_force) if in_force is not None else "none (built-in defaults)"),
        (f"           copy config/briefing.yaml.example to {default_config_path()} to set one"),
        f"state dir   {loaded.paths.state_dir}",
        f"whitelist   {loaded.paths.whitelist}",
        f"log file    {loaded.paths.log_file}",
        f"api calls   {loaded.paths.state_dir / 'api-calls.jsonl'}",
        "",
        (
            f"search      {loaded.search.results} results · region {loaded.search.region}"
            f" · auto news detect {loaded.search.auto_news_detect}"
        ),
        (
            f"local       {loaded.firecrawl.local.base_url}"
            f" · timeout {loaded.firecrawl.local.timeout_s}s"
            f" · concurrency {loaded.firecrawl.local.concurrency}"
        ),
        (
            f"api         {loaded.firecrawl.api.base_url}"
            f" · key env {loaded.firecrawl.api.key_env}"
            f" · daily limit {loaded.firecrawl.api.daily_limit}"
        ),
        (
            f"whitelist   auto_add {loaded.whitelist.auto_add}"
            f" · prefer api {loaded.whitelist.prefer_api_for_whitelisted}"
        ),
        f"summary     {loaded.summary.mode} · {loaded.summary.sentences} sentences",
        f"gemini      {loaded.briefing.gemini.model} · key env {loaded.briefing.gemini.api_key_env}",
        f"openai      {loaded.briefing.openai.model} · key env {loaded.briefing.openai.api_key_env}",
        (
            f"dedup       {loaded.dedup.headline_ttl_days} day TTL"
            f" · {loaded.dedup.schedule_window_hours}h schedule window"
        ),
        f"topics      {', '.join(loaded.news_topics)}",
        f"blocklist   {', '.join(loaded.blocklist_topics)}",
    ]
    if loaded.preferred_sources.enabled:
        lines.append(f"preferred   {len(loaded.preferred_sources.sources)} sources")
    for line in lines:
        typer.echo(line)


def _research_json(answer: Answer) -> dict[str, t.Any]:
    """The answer as research JSON: the keys research consumers already rely on.

    `found`, `succeeded`, `elapsed_s`, `whitelisted` and `results[...]` are the
    old report's fields and keep their names and shapes, so a consumer written
    against `briefing research --json` keeps working. `answer`, `model` and
    `notices` are the engine's additions, absent-with-a-null where they do not
    apply rather than silently dropped.
    """
    # Filter out knowledge sources (Wiki, SO) from results since `found` doesn't count them
    web_sources = [s for s in answer.sources if s.method not in (Method.WIKI, Method.SO)]
    payload: dict[str, t.Any] = {
        "found": answer.found,
        "succeeded": sum(1 for s in answer.sources if s.ok),
        "elapsed_s": sum(answer.timings.values()) if answer.timings else 0.0,
        "whitelisted": [[domain, reason] for domain, reason in answer.whitelisted],
        "used_llm": answer.used_llm,
        "results": [
            {
                "rank": source.number,
                "title": source.title,
                "heading": source.heading,
                "summary": source.text,
                "snippet": source.snippet,
                "url": source.url,
                "domain": source.domain,
                "source": source.outlet or source.source,
                "age": source.age,
                "method": source.method_name.lower(),
                "ok": source.ok,
                "error_class": source.error_class.name,
                # SPEC section 4's reason, so a consumer sees what the terminal
                # sees rather than inferring it from `method` alone.
                "warning": source.warning,
                "license": source.license,
                "author": source.author,
            }
            for source in web_sources
        ],
        **answer.diagnostics(),
    }
    # Distinguish: when used_llm is True, answer.text is the model's answer.
    # When False, answer.text is the passages fallback and the consumer should
    # know the model was not invoked.
    if answer.used_llm:
        payload["answer"] = answer.text
        payload["passages"] = None
    else:
        payload["answer"] = None
        payload["passages"] = answer.text
    return payload


def _research(
    query: str,
    *,
    results: int | None = None,
    time: str | None = None,
    news: bool = False,
    web: bool = False,
    no_api: bool = False,
    json_out: bool = False,
    plain: bool | None = None,
    config: str | None = None,
    verbose: bool = False,
    llm: bool = False,
    synth: bool = False,
) -> None:
    """Wire the collaborators from config, run inquiry, render the answer.

    Every failure path exits with a plain-English message and a fix hint and no
    traceback (SPEC section 3); `_load` already turns a `ConfigError` into one.

    Note: `--synth` and `--llm` flags are kept for backward compatibility but
    the synthesis is now handled internally by the inquire engine (RESEARCH profile).
    """
    loaded = _begin(config, verbose, news=news, web=web)

    if results is not None and results < 1:
        _fail(f"--results must be at least 1, not {results}.", "Try a value like 10.")

    # Check LLM availability for --llm/--synth flags (kept for backward compat)
    has_llm = _has_llm(loaded)
    if (llm or synth) and not has_llm:
        typer.echo(
            "No LLM API key found (set OPENAI_API_KEY or GEMINI_API_KEY); using extractive summary.",
            err=True,
        )

    if json_out:
        # Nothing prints early in JSON mode: the whole payload comes at the end.
        try:
            answer = asyncio.run(
                _inquire_command(
                    profile=RESEARCH,
                    query=query,
                    loaded=loaded,
                    pages=None,
                    time=time,
                    no_api=no_api,
                    no_knowledge=False,
                    results=results,
                    news=news,
                    web=web,
                    json_out=json_out,
                )
            )
        except NoSearchResultsError as exc:
            _fail(exc.message, exc.hint)
        except KeyboardInterrupt:  # pragma: no cover - interactive only
            _fail("Interrupted.", "Run the same command again; partial results were not saved.")
        typer.echo(json.dumps(_research_json(answer), indent=2))
        return

    # A display is present: give it the live per-page lines and the
    # provisional answer, same as ask.
    with UI(plain=plain) as ui:
        ui.begin(query, RESEARCH, _mode_for(news, web))
        try:
            answer = asyncio.run(
                _inquire_command(
                    profile=RESEARCH,
                    query=query,
                    loaded=loaded,
                    pages=None,
                    time=time,
                    no_api=no_api,
                    no_knowledge=False,
                    results=results,
                    news=news,
                    web=web,
                    json_out=json_out,
                    on_progress=ui.on_progress,
                    on_source=ui.on_source,
                    on_partial=ui.on_partial if not ui.plain else None,
                )
            )
        except NoSearchResultsError as exc:
            ui.close()
            _fail(exc.message, exc.hint)
        except KeyboardInterrupt:  # pragma: no cover - interactive only
            ui.close()
            _fail("Interrupted.", "Run the same command again; partial results were not saved.")
        ui.show(answer)

    searcher = _LAST_BUILT.get("searcher")
    mode = searcher.mode_for(query) if searcher is not None else None
    LOG.info(
        "research %r via %s search: %d results, %d read ok, %.1fs",
        query,
        mode or "auto",
        answer.found,
        sum(1 for s in answer.sources if s.ok),
        sum(answer.timings.values()) if answer.timings else 0.0,
    )


@app.command()
def run(
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the command, speak nothing."),
    verbose: bool = typer.Option(False, "--verbose", help="Log each decision to stderr."),
    config: str = typer.Option(None, "--config", help="Path to a YAML config file."),
) -> None:
    """Run the morning briefing now: the scheduler's entry point (SPEC section 6).

    In order: the 24h gate, then the audio gate, then headlines per unblocked
    topic minus the ones already seen, then synthesis, then delivery. A refused
    run says why; a run with no headlines still speaks the greeting, because
    silence is the one outcome a morning briefing must not produce.
    """
    loaded = _load(config)
    _configure_logging(loaded, verbose)
    asyncio.run(_briefing(loaded, dry_run=dry_run))


async def _briefing(loaded: Config, *, dry_run: bool) -> None:
    """The briefing itself, with every collaborator taken from its seam.

    Async because search, the gates, synthesis and delivery all are. A test
    patches the seams instead of calling this directly, which is what keeps the
    whole graph — including `voice-tts` — off a real run.
    """
    if not _has_llm(loaded):
        typer.echo(
            "No LLM API key found (set OPENAI_API_KEY or GEMINI_API_KEY); using plain greeting.",
            err=True,
        )
    store = _DEDUP(loaded)
    gate = Gate(store, _AUDIO(loaded))

    now = datetime.now(UTC)
    schedule = store.schedule_id(now)
    refusal = await gate.refusal(now=now, schedule=schedule)
    if refusal is not None:
        typer.echo(f"Briefing not spoken: {refusal}.")
        return

    keep = TopicFilter(loaded.blocklist_topics).keep(loaded.news_topics)
    search = _SEARCH(loaded)
    fresh: list[str] = []
    queued: set[str] = set()
    for topic in keep:
        for headline in await search.headlines(topic):
            digest = headline_hash(headline)
            if headline.strip() and digest not in queued and not store.seen(headline):
                queued.add(digest)
                fresh.append(headline)

    summary = await FileSessionSummary(loaded.paths.session_summary).text()
    speaker = _SPEAKER(loaded, summary)
    try:
        delivery = await deliver(
            (await speaker.briefing(fresh)).text, runner=_RUNNER(), dry_run=dry_run
        )
    except DeliveryError as exc:
        _fail(exc.message, exc.hint)

    if not dry_run:
        # Nothing is remembered for a dry run, and a failed delivery has
        # already exited above, so what gets recorded here was really spoken.
        for headline in fresh:
            store.record(headline)
        store.mark_fired(schedule, now=now)
    typer.echo(f"{'Would speak (dry run)' if dry_run else 'Spoke'}: {delivery.text}")


def _mode_for(news: bool, web: bool) -> str | None:
    """`--news`/`--web` force the mode; neither leaves auto-detect in charge."""
    if news:
        return "news"
    if web:
        return "text"
    return None


def _config_file(config: str | None, env: t.Mapping[str, str] = os.environ) -> Path | None:
    """Which config file is in force, or `None` for built-in defaults (T8.3).

    `--config` wins and must exist; without it, `discover_config` looks at
    `$BRIEFING_CONFIG` and then the platformdirs default, and only ever returns a
    file that exists.
    """
    if config is not None:
        return Path(config).expanduser()
    return discover_config(env)


def _load(config: str | None, env: t.Mapping[str, str] = os.environ) -> Config:
    """Load the config, turning a ConfigError into a clean exit.

    Every command goes through here, so the SPEC §3 promise (plain-English error
    plus fix hint, never a traceback) holds for `config` and the subcommands too
    rather than only for `research`.
    """
    try:
        return load_config(_config_file(config, env), state_dir=_STATE_DIR())
    except ConfigError as exc:
        _fail(exc.message, exc.hint)


def _local_firecrawl(loaded: Config) -> LocalFirecrawl:
    return LocalFirecrawl(
        base_url=loaded.firecrawl.local.base_url,
        timeout_s=loaded.firecrawl.local.timeout_s,
    )


def _preferred_kwargs(loaded: Config) -> dict[str, t.Any]:
    """Extract preferred sources configuration from the loaded config.

    Returns a dict with `preferred` (list of PreferredSite), `preferred_extra`,
    and `preferred_max_searches` for the Searcher constructor.
    """
    cfg = loaded.preferred_sources
    if not cfg.enabled:
        return {}
    preferred = [PreferredSite.from_config(s) for s in cfg.sources]
    return {
        "preferred": preferred,
        "preferred_extra": cfg.extra_results,
        "preferred_max_searches": cfg.max_extra_searches,
    }


def _searcher(loaded: Config, mode: str | None) -> Searcher:
    # T8.2: the backup is `FirecrawlSearch`, not the scrape client — it POSTs to
    # `/v2/search`, honors `mode`, and never raises (a failed backup is the last
    # event in a search that already failed).
    backup = FirecrawlSearch(
        base_url=loaded.firecrawl.local.base_url,
        timeout_s=loaded.firecrawl.local.timeout_s,
    )

    # Build provider chain from config
    providers: list[SearchProvider] = []

    for provider_name in loaded.search.providers:
        if provider_name == "searxng":
            providers.append(
                SearxngProvider(
                    base_url=loaded.search.searxng_url,
                    timeout_s=loaded.search.searxng_timeout_s,
                    engines=loaded.search.searxng_engines or None,
                )
            )
        elif provider_name == "ddg":
            providers.append(
                DdgProvider(
                    region=loaded.search.region,
                    timelimit="w",
                    max_retries=1,
                    backoff_s=0.0,
                )
            )
        else:
            LOG.warning("Unknown search provider: %s", provider_name)

    if not providers:
        # Fallback to DDG if nothing configured
        providers.append(
            DdgProvider(
                region=loaded.search.region,
                timelimit="w",
                max_retries=1,
                backoff_s=0.0,
            )
        )

    provider_chain = SearchProviderChain(providers)

    return Searcher(
        region=loaded.search.region,
        max_results=loaded.search.results,
        backup=backup,
        mode=mode,
        provider_chain=provider_chain,
        **_preferred_kwargs(loaded),
    )


class Extractor:
    """Adapts `extract` to the pipeline's `extractor.extract(markdown, url=...)`.

    The pipeline's contract is an object with that method, and `extract` is a
    plain function taking `sentences` — this binds the configured sentence count.
    """

    def __init__(self, sentences: int = 2) -> None:
        self.sentences = sentences

    def extract(
        self,
        markdown: str,
        title: str | None = None,
        url: str = "",
        search_title: str = "",
        query: str | None = None,
    ) -> Extracted:
        return extract(
            markdown,
            title=title,
            sentences=self.sentences,
            url=url,
            search_title=search_title,
            query=query,
        )


def _whitelist(loaded: Config) -> Whitelist:
    # `config.whitelist.path` is relative to the state dir in the default config;
    # `Paths.whitelist` is that path already resolved (T0.4's `_build_paths`).
    return Whitelist(loaded.paths.whitelist)


def _router(loaded: Config, no_api: bool, whitelist: Whitelist) -> Router:
    """The fetch router: local client, API client, whitelist, per SPEC §4."""
    key = resolve_api_key(loaded, os.environ)
    # A missing key is not fatal here: the router only needs it when a URL is
    # whitelisted or local is down, and both of those degrade to snippet-only on
    # a missing key. Failing early would block an entirely local run.
    return Router(
        local=_local_firecrawl(loaded),
        api=ApiFirecrawl(
            base_url=loaded.firecrawl.api.base_url,
            api_key=key,
            daily_limit=loaded.firecrawl.api.daily_limit,
            timeout_s=loaded.firecrawl.api.timeout_s,
            log_path=loaded.paths.state_dir / "api-calls.jsonl",
        ),
        whitelist=whitelist,
        no_api=no_api,
        prefer_api_for_whitelisted=loaded.whitelist.prefer_api_for_whitelisted,
        backoff_s=loaded.timeouts.transient_backoff_s,
    )


def _timelimit(time: str) -> str | None:
    """Map a CLI word to ddgs' `timelimit`, or fail naming the four values."""
    mapping = {"day": "d", "week": "w", "month": "m", "any": None}
    if time not in mapping:
        _fail(f"Unknown --time value {time!r}.", "Use one of: day, week, month, any.")
    return mapping[time]


def _fail(message: str, hint: str) -> t.NoReturn:
    """A plain-English error with its fix hint, on stderr, and no traceback."""
    console = Console(stderr=True)
    console.print(f"[bold red]Error:[/bold red] {message}")
    if hint:
        console.print(f"[dim]Fix: {hint}[/dim]")
    raise typer.Exit(1)


if __name__ == "__main__":  # pragma: no cover
    app()
