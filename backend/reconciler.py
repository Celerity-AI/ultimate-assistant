"""Workspace reconciler — materializes skill symlinks from workspace settings.

MCP servers and plugin settings are workspace-owned (written by bootstrap and
maintained by the workspace's settings.json). This module only handles skill
symlinks so that toggling a skill in the UI takes effect immediately.
"""

import logging
import os
from pathlib import Path

from contexts import ContextConfig, CONTEXTS

logger = logging.getLogger("ua.reconciler")

CLAUDE_CONFIG_DIR = Path(os.path.expanduser(
    os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude")
))
PLUGINS_DIR = CLAUDE_CONFIG_DIR / "plugins" / "cache"
CUSTOM_SKILLS_DIR = Path(__file__).parent / "data" / "skills"

SKILLS_DIRS: list[Path] = []


def _build_skills_dirs() -> list[Path]:
    """Collect all skills/<name>/ parent directories from installed plugins."""
    dirs = []
    if PLUGINS_DIR.exists():
        for source_dir in PLUGINS_DIR.iterdir():
            if not source_dir.is_dir() or source_dir.name.startswith("temp_"):
                continue
            for plugin_dir in source_dir.iterdir():
                if not plugin_dir.is_dir():
                    continue
                version_dirs = [d for d in plugin_dir.iterdir() if d.is_dir()]
                if not version_dirs:
                    continue
                latest = sorted(version_dirs, key=lambda d: d.name, reverse=True)[0]
                skills_root = latest / "skills"
                if skills_root.is_dir():
                    dirs.append(skills_root)
    return dirs


def _find_skill_path(name: str) -> Path | None:
    """Return the global skill directory for the given skill name, or None."""
    for skills_root in SKILLS_DIRS:
        candidate = skills_root / name
        if candidate.is_dir():
            return candidate
    return None


def reconcile_context(ctx: ContextConfig) -> None:
    """Materialize skill symlinks this workspace has enabled.

    Skills to enable are listed in <workspace>/.claude/settings.json under
    uaEnabledSkills (a UA-specific key — Claude Code ignores unknown keys).
    """
    from workspace_config import read_settings

    workspace = Path(ctx.workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    settings = read_settings(workspace)
    desired = set(settings.get("uaEnabledSkills", []))

    skills_dir = workspace / ".claude" / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)

    for entry in list(skills_dir.iterdir()):
        if entry.is_symlink() and (entry.name not in desired or not entry.resolve().exists()):
            entry.unlink()
            logger.debug("[%s] removed stale skill symlink: %s", ctx.id, entry.name)

    for name in desired:
        link = skills_dir / name
        if link.exists() or link.is_symlink():
            continue
        target = _find_skill_path(name)
        if target is None:
            logger.warning("[%s] skill '%s' not found in pool", ctx.id, name)
            continue
        link.symlink_to(target)
        logger.debug("[%s] created skill symlink: %s -> %s", ctx.id, name, target)


def reconcile_all() -> None:
    """Reconcile all loaded contexts. Called on startup."""
    global SKILLS_DIRS
    SKILLS_DIRS = _build_skills_dirs()
    if CUSTOM_SKILLS_DIR.exists():
        SKILLS_DIRS.append(CUSTOM_SKILLS_DIR)
    for ctx in CONTEXTS:
        try:
            reconcile_context(ctx)
            logger.info(f"Reconciled context '{ctx.id}'")
        except Exception as e:
            logger.error(f"Failed to reconcile context '{ctx.id}': {e}")
