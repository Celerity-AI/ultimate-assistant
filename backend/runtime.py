"""Claude Code SDK runtime — execute agent turns, stream events, persist messages."""

import json
import asyncio
import logging
from pathlib import Path
from typing import Callable, Awaitable, Any

from claude_agent_sdk import (
    query,
    ClaudeAgentOptions,
    AssistantMessage,
    ResultMessage,
    TextBlock,
    ThinkingBlock,
    ToolUseBlock,
    ToolResultBlock,
)

from contexts import ContextConfig
from provider_settings import build_provider_env, get_global_provider, get_provider_model_ids
import database

logger = logging.getLogger("ua.runtime")

MASTER_INSTRUCTIONS = Path(__file__).parent / "master_instructions.md"

# Tools that are always safe
SAFE_TOOLS = {
    "Read", "Glob", "Grep", "LS", "WebSearch", "WebFetch",
    "NotebookRead", "TodoRead",
}

# Tools blocked in scheduled mode
DANGEROUS_TOOLS = {"Bash", "Edit", "Write", "NotebookEdit"}


def _build_system_prompt(ctx: ContextConfig) -> str:
    """Assemble system prompt from master instructions + CLAUDE.md + MEMORY.md."""
    parts = []

    # Master instructions
    if MASTER_INSTRUCTIONS.exists():
        parts.append(MASTER_INSTRUCTIONS.read_text().strip())

    # Context CLAUDE.md
    if ctx.claude_md_path.exists():
        parts.append(f"# Context: {ctx.name}\n\n{ctx.claude_md_path.read_text().strip()}")

    # Memory
    if ctx.memory_md.exists():
        memory = ctx.memory_md.read_text().strip()
        # Truncate to ~200 lines
        lines = memory.split("\n")
        if len(lines) > 200:
            memory = "\n".join(lines[:200]) + "\n\n... (truncated)"
        parts.append(f"# Memory\n\n{memory}")

    return "\n\n---\n\n".join(parts)


