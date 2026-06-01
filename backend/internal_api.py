"""Localhost-only HTTP API for gateway processes (Telegram, future WhatsApp...)."""

import asyncio
import logging
import re
import uuid
from typing import Optional
from dataclasses import dataclass, field
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

import database
import router as router_mod
import runtime
import turn_queue
import contexts as _ctx_mod
from contexts import get_context

FLAG_RE = re.compile(r'^--(deepseek|claude)\s*', re.IGNORECASE)

log = logging.getLogger("ua.internal")

router = APIRouter(prefix="/internal", tags=["internal"])


class TurnRequest(BaseModel):
    source: str
    telegram_chat_id: int
    telegram_topic_id: Optional[int] = None
    topic_name: Optional[str] = None
    text: str
    file_paths: list[str] = []
    force_new_session: bool = False


class TurnAcceptedResponse(BaseModel):
    run_id: str
    ua_chat_id: str
    context_id: str


class TurnStatusResponse(BaseModel):
    run_id: str
    status: str  # "running" | "done" | "error"
    ua_chat_id: str
    context_id: str
    messages: list[str] = []
    files: list[str] = []
    needs_approval: bool = False
    approval_url: Optional[str] = None
    error: Optional[str] = None


# ── In-memory run store ────────────────────────────────────────────

@dataclass
class RunState:
    run_id: str
    status: str  # "running" | "done" | "error"
    ua_chat_id: str
    context_id: str
    messages: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    error: str | None = None
    needs_approval: bool = False
    approval_url: str | None = None
    # For cleanup / touch on completion
    telegram_chat_id: int = 0
    telegram_topic_id: int | None = None


_run_store: dict[str, RunState] = {}


def _cleanup_old_runs():
    """Remove runs older than 30 minutes to prevent memory leaks."""
    # Simple approach: cap at 500 entries, drop oldest
    if len(_run_store) > 500:
        keys = list(_run_store.keys())
        for k in keys[:200]:
            del _run_store[k]


# ── Topic → context helpers ────────────────────────────────────────

def _topic_to_context_id(topic_name: Optional[str]) -> Optional[str]:
    if not topic_name:
        return None
    for c in _ctx_mod.CONTEXTS:
        if c.telegram_topic and c.telegram_topic.lower() == topic_name.lower():
            return c.id
    return None


def _topic_id_to_context_id(topic_id: Optional[int]) -> Optional[str]:
    if topic_id is None:
        return None
    for c in _ctx_mod.CONTEXTS:
        if c.telegram_topic_id == topic_id:
            return c.id
    return None


# ── Session resolution ─────────────────────────────────────────────

async def _resolve_session(req: TurnRequest) -> tuple[str, str]:
    """Return (ua_chat_id, context_id). Creates chat + session if needed."""
    chat_id = req.telegram_chat_id
    topic_id = req.telegram_topic_id

    if req.force_new_session:
        await database.delete_telegram_session(chat_id, topic_id)

    existing = await database.get_telegram_session(chat_id, topic_id)
    if existing:
        return existing["ua_chat_id"], existing["context_id"]

    mapped = _topic_id_to_context_id(req.telegram_topic_id) or _topic_to_context_id(req.topic_name)
    if mapped:
        log.info("Topic routing: topic_id=%s name=%r -> %s", req.telegram_topic_id, req.topic_name, mapped)
        context_id = mapped
    else:
        result = await router_mod.classify_context(req.text, _ctx_mod.CONTEXTS)
        context_id = result.context_id
        log.info(
            "Router picked %s (conf=%.2f) for '%s...'",
            context_id, result.confidence, req.text[:40],
        )

    title = (req.text[:50] + "…") if len(req.text) > 50 else req.text
    chat = await database.create_chat(context_id, title=title, source="telegram")
    await database.upsert_telegram_session(chat_id, topic_id, chat["id"], context_id)
    return chat["id"], context_id


# ── Turn endpoints ─────────────────────────────────────────────────

def _make_background_runner(
    run_id: str,
    ua_chat_id: str,
    context_id: str,
    context,
    prompt: str,
    req: TurnRequest,
):
    """Return a coroutine that runs the agent and writes results to the run store."""

    async def run():
        state = _run_store[run_id]
        approval_needed = {"needs": False}

        async def on_event(event: dict):
            if event.get("type") == "token":
                state.messages.append(event.get("text", ""))
            elif event.get("type") == "error":
                state.error = event.get("message", "Unknown error")

        from gateway_approval import make_gateway_approval_callback
        approval_cb = make_gateway_approval_callback(approval_needed)

        try:
            await runtime.run_agent_turn(
                chat_id=ua_chat_id,
                context=context,
                user_message=prompt,
                on_event=on_event,
                approval_callback=approval_cb,
            )
        except Exception as e:
            log.exception("agent turn failed for run %s", run_id)
            state.error = str(e)
            state.status = "error"
            return

        state.status = "done"

        try:
            await database.touch_telegram_session(
                req.telegram_chat_id, req.telegram_topic_id
            )
        except Exception:
            log.exception("touch_telegram_session failed for run %s", run_id)

        if approval_needed["needs"]:
            state.needs_approval = True
            state.approval_url = f"/?chat={ua_chat_id}"

    return run


