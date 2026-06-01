"""Haiku-based context classifier for Telegram / quick-send messages."""

import json
import logging
import re
from dataclasses import dataclass

from claude_agent_sdk import query, ClaudeAgentOptions, AssistantMessage, TextBlock

from contexts import ContextConfig

logger = logging.getLogger("ua.router")

FALLBACK_CONTEXT_ID = "personal"
CONFIDENCE_THRESHOLD = 0.5
ROUTER_MODEL = "claude-haiku-4-5-20251001"


@dataclass
class RouterResult:
    context_id: str
    confidence: float
    reasoning: str = ""


ROUTING_EXCLUDED = {"ultimate-assistant"}


def _build_system_prompt(contexts: list[ContextConfig]) -> str:
    routable = [c for c in contexts if c.id not in ROUTING_EXCLUDED and c.description]
    lines = [
        "You are a message router. Given a user message, pick the best-fitting context.",
        "Respond with ONLY a JSON object:",
        '  {"context_id": "<id>", "confidence": <0.0-1.0>, "reasoning": "<one short sentence>"}',
        "No prose, no markdown, no code fences.",
        "",
        "Rules:",
        "- If the user explicitly names a context (e.g. 'job-search', 'client-ops'), use it — confidence 0.95.",
        "- Match on keywords, topic, and tone described below.",
        f'- If nothing clearly fits, use "{FALLBACK_CONTEXT_ID}" with confidence 0.3.',
        "",
        "Contexts:",
    ]
    for c in routable:
        lines.append(f"\n[{c.id}]\n{c.description}")
    return "\n".join(lines)


async def classify_context(
    text: str, contexts: list[ContextConfig]
) -> RouterResult:
    """Classify `text` into one of `contexts`. Always returns a valid result."""
    system = _build_system_prompt(contexts)
    options = ClaudeAgentOptions(
        system_prompt=system,
        model=ROUTER_MODEL,
        permission_mode="bypassPermissions",
        cwd="/tmp",
    )
    valid_ids = {c.id for c in contexts}
    raw_text = ""
    try:
        async for message in query(prompt=text, options=options):
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock):
                        raw_text += block.text
        cleaned = re.sub(r"^```(?:json)?\s*", "", raw_text.strip())
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
        data = json.loads(cleaned)
        ctx_id = data.get("context_id", "")
        conf = float(data.get("confidence", 0.0))
        reasoning = data.get("reasoning", "")
        if ctx_id not in valid_ids or conf < CONFIDENCE_THRESHOLD:
            logger.info(
                "Router fallback: id=%s conf=%.2f raw=%r -> %s",
                ctx_id, conf, raw_text[:200], FALLBACK_CONTEXT_ID,
            )
            return RouterResult(FALLBACK_CONTEXT_ID, conf, reasoning)
        logger.info("Router: id=%s conf=%.2f reason=%s", ctx_id, conf, reasoning)
        return RouterResult(ctx_id, conf, reasoning)
    except Exception as e:
        logger.warning("Router failed (%s) raw=%r, falling back to %s", e, raw_text[:200], FALLBACK_CONTEXT_ID)
        return RouterResult(FALLBACK_CONTEXT_ID, 0.0, f"router error: {e}")
