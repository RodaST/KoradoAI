"""Single entry point for every Claude call in the app.

One model, one client, one place that knows the API shape. Before this module
each caller built its own client and read `msg.content[0].text`, which breaks on
current models: they think adaptively and the first content block can be an
(empty) thinking block, not text.

Defaults (override in .env):
  ANTHROPIC_MODEL   claude-haiku-5-5  — answers, rewrites, extraction
  BUILD_MODEL       same as ANTHROPIC_MODEL — offline knowledge builds
  ANSWER_EFFORT     low   — chat answers (latency + cost)
"""
from __future__ import annotations

import logging
import os
from typing import Callable, Iterator, List, Optional, Union

logger = logging.getLogger("korado.llm")

DEFAULT_MODEL = "claude-haiku-5-5"

_client = None


def model_name(build: bool = False) -> str:
    base = os.getenv("ANTHROPIC_MODEL") or DEFAULT_MODEL
    if build:
        return os.getenv("BUILD_MODEL") or base
    return base


def _get_client():
    global _client
    if _client is None:
        import anthropic
        if not os.getenv("ANTHROPIC_API_KEY"):
            raise RuntimeError("ANTHROPIC_API_KEY nije postavljen")
        _client = anthropic.Anthropic(max_retries=3)
    return _client


SystemArg = Union[str, List[dict], None]


def _system_blocks(system: SystemArg, cache_prefix: Optional[str]) -> list:
    """Build system blocks. `cache_prefix` is the stable part (identity, rules,
    principles) and gets a cache breakpoint; `system` is the per-request rest."""
    blocks: list = []
    if cache_prefix:
        blocks.append({"type": "text", "text": cache_prefix,
                       "cache_control": {"type": "ephemeral"}})
    if isinstance(system, list):
        blocks.extend(system)
    elif system:
        blocks.append({"type": "text", "text": system})
    return blocks


def _text_of(msg) -> str:
    return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip()


def complete(
    user: str,
    system: SystemArg = None,
    *,
    cache_prefix: Optional[str] = None,
    max_tokens: int = 4000,
    effort: str = "low",
    build: bool = False,
    model: Optional[str] = None,
) -> str:
    """Return the text answer. Raises on API errors — callers decide the fallback."""
    client = _get_client()
    kwargs = dict(
        model=model or model_name(build),
        max_tokens=max_tokens,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": effort},
    )
    blocks = _system_blocks(system, cache_prefix)
    if blocks:
        kwargs["system"] = blocks
    if max_tokens > 16000:
        with client.messages.stream(**kwargs) as s:
            msg = s.get_final_message()
    else:
        msg = client.messages.create(**kwargs)
    if msg.stop_reason == "refusal":
        logger.warning("LLM refusal: %s", getattr(msg, "stop_details", None))
    elif msg.stop_reason == "max_tokens":
        logger.warning("LLM hit max_tokens=%s", max_tokens)
    _log_usage(msg)
    return _text_of(msg)


def stream(
    user: str,
    system: SystemArg = None,
    *,
    cache_prefix: Optional[str] = None,
    max_tokens: int = 4000,
    effort: str = "low",
    model: Optional[str] = None,
) -> Iterator[str]:
    """Yield text deltas only (thinking deltas are skipped)."""
    client = _get_client()
    kwargs = dict(
        model=model or model_name(),
        max_tokens=max_tokens,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": effort},
    )
    blocks = _system_blocks(system, cache_prefix)
    if blocks:
        kwargs["system"] = blocks
    with client.messages.stream(**kwargs) as s:
        for text in s.text_stream:
            yield text
        _log_usage(s.get_final_message())


def _log_usage(msg) -> None:
    try:
        u = msg.usage
        logger.info(
            "LLM %s in=%s cache_read=%s cache_write=%s out=%s",
            msg.model, u.input_tokens, getattr(u, "cache_read_input_tokens", 0),
            getattr(u, "cache_creation_input_tokens", 0), u.output_tokens,
        )
    except Exception:
        pass


class LLMFailure(RuntimeError):
    """The model call failed. Callers must not cache or remember the result."""


ERROR_TEXT = "Greška pri generiranju odgovora. Pokušaj ponovno za minutu."


def generate(system: SystemArg, user: str, max_tokens: int = 4000,
             token_callback: Optional[Callable[[str], None]] = None,
             cache_prefix: Optional[str] = None, effort: Optional[str] = None) -> str:
    """Answer generation used by the chat path: streams to `token_callback` when
    given, returns the full text either way. Raises LLMFailure on API errors."""
    eff = effort or os.getenv("ANSWER_EFFORT", "low")
    try:
        if token_callback is None:
            return complete(user, system, cache_prefix=cache_prefix,
                            max_tokens=max_tokens, effort=eff)
        parts: List[str] = []
        for tok in stream(user, system, cache_prefix=cache_prefix,
                          max_tokens=max_tokens, effort=eff):
            parts.append(tok)
            try:
                token_callback(tok)
            except Exception:
                pass
        return "".join(parts)
    except Exception as e:
        logger.error("Generation error: %s", e)
        raise LLMFailure(str(e)) from e
