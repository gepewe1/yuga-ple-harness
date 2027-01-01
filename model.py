"""Model transports for the PLE harness.

Two transports, selected by the PLE_TRANSPORT environment variable:

- ``openai`` (default): OpenAI Chat Completions against ``MODEL_BASE_URL``
  with ``MODEL_API_KEY`` / ``MODEL_NAME``. This is the transport used in the
  evaluation container, where the evaluator injects those variables for the
  declared ``google-cloud/<id>`` model, and locally behind any compatible
  proxy. No key is ever stored in the entry.

- ``gemini-native`` (host-side development only, never in the submitted
  container): native Gemini ``generateContent`` calls to
  generativelanguage.googleapis.com, authenticated through the Muse
  custom.gemini connector's surrogate credential exchange. The real API key
  never appears in this process's environment, argv, files, or logs. This is
  the $0 free-tier path used to develop the harness on the host.

Both transports expose the same interface: ``chat(messages, tools)`` takes the
internal conversation (OpenAI-shaped dicts) and returns a ``Reply`` with text,
tool calls, and token usage. HTTP 429/5xx and dropped connections are retried
with exponential backoff; 400s are raised immediately.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field

GEMINI_HOST = "generativelanguage.googleapis.com"
GEMINI_BASE = f"https://{GEMINI_HOST}/v1beta"
CONNECTOR_BIN = "/opt/muse/skills/custom-connector-setup/bin"


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict
    thought_signature: str = ""  # Gemini 4: must be echoed back verbatim


@dataclass
class Reply:
    text: str = ""
    tool_calls: list = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    model: str = ""


def _is_retryable(status: int) -> bool:
    return status in (408, 409, 429, 500, 502, 503, 504)


class HttpStatusError(Exception):
    """HTTP error carrying the response body, so a 400 says what was wrong."""

    def __init__(self, code: int, body: str):
        super().__init__(f"HTTP {code}: {body[:600]}")
        self.code = code
        self.body = body


async def _post_json(url: str, body: dict, headers: dict, timeout: float = 180.0,
                     surrogate: bool = False) -> dict:
    """POST JSON with retry/backoff. Runs the blocking HTTP call in a thread."""
    def _once() -> dict:
        data = json.dumps(body).encode()
        req = urllib.request.Request(url, data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        for k, v in headers.items():
            req.add_header(k, v)
        if surrogate:
            if CONNECTOR_BIN not in sys.path:
                sys.path.insert(0, CONNECTOR_BIN)
            from dynamic_credentials import add_surrogate_to_request
            add_surrogate_to_request(req, "custom.gemini", allowed_hosts=[GEMINI_HOST])
        opener = urllib.request.build_opener(_NoRedirect())
        try:
            with opener.open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8", "replace")
            except Exception:
                detail = ""
            raise HttpStatusError(exc.code, detail) from None

    delay = 2.0
    last_exc: Exception | None = None
    for attempt in range(4):
        try:
            return await asyncio.to_thread(_once)
        except HttpStatusError as exc:
            if not _is_retryable(exc.code) or attempt == 3:
                raise
            last_exc = exc
        except Exception as exc:  # dropped connection, timeout, reset
            if attempt == 3:
                raise
            last_exc = exc
        await asyncio.sleep(delay)
        delay = min(delay * 2, 60.0)
    raise RuntimeError(f"model call failed: {last_exc}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused")


# ---------------------------------------------------------------------------
# OpenAI Chat Completions transport (evaluation + proxied local runs)
# ---------------------------------------------------------------------------

def _to_openai_messages(messages: list, model: str = "") -> list:
    """Translate the internal conversation to strict OpenAI Chat Completions.

    The internal assistant entries carry tool calls as
    ``{id, name, args, thought_signature}`` (the shape the native Gemini
    transport needs). Sending that verbatim to an OpenAI-compatible endpoint
    is rejected with HTTP 400: tool calls must be
    ``{id, type: "function", function: {name, arguments: "<json string>"}}``.

    Gemini 3/4 additionally require the thought signature issued with a
    function call to be echoed back, on the OpenAI-compatible endpoint as
    ``extra_content.google.thought_signature``; dropping it (the previous
    behaviour) makes the turn after the first tool call fail with HTTP 400
    "Function call is missing a thought_signature". Only the first of
    parallel calls carries one. If no call in a turn has a signature (a
    proxy stripped it) and the model is Gemini, Google's documented
    placeholder goes on the first call so validation still passes.
    """
    out = []
    for m in messages:
        role = m["role"]
        if role == "assistant" and m.get("tool_calls"):
            calls = []
            for tc in m["tool_calls"]:
                if "function" in tc:  # already OpenAI-shaped
                    calls.append(tc)
                    continue
                args = tc.get("args") or {}
                call = {
                    "id": tc.get("id") or "call-0",
                    "type": "function",
                    "function": {
                        "name": tc.get("name", ""),
                        "arguments": args if isinstance(args, str) else json.dumps(args),
                    },
                }
                if tc.get("thought_signature"):
                    call["extra_content"] = {"google": {
                        "thought_signature": tc["thought_signature"]}}
                calls.append(call)
            signed = any(c.get("extra_content") for c in calls)
            if not signed and "gemini" in model.lower() and calls:
                calls[0]["extra_content"] = {"google": {
                    "thought_signature": "skip_thought_signature_validator"}}
            out.append({"role": "assistant",
                        "content": m.get("content") or None,
                        "tool_calls": calls})
        elif role == "tool":
            out.append({"role": "tool",
                        "tool_call_id": m.get("tool_call_id", ""),
                        "content": m.get("content", "")})
        else:
            out.append({"role": role, "content": m.get("content", "")})
    return out


class OpenAICompatClient:
    def __init__(self) -> None:
        self.base = os.environ["MODEL_BASE_URL"].rstrip("/")
        self.key = os.environ.get("MODEL_API_KEY", "")
        self.model = os.environ["MODEL_NAME"]

    async def chat(self, messages: list, tools: list) -> Reply:
        body = {"model": self.model,
                "messages": _to_openai_messages(messages, self.model)}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        out = await _post_json(
            f"{self.base}/chat/completions", body,
            {"Authorization": f"Bearer {self.key}"},
        )
        choice = out["choices"][0]["message"]
        calls = []
        for i, tc in enumerate(choice.get("tool_calls") or []):
            fn = tc.get("function", {})
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            signature = ((tc.get("extra_content") or {}).get("google") or {}
                         ).get("thought_signature", "")
            calls.append(ToolCall(id=tc.get("id") or f"call-{i}",
                                  name=fn.get("name", ""), args=args,
                                  thought_signature=signature))
        usage = out.get("usage") or {}
        details = usage.get("prompt_tokens_details") or {}
        content = choice.get("content") or ""
        if isinstance(content, list):
            content = "".join(
                part.get("text", "") if isinstance(part, dict) else str(part)
                for part in content)
        return Reply(
            text=content,
            tool_calls=calls,
            input_tokens=usage.get("prompt_tokens", 0),
            output_tokens=usage.get("completion_tokens", 0),
            cache_read_tokens=details.get("cached_tokens", 0),
            model=out.get("model", self.model),
        )


# ---------------------------------------------------------------------------
# Native Gemini transport (host-side $0 development only)
# ---------------------------------------------------------------------------

def _to_gemini(messages: list, tools: list) -> tuple[str, list, list]:
    """Translate the internal OpenAI-shaped conversation to Gemini contents."""
    system = ""
    contents: list = []
    gemini_tools: list = []
    for t in tools:
        fn = t["function"]
        gemini_tools.append({
            "name": fn["name"],
            "description": fn.get("description", ""),
            "parameters": fn.get("parameters", {"type": "object", "properties": {}}),
        })
    for m in messages:
        role = m["role"]
        if role == "system":
            system = (system + "\n" + m["content"]).strip() if system else m["content"]
        elif role == "user":
            contents.append({"role": "user", "parts": [{"text": m["content"]}]})
        elif role == "assistant":
            parts = []
            if m.get("content"):
                parts.append({"text": m["content"]})
            for tc in m.get("tool_calls") or []:
                part = {"functionCall": {"name": tc["name"], "args": tc["args"]}}
                if tc.get("thought_signature"):
                    part["thoughtSignature"] = tc["thought_signature"]
                parts.append(part)
            contents.append({"role": "model", "parts": parts or [{"text": ""}]})
        elif role == "tool":
            try:
                response = json.loads(m["content"])
            except (json.JSONDecodeError, TypeError):
                response = {"result": m["content"]}
            contents.append({"role": "user", "parts": [
                {"functionResponse": {"name": m.get("name", "tool"), "response": response}}
            ]})
    return system, contents, ([{"functionDeclarations": gemini_tools}] if gemini_tools else [])


class GeminiNativeClient:
    def __init__(self) -> None:
        self.model = os.environ.get("PLE_MODEL", "gemini-3.8-flash")

    async def chat(self, messages: list, tools: list) -> Reply:
        system, contents, gtools = _to_gemini(messages, tools)
        body: dict = {"contents": contents}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if gtools:
            body["tools"] = gtools
        out = await _post_json(
            f"{GEMINI_BASE}/models/{self.model}:generateContent", body, {}, surrogate=True,
        )
        cand = (out.get("candidates") or [{}])[0]
        text_parts, calls = [], []
        for i, part in enumerate(cand.get("content", {}).get("parts", [])):
            if "text" in part:
                text_parts.append(part["text"])
            elif "functionCall" in part:
                fc = part["functionCall"]
                calls.append(ToolCall(id=f"call-{i}", name=fc.get("name", ""),
                                      args=fc.get("args") or {},
                                      thought_signature=part.get("thoughtSignature", "")))
        usage = out.get("usageMetadata") or {}
        return Reply(
            text="\n".join(text_parts),
            tool_calls=calls,
            input_tokens=usage.get("promptTokenCount", 0),
            output_tokens=usage.get("candidatesTokenCount", 0),
            cache_read_tokens=usage.get("cachedContentTokenCount", 0),
            model=self.model,
        )


def make_client():
    if os.environ.get("PLE_TRANSPORT", "openai") == "gemini-native":
        return GeminiNativeClient()
    return OpenAICompatClient()
