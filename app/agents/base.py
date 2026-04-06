"""BaseAgent — Anthropic SDK tool-use loop.

Concrete agents subclass this, register their tools, and call ``run()``.
"""
import json
import logging
import os
from typing import Any, Callable

import anthropic

logger = logging.getLogger("korado.agents")


def _safe_json_default(obj: Any) -> Any:
    if hasattr(obj, "isoformat"):
        return obj.isoformat()
    if hasattr(obj, "items"):
        return dict(obj)
    return str(obj)


class BaseAgent:
    def __init__(
        self,
        model: str,
        system_prompt: str,
        tool_definitions: list[dict],
        max_iterations: int = 10,
    ):
        self._client = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))
        self.model = model
        self.system_prompt = system_prompt
        self.tool_definitions = tool_definitions
        self.max_iterations = max_iterations
        self._registry: dict[str, Callable] = {}

    def register_tool(self, name: str, fn: Callable) -> None:
        self._registry[name] = fn

    def run(self, user_message: str) -> dict:
        messages = [{"role": "user", "content": user_message}]
        iterations = 0
        response = None

        while iterations < self.max_iterations:
            iterations += 1
            logger.debug("Agent iteration %d/%d (model=%s)", iterations, self.max_iterations, self.model)

            response = self._client.messages.create(
                model=self.model,
                max_tokens=4096,
                system=self.system_prompt,
                tools=self.tool_definitions,
                messages=messages,
            )

            # Always append the full assistant content (list of content blocks).
            # This is required for multi-tool turns — the API validates the shape.
            messages.append({"role": "assistant", "content": response.content})

            if response.stop_reason == "end_turn":
                logger.debug("Agent finished after %d iteration(s)", iterations)
                break

            if response.stop_reason == "tool_use":
                tool_results = []
                for block in response.content:
                    if block.type == "tool_use":
                        logger.debug("Tool call: %s(%s)", block.name, list(block.input.keys()))
                        result = self._dispatch_tool(block.name, block.input)
                        tool_results.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": block.id,
                                "content": json.dumps(result, default=_safe_json_default),
                            }
                        )
                # All tool results go into a single user message
                messages.append({"role": "user", "content": tool_results})
                continue

            # Unexpected stop reason (e.g. max_tokens) — stop gracefully
            logger.warning("Unexpected stop_reason=%s at iteration %d", response.stop_reason, iterations)
            break

        return self._build_result(response, iterations)

    def _dispatch_tool(self, name: str, inputs: dict) -> dict:
        fn = self._registry.get(name)
        if fn is None:
            return {"error": f"Unknown tool: {name}"}
        try:
            return fn(**inputs)
        except Exception as exc:
            logger.warning("Tool %s raised: %s", name, exc)
            return {"error": str(exc)}

    def _build_result(self, response, iterations: int) -> dict:
        if response is None:
            return {"result": "", "iterations_used": iterations}
        text_blocks = [b for b in response.content if b.type == "text"]
        final_text = text_blocks[-1].text if text_blocks else ""
        return {
            "result": final_text,
            "iterations_used": iterations,
            "stop_reason": response.stop_reason,
        }
