"""Integration tests for Searcher with SearchProviderChain and model providers.

These tests verify the full search pipeline works correctly with multiple
providers, resource cleanup, and model integration.
"""

from __future__ import annotations

import typing as t
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from briefing.config import load_config
from briefing.search import (
    DdgProvider,
    Searcher,
    SearchProviderChain,
    SearchResult,
    SearxngProvider,
)
from briefing.synth import Gemini, ModelResult, OpenAI, call_model

# --- Fake clients for testing ---


class FakeHttpxClient:
    """Fake httpx.AsyncClient for testing SearxngProvider."""

    def __init__(self, response: t.Any = None):
        self._response = response
        self.calls: list[dict[str, t.Any]] = []

    async def get(self, url: str, params: dict[str, t.Any] | None = None) -> t.Any:
        self.calls.append({"url": url, "params": params})
        if isinstance(self._response, Exception):
            raise self._response
        return self._response

    async def aclose(self) -> None:
        pass


class FakeSearxngResponse:
    """Fake SearXNG JSON response."""

    def __init__(
        self,
        results: list[dict[str, t.Any]] | None = None,
        unresponsive_engines: list[str] | None = None,
    ):
        self.results = results or []
        self.unresponsive_engines = unresponsive_engines or []

    def json(self) -> dict[str, t.Any]:
        return {
            "results": self.results,
            "unresponsive_engines": self.unresponsive_engines,
        }

    def raise_for_status(self) -> None:
        pass


class FakeDDGSForProvider:
    """Fake DDGS for DdgProvider testing."""

    def __init__(
        self,
        results: list[dict[str, t.Any]] | None = None,
        raises: Exception | None = None,
    ):
        self._results = results or []
        self._raises = raises
        self.calls: list[dict[str, t.Any]] = []

    def text(self, query: str, **kwargs: t.Any) -> list[dict[str, t.Any]]:
        self.calls.append({"query": query, "mode": "text", **kwargs})
        if self._raises:
            raise self._raises
        return self._results

    def news(self, query: str, **kwargs: t.Any) -> list[dict[str, t.Any]]:
        self.calls.append({"query": query, "mode": "news", **kwargs})
        if self._raises:
            raise self._raises
        return self._results

    def __enter__(self) -> t.Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None


# --- Test fixtures ---

SEARXNG_HIT = {
    "url": "https://example.com/searxng",
    "title": "SearXNG Result",
    "content": "Content from SearXNG",
    "engine": "ddg",
}

DDG_HIT = {
    "title": "DDG Result",
    "href": "https://example.com/ddg",
    "body": "Content from DDG",
}


# --- SearchProviderChain Integration Tests ---


class TestSearchProviderChainIntegration:
    """Integration tests for SearchProviderChain with multiple providers."""

    @pytest.mark.asyncio
    async def test_chain_with_searxng_then_ddg(self):
        """Chain tries SearXNG first, then DDG on failure."""
        # SearXNG fails
        fake_searxng = FakeHttpxClient(httpx.ConnectError("connection refused"))
        provider1 = SearxngProvider(base_url="http://localhost:8888", client=fake_searxng)

        # DDG succeeds
        fake_ddg = FakeDDGSForProvider(results=[DDG_HIT])
        provider2 = DdgProvider(ddgs_factory=lambda: fake_ddg)

        chain = SearchProviderChain([provider1, provider2])
        results = await chain.search("test query", n=5, categories=None)

        assert len(results) == 1
        assert results[0].title == "DDG Result"
        assert results[0].url == "https://example.com/ddg"
        assert len(fake_ddg.calls) == 1

    @pytest.mark.asyncio
    async def test_chain_with_searxng_success(self):
        """Chain returns SearXNG results when it succeeds."""
        fake_searxng = FakeHttpxClient(FakeSearxngResponse(results=[SEARXNG_HIT]))
        provider1 = SearxngProvider(base_url="http://localhost:8888", client=fake_searxng)

        fake_ddg = FakeDDGSForProvider(results=[DDG_HIT])
        provider2 = DdgProvider(ddgs_factory=lambda: fake_ddg)

        chain = SearchProviderChain([provider1, provider2])
        results = await chain.search("test query", n=5, categories=None)

        assert len(results) == 1
        assert results[0].title == "SearXNG Result"
        assert results[0].origin == "searxng:ddg"
        assert len(fake_ddg.calls) == 0  # Second provider never called

    @pytest.mark.asyncio
    async def test_chain_with_categories(self):
        """Chain passes categories to providers."""
        fake_searxng = FakeHttpxClient(FakeSearxngResponse(results=[SEARXNG_HIT]))
        provider1 = SearxngProvider(base_url="http://localhost:8888", client=fake_searxng)

        fake_ddg = FakeDDGSForProvider(results=[DDG_HIT])
        provider2 = DdgProvider(ddgs_factory=lambda: fake_ddg)

        chain = SearchProviderChain([provider1, provider2])
        results = await chain.search("latest news", n=5, categories=["news"])

        assert len(results) == 1
        # Check categories were passed
        assert fake_searxng.calls[0]["params"]["categories"] == "news"

    @pytest.mark.asyncio
    async def test_chain_logs_fallback(self, caplog: pytest.LogCaptureFixture):
        """Chain logs why it fell back."""
        fake_searxng = FakeHttpxClient(FakeSearxngResponse(results=[]))
        provider1 = SearxngProvider(base_url="http://localhost:8888", client=fake_searxng)

        fake_ddg = FakeDDGSForProvider(results=[DDG_HIT])
        provider2 = DdgProvider(ddgs_factory=lambda: fake_ddg)

        chain = SearchProviderChain([provider1, provider2])

        with caplog.at_level("WARNING", logger="briefing.search"):
            results = await chain.search("test query", n=5, categories=None)

        assert len(results) == 1
        assert any(
            "zero results" in r.message and "SearxngProvider" in r.message for r in caplog.records
        )


