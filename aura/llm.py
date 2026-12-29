"""Unified async JSON LLM client for Gemini, Anthropic, OpenAI-compatible, and local Ollama."""

from __future__ import annotations

import base64
import json
import logging
import os
import re
from typing import Any

import aiohttp

from aura.config import AuraConfig
from aura.secrets import LLM_KEY_PROVIDERS, SecretStore

LOG = logging.getLogger(__name__)

_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)


def _extract_json_dict(raw_text: str) -> dict[str, Any] | None:
    """Parse a JSON object from model text, tolerating Markdown code fences or wrapper prose."""
    text = (raw_text or "").strip()
    if not text:
        return None
    cleaned = _FENCE_RE.sub("", text).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass

    idx = cleaned.find("{")
    if idx < 0:
        return None
    decoder = json.JSONDecoder()
    while idx >= 0:
        try:
            obj, _ = decoder.raw_decode(cleaned[idx:])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
        idx = cleaned.find("{", idx + 1)
    return None


DEFAULT_GEMINI_TEXT_FALLBACKS: tuple[str, ...] = (
    "gemini-3-flash-preview",
    # gemini-2.5-flash is retired for this key (HTTP 404 "no longer available"), so it is not tried.
    "gemini-3.5-flash-lite",
)
_VALID_THINKING_LEVELS = ("none", "minimal", "low", "medium", "high")
_GEMINI_25_THINKING_BUDGET = {
    "none": 0,
    "minimal": 0,
    "low": 1024,
    "medium": 4096,
    "high": 8192,
}


_ANTHROPIC_EFFORT_MODELS = ("claude-haiku-5", "claude-sonnet-5", "claude-opus-5")


def _normalize_thinking(thinking: str | None) -> str:
    level = str(thinking or "low").strip().lower()
    return level if level in _VALID_THINKING_LEVELS else "low"


def _gemini_thinking_config(model: str, thinking: str) -> dict[str, Any] | None:
    level = _normalize_thinking(thinking)
    low_model = model.lower()
    if "gemini-3" in low_model or "3." in low_model:
        gemini_level = "minimal" if level == "none" else level
        return {"thinkingLevel": gemini_level}
    if "2.5" in low_model and "flash" in low_model:
        return {"thinkingBudget": _GEMINI_25_THINKING_BUDGET[level]}
    return None