@router.post("/turn", status_code=202)
async def turn(req: TurnRequest) -> TurnAcceptedResponse:
    """Start an agent turn in the background. Returns immediately with a run_id."""
    # Strip provider flag *before* session resolution so the router classifies on
    # the real prompt and new chats get a clean title. Apply the override after
    # the chat exists.
    provider_override: str | None = None
    flag_match = FLAG_RE.match(req.text)
    if flag_match:
        provider_override = flag_match.group(1).lower()
        req.text = req.text[flag_match.end():] or "Hello"

    try:
        ua_chat_id, context_id = await _resolve_session(req)
    except Exception as e:
        log.exception("session resolution failed")
        raise HTTPException(status_code=500, detail=str(e))

    context = get_context(context_id)
    if not context:
        raise HTTPException(status_code=500, detail=f"context '{context_id}' missing")

    if provider_override:
        await database.update_chat(ua_chat_id, provider=provider_override)
        log.info("Chat %s provider set to '%s' via Telegram flag", ua_chat_id, provider_override)

    prompt = req.text
    if req.file_paths:
        prompt = prompt + "\n\nAttached files:\n" + "\n".join(req.file_paths)

    _cleanup_old_runs()

    run_id = uuid.uuid4().hex[:12]
    state = RunState(
        run_id=run_id,
        status="running",
        ua_chat_id=ua_chat_id,
        context_id=context_id,
        telegram_chat_id=req.telegram_chat_id,
        telegram_topic_id=req.telegram_topic_id,
    )
    _run_store[run_id] = state

    runner = _make_background_runner(
        run_id=run_id,
        ua_chat_id=ua_chat_id,
        context_id=context_id,
        context=context,
        prompt=prompt,
        req=req,
    )

    # Launch background task — runs under the per-chat lock to serialize turns
    async def queued_runner():
        await turn_queue.run_queued(ua_chat_id, runner)

    asyncio.create_task(queued_runner())

    log.info("Turn accepted: run_id=%s chat=%s ctx=%s", run_id, ua_chat_id, context_id)
    return TurnAcceptedResponse(
        run_id=run_id,
        ua_chat_id=ua_chat_id,
        context_id=context_id,
    )


@router.get("/turn/{run_id}")
async def turn_status(run_id: str) -> TurnStatusResponse:
    """Poll for turn results. Returns current status + any collected messages."""
    state = _run_store.get(run_id)
    if state is None:
        raise HTTPException(status_code=404, detail="run not found")

    return TurnStatusResponse(
        run_id=state.run_id,
        status=state.status,
        ua_chat_id=state.ua_chat_id,
        context_id=state.context_id,
        messages=list(state.messages),
        files=list(state.files),
        needs_approval=state.needs_approval,
        approval_url=state.approval_url,
        error=state.error,
    )


# ── Session management (unchanged) ─────────────────────────────────

@router.post("/session/reset")
async def reset_session(
    telegram_chat_id: int, telegram_topic_id: Optional[int] = None
):
    await database.delete_telegram_session(telegram_chat_id, telegram_topic_id)
    return {"ok": True}


@router.post("/session/switch")
async def switch_session(
    telegram_chat_id: int,
    context_id: str,
    telegram_topic_id: Optional[int] = None,
):
    ctx = get_context(context_id)
    if not ctx:
        raise HTTPException(404, f"Context '{context_id}' not found")
    await database.delete_telegram_session(telegram_chat_id, telegram_topic_id)
    chat = await database.create_chat(context_id, source="telegram")
    await database.upsert_telegram_session(telegram_chat_id, telegram_topic_id, chat["id"], context_id)
    return {"ok": True, "context_id": context_id, "ua_chat_id": chat["id"]}


@router.post("/session/resume")
async def resume_session(
    telegram_chat_id: int,
    ua_chat_id: str,
    telegram_topic_id: Optional[int] = None,
):
    chat = await database.get_chat(ua_chat_id)
    if not chat:
        raise HTTPException(404, "Chat not found")
    await database.upsert_telegram_session(telegram_chat_id, telegram_topic_id, ua_chat_id, chat["context_id"])
    return {"ok": True, "context_id": chat["context_id"], "ua_chat_id": ua_chat_id}


@router.get("/chats")
async def list_internal_chats(context_id: Optional[str] = None, limit: int = 10):
    return await database.list_recent_chats(context_id, min(limit, 20))


@router.get("/contexts")
async def list_contexts_internal():
    return _ctx_mod.list_contexts()