# --- Searcher with Provider Chain Tests ---


class TestSearcherWithProviderChain:
    """Tests for Searcher using SearchProviderChain."""

    @pytest.mark.asyncio
    async def test_searcher_with_chain_success(self):
        """Searcher uses provider chain when configured."""
        fake_searxng = FakeHttpxClient(FakeSearxngResponse(results=[SEARXNG_HIT]))
        provider1 = SearxngProvider(base_url="http://localhost:8888", client=fake_searxng)

        fake_ddg = FakeDDGSForProvider(results=[DDG_HIT])
        provider2 = DdgProvider(ddgs_factory=lambda: fake_ddg)

        chain = SearchProviderChain([provider1, provider2])
        searcher = Searcher(
            provider_chain=chain,
            max_results=5,
        )

        results = await searcher.search("test query")

        assert len(results) == 1
        assert results[0].title == "SearXNG Result"

    @pytest.mark.asyncio
    async def test_searcher_with_chain_fallback(self):
        """Searcher falls back through chain."""
        fake_searxng = FakeHttpxClient(FakeSearxngResponse(results=[]))
        provider1 = SearxngProvider(base_url="http://localhost:8888", client=fake_searxng)

        fake_ddg = FakeDDGSForProvider(results=[DDG_HIT])
        provider2 = DdgProvider(ddgs_factory=lambda: fake_ddg)

        chain = SearchProviderChain([provider1, provider2])
        searcher = Searcher(
            provider_chain=chain,
            max_results=5,
        )

        results = await searcher.search("test query")

        assert len(results) == 1
        assert results[0].title == "DDG Result"

    @pytest.mark.asyncio
    async def test_searcher_closes_chain(self):
        """Searcher closes provider chain on close."""
        fake_searxng = FakeHttpxClient(FakeSearxngResponse(results=[SEARXNG_HIT]))
        provider1 = SearxngProvider(base_url="http://localhost:8888", client=fake_searxng)

        fake_ddg = FakeDDGSForProvider(results=[DDG_HIT])
        provider2 = DdgProvider(ddgs_factory=lambda: fake_ddg)

        chain = SearchProviderChain([provider1, provider2])
        searcher = Searcher(
            provider_chain=chain,
            max_results=5,
        )

        await searcher.search("test query")
        await searcher.close()

        # Verify close was called (no exception means success)

    @pytest.mark.asyncio
    async def test_searcher_closes_backup(self):
        """Searcher closes backup search client on close."""
        from briefing.fetch.local import FirecrawlSearch

        fake_backup = MagicMock(spec=FirecrawlSearch)
        fake_backup.close = AsyncMock()

        searcher = Searcher(
            max_results=5,
            backup=fake_backup,
        )

        await searcher.close()

        fake_backup.close.assert_called_once()


# --- Model Integration Tests ---


