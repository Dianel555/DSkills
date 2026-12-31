import asyncio
import json
import sys
from datetime import UTC, datetime
from io import StringIO

from .config import config
from .http import get_http_client, retry_attempts
from .prompts import FETCH_PROMPT, SEARCH_PROMPT


# Search and fetch responses are text-sized; keep both streaming and fallback
# paths within the same documented aggregate byte and elapsed-time budgets.
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_RESPONSE_SECONDS = 120.0


class ResponseLimitError(ValueError):
    """A remote response exceeded its byte or total-time budget."""


def _reject_oversized_content_length(response, max_bytes: int) -> None:
    value = response.headers.get("Content-Length")
    if value is None:
        return
    try:
        declared_size = int(value)
    except (TypeError, ValueError):
        return
    if declared_size > max_bytes:
        raise ResponseLimitError(f"response exceeds {max_bytes}-byte limit")


async def _read_bounded_body(response, max_bytes: int) -> bytes:
    _reject_oversized_content_length(response, max_bytes)
    body = bytearray()
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise ResponseLimitError(f"response exceeds {max_bytes}-byte limit")
        body.extend(chunk)
    return bytes(body)


async def _iter_bounded_lines(response, max_bytes: int):
    """Yield UTF-8 response lines only after counting their source bytes."""
    _reject_oversized_content_length(response, max_bytes)
    total = 0
    pending = bytearray()
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise ResponseLimitError(f"response exceeds {max_bytes}-byte limit")
        pending.extend(chunk)
        line_start = 0
        while True:
            newline = pending.find(b"\n", line_start)
            if newline < 0:
                break
            raw_line = bytes(pending[line_start:newline])
            line_start = newline + 1
            yield raw_line.rstrip(b"\r").decode("utf-8", errors="replace")
        if line_start:
            del pending[:line_start]
    if pending:
        yield bytes(pending).decode("utf-8", errors="replace")


async def _within_response_deadline(awaitable, deadline_seconds: float):
    try:
        return await asyncio.wait_for(awaitable, timeout=deadline_seconds)
    except asyncio.TimeoutError as e:
        raise ResponseLimitError(f"response exceeded {deadline_seconds:g}-second deadline") from e


def _get_local_time_info() -> str:
    try:
        local_tz = datetime.now().astimezone().tzinfo
        local_now = datetime.now(local_tz)
    except Exception:
        local_now = datetime.now(UTC)

    weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    return (
        f"[Current Time Context]\n"
        f"- Date: {local_now.strftime('%Y-%m-%d')} ({weekdays[local_now.weekday()]})\n"
        f"- Time: {local_now.strftime('%H:%M:%S')}\n"
    )


def _needs_time_context(query: str) -> bool:
    keywords = [
        "current",
        "now",
        "today",
        "tomorrow",
        "yesterday",
        "this week",
        "last week",
        "next week",
        "latest",
        "recent",
        "recently",
        "up-to-date",
        "当前",
        "现在",
        "今天",
        "最新",
        "最近",
    ]
    query_lower = query.lower()
    return any(kw in query_lower or kw in query for kw in keywords)


class GrokSearchProvider:
    def __init__(self, api_url: str, api_key: str, model: str):
        self.api_url = api_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

    async def search(self, query: str, platform: str = "", min_results: int = 3, max_results: int = 10) -> str:
        platform_prompt = f"\n\nFocus on platforms: {platform}" if platform else ""
        return_prompt = f"\n\nReturn {min_results}-{max_results} results as JSON array."
        time_context = _get_local_time_info() + "\n" if _needs_time_context(query) else ""

        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SEARCH_PROMPT},
                {"role": "user", "content": time_context + query + platform_prompt + return_prompt},
            ],
        }

        # Enable web search for supported endpoints
        if "openrouter" not in config.grok_api_url:
            # xAI native and compatible endpoints: explicit tools array
            payload["tools"] = [{"type": "web_search"}]

        return await self._execute(payload)

    async def fetch(self, url: str) -> str:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": FETCH_PROMPT},
                {"role": "user", "content": f"{url}\n\nFetch and return structured Markdown."},
            ],
        }
        return await self._execute(payload)

    async def _execute(self, payload: dict) -> str:
        try:
            content = await self._execute_stream(payload)
            if not content:
                raise ValueError("Streaming response returned empty content")
            return content
        except ResponseLimitError:
            raise
        except Exception as e:
            if config.debug_enabled:
                print(f"[DEBUG] Streaming failed: {e}, falling back to non-streaming", file=sys.stderr)
            return await self._execute_non_stream(payload)

    async def _execute_non_stream(self, payload: dict) -> str:
        payload_copy = {**payload, "stream": False}
        client = await get_http_client()

        async def send() -> bytes:
            async with client.stream(
                "POST",
                f"{self.api_url}/chat/completions",
                headers=self._headers,
                json=payload_copy,
            ) as response:
                response.raise_for_status()
                return await _read_bounded_body(response, MAX_RESPONSE_BYTES)

        async for attempt in retry_attempts(config):
            with attempt:
                body = await _within_response_deadline(send(), MAX_RESPONSE_SECONDS)
                data = json.loads(body)
                choices = data.get("choices", [])
                if choices:
                    return choices[0].get("message", {}).get("content", "")
                return ""

    async def _execute_stream(self, payload: dict) -> str:
        payload_copy = {**payload, "stream": True}
        client = await get_http_client()

        async def send() -> str:
            async with client.stream(
                "POST",
                f"{self.api_url}/chat/completions",
                headers=self._headers,
                json=payload_copy,
            ) as response:
                response.raise_for_status()
                return await self._parse_streaming_response(response)

        async for attempt in retry_attempts(config):
            with attempt:
                return await _within_response_deadline(send(), MAX_RESPONSE_SECONDS)

    async def _parse_streaming_response(self, response) -> str:
        async def consume() -> str:
            content_buffer = StringIO()
            full_body_buffer = StringIO()

            async for line in _iter_bounded_lines(response, MAX_RESPONSE_BYTES):
                line = line.strip()
                if not line:
                    continue
                full_body_buffer.write(line)

                if line.startswith("data:"):
                    if line in ("data: [DONE]", "data:[DONE]"):
                        continue
                    try:
                        json_str = line[5:].lstrip()
                        data = json.loads(json_str)
                        choices = data.get("choices", [])
                        if choices:
                            delta = choices[0].get("delta", {})
                            if "content" in delta:
                                content_buffer.write(delta["content"])
                    except (json.JSONDecodeError, IndexError):
                        continue

            content = content_buffer.getvalue()
            if not content and full_body_buffer.tell():
                try:
                    full_text = full_body_buffer.getvalue()
                    data = json.loads(full_text)
                    if "choices" in data and data["choices"]:
                        message = data["choices"][0].get("message", {})
                        content = message.get("content", "")
                except json.JSONDecodeError:
                    pass

            return content

        return await _within_response_deadline(consume(), MAX_RESPONSE_SECONDS)
