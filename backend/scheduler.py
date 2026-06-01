"""APScheduler integration — run scheduled prompts via Claude Code SDK."""

import asyncio
import logging
import os
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from contexts import get_context, CONTEXTS
from runtime import run_agent_turn
import database

logger = logging.getLogger("ua.scheduler")

scheduler = AsyncIOScheduler()

import json as _json
from pathlib import Path as _Path

PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "")

STATE_DIR = _Path(__file__).parent / "data" / "schedule_state"
STATE_DIR.mkdir(parents=True, exist_ok=True)


def _state_file(schedule_id: str) -> _Path:
    return STATE_DIR / f"{schedule_id}.json"


def _load_state(schedule_id: str) -> dict:
    path = _state_file(schedule_id)
    if not path.exists():
        return {}
    try:
        return _json.loads(path.read_text())
    except Exception as e:
        logger.warning(f"State file corrupted for {schedule_id}: {e}. Resetting.")
        return {}


async def _run_scheduled_task(schedule_id: str):
    """Execute a scheduled task — runs an agent turn with restricted permissions."""
    schedule = await database.get_schedule(schedule_id)

    if not schedule or not schedule.get("enabled"):
        return

    context = get_context(schedule["context_id"])
    if not context:
        logger.error(f"Context '{schedule['context_id']}' not found for schedule {schedule_id}")
        return

    # Create or find a dedicated chat for this schedule
    chat_title = f"[Scheduled] {schedule['name']}"
    chats = await database.list_chats(schedule["context_id"])
    chat = next((c for c in chats if c["title"] == chat_title), None)
    if not chat:
        chat = await database.create_chat(schedule["context_id"], chat_title, source="scheduled")
    chat_id = chat["id"]

    # Record the run start
    run = await database.create_schedule_run(schedule_id)
    run_id = run["id"]

    # Collect assistant text for summary
    collected_text: list[str] = []

    async def capture_event(event: dict):
        etype = event.get("type")
        if etype == "token":
            collected_text.append(event.get("text", ""))
        logger.debug(f"Scheduled event: {etype}")

    # Build augmented prompt
    state = _load_state(schedule_id)
    state_path_rel = f"data/schedule_state/{schedule_id}.json"
    injections = [
        f"Your persistent state file is at `{state_path_rel}` (relative to the backend cwd). "
        f"Current state JSON: {_json.dumps(state)}. "
        f"Read it before acting, and update it after to track what you have processed "
        f"(e.g. last-seen email IDs) so you do not re-process the same items."
    ]
    if schedule.get("notify_matrix_room"):
        room = schedule["notify_matrix_room"]
        msg_suffix = ""
        if PUBLIC_BASE_URL:
            msg_suffix = f" End the Matrix message with: 'Reply in the PWA to act: {PUBLIC_BASE_URL}/?chat={chat_id}'"
        injections.append(
            f"When done, send a concise summary of what you did (or what needs attention) "
            f"to Matrix room `{room}` via the Matrix MCP `send_message` tool.{msg_suffix}"
        )

    augmented_task = schedule["task"] + "\n\n---\n\n" + "\n\n".join(injections)

    try:
        await run_agent_turn(
            chat_id=chat_id,
            context=context,
            user_message=augmented_task,
            on_event=capture_event,
            is_scheduled=True,
        )
        summary = "".join(collected_text).strip()[:500] or None
        await database.finish_schedule_run(run_id, "success", summary=summary)
    except Exception as e:
        logger.exception(f"Scheduled task {schedule_id} failed")
        await database.finish_schedule_run(run_id, "error", error=str(e)[:500])
        return

    # Update last_run
    from datetime import datetime
    await database.update_schedule(schedule_id, last_run=datetime.now().isoformat())
    logger.info(f"Scheduled task '{schedule['name']}' completed")


def _parse_cron(cron_str: str) -> CronTrigger:
    """Parse '0 9 * * *' format into CronTrigger."""
    parts = cron_str.strip().split()
    if len(parts) != 5:
        raise ValueError(f"Invalid cron expression: {cron_str}")
    return CronTrigger(
        minute=parts[0], hour=parts[1],
        day=parts[2], month=parts[3], day_of_week=parts[4],
    )


async def load_schedules():
    """Load all enabled schedules from DB and register with APScheduler."""
    # Get all contexts' schedules
    for ctx in CONTEXTS:
        schedules = await database.list_schedules(ctx.id)
        for sched in schedules:
            if sched["enabled"]:
                try:
                    trigger = _parse_cron(sched["cron"])
                    scheduler.add_job(
                        _run_scheduled_task,
                        trigger=trigger,
                        args=[sched["id"]],
                        id=sched["id"],
                        replace_existing=True,
                    )
                    logger.info(f"Loaded schedule: {sched['name']} ({sched['cron']})")
                except Exception as e:
                    logger.error(f"Failed to load schedule {sched['id']}: {e}")


def add_schedule_job(schedule_id: str, cron: str):
    """Add or update a scheduled job."""
    try:
        trigger = _parse_cron(cron)
        scheduler.add_job(
            _run_scheduled_task,
            trigger=trigger,
            args=[schedule_id],
            id=schedule_id,
            replace_existing=True,
        )
    except Exception as e:
        logger.error(f"Failed to add schedule job {schedule_id}: {e}")


def remove_schedule_job(schedule_id: str):
    """Remove a scheduled job."""
    try:
        scheduler.remove_job(schedule_id)
    except Exception:
        pass  # Job may not exist


def start():
    scheduler.start()


def stop():
    scheduler.shutdown(wait=False)