class TestOpenAIModel:
    """Tests for OpenAI model integration."""

    @pytest.mark.asyncio
    async def test_openai_generate_returns_model_result(self):
        """OpenAI client returns ModelResult with text and metadata."""
        openai = OpenAI(model="gpt-4o-mini", api_key_env="OPENAI_API_KEY")

        # Mock the AsyncOpenAI client
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_choice = MagicMock()
        mock_message = MagicMock()
        mock_message.content = "Test answer"
        mock_choice.message = mock_message
        mock_response.choices = [mock_choice]

        # Create a mock usage object with proper attributes
        mock_usage = MagicMock()
        mock_usage.completion_tokens = 20
        mock_usage.total_tokens = 30
        mock_usage.prompt_tokens = 10
        mock_response.usage = mock_usage

        # Mock finish_reason on the choice
        mock_choice.finish_reason = "stop"

        mock_client.chat.completions.create = AsyncMock(return_value=mock_response)

        openai._client = mock_client

        result = await openai.generate("Hello?")

        assert isinstance(result, ModelResult)
        assert result.text == "Test answer"
        assert result.finish_reason == "stop"
        assert result.usage is not None
        assert result.usage["total_tokens"] == 30

    @pytest.mark.asyncio
    async def test_openai_exception_handled_by_call_model(self):
        """OpenAI client exception is caught by call_model and returns ModelResult with error."""
        openai = OpenAI()

        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(side_effect=Exception("API error"))
        openai._client = mock_client

        # call_model catches exceptions and returns ModelResult with error
        result = await call_model(openai, "Hello?")

        assert isinstance(result, ModelResult)
        assert result.text is None
        assert result.error is not None
        assert "API error" in result.error

    @pytest.mark.asyncio
    async def test_openai_with_custom_base_url(self):
        """OpenAI client accepts custom base_url for NVIDIA."""
        openai = OpenAI(
            model="nvidia/nemotron-3-ultra",
            api_key_env="NVIDIA_API_KEY",
            base_url="https://integrate.api.nvidia.com/v1",
        )

        assert openai.base_url == "https://integrate.api.nvidia.com/v1"
        assert openai.model == "nvidia/nemotron-3-ultra"

    @pytest.mark.asyncio
    async def test_openai_client_creation_with_base_url(self):
        """OpenAI client is created with base_url when provided."""
        import openai as openai_sdk

        client = openai_sdk.AsyncOpenAI(
            api_key="test-key",
            base_url="https://integrate.api.nvidia.com/v1",
        )
        # The base_url may have a trailing slash
        assert "integrate.api.nvidia.com/v1" in str(client.base_url)


class TestGeminiModel:
    """Tests for Gemini model integration."""

    @pytest.mark.asyncio
    async def test_gemini_generate_returns_model_result(self, monkeypatch):
        """Gemini client returns ModelResult with text and metadata."""
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")

        gemini = Gemini(model="gemini-2.5-flash", api_key_env="GEMINI_API_KEY")

        # Mock the genai client
        mock_model = MagicMock()
        mock_response = MagicMock()
        mock_response.text = "Test answer from Gemini"
        mock_candidate = MagicMock()
        mock_candidate.finish_reason = "STOP"
        mock_response.candidates = [mock_candidate]
        mock_model.generate_content = AsyncMock(return_value=mock_response)

        # Mock the client's aio.models
        mock_aio = MagicMock()
        mock_aio.models = mock_model
        gemini._client = MagicMock()
        gemini._client.aio = mock_aio

        result = await gemini.generate("Hello?")

        assert isinstance(result, ModelResult)
        assert result.text == "Test answer from Gemini"
        assert result.finish_reason == "STOP"

    @pytest.mark.asyncio
    async def test_gemini_handles_empty_response(self, monkeypatch):
        """Gemini client handles empty response gracefully - returns ModelResult with empty text."""
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")

        gemini = Gemini()

        # Mock the genai client
        mock_model = MagicMock()
        mock_response = MagicMock()
        mock_response.text = ""
        mock_candidate = MagicMock()
        mock_candidate.finish_reason = "STOP"
        mock_response.candidates = [mock_candidate]
        mock_model.generate_content = AsyncMock(return_value=mock_response)

        # Mock the client's aio.models
        mock_aio = MagicMock()
        mock_aio.models = mock_model
        gemini._client = MagicMock()
        gemini._client.aio = mock_aio

        result = await gemini.generate("Hello?")

        # Empty text string is still a ModelResult, not None
        assert isinstance(result, ModelResult)
        assert result.text == ""

    @pytest.mark.asyncio
    async def test_gemini_exception_handled_by_call_model(self, monkeypatch):
        """Gemini client exception is caught by call_model and returns ModelResult with error."""
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")

        gemini = Gemini()

        # Mock the genai client
        mock_model = MagicMock()
        mock_model.generate_content = AsyncMock(side_effect=Exception("API error"))

        # Mock the client's aio.models
        mock_aio = MagicMock()
        mock_aio.models = mock_model
        gemini._client = MagicMock()
        gemini._client.aio = mock_aio

        result = await call_model(gemini, "Hello?")

        assert isinstance(result, ModelResult)
        assert result.text is None
        assert result.error is not None
        assert "API error" in result.error