async def run_agent_turn(
    chat_id: str,
    context: ContextConfig,
    user_message: str,
    on_event: Callable[[dict], Awaitable[None]],
    approval_callback: Callable[[str, str, dict], Awaitable[bool]] | None = None,  # unused, kept for backward compat
    is_scheduled: bool = False,
    provider: str | None = None,
) -> None:
    """Run a single agent turn: send user message, stream response, persist."""

    # Persist user message
    await database.add_message(chat_id, "user", user_message)

    # Get chat for session_id
    chat = await database.get_chat(chat_id)
    session_id = chat.get("session_id") if chat else None

    # Resolve provider: explicit arg → chat override → global → default
    resolved_provider = provider
    if not resolved_provider and chat:
        resolved_provider = chat.get("provider")
    if not resolved_provider:
        resolved_provider = get_global_provider()

    # Build provider env vars
    try:
        provider_env = build_provider_env(resolved_provider)
    except RuntimeError as e:
        logger.error(f"Provider config error for chat {chat_id}: {e}")
        await on_event({
            "type": "error",
            "chat_id": chat_id,
            "message": str(e),
        })
        return

    # Build system prompt
    system_prompt = _build_system_prompt(context)

    # MCP servers are loaded from <workspace>/.mcp.json by Claude Code CLI via cwd.
    # Permissions are enforced by <workspace>/.claude/settings.json natively.
    # We use bypassPermissions here because settings.json is the actual gate.
    options = ClaudeAgentOptions(
        system_prompt=system_prompt,
        cwd=context.workspace,
        permission_mode="bypassPermissions",
    )

    if session_id:
        options.resume = session_id

    # Thinking — always on, model self-paces unless chat specifies an effort.
    options.thinking = {"type": "adaptive"}
    effort = chat.get("thinking_effort") if chat else None
    if effort:
        options.effort = effort

    chat_model = chat.get("model") if chat else None
    resolved_model = chat_model or (context.model if hasattr(context, "model") else None)
    # Validate model against provider's model_picker
    if resolved_model:
        valid_ids = get_provider_model_ids(resolved_provider)
        if valid_ids and resolved_model not in valid_ids:
            logger.warning(
                f"Model '{resolved_model}' not available for provider "
                f"'{resolved_provider}', falling back to provider default"
            )
            await on_event({
                "type": "info",
                "chat_id": chat_id,
                "message": (
                    f"Model '{resolved_model}' is not available for "
                    f"'{resolved_provider}'. Using provider default instead."
                ),
            })
            resolved_model = None
    if resolved_model:
        options.model = resolved_model

    if is_scheduled:
        options.disallowed_tools = list(DANGEROUS_TOOLS)

    if provider_env:
        options.env = provider_env

    # bypassPermissions is the gate; settings.json enforces per-tool rules.
    # can_use_tool callback is incompatible with bypassPermissions mode.
    prompt: Any = user_message

    pending_thinking: list[str] = []
    text_written = False

    try:
        async for message in query(prompt=prompt, options=options):
            if isinstance(message, AssistantMessage):
                for block in message.content:
                    if isinstance(block, TextBlock):
                        # Persist immediately so partial answers survive crashes,
                        # disconnects, and turns that never reach ResultMessage.
                        await database.add_message(
                            chat_id, "assistant", block.text,
                            thinking="".join(pending_thinking)[:20_000] if pending_thinking else None,
                        )
                        pending_thinking.clear()
                        text_written = True
                        await on_event({
                            "type": "token",
                            "chat_id": chat_id,
                            "text": block.text,
                        })
                    elif isinstance(block, ThinkingBlock):
                        pending_thinking.append(block.thinking)
                        await on_event({
                            "type": "thinking",
                            "chat_id": chat_id,
                            "text": block.thinking,
                        })
                    elif isinstance(block, ToolUseBlock):
                        # Streamed live to the client but not persisted — tool cards
                        # are a streaming-time affordance, and at hundreds of calls per
                        # /job-search run they were pushing user/assistant text past
                        # the messages page window on reload.
                        await on_event({
                            "type": "tool_use",
                            "chat_id": chat_id,
                            "name": block.name,
                            "input": block.input,
                        })
                    elif isinstance(block, ToolResultBlock):
                        result_text = block.content if isinstance(block.content, str) else json.dumps(block.content)
                        await on_event({
                            "type": "tool_result",
                            "chat_id": chat_id,
                            "output": result_text[:2000],
                            "is_error": block.is_error or False,
                        })

            elif isinstance(message, ResultMessage):
                # Text/tools were already persisted as they streamed.
                # Flush any thinking that arrived after the last text block.
                if pending_thinking:
                    await database.add_message(
                        chat_id, "assistant", "",
                        thinking="".join(pending_thinking)[:20_000],
                    )
                    pending_thinking.clear()
                elif not text_written:
                    # Tool-only turn: no text block was emitted, write a marker
                    # so the chat shows the turn ended rather than looking unfinished.
                    await database.add_message(chat_id, "assistant", "")

                # Store session_id + accumulate cost + persist last-turn stats
                usage = message.usage or {}
                stats = {
                    "duration_ms": message.duration_ms,
                    "tokens": {
                        "in": usage.get("input_tokens", 0),
                        "out": usage.get("output_tokens", 0),
                        "cache_read": usage.get("cache_read_input_tokens", 0),
                    },
                    "num_turns": message.num_turns,
                }
                await database.update_chat(
                    chat_id,
                    session_id=message.session_id,
                    total_cost_usd_delta=float(message.total_cost_usd or 0.0),
                    last_turn_stats=json.dumps(stats),
                )

                # Auto-generate title from first user message if still "New Chat"
                if chat and chat.get("title") == "New Chat":
                    title = user_message[:80].strip()
                    if len(user_message) > 80:
                        title += "..."
                    await database.update_chat(chat_id, title=title)

                await on_event({
                    "type": "done",
                    "chat_id": chat_id,
                    "session_id": message.session_id,
                    "cost": message.total_cost_usd,
                })

    except Exception as e:
        logger.exception(f"Agent turn failed for chat {chat_id}")
        # Text/tools up to the crash are already persisted (per-block writes).
        # Just record an error marker so the UI can show what went wrong.
        await database.add_message(
            chat_id, "assistant",
            f"_[turn interrupted: {e}]_",
            thinking="".join(pending_thinking)[:20_000] if pending_thinking else None,
        )
        await on_event({
            "type": "error",
            "chat_id": chat_id,
            "message": str(e),
        })