class LLMClient:
    """Routes structured JSON and multimodal vision prompts across web APIs and local Ollama."""

    def __init__(self, config: AuraConfig, secrets: SecretStore) -> None:
        self.config = config
        self.secrets = secrets
        # Ollama models found to have no thinking mode; asking them to think is an error.
        self._ollama_no_thinking: set[str] = set()
        # Ollama models found to be text-only; a request with a picture is an error for them.
        self._ollama_no_vision: set[str] = set()

    def _get_key(self, provider: str) -> str | None:
        if provider not in LLM_KEY_PROVIDERS:
            return None
        try:
            stored = self.secrets.get_key(provider)
            if stored and stored.strip():
                return stored.strip()
        except Exception as exc:
            LOG.debug("Secret lookup skipped for %s: %s", provider, exc)
        env_key = os.environ.get(f"AURA_{provider.upper()}_API_KEY")
        if env_key and env_key.strip():
            return env_key.strip()
        return None

    def llm_keys_configured(self) -> dict[str, bool]:
        """Return whether each supported web LLM provider has a configured API key."""
        return {provider: bool(self._get_key(provider)) for provider in LLM_KEY_PROVIDERS}

    def _model_for(self, provider: str) -> str:
        if provider == "gemini":
            return self.config.llm_gemini_model or "gemini-3-flash-preview"
        if provider == "anthropic":
            return self.config.llm_anthropic_model or "claude-haiku-5-5"
        if provider == "openai":
            return self.config.llm_openai_model or "gpt-4.1-mini"
        if provider == "ollama":
            return self.config.ollama_model or "qwen3.5:9b"
        return ""

    def resolve_candidates(self) -> list[tuple[str, str, str | None]]:
        """Return ordered runnable `(provider, model, api_key)` candidates with fallback."""
        pref = self.config.llm_provider
        ordered_names: list[str] = []
        if pref == "ollama":
            ordered_names = ["ollama"]
        elif pref == "auto":
            ordered_names = ["gemini", "anthropic", "openai", "ollama"]
        elif pref == "anthropic":
            # Gemini covers an empty credit balance or an outage before the local GPU does.
            ordered_names = ["anthropic", "gemini", "ollama"]
        elif pref in LLM_KEY_PROVIDERS:
            ordered_names = [pref, "ollama"]
        else:
            ordered_names = ["gemini", "anthropic", "openai", "ollama"]

        candidates: list[tuple[str, str, str | None]] = []
        seen: set[str] = set()
        for name in ordered_names:
            if name in seen:
                continue
            seen.add(name)
            if name == "ollama":
                if self.config.ollama_enabled:
                    candidates.append(("ollama", self._model_for("ollama"), None))
                continue
            api_key = self._get_key(name)
            if api_key:
                candidates.append((name, self._model_for(name), api_key))
        return candidates

    def resolve_backend(self) -> tuple[str, str, str | None]:
        """Return the highest-priority currently runnable `(provider, model, api_key)`."""
        candidates = self.resolve_candidates()
        if candidates:
            return candidates[0]
        return ("none", "", None)

    def status(self) -> dict[str, Any]:
        """Summarize active backend, key availability, and vision support for UI/CLI."""
        active_provider, model, _ = self.resolve_backend()
        keys = self.llm_keys_configured()
        return {
            "configured_provider": self.config.llm_provider,
            "active_provider": active_provider,
            "model": model,
            "has_web_key": any(keys.values()),
            "vision_enabled": bool(
                self.config.vision_vetting_enabled and active_provider != "none"
            ),
            "ai_wallpapers_enabled": bool(self.config.ai_wallpapers_enabled),
            "ai_wallpaper_model": self.config.ai_wallpaper_model,
            "ai_image_key_available": bool(keys.get("gemini") or keys.get("openai")),
            "llm_keys": keys,
        }

    def _expand_attempts(
        self,
        candidates: list[tuple[str, str, str | None]],
        *,
        ollama_model_override: str | None = None,
    ) -> list[tuple[str, str, str | None]]:
        """Expand provider candidates into ordered (provider, model, api_key) attempts."""
        attempts: list[tuple[str, str, str | None]] = []
        seen: set[tuple[str, str]] = set()
        override = (ollama_model_override or "").strip()
        for provider, model, api_key in candidates:
            if provider == "gemini" and api_key:
                models = [model, *(fb for fb in DEFAULT_GEMINI_TEXT_FALLBACKS if fb != model)]
            elif provider == "ollama" and override and override != model:
                models = [override, model]
            else:
                models = [model]
            for m in models:
                if m and (provider, m) not in seen:
                    seen.add((provider, m))
                    attempts.append((provider, m, api_key))
        return attempts

    async def chat_json(
        self,
        session: aiohttp.ClientSession,
        *,
        system_prompt: str,
        messages: list[dict[str, str]],
        image_jpeg_bytes: bytes | None = None,
        temperature: float = 0.3,
        timeout_s: float = 20.0,
        keep_alive: str | None = None,
        thinking: str = "low",
        ollama_model_override: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """Execute a structured JSON LLM call, cascading Gemini fallbacks and local Ollama."""
        candidates = self.resolve_candidates()
        if not candidates:
            return None, "none"

        norm_thinking = _normalize_thinking(thinking)
        norm_messages = _normalize_messages(messages)
        attempts = self._expand_attempts(candidates, ollama_model_override=ollama_model_override)
        for provider, model, api_key in attempts:
            try:
                if provider == "gemini" and api_key:
                    raw = await self._call_gemini(
                        session,
                        model=model,
                        api_key=api_key,
                        system_prompt=system_prompt,
                        messages=norm_messages,
                        image_jpeg_bytes=image_jpeg_bytes,
                        temperature=temperature,
                        timeout_s=timeout_s,
                        thinking=norm_thinking,
                    )
                elif provider == "anthropic" and api_key:
                    raw = await self._call_anthropic(
                        session,
                        model=model,
                        api_key=api_key,
                        system_prompt=system_prompt,
                        messages=norm_messages,
                        image_jpeg_bytes=image_jpeg_bytes,
                        timeout_s=timeout_s,
                        thinking=norm_thinking,
                    )
                elif provider == "openai" and api_key:
                    raw = await self._call_openai(
                        session,
                        model=model,
                        api_key=api_key,
                        system_prompt=system_prompt,
                        messages=norm_messages,
                        image_jpeg_bytes=image_jpeg_bytes,
                        temperature=temperature,
                        timeout_s=timeout_s,
                    )
                elif provider == "ollama":
                    if image_jpeg_bytes and model in self._ollama_no_vision:
                        continue  # text-only model: said once in the log, not on every photo
                    raw = await self._call_ollama(
                        session,
                        model=model,
                        system_prompt=system_prompt,
                        messages=norm_messages,
                        image_jpeg_bytes=image_jpeg_bytes,
                        temperature=temperature,
                        timeout_s=timeout_s,
                        keep_alive=keep_alive,
                        think=norm_thinking in ("medium", "high"),
                    )
                else:
                    continue

                parsed = _extract_json_dict(raw)
                if parsed is not None:
                    return parsed, provider
                LOG.warning("LLM %s (%s) returned non-JSON payload; trying fallback", provider, model)
            except Exception as exc:
                # A timeout has no message of its own: name it rather than log "()".
                reason = str(exc) or type(exc).__name__
                LOG.warning("LLM %s (%s) request failed (%s); trying fallback", provider, model, reason)

        return None, "none"

    async def _call_gemini(
        self,
        session: aiohttp.ClientSession,
        *,
        model: str,
        api_key: str,
        system_prompt: str,
        messages: list[dict[str, str]],
        image_jpeg_bytes: bytes | None,
        temperature: float,
        timeout_s: float,
        thinking: str = "low",
    ) -> str:
        last_user_idx = _last_user_index(messages)
        contents: list[dict[str, Any]] = []
        for idx, msg in enumerate(messages):
            role = "model" if msg["role"] == "assistant" else "user"
            parts: list[dict[str, Any]] = [{"text": msg["content"]}]
            if image_jpeg_bytes and idx == last_user_idx:
                parts.append(
                    {
                        "inline_data": {
                            "mime_type": "image/jpeg",
                            "data": base64.b64encode(image_jpeg_bytes).decode("ascii"),
                        }
                    }
                )
            contents.append({"role": role, "parts": parts})

        gen_cfg: dict[str, Any] = {
            "temperature": temperature,
            "responseMimeType": "application/json",
        }
        thinking_cfg = _gemini_thinking_config(model, thinking)
        if thinking_cfg is not None:
            gen_cfg["thinkingConfig"] = thinking_cfg

        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": contents,
            "generationConfig": gen_cfg,
        }
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        }
        async with session.post(
            url,
            json=payload,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout_s),
        ) as resp:
            if resp.status == 400:
                detail = await resp.text()
                if "thinkingConfig" in payload.get("generationConfig", {}):
                    payload["generationConfig"].pop("thinkingConfig", None)
                    async with session.post(
                        url,
                        json=payload,
                        headers=headers,
                        timeout=aiohttp.ClientTimeout(total=timeout_s),
                    ) as retry_resp:
                        if retry_resp.status != 200:
                            retry_detail = (await retry_resp.text())[:240]
                            raise RuntimeError(f"HTTP {retry_resp.status}: {retry_detail}")
                        body = await retry_resp.json(content_type=None)
                else:
                    raise RuntimeError(f"HTTP 400: {detail[:240]}")
            elif resp.status != 200:
                detail = (await resp.text())[:240]
                raise RuntimeError(f"HTTP {resp.status}: {detail}")
            else:
                body = await resp.json(content_type=None)

        candidates = body.get("candidates") or []
        if not candidates:
            return ""
        parts = ((candidates[0].get("content") or {}).get("parts")) or []
        texts = [
            str(part.get("text") or "")
            for part in parts
            if part.get("text") and not part.get("thought")
        ]
        return "\n".join(texts).strip()

    async def _call_anthropic(
        self,
        session: aiohttp.ClientSession,
        *,
        model: str,
        api_key: str,
        system_prompt: str,
        messages: list[dict[str, str]],
        image_jpeg_bytes: bytes | None,
        timeout_s: float,
        thinking: str = "low",
    ) -> str:
        last_user_idx = _last_user_index(messages)
        formatted: list[dict[str, Any]] = []
        for idx, msg in enumerate(messages):
            role = "assistant" if msg["role"] == "assistant" else "user"
            if image_jpeg_bytes and idx == last_user_idx:
                content: Any = [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/jpeg",
                            "data": base64.b64encode(image_jpeg_bytes).decode("ascii"),
                        },
                    },
                    {"type": "text", "text": msg["content"]},
                ]
            else:
                content = msg["content"]
            formatted.append({"role": role, "content": content})

        if formatted and formatted[0]["role"] != "user":
            formatted.insert(0, {"role": "user", "content": "Continue."})

        # Current models reject non-default sampling parameters, so none are sent.
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": 1200,
            "system": system_prompt,
            "messages": formatted,
        }
        if model.startswith(_ANTHROPIC_EFFORT_MODELS):
            level = _normalize_thinking(thinking)
            payload["output_config"] = {"effort": "low" if level in ("none", "minimal") else level}
            # These models think by default and thinking counts toward max_tokens.
            payload["max_tokens"] = 8000
        headers = {
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        }
        async with session.post(
            "https://api.anthropic.com/v1/messages",
            json=payload,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout_s),
        ) as resp:
            if resp.status != 200:
                detail = (await resp.text())[:240]
                raise RuntimeError(f"HTTP {resp.status}: {detail}")
            body = await resp.json(content_type=None)

        blocks = body.get("content") or []
        texts = [
            str(block.get("text") or "")
            for block in blocks
            if block.get("type") == "text" and block.get("text")
        ]
        return "\n".join(texts).strip()

    async def _call_openai(
        self,
        session: aiohttp.ClientSession,
        *,
        model: str,
        api_key: str,
        system_prompt: str,
        messages: list[dict[str, str]],
        image_jpeg_bytes: bytes | None,
        temperature: float,
        timeout_s: float,
    ) -> str:
        last_user_idx = _last_user_index(messages)
        formatted: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for idx, msg in enumerate(messages):
            role = "assistant" if msg["role"] == "assistant" else "user"
            if image_jpeg_bytes and idx == last_user_idx:
                b64 = base64.b64encode(image_jpeg_bytes).decode("ascii")
                content: Any = [
                    {"type": "text", "text": msg["content"]},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ]
            else:
                content = msg["content"]
            formatted.append({"role": role, "content": content})

        base_url = (self.config.llm_openai_base_url or "https://api.openai.com/v1").rstrip("/")
        url = f"{base_url}/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        payload: dict[str, Any] = {
            "model": model,
            "temperature": temperature,
            "response_format": {"type": "json_object"},
            "messages": formatted,
        }
        async with session.post(
            url,
            json=payload,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout_s),
        ) as resp:
            if resp.status == 400:
                detail = await resp.text()
                if "response_format" in detail:
                    payload.pop("response_format", None)
                    async with session.post(
                        url,
                        json=payload,
                        headers=headers,
                        timeout=aiohttp.ClientTimeout(total=timeout_s),
                    ) as retry_resp:
                        if retry_resp.status != 200:
                            retry_detail = (await retry_resp.text())[:240]
                            raise RuntimeError(f"HTTP {retry_resp.status}: {retry_detail}")
                        body = await retry_resp.json(content_type=None)
                else:
                    raise RuntimeError(f"HTTP 400: {detail[:240]}")
            elif resp.status != 200:
                detail = (await resp.text())[:240]
                raise RuntimeError(f"HTTP {resp.status}: {detail}")
            else:
                body = await resp.json(content_type=None)

        choices = body.get("choices") or []
        if not choices:
            return ""
        msg_obj = choices[0].get("message") or {}
        content = msg_obj.get("content")
        if isinstance(content, list):
            return "\n".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
        return str(content or "").strip()

    async def _call_ollama(
        self,
        session: aiohttp.ClientSession,
        *,
        model: str,
        system_prompt: str,
        messages: list[dict[str, str]],
        image_jpeg_bytes: bytes | None,
        temperature: float,
        timeout_s: float,
        keep_alive: str | None,
        think: bool = False,
    ) -> str:
        last_user_idx = _last_user_index(messages)
        formatted: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for idx, msg in enumerate(messages):
            role = "assistant" if msg["role"] == "assistant" else "user"
            entry: dict[str, Any] = {"role": role, "content": msg["content"]}
            if image_jpeg_bytes and idx == last_user_idx:
                entry["images"] = [base64.b64encode(image_jpeg_bytes).decode("ascii")]
            formatted.append(entry)

        payload = {
            "model": model,
            "stream": False,
            "think": bool(think) and model not in self._ollama_no_thinking,
            "format": "json",
            "keep_alive": keep_alive or self.config.ollama_keep_alive,
            "options": {"temperature": temperature},
            "messages": formatted,
        }
        url = f"{self.config.ollama_url.rstrip('/')}/api/chat"
        while True:
            async with session.post(
                url,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=timeout_s),
            ) as resp:
                if resp.status == 200:
                    body = await resp.json(content_type=None)
                    break
                detail = (await resp.text())[:240]
            # Many small models cannot think. Ollama refuses the request instead of ignoring
            # the option, so ask once more without it and remember that for this model.
            if payload["think"] and "does not support thinking" in detail:
                LOG.info("Ollama model %s has no thinking mode; asking without it", model)
                self._ollama_no_thinking.add(model)
                payload["think"] = False
                continue
            if image_jpeg_bytes and "does not support multimodal" in detail:
                self._ollama_no_vision.add(model)
                raise RuntimeError(
                    f"{model} is a text-only model and cannot look at pictures; "
                    "photo checks are skipped while it is the model in use"
                )
            raise RuntimeError(f"HTTP {resp.status}: {detail}")
        return str(((body.get("message") or {}).get("content")) or "").strip()


def _normalize_messages(messages: list[dict[str, str]]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for msg in messages:
        role = "assistant" if str(msg.get("role") or "").lower() == "assistant" else "user"
        content = str(msg.get("content") or "")
        out.append({"role": role, "content": content})
    if not out or not any(m["role"] == "user" for m in out):
        out.append({"role": "user", "content": ""})
    return out


def _last_user_index(messages: list[dict[str, str]]) -> int:
    for idx in range(len(messages) - 1, -1, -1):
        if messages[idx]["role"] == "user":
            return idx
    return len(messages) - 1