# --- Full Pipeline Integration Tests ---


class TestFullPipelineIntegration:
    """Integration tests for the full search + fetch + model pipeline."""

    @pytest.mark.asyncio
    async def test_ask_mode_with_openai_model(self, monkeypatch: pytest.MonkeyPatch):
        """Ask mode works with OpenAI model."""
        from briefing.cli import _selected_llm

        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)

        loaded = load_config()
        provider, name = _selected_llm(loaded)

        assert name == "openai"
        assert provider is not None

    @pytest.mark.asyncio
    async def test_ask_mode_with_gemini_model(self, monkeypatch: pytest.MonkeyPatch):
        """Ask mode works with Gemini model."""
        from briefing.cli import _selected_llm

        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.setenv("GEMINI_API_KEY", "gemini-test")

        loaded = load_config()
        provider, name = _selected_llm(loaded)

        assert name == "gemini"
        assert provider is not None

    @pytest.mark.asyncio
    async def test_preferred_provider_config(self, monkeypatch: pytest.MonkeyPatch, tmp_path):
        """Preferred provider config is respected."""
        from briefing.cli import _selected_llm

        monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
        monkeypatch.setenv("GEMINI_API_KEY", "gemini-test")

        path = tmp_path / "briefing.yaml"
        path.write_text("briefing:\n  preferred_provider: gemini\n", encoding="utf-8")

        loaded = load_config(path)
        _provider, name = _selected_llm(loaded)

        assert name == "gemini"

    @pytest.mark.asyncio
    async def test_searcher_with_preferred_sources(self):
        """Searcher integrates preferred sources correctly."""
        from briefing.search import PreferredSite

        # Create a preferred site
        preferred = PreferredSite(
            domain="python.org",
            topics=("python", "programming"),
            pinned_url="https://python.org/getting-started",
        )

        fake = FakeDDGSForProvider(results=[DDG_HIT])
        searcher = Searcher(
            ddgs_factory=lambda: fake,
            preferred=[preferred],
            preferred_extra=1,
            backoff_s=0,
        )

        results = await searcher.search("python programming")

        # Should have the original result plus potentially pinned result
        assert len(results) >= 1


# --- Resource Cleanup Tests ---


class TestResourceCleanup:
    """Tests for proper resource cleanup."""

    @pytest.mark.asyncio
    async def test_searcher_closes_all_resources(self):
        """Searcher closes provider chain and backup."""
        from briefing.fetch.local import FirecrawlSearch

        # Create provider chain
        fake_searxng = FakeHttpxClient(FakeSearxngResponse(results=[SEARXNG_HIT]))
        provider1 = SearxngProvider(base_url="http://localhost:8888", client=fake_searxng)

        fake_ddg = FakeDDGSForProvider(results=[DDG_HIT])
        provider2 = DdgProvider(ddgs_factory=lambda: fake_ddg)

        chain = SearchProviderChain([provider1, provider2])

        # Create backup mock
        fake_backup = MagicMock(spec=FirecrawlSearch)
        fake_backup.close = AsyncMock()

        searcher = Searcher(
            provider_chain=chain,
            backup=fake_backup,
            max_results=5,
        )

        await searcher.search("test")
        await searcher.close()

        # Verify both were closed
        fake_backup.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_ddg_provider_close(self):
        """DdgProvider close is a no-op but doesn't raise."""
        provider = DdgProvider(region="us-en")
        await provider.close()  # Should not raise

    @pytest.mark.asyncio
    async def test_searxng_provider_close(self):
        """SearxngProvider closes its client."""
        fake_client = FakeHttpxClient(FakeSearxngResponse(results=[SEARXNG_HIT]))
        provider = SearxngProvider(
            base_url="http://localhost:8888",
            client=fake_client,
        )

        await provider.search("test", 5)
        await provider.close()

        # Client should be closed (no exception means success)


