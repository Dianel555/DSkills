"""Endpoint routing, third-party detection, hard errors, and config output."""

import os
from unittest.mock import patch

import client as client_module
import httpx
import pytest
from client import AceToolClient, ResponseLimitError


def _use_mock_transport(monkeypatch, handler):
    real_client = httpx.Client

    def create_client(**kwargs):
        return real_client(timeout=kwargs.get("timeout"), transport=httpx.MockTransport(handler))

    monkeypatch.setattr(client_module.httpx, "Client", create_client)


class TestEndpointResolution:
    """Resolution order: PROMPT_ENHANCER_ENDPOINT > ACE_ENHANCER_ENDPOINT > constructor > default."""

    def test_env_overrides_constructor(self):
        with patch.dict(
            os.environ,
            {
                "PROMPT_ENHANCER_ENDPOINT": "claude",
                "ACE_ENHANCER_ENDPOINT": "",
            },
            clear=False,
        ):
            c = AceToolClient(endpoint="openai")
            assert c.endpoint == "claude"

    def test_new_env_wins_over_legacy_and_constructor(self):
        with patch.dict(
            os.environ,
            {
                "PROMPT_ENHANCER_ENDPOINT": "claude",
                "ACE_ENHANCER_ENDPOINT": "openai",
            },
            clear=False,
        ):
            c = AceToolClient(endpoint="gemini")
            assert c.endpoint == "claude"

    def test_legacy_env_used_when_new_absent(self):
        with patch.dict(
            os.environ,
            {
                "PROMPT_ENHANCER_ENDPOINT": "",
                "ACE_ENHANCER_ENDPOINT": "gemini",
            },
            clear=False,
        ):
            c = AceToolClient()
            assert c.endpoint == "gemini"

    def test_constructor_arg_used_when_no_env(self):
        with patch.dict(
            os.environ,
            {
                "PROMPT_ENHANCER_ENDPOINT": "",
                "ACE_ENHANCER_ENDPOINT": "",
            },
            clear=False,
        ):
            c = AceToolClient(endpoint="openai")
            assert c.endpoint == "openai"

    def test_default_when_nothing_set(self):
        with patch.dict(
            os.environ,
            {
                "PROMPT_ENHANCER_ENDPOINT": "",
                "ACE_ENHANCER_ENDPOINT": "",
            },
            clear=False,
        ):
            c = AceToolClient()
            assert c.endpoint == "new"


class TestIsThirdParty:
    def _client(self, endpoint):
        with patch.dict(
            os.environ,
            {
                "PROMPT_ENHANCER_ENDPOINT": "",
                "ACE_ENHANCER_ENDPOINT": "",
            },
            clear=False,
        ):
            return AceToolClient(endpoint=endpoint)

    def test_codex_is_third_party(self):
        assert self._client("codex")._is_third_party() is True

    def test_claude_is_third_party(self):
        assert self._client("claude")._is_third_party() is True

    def test_new_is_not_third_party(self):
        assert self._client("new")._is_third_party() is False


class TestHardError:
    """Unconfigured third-party endpoints raise immediately, no silent fallback."""

    def _assert_raises(self, endpoint):
        with patch.dict(
            os.environ,
            {
                "PROMPT_ENHANCER_ENDPOINT": "",
                "ACE_ENHANCER_ENDPOINT": "",
                "PROMPT_ENHANCER_BASE_URL": "",
                "PROMPT_ENHANCER_TOKEN": "",
            },
            clear=False,
        ):
            c = AceToolClient(endpoint=endpoint)
            with pytest.raises(ValueError, match="PROMPT_ENHANCER_BASE_URL"):
                c.enhance_prompt("test", "")

    def test_unconfigured_claude_raises(self):
        self._assert_raises("claude")

    def test_unconfigured_codex_raises(self):
        self._assert_raises("codex")


class TestGetConfigExtended:
    def test_get_config_has_extended_fields(self):
        with patch.dict(
            os.environ,
            {
                "ACE_API_URL": "http://test",
                "ACE_API_TOKEN": "tok",
                "PROMPT_ENHANCER_ENDPOINT": "claude",
                "ACE_ENHANCER_ENDPOINT": "",
                "PROMPT_ENHANCER_INCLUDE_SEARCH_CONTEXT": "1",
                "PROMPT_ENHANCER_BASE_URL": "http://third",
                "PROMPT_ENHANCER_TOKEN": "tp",
            },
            clear=False,
        ):
            config = AceToolClient().get_config()
            assert "endpoint_effective" in config
            assert "endpoint_env_ready" in config
            assert "search_context_injection" in config


class TestResponseLimits:
    def test_declared_oversized_json_is_rejected_before_read(self, monkeypatch):
        class UnreadableStream(httpx.SyncByteStream):
            def __iter__(self):
                raise AssertionError("oversized declared body must not be consumed")
                yield b""

        def handler(request):
            return httpx.Response(
                200,
                request=request,
                headers={"Content-Length": str(client_module.MAX_API_RESPONSE_BYTES + 1)},
                stream=UnreadableStream(),
            )

        _use_mock_transport(monkeypatch, handler)
        client = AceToolClient(base_url="https://example.invalid", token="dummy")
        with pytest.raises(ResponseLimitError, match="byte limit"):
            client._post_json(
                "https://example.invalid/prompt", {}, headers=client._get_headers()
            )

    def test_chunked_oversized_json_is_counted_without_length(self):
        class ChunkedResponse:
            headers = {}

            @staticmethod
            def iter_bytes():
                yield b"1234"
                yield b"56789"

        with pytest.raises(ResponseLimitError, match="byte limit"):
            client_module._read_bounded_response(ChunkedResponse(), 8, 1.0)

    def test_chunked_json_preserves_normal_response(self, monkeypatch):
        class ChunkedStream(httpx.SyncByteStream):
            def __iter__(self):
                yield b'{"text":'
                yield b' "enhanced"}'

        def handler(request):
            return httpx.Response(200, request=request, stream=ChunkedStream())

        _use_mock_transport(monkeypatch, handler)
        client = AceToolClient(base_url="https://example.invalid", token="dummy")
        result = client._post_json(
            "https://example.invalid/prompt", {}, headers=client._get_headers()
        )
        assert result == {"text": "enhanced"}

    def test_bounded_legacy_sse_preserves_enhanced_text(self, monkeypatch):
        class ChunkedStream(httpx.SyncByteStream):
            def __iter__(self):
                yield b'data: {"text":"enhanced '
                yield b'prompt"}\n\ndata: [DONE]\n'

        def handler(request):
            return httpx.Response(200, request=request, stream=ChunkedStream())

        _use_mock_transport(monkeypatch, handler)
        client = AceToolClient(base_url="https://example.invalid", token="dummy")
        response = client._post_bounded(
            "https://example.invalid/chat-stream", {}, headers=client._get_headers()
        )
        assert client._parse_streaming_response(response.text) == "enhanced prompt"

    def test_total_deadline_stops_trickle_response(self):
        class TrickleResponse:
            headers = {}

            @staticmethod
            def iter_bytes():
                yield b"{}"

        with (
            patch.object(client_module.time, "monotonic", side_effect=[0.0, 2.0]),
            pytest.raises(ResponseLimitError, match="deadline"),
        ):
            client_module._read_bounded_response(TrickleResponse(), 1024, 1.0)
