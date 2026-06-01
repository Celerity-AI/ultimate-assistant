"""Context registry — loads context definitions from contexts/*/context.json."""

import json
import logging
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("ua.contexts")

CONTEXTS_DIR = Path(__file__).parent.parent / "contexts"


@dataclass
class ContextConfig:
    id: str
    name: str
    color: str
    workspace: str
    model: str | None = None
    description: str | None = None
    telegram_topic: str | None = None
    telegram_topic_id: int | None = None
    hidden: bool = False

    @property
    def claude_md_path(self) -> Path:
        return Path(self.workspace) / "CLAUDE.md"

    @property
    def memory_dir(self) -> Path:
        return CONTEXTS_DIR / self.id / "memory"

    @property
    def memory_md(self) -> Path:
        return self.memory_dir / "MEMORY.md"


def _load_contexts() -> list[ContextConfig]:
    all_contexts = []
    if not CONTEXTS_DIR.exists():
        logger.warning(f"Contexts directory not found: {CONTEXTS_DIR}")
        return all_contexts

    for ctx_dir in sorted(CONTEXTS_DIR.iterdir()):
        config_path = ctx_dir / "context.json"
        if not ctx_dir.is_dir() or not config_path.exists():
            continue
        try:
            data = json.loads(config_path.read_text())
            if "workspace" not in data:
                logger.error(f"Skipping context '{ctx_dir.name}': context.json is missing required 'workspace' field")
                continue
            ctx = ContextConfig(
                id=ctx_dir.name,
                name=data.get("name", ctx_dir.name.title()),
                color=data.get("color", "#6B7280"),
                workspace=data["workspace"],
                model=data.get("model"),
                description=data.get("description"),
                telegram_topic=data.get("telegram_topic"),
                telegram_topic_id=data.get("telegram_topic_id"),
                hidden=data.get("hidden", False),
            )
            all_contexts.append(ctx)
            logger.info(f"Loaded context '{ctx.id}': {ctx.name} (workspace: {ctx.workspace}, hidden: {ctx.hidden})")
        except Exception as e:
            logger.error(f"Failed to load context from {config_path}: {e}")

    return all_contexts


_ALL_CONTEXTS: list[ContextConfig] = _load_contexts()
# Visible contexts (shown in PWA sidebar, Telegram routing, etc.)
CONTEXTS: list[ContextConfig] = [c for c in _ALL_CONTEXTS if not c.hidden]
# Full map including hidden contexts (accessible via API but not listed)
CONTEXT_MAP: dict[str, ContextConfig] = {c.id: c for c in _ALL_CONTEXTS}


def get_context(context_id: str) -> ContextConfig | None:
    return CONTEXT_MAP.get(context_id)


def list_contexts() -> list[dict]:
    return [
        {"id": c.id, "name": c.name, "color": c.color, "telegram_topic": c.telegram_topic}
        for c in CONTEXTS
    ]