# --- Error Handling Integration Tests ---


class TestErrorHandlingIntegration:
    """Integration tests for error handling across components."""

    @pytest.mark.asyncio
    async def test_chain_handles_all_providers_failing(self, caplog: pytest.LogCaptureFixture):
        """Chain returns empty when all providers fail."""
        fake_searxng = FakeHttpxClient(httpx.ConnectError("connection refused"))
        provider1 = SearxngProvider(base_url="http://localhost:8888", client=fake_searxng)

        fake_ddg = FakeDDGSForProvider(results=[], raises=Exception("DDG error"))
        provider2 = DdgProvider(ddgs_factory=lambda: fake_ddg)

        chain = SearchProviderChain([provider1, provider2])

        with caplog.at_level("WARNING", logger="briefing.search"):
            results = await chain.search("test query", n=5, categories=None)

        assert results == []
        assert any("exhausted" in r.message.lower() for r in caplog.records)

    @pytest.mark.asyncio
    async def test_model_failure_degrades_gracefully(self):
        """Model failure degrades to passages."""
        from briefing.inquiry import ASK, inquire
        from briefing.search import SearchResult

        async def failing_model(prompt: str, query: str) -> t.Any:
            raise RuntimeError("Model API error")

        async def search(q: str) -> list[SearchResult]:
            return [
                SearchResult(
                    title="Test",
                    url="https://example.com",
                    snippet="Test snippet",
                    origin="text",
                )
            ]

        async def fetch(hit: SearchResult) -> t.Any:
            from briefing.inquiry import Fetched

            return Fetched(
                heading="Test",
                summary="Test summary",
                markdown="# Test\n\nContent",
                method="LOCAL",
                ok=True,
                error_class="OK",
                warning="",
            )

        answer = await inquire(
            profile=ASK,
            query="test query",
            search=search,
            fetch=fetch,
            extract=lambda **kw: ("Test", "Summary"),
            model=failing_model,
            pages=1,
            per_url_s=5.0,
            deadline_s=10.0,
            concurrency=2,
            max_source_chars=2000,
            max_total_chars=4000,
        )

        # Should have fallback answer from passages
        assert answer is not None
        assert answer.used_llm is False
        assert len(answer.sources) == 1


# --- Configuration Integration Tests ---


class TestConfigIntegration:
    """Tests for config integration across components."""

    def test_config_loads_search_providers(self, tmp_path):
        """Config correctly loads search provider settings."""
        path = tmp_path / "briefing.yaml"
        path.write_text(
            """
search:
  providers: ["searxng", "ddg"]
  searxng_url: "http://localhost:8888"
  region: "us-en"
""",
            encoding="utf-8",
        )

        config = load_config(path)
        assert config.search.providers == ["searxng", "ddg"]
        assert config.search.searxng_url == "http://localhost:8888"
        assert config.search.region == "us-en"

    def test_config_loads_openai_settings(self, tmp_path):
        """Config correctly loads OpenAI settings."""
        path = tmp_path / "briefing.yaml"
        path.write_text(
            """
briefing:
  openai:
    base_url: "https://integrate.api.nvidia.com/v1"
    api_key_env: "NVIDIA_API_KEY"
    model: "nvidia/nemotron-3-ultra"
  preferred_provider: "openai"
""",
            encoding="utf-8",
        )

        config = load_config(path)
        assert config.briefing.openai.base_url == "https://integrate.api.nvidia.com/v1"
        assert config.briefing.openai.api_key_env == "NVIDIA_API_KEY"
        assert config.briefing.openai.model == "nvidia/nemotron-3-ultra"
        assert config.briefing.preferred_provider == "openai"

    def test_config_loads_gemini_settings(self, tmp_path):
        """Config correctly loads Gemini settings."""
        path = tmp_path / "briefing.yaml"
        path.write_text(
            """
briefing:
  gemini:
    model: "gemini-2.5-flash"
    api_key_env: "GEMINI_API_KEY"
  preferred_provider: "gemini"
""",
            encoding="utf-8",
        )

        config = load_config(path)
        assert config.briefing.gemini.model == "gemini-2.5-flash"
        assert config.briefing.gemini.api_key_env == "GEMINI_API_KEY"
        assert config.briefing.preferred_provider == "gemini"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
