"""FastAPI server — REST API + WebSocket for Ultimate Assistant."""

import os
import json
import asyncio
import logging
import time
import re
import jwt
from pathlib import Path
from contextlib import asynccontextmanager
from typing import List

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect, Query, Depends, Request, UploadFile, File as FastAPIFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, JSONResponse, StreamingResponse
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from auth import authenticate, verify_token, get_current_user
from contexts import list_contexts, get_context, CONTEXTS_DIR, CONTEXTS, CONTEXT_MAP
import database
import router
import scheduler
from internal_api import router as internal_router
from provider_settings import get_global_provider, set_global_provider, list_providers
from reconciler import reconcile_all

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("ua.server")

CLAUDE_CONFIG_DIR = Path(os.path.expanduser(
    os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude")
))
PLUGINS_DIR = CLAUDE_CONFIG_DIR / "plugins" / "cache"
CUSTOM_SKILLS_DIR = Path(__file__).parent / "data" / "skills"
CUSTOM_SKILLS_DIR.mkdir(parents=True, exist_ok=True)

# ── Lifespan ──

@asynccontextmanager
async def lifespan(app: FastAPI):
    await database.init_db()
    await scheduler.load_schedules()
    scheduler.start()
    await run_in_threadpool(reconcile_all)
    logger.info("UA server started")
    try:
        yield
    finally:
        scheduler.stop()


app = FastAPI(title="Ultimate Assistant", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(internal_router)


@app.middleware("http")
async def restrict_internal_to_localhost(request: Request, call_next):
    if request.url.path.startswith("/internal/"):
        host = request.client.host if request.client else ""
        if host not in ("127.0.0.1", "::1", "localhost", "testclient"):
            return JSONResponse({"detail": "forbidden"}, status_code=403)
    return await call_next(request)


# ── Auth ──

class LoginRequest(BaseModel):
    username: str
    password: str


@app.post("/api/auth/login")
async def login(req: LoginRequest):
    token = authenticate(req.username, req.password)
    return {"token": token}


# ── Jobs dashboard auth (long-lived cookie gating /jobs/ in nginx) ──

JOBS_AUTH_PASSWORD = os.environ.get("JOBS_AUTH_PASSWORD", "")
JOBS_AUTH_TOKEN = os.environ.get("JOBS_AUTH_TOKEN", "")


class JobsAuthRequest(BaseModel):
    password: str


@app.post("/api/jobs-auth")
async def jobs_auth(req: JobsAuthRequest):
    if not JOBS_AUTH_PASSWORD or not JOBS_AUTH_TOKEN:
        raise HTTPException(500, "jobs auth not configured")
    if req.password != JOBS_AUTH_PASSWORD:
        raise HTTPException(401, "invalid password")
    response = JSONResponse({"ok": True})
    response.set_cookie(
        key="jobs_auth",
        value=JOBS_AUTH_TOKEN,
        max_age=365 * 24 * 3600,
        path="/jobs",
        secure=True,
        httponly=True,
        samesite="lax",
    )
    return response


# ── Contexts ──

@app.get("/api/contexts")
async def get_contexts(user: str = Depends(get_current_user)):
    return list_contexts()


# ── Chats ──

@app.get("/api/contexts/{context_id}/chats")
async def get_chats(context_id: str, limit: int = 50, offset: int = 0,
                    user: str = Depends(get_current_user)):
    ctx = get_context(context_id)
    if not ctx:
        raise HTTPException(404, "Context not found")
    return await database.list_chats(context_id, limit, offset)


@app.post("/api/contexts/{context_id}/chats")
async def create_chat(context_id: str, user: str = Depends(get_current_user)):
    ctx = get_context(context_id)
    if not ctx:
        raise HTTPException(404, "Context not found")
    return await database.create_chat(context_id)


@app.delete("/api/chats/{chat_id}")
async def delete_chat(chat_id: str, user: str = Depends(get_current_user)):
    deleted = await database.delete_chat(chat_id)
    if not deleted:
        raise HTTPException(404, "Chat not found")
    return {"ok": True}


@app.get("/api/chats/{chat_id}/messages")
async def get_messages(chat_id: str, limit: int = 200, offset: int = 0,
                       user: str = Depends(get_current_user)):
    return await database.list_messages(chat_id, limit, offset)


@app.get("/api/chats/{chat_id}/settings")
async def get_chat_settings(chat_id: str, user: str = Depends(get_current_user)):
    chat = await database.get_chat(chat_id)
    if not chat:
        raise HTTPException(404, "Chat not found")
    mcp_raw = chat.get("mcp_servers")
    mcp_ids = None
    if mcp_raw is not None:
        try:
            mcp_ids = json.loads(mcp_raw)
        except Exception:
            mcp_ids = None
    return {
        "model": chat.get("model"),
        "thinking_effort": chat.get("thinking_effort"),
        "mcp_servers": mcp_ids,
        "provider": chat.get("provider"),
        "inherited": {
            "model": chat.get("model") is None,
            "thinking_effort": chat.get("thinking_effort") is None,
            "mcp_servers": mcp_raw is None,
            "provider": chat.get("provider") is None,
        },
    }


VALID_EFFORT = {"low", "medium", "high", "max"}


@app.put("/api/chats/{chat_id}/settings")
async def put_chat_settings(chat_id: str, request: Request,
                            user: str = Depends(get_current_user)):
    chat = await database.get_chat(chat_id)
    if not chat:
        raise HTTPException(404, "Chat not found")

    # Manual JSON parsing so we distinguish "omitted" from "null"
    raw = await request.json()
    if not isinstance(raw, dict):
        raise HTTPException(422, "Body must be an object")

    updates: dict = {}
    if "model" in raw:
        val = raw["model"]
        if val is not None and not isinstance(val, str):
            raise HTTPException(422, "model must be string or null")
        updates["model"] = val
    if "thinking_effort" in raw:
        val = raw["thinking_effort"]
        if val is not None and val not in VALID_EFFORT:
            raise HTTPException(422, f"thinking_effort must be one of {sorted(VALID_EFFORT)} or null")
        updates["thinking_effort"] = val
    # mcp_servers is handled by A+B's endpoint; we accept it here too for convenience
    if "mcp_servers" in raw:
        val = raw["mcp_servers"]
        if val is not None and not (isinstance(val, list) and all(isinstance(x, str) for x in val)):
            raise HTTPException(422, "mcp_servers must be list[str] or null")
        updates["mcp_servers"] = json.dumps(val) if val is not None else None

    if "provider" in raw:
        val = raw["provider"]
        if val is not None and not isinstance(val, str):
            raise HTTPException(422, "provider must be string or null")
        updates["provider"] = val

    if updates:
        mcp_update = updates.pop("mcp_servers", "__skip__")
        if updates:
            await database.update_chat(chat_id, **updates)
        if mcp_update != "__skip__":
            # Direct write — requires A+B's mcp_servers column. Ignore if absent.
            import aiosqlite
            try:
                async with aiosqlite.connect(database.DB_PATH) as db:
                    await db.execute(
                        "UPDATE chats SET mcp_servers = ? WHERE id = ?",
                        (mcp_update, chat_id),
                    )
                    await db.commit()
            except aiosqlite.OperationalError:
                logger.warning("mcp_servers column not present (A+B not yet merged); ignoring write")

    return {"ok": True}


@app.put("/api/chats/{chat_id}/provider")
async def put_chat_provider(chat_id: str, request: Request,
                           user: str = Depends(get_current_user)):
    chat = await database.get_chat(chat_id)
    if not chat:
        raise HTTPException(404, "Chat not found")

    body = await request.json()
    if "provider" not in body:
        raise HTTPException(422, "Missing 'provider' field")
    provider = body["provider"]

    if provider is not None and not isinstance(provider, str):
        raise HTTPException(422, "provider must be string or null")

    await database.update_chat(chat_id, provider=provider)
    return {"ok": True}


@app.get("/api/chats/{chat_id}/status")
async def get_chat_status(chat_id: str, user: str = Depends(get_current_user)):
    chat = await database.get_chat(chat_id)
    if not chat:
        raise HTTPException(404, "Chat not found")
    stats_raw = chat.get("last_turn_stats")
    stats = None
    if stats_raw:
        try:
            stats = json.loads(stats_raw)
        except Exception:
            stats = None
    return {
        "model": chat.get("model"),
        "session_id": chat.get("session_id"),
        "total_cost_usd": chat.get("total_cost_usd") or 0.0,
        "last_turn_stats": stats,
    }


# ── Files ──

def _safe_workspace_path(context_id: str, relative_path: str) -> Path:
    """Resolve a path within the context workspace, preventing traversal."""
    ctx = get_context(context_id)
    if not ctx:
        raise HTTPException(404, "Context not found")
    workspace = Path(ctx.workspace)
    resolved = (workspace / relative_path).resolve()
    if not str(resolved).startswith(str(workspace.resolve())):
        raise HTTPException(403, "Path traversal not allowed")
    return resolved


@app.get("/api/files/{context_id}")
async def browse_files(context_id: str, path: str = "",
                       user: str = Depends(get_current_user)):
    target = _safe_workspace_path(context_id, path)
    if not target.exists():
        raise HTTPException(404, "Path not found")
    if not target.is_dir():
        raise HTTPException(400, "Not a directory")

    entries = []
    for item in sorted(target.iterdir()):
        # Skip hidden files and common noise
        if item.name.startswith(".") or item.name in ("node_modules", "__pycache__", ".venv", ".git"):
            continue
        entries.append({
            "name": item.name,
            "type": "directory" if item.is_dir() else "file",
            "size": item.stat().st_size if item.is_file() else None,
        })
    return entries


@app.get("/api/files/{context_id}/read")
async def read_file(context_id: str, path: str = Query(...),
                    user: str = Depends(get_current_user)):
    target = _safe_workspace_path(context_id, path)
    if not target.is_file():
        raise HTTPException(404, "File not found")
    # Limit to 500KB
    if target.stat().st_size > 500_000:
        raise HTTPException(413, "File too large (max 500KB)")
    try:
        content = target.read_text(errors="replace")
    except Exception:
        raise HTTPException(400, "Cannot read file as text")
    return {"path": path, "content": content}


@app.get("/api/files/{context_id}/download")
async def download_file(context_id: str, path: str = Query(...),
                        token: str = Query(None), request: Request = None,
                        user: str = None):
    # Accept token from query param (for img/iframe src) or header
    auth = request.headers.get("Authorization", "") if request else ""
    if auth.startswith("Bearer "):
        user = verify_token(auth[7:])
    elif token:
        user = verify_token(token)
    else:
        raise HTTPException(401, "Missing token")
    target = _safe_workspace_path(context_id, path)
    if not target.is_file():
        raise HTTPException(404, "File not found")

    stat = target.stat()
    etag = f'"{stat.st_mtime_ns}-{stat.st_size}"'
    if_none_match = request.headers.get("if-none-match") if request else None
    if if_none_match == etag:
        return Response(status_code=304, headers={"ETag": etag})

    return FileResponse(
        target,
        filename=target.name,
        headers={
            "ETag": etag,
            "Cache-Control": "private, max-age=86400",
        },
    )


@app.get("/api/files/{context_id}/thumbnail")
async def get_thumbnail(
    context_id: str,
    path: str = Query(...),
    size: int = Query(512),
    token: str = Query(None),
    request: Request = None,
):
    import thumbnails as thumb_mod
    # Same dual auth pattern as download_file
    user: str | None = None
    auth = request.headers.get("Authorization", "") if request else ""
    if auth.startswith("Bearer "):
        user = verify_token(auth[7:])
    elif token:
        user = verify_token(token)
    if not user:
        raise HTTPException(401, "Missing or invalid token")

    if size not in thumb_mod.ALLOWED_SIZES:
        raise HTTPException(400, f"size must be one of {sorted(thumb_mod.ALLOWED_SIZES)}")

    target = _safe_workspace_path(context_id, path)
    if not target.is_file():
        raise HTTPException(404, "File not found")

    ext = target.suffix.lower()
    if ext not in thumb_mod.IMAGE_EXTS and ext not in thumb_mod.PDF_EXTS:
        raise HTTPException(415, "Not thumbnailable")

    try:
        cached = await run_in_threadpool(thumb_mod.get_or_make_thumb, target, size)
    except thumb_mod.UnsupportedSourceError:
        raise HTTPException(415, "Not thumbnailable")
    except thumb_mod.ThumbnailGenerationError as e:
        raise HTTPException(422, str(e))

    etag = f'"{cached.stem}"'
    return FileResponse(
        cached,
        media_type="image/webp",
        headers={
            "Cache-Control": "private, max-age=604800, immutable",
            "ETag": etag,
        },
    )


class SaveFileRequest(BaseModel):
    path: str
    content: str


@app.put("/api/files/{context_id}/save")
async def save_file(context_id: str, req: SaveFileRequest,
                    user: str = Depends(get_current_user)):
    target = _safe_workspace_path(context_id, req.path)
    if not target.parent.exists():
        raise HTTPException(404, "Parent directory not found")
    # Limit to 2MB
    if len(req.content.encode()) > 2_000_000:
        raise HTTPException(413, "Content too large (max 2MB)")
    try:
        target.write_text(req.content)
    except Exception as e:
        raise HTTPException(500, f"Failed to save file: {e}")
    return {"ok": True, "path": req.path}


@app.get("/api/files/{context_id}/tree")
async def file_tree(context_id: str, path: str = "", depth: int = 3,
                    user: str = Depends(get_current_user)):
    """Recursive file tree for the workspace."""
    target = _safe_workspace_path(context_id, path)
    if not target.exists() or not target.is_dir():
        raise HTTPException(404, "Directory not found")

    SKIP = {".git", "node_modules", "__pycache__", ".venv", ".next", "dist", ".cache", ".DS_Store"}

    def build_tree(dir_path: Path, current_depth: int) -> list[dict]:
        if current_depth <= 0:
            return []
        entries = []
        try:
            for item in sorted(dir_path.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
                if item.name in SKIP or item.name.startswith("."):
                    continue
                node = {"name": item.name, "path": str(item.relative_to(_safe_workspace_path(context_id, "")))}
                if item.is_dir():
                    node["type"] = "directory"
                    node["children"] = build_tree(item, current_depth - 1)
                else:
                    node["type"] = "file"
                    node["size"] = item.stat().st_size
                entries.append(node)
        except PermissionError:
            pass
        return entries

    return build_tree(target, depth)


class SearchRequest(BaseModel):
    query: str
    search_content: bool = False
    max_results: int = 50


@app.post("/api/files/{context_id}/search")
async def search_files(context_id: str, req: SearchRequest,
                       user: str = Depends(get_current_user)):
    """Search files by name or content using find/grep."""
    import subprocess
    ctx = get_context(context_id)
    if not ctx:
        raise HTTPException(404, "Context not found")
    workspace = Path(ctx.workspace)
    if not workspace.exists():
        return []

    results = []
    try:
        if req.search_content:
            proc = subprocess.run(
                ["grep", "-rl", "--include=*", "-m", "1",
                 "--exclude-dir=node_modules", "--exclude-dir=.git",
                 "--exclude-dir=__pycache__", "--exclude-dir=.venv",
                 "--exclude-dir=dist", "--exclude-dir=.next",
                 req.query, str(workspace)],
                capture_output=True, text=True, timeout=10,
            )
            for line in proc.stdout.strip().split("\n"):
                if line and len(results) < req.max_results:
                    try:
                        rel = str(Path(line).relative_to(workspace))
                        results.append({"path": rel, "type": "file"})
                    except ValueError:
                        pass
        else:
            proc = subprocess.run(
                ["find", str(workspace),
                 "-not", "-path", "*/node_modules/*",
                 "-not", "-path", "*/.git/*",
                 "-not", "-path", "*/__pycache__/*",
                 "-not", "-path", "*/.venv/*",
                 "-not", "-path", "*/dist/*",
                 "-iname", f"*{req.query}*",
                 "-maxdepth", "8"],
                capture_output=True, text=True, timeout=10,
            )
            for line in proc.stdout.strip().split("\n"):
                if line and len(results) < req.max_results:
                    try:
                        p = Path(line)
                        rel = str(p.relative_to(workspace))
                        results.append({
                            "path": rel,
                            "type": "directory" if p.is_dir() else "file",
                        })
                    except ValueError:
                        pass
    except subprocess.TimeoutExpired:
        pass
    except FileNotFoundError:
        raise HTTPException(500, "Search tools not available on server")

    return results


class CreateFileRequest(BaseModel):
    path: str
    is_directory: bool = False
    content: str = ""


@app.post("/api/files/{context_id}/create")
async def create_file(context_id: str, req: CreateFileRequest,
                      user: str = Depends(get_current_user)):
    target = _safe_workspace_path(context_id, req.path)
    if target.exists():
        raise HTTPException(409, "Path already exists")
    if not target.parent.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
    if req.is_directory:
        target.mkdir(parents=True, exist_ok=True)
    else:
        target.write_text(req.content)
    return {"ok": True, "path": req.path}


class RenameRequest(BaseModel):
    old_path: str
    new_path: str


@app.post("/api/files/{context_id}/rename")
async def rename_file(context_id: str, req: RenameRequest,
                      user: str = Depends(get_current_user)):
    source = _safe_workspace_path(context_id, req.old_path)
    dest = _safe_workspace_path(context_id, req.new_path)
    if not source.exists():
        raise HTTPException(404, "Source not found")
    if dest.exists():
        raise HTTPException(409, "Destination already exists")
    dest.parent.mkdir(parents=True, exist_ok=True)
    source.rename(dest)
    return {"ok": True, "path": req.new_path}


class DeleteRequest(BaseModel):
    path: str


@app.delete("/api/files/{context_id}/delete")
async def delete_file_endpoint(context_id: str, req: DeleteRequest,
                               user: str = Depends(get_current_user)):
    target = _safe_workspace_path(context_id, req.path)
    if not target.exists():
        raise HTTPException(404, "Path not found")
    if target.is_dir():
        import shutil
        shutil.rmtree(target)
    else:
        target.unlink()
    return {"ok": True}


@app.post("/api/sync")
async def trigger_sync(user: str = Depends(get_current_user)):
    """Trigger bidirectional rclone sync for all contexts."""
    import subprocess
    vps_dir = "/root/ultimate-assistant"
    local_host = os.environ.get("UA_LOCAL_HOST", "")
    if not local_host:
        raise HTTPException(400, "UA_LOCAL_HOST not configured — sync not available")
    try:
        proc = subprocess.run(
            ["rclone", "bisync",
             f"{vps_dir}/contexts/",
             f"{local_host}:{vps_dir}/contexts/",
             "--create-empty-src-dirs",
             "--no-cleanup"],
            capture_output=True, text=True, timeout=60,
        )
        return {"ok": True, "output": proc.stdout[-500:] if proc.stdout else "", "error": proc.stderr[-500:] if proc.stderr else ""}
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "Sync timed out")
    except FileNotFoundError:
        raise HTTPException(500, "rclone not installed on server")


class McpEntryBody(BaseModel):
    command: str
    args: list[str] = []
    env: dict[str, str] = {}


class ContextSkillsBody(BaseModel):
    enabled_skills: list[str]


def _strip_quotes(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        return s[1:-1]
    return s


def _parse_skill_frontmatter(text: str) -> dict:
    """Extract name and description from skill markdown frontmatter."""
    if not text.startswith("---"):
        return {}
    end = text.find("---", 3)
    if end == -1:
        return {}
    result = {}
    for line in text[3:end].splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            result[k.strip()] = _strip_quotes(v)
    return result


def _scan_commands(commands_dir: Path) -> list[dict]:
    """Return slash command entries from a .claude/commands/ directory."""
    if not commands_dir.exists():
        return []
    entries = []
    for item in sorted(commands_dir.iterdir()):
        if item.is_dir():
            md_files = [f for f in item.iterdir() if f.suffix == ".md" and not f.name.startswith(".")]
            if md_files:
                entries.append({"name": item.name, "description": "", "plugin": "commands", "native": True})
        elif item.suffix == ".md":
            entries.append({"name": item.stem, "description": "", "plugin": "commands", "native": True})
    return entries


def _iter_plugin_versions(plugins_dir: Path):
    """Yield (source_name, plugin_name, version_dir) for latest version of each plugin.
    Matches layout: <plugins>/<source>/<plugin>/<version>/ .
    """
    if not plugins_dir.exists():
        return
    for source_dir in plugins_dir.iterdir():
        if not source_dir.is_dir() or source_dir.name.startswith("temp_"):
            continue
        for plugin_dir in source_dir.iterdir():
            if not plugin_dir.is_dir():
                continue
            version_dirs = [d for d in plugin_dir.iterdir() if d.is_dir()]
            if not version_dirs:
                continue
            latest = sorted(version_dirs, key=lambda d: d.name, reverse=True)[0]
            yield source_dir.name, plugin_dir.name, latest


@app.get("/api/plugins")
async def list_plugins(user: str = Depends(get_current_user)):
    """List installed Claude Code plugins by scanning <plugins>/<source>/<name>/<version>/.claude-plugin/plugin.json."""
    plugins = []
    for source_name, plugin_name, version_dir in _iter_plugin_versions(PLUGINS_DIR):
        manifest_path = version_dir / ".claude-plugin" / "plugin.json"
        if not manifest_path.exists():
            continue
        try:
            manifest = json.loads(manifest_path.read_text())
        except (json.JSONDecodeError, ValueError):
            continue
        plugins.append({
            "name": manifest.get("name", plugin_name),
            "version": manifest.get("version", version_dir.name),
            "source": source_name,
            "status": "active",
        })
    return plugins


@app.get("/api/skills")
async def list_skills(user: str = Depends(get_current_user)):
    """List all skills: custom registry + installed plugins + global commands."""
    skills = []
    seen: set[str] = set()

    # 1. Custom skills registry
    for skill_dir in sorted(CUSTOM_SKILLS_DIR.iterdir()) if CUSTOM_SKILLS_DIR.exists() else []:
        if not skill_dir.is_dir():
            continue
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.exists():
            continue
        name = skill_dir.name
        seen.add(name)
        try:
            fm = _parse_skill_frontmatter(skill_md.read_text())
        except Exception:
            fm = {}
        skills.append({
            "name": fm.get("name", name),
            "description": fm.get("description", ""),
            "plugin": "custom",
            "custom": True,
        })

    # 2. Installed plugin skills
    for source_name, plugin_name, version_dir in _iter_plugin_versions(PLUGINS_DIR):
        skills_root = version_dir / "skills"
        if not skills_root.exists():
            continue
        for skill_dir in skills_root.iterdir():
            if not skill_dir.is_dir():
                continue
            skill_md = skill_dir / "SKILL.md"
            if not skill_md.exists():
                continue
            name = skill_dir.name
            if name in seen:
                continue
            seen.add(name)
            try:
                fm = _parse_skill_frontmatter(skill_md.read_text())
            except (json.JSONDecodeError, ValueError):
                fm = {}
            skills.append({
                "name": fm.get("name", name),
                "description": fm.get("description", ""),
                "plugin": plugin_name,
            })

    # 3. Global commands
    for cmd in _scan_commands(CLAUDE_CONFIG_DIR / "commands"):
        if cmd["name"] not in seen:
            seen.add(cmd["name"])
            skills.append(cmd)
    return skills


class SkillRegistryBody(BaseModel):
    name: str
    description: str = ""
    content: str = ""


@app.get("/api/skills/registry")
async def list_skills_registry(user: str = Depends(get_current_user)):
    """List all custom skills in the registry."""
    result = []
    for skill_dir in sorted(CUSTOM_SKILLS_DIR.iterdir()) if CUSTOM_SKILLS_DIR.exists() else []:
        if not skill_dir.is_dir():
            continue
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.exists():
            continue
        raw = skill_md.read_text()
        fm = _parse_skill_frontmatter(raw)
        # Extract body after frontmatter
        body = raw
        if raw.startswith("---"):
            end = raw.find("---", 3)
            if end != -1:
                body = raw[end + 3:].lstrip("\n")
        result.append({
            "name": skill_dir.name,
            "description": fm.get("description", ""),
            "content": body,
        })
    return result


def _write_skill(name: str, description: str, content: str) -> None:
    skill_dir = CUSTOM_SKILLS_DIR / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    frontmatter = f"---\nname: {name}\ndescription: {description}\n---\n\n"
    (skill_dir / "SKILL.md").write_text(frontmatter + content)


@app.post("/api/skills/registry")
async def create_skill(body: SkillRegistryBody, user: str = Depends(get_current_user)):
    name = body.name.strip().replace(" ", "-")
    if not name:
        raise HTTPException(422, "name is required")
    if (CUSTOM_SKILLS_DIR / name).exists():
        raise HTTPException(409, f"Skill '{name}' already exists")
    _write_skill(name, body.description, body.content)
    from reconciler import reconcile_all as _reconcile
    await run_in_threadpool(_reconcile)
    return {"ok": True}


@app.put("/api/skills/registry/{name}")
async def update_skill(name: str, body: SkillRegistryBody, user: str = Depends(get_current_user)):
    skill_dir = CUSTOM_SKILLS_DIR / name
    if not skill_dir.exists():
        raise HTTPException(404, f"Skill '{name}' not found")
    _write_skill(name, body.description, body.content)
    return {"ok": True}


@app.delete("/api/skills/registry/{name}")
async def delete_skill(name: str, user: str = Depends(get_current_user)):
    import shutil
    skill_dir = CUSTOM_SKILLS_DIR / name
    if not skill_dir.exists():
        raise HTTPException(404, f"Skill '{name}' not found")
    shutil.rmtree(skill_dir)
    from reconciler import reconcile_all as _reconcile
    await run_in_threadpool(_reconcile)
    return {"ok": True}


@app.get("/api/contexts/{context_id}/skills")
async def get_context_skills(context_id: str, user: str = Depends(get_current_user)):
    ctx = get_context(context_id)
    if not ctx:
        raise HTTPException(404, "Context not found")
    workspace_commands = _scan_commands(Path(ctx.workspace) / ".claude" / "commands")
    from workspace_config import read_settings
    settings = read_settings(Path(ctx.workspace))
    enabled_skills = settings.get("uaEnabledSkills", [])
    return {"enabled_skills": enabled_skills, "native_commands": workspace_commands}


@app.put("/api/contexts/{context_id}/skills")
async def update_context_skills(context_id: str, body: ContextSkillsBody,
                                 user: str = Depends(get_current_user)):
    ctx = get_context(context_id)
    if not ctx:
        raise HTTPException(404, "Context not found")
    from workspace_config import read_settings, write_settings
    workspace = Path(ctx.workspace)
    settings = read_settings(workspace)
    settings["uaEnabledSkills"] = body.enabled_skills
    write_settings(workspace, settings)
    from reconciler import reconcile_context as _reconcile_ctx
    await run_in_threadpool(_reconcile_ctx, ctx)
    return {"ok": True}


@app.get("/api/contexts/{context_id}/config")
async def get_context_config(context_id: str, user: str = Depends(get_current_user)):
    ctx = get_context(context_id)
    if not ctx:
        raise HTTPException(404, "Context not found")
    return {
        "id": ctx.id,
        "name": ctx.name,
        "color": ctx.color,
        "workspace": ctx.workspace,
        "model": ctx.model,
        "description": ctx.description,
    }


# ── Settings Overview ──

@app.get("/api/settings/overview")
async def get_settings_overview(user: str = Depends(get_current_user)):
    """Single payload for the full settings page."""
    from contexts import CONTEXTS

    context_list = []
    for ctx in CONTEXTS:
        context_list.append({
            "id": ctx.id,
            "name": ctx.name,
            "color": ctx.color,
            "workspace": ctx.workspace,
            "model": ctx.model,
            "description": ctx.description,
        })

    plugins_resp = await list_plugins(user=user)

    return {
        "contexts": context_list,
        "plugins": plugins_resp,
    }


# ── Force Reconcile ──

@app.post("/api/contexts/{context_id}/reconcile")
async def force_reconcile(context_id: str, user: str = Depends(get_current_user)):
    from reconciler import reconcile_context
    ctx = get_context(context_id)
    if not ctx:
        raise HTTPException(404, "Context not found")
    await run_in_threadpool(reconcile_context, ctx)
    return {"ok": True}


# ── Provider Settings ──

class ProviderBody(BaseModel):
    provider: str


@app.get("/api/settings/provider")
async def get_global_provider_setting(user: str = Depends(get_current_user)):
    return {
        "provider": get_global_provider(),
        "providers": list_providers(),
    }


@app.put("/api/settings/provider")
async def put_global_provider_setting(body: ProviderBody, user: str = Depends(get_current_user)):
    try:
        set_global_provider(body.provider)
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(422, str(e))


# ── CLAUDE.md read/write ──

class ClaudeMdBody(BaseModel):
    content: str


@app.get("/api/contexts/{context_id}/claude-md")
async def get_claude_md(context_id: str, user: str = Depends(get_current_user)):
    ctx = get_context(context_id)
    if not ctx:
        raise HTTPException(404, "Context not found")
    p = ctx.claude_md_path
    content = p.read_text() if p.exists() else ""
    return {"content": content}


@app.put("/api/contexts/{context_id}/claude-md")
async def put_claude_md(context_id: str, body: ClaudeMdBody,
                        user: str = Depends(get_current_user)):
    ctx = get_context(context_id)
    if not ctx:
        raise HTTPException(404, "Context not found")
    p = ctx.claude_md_path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body.content)
    return {"ok": True}


# ── Workspace MCP config & Permissions ──

@app.get("/api/contexts/{context_id}/mcp-config")
async def get_workspace_mcp(context_id: str, user: str = Depends(get_current_user)):
    ctx = get_context(context_id)
    if not ctx:
        raise HTTPException(404, "Context not found")
    from workspace_config import read_mcp_config
    return read_mcp_config(Path(ctx.workspace))


@app.put("/api/contexts/{context_id}/mcp-config")
async def put_workspace_mcp(context_id: str, request: Request, user: str = Depends(get_current_user)):
    ctx = get_context(context_id)
    if not ctx:
        raise HTTPException(404, "Context not found")
    body = await request.json()
    if not isinstance(body, dict) or "mcpServers" not in body or not isinstance(body["mcpServers"], dict):
        raise HTTPException(422, "Body must be {mcpServers: object}")
    from workspace_config import write_mcp_config
    write_mcp_config(Path(ctx.workspace), body)
    return {"ok": True}


@app.get("/api/contexts/{context_id}/permissions")
async def get_workspace_permissions(context_id: str, user: str = Depends(get_current_user)):
    ctx = get_context(context_id)
    if not ctx:
        raise HTTPException(404, "Context not found")
    from workspace_config import read_settings
    return read_settings(Path(ctx.workspace))["permissions"]


@app.put("/api/contexts/{context_id}/permissions")
async def put_workspace_permissions(context_id: str, request: Request, user: str = Depends(get_current_user)):
    ctx = get_context(context_id)
    if not ctx:
        raise HTTPException(404, "Context not found")
    body = await request.json()
    for key in ("allow", "ask", "deny"):
        if key in body and not (isinstance(body[key], list) and all(isinstance(x, str) for x in body[key])):
            raise HTTPException(422, f"{key} must be list[str]")
    from workspace_config import read_settings, write_settings
    current = read_settings(Path(ctx.workspace))
    current["permissions"] = {
        "allow": body.get("allow", current["permissions"].get("allow", [])),
        "ask": body.get("ask", current["permissions"].get("ask", [])),
        "deny": body.get("deny", current["permissions"].get("deny", [])),
    }
    write_settings(Path(ctx.workspace), current)
    return {"ok": True}


# ── File Upload ──

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".ico"}
TEXT_EXTS = {".txt", ".md", ".csv", ".json", ".xml", ".yaml", ".yml", ".toml",
             ".py", ".js", ".ts", ".tsx", ".jsx", ".html", ".css", ".sh", ".bash",
             ".rb", ".go", ".rs", ".java", ".c", ".cpp", ".h", ".sql", ".env", ".log"}
PDF_EXTS = {".pdf"}
MAX_UPLOAD_SIZE = 50 * 1024 * 1024  # 50MB


def _detect_file_type(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in TEXT_EXTS:
        return "text"
    if ext in PDF_EXTS:
        return "pdf"
    return "binary"


@app.post("/api/files/{context_id}/upload")
async def upload_files(context_id: str,
                       files: List[UploadFile] = FastAPIFile(...),
                       user: str = Depends(get_current_user)):
    ctx = get_context(context_id)
    if not ctx:
        raise HTTPException(404, "Context not found")

    upload_dir = Path(ctx.workspace) / "uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)

    results = []
    for f in files:
        content = await f.read()
        if len(content) > MAX_UPLOAD_SIZE:
            raise HTTPException(413, f"File '{f.filename}' exceeds 50MB limit")

        ts = int(time.time())
        safe_name = f"{ts}_{f.filename}"
        dest = upload_dir / safe_name
        dest.write_bytes(content)

        results.append({
            "path": str(dest),
            "type": _detect_file_type(f.filename or ""),
            "size": len(content),
            "original_name": f.filename,
        })

    return results


# ── Context Config Update ──

@app.put("/api/contexts/{context_id}/config")
async def update_context_config(context_id: str, request: Request,
                                user: str = Depends(get_current_user)):
    ctx = get_context(context_id)
    if not ctx:
        raise HTTPException(404, "Context not found")
    body = await request.json()
    import json as json_mod
    ctx_dir = Path(__file__).parent.parent / "contexts" / context_id
    config_path = ctx_dir / "context.json"
    if not config_path.exists():
        raise HTTPException(404, "Context config not found")
    config = json_mod.loads(config_path.read_text())
    UPDATABLE = ("model", "workspace", "name", "color", "description")
    for key in UPDATABLE:
        if key in body:
            config[key] = body[key]
    config_path.write_text(json_mod.dumps(config, indent=2))
    for key in UPDATABLE:
        if key in body and hasattr(ctx, key):
            setattr(ctx, key, body[key])
    from reconciler import reconcile_context
    await run_in_threadpool(reconcile_context, ctx)
    return {"ok": True}


# ── Schedules ──

class ScheduleRequest(BaseModel):
    name: str
    cron: str
    task: str
    notify_matrix_room: str | None = None


class ScheduleUpdate(BaseModel):
    name: str | None = None
    cron: str | None = None
    task: str | None = None
    enabled: bool | None = None
    notify_matrix_room: str | None = None


@app.get("/api/contexts/{context_id}/schedules")
async def get_schedules(context_id: str, user: str = Depends(get_current_user)):
    return await database.list_schedules(context_id)


@app.post("/api/contexts/{context_id}/schedules")
async def create_schedule(context_id: str, req: ScheduleRequest,
                          user: str = Depends(get_current_user)):
    ctx = get_context(context_id)
    if not ctx:
        raise HTTPException(404, "Context not found")
    sched = await database.create_schedule(
        context_id, req.name, req.cron, req.task,
        notify_matrix_room=req.notify_matrix_room,
    )
    scheduler.add_schedule_job(sched["id"], req.cron)
    return sched


@app.put("/api/schedules/{schedule_id}")
async def update_schedule(schedule_id: str, req: ScheduleUpdate,
                          user: str = Depends(get_current_user)):
    updates = req.model_dump(exclude_none=True)
    result = await database.update_schedule(schedule_id, **updates)
    if not result:
        raise HTTPException(404, "Schedule not found")
    if "cron" in updates:
        scheduler.add_schedule_job(schedule_id, updates["cron"])
    if "enabled" in updates and not updates["enabled"]:
        scheduler.remove_schedule_job(schedule_id)
    elif "enabled" in updates and updates["enabled"] and result.get("cron"):
        scheduler.add_schedule_job(schedule_id, result["cron"])
    return result


@app.delete("/api/schedules/{schedule_id}")
async def delete_schedule_endpoint(schedule_id: str, user: str = Depends(get_current_user)):
    scheduler.remove_schedule_job(schedule_id)
    deleted = await database.delete_schedule(schedule_id)
    if not deleted:
        raise HTTPException(404, "Schedule not found")
    return {"ok": True}


@app.post("/api/schedules/{schedule_id}/run")
async def run_schedule_now(schedule_id: str, user: str = Depends(get_current_user)):
    """Manually trigger a scheduled task."""
    sched = await database.get_schedule(schedule_id)
    if not sched:
        raise HTTPException(404, "Schedule not found")
    asyncio.create_task(scheduler._run_scheduled_task(schedule_id))
    return {"ok": True}


@app.get("/api/schedules/{schedule_id}/runs")
async def list_schedule_runs_endpoint(schedule_id: str, limit: int = 20,
                                      user: str = Depends(get_current_user)):
    return await database.list_schedule_runs(schedule_id, limit)


@app.get("/api/contexts/{context_id}/matrix-rooms")
async def list_matrix_rooms(context_id: str, user: str = Depends(get_current_user)):
    """Return cached Matrix rooms for the UI picker.

    Cache at backend/data/matrix_rooms_cache.json, refreshed out-of-band.
    """
    ctx = get_context(context_id)
    if not ctx:
        raise HTTPException(404, "Context not found")
    # MCP servers are now workspace-owned (.mcp.json); check workspace config
    from workspace_config import read_mcp_config
    mcp_config = read_mcp_config(Path(ctx.workspace))
    has_matrix = any("matrix" in s.lower() for s in mcp_config.get("mcpServers", {}))
    if not has_matrix:
        return []
    cache = Path(__file__).parent / "data" / "matrix_rooms_cache.json"
    if not cache.exists():
        return []
    try:
        return json.loads(cache.read_text())
    except Exception:
        return []


# ── Chat API (REST) ──

class ChatRequest(BaseModel):
    context_id: str
    message: str
    chat_id: str | None = None  # omit to start a new chat
    model: str | None = None    # e.g. "claude-opus-4-7" — overrides context default


class ChatResponse(BaseModel):
    chat_id: str
    context_id: str
    response: str
    needs_approval: bool = False
    approval_url: str | None = None


@app.post("/api/chat", response_model=ChatResponse)
async def api_chat(req: ChatRequest, user: str = Depends(get_current_user)):
    """Send a message to a context and get a synchronous response.

    - Pass ``chat_id`` to continue an existing conversation.
    - Omit it to start a fresh chat (the new chat_id is returned).
    - ``needs_approval`` is set when the agent hit a tool that requires
      human approval; open ``approval_url`` in the PWA to unblock it.
    """
    from runtime import run_agent_turn
    import turn_queue

    ctx = get_context(req.context_id)
    if not ctx:
        raise HTTPException(404, f"Context '{req.context_id}' not found")

    if req.chat_id:
        chat = await database.get_chat(req.chat_id)
        if not chat:
            raise HTTPException(404, f"Chat '{req.chat_id}' not found")
        if chat["context_id"] != req.context_id:
            raise HTTPException(400, "chat_id belongs to a different context")
        chat_id = req.chat_id
    else:
        title = (req.message[:50] + "…") if len(req.message) > 50 else req.message
        chat = await database.create_chat(req.context_id, title=title, source="api", model=req.model)
        chat_id = chat["id"]

    collected: list[str] = []

    # Parse provider flags
    stripped_message = req.message
    flag_match = FLAG_RE.match(req.message)
    if flag_match:
        stripped_message = req.message[flag_match.end():]
        await database.update_chat(chat_id, provider=flag_match.group(1).lower())

    async def on_event(event: dict):
        if event.get("type") == "token":
            collected.append(event.get("text", ""))

    async def run():
        await run_agent_turn(
            chat_id=chat_id,
            context=ctx,
            user_message=stripped_message,
            on_event=on_event,
        )

    try:
        await turn_queue.run_queued(chat_id, run)
    except Exception as exc:
        logger.exception("api_chat agent turn failed")
        raise HTTPException(500, str(exc))

    return ChatResponse(
        chat_id=chat_id,
        context_id=req.context_id,
        response="".join(collected).strip() or "(no response)",
    )


@app.post("/api/chat/stream")
async def api_chat_stream(req: ChatRequest, user: str = Depends(get_current_user)):
    """Stream agent response as Server-Sent Events.

    Each event is ``data: <json>\\n\\n``. Event types:
    - ``chat_id``   — first event, always; contains ``chat_id`` and ``context_id``
    - ``token``     — assistant text chunk
    - ``thinking``  — thinking block
    - ``tool_use``  — tool invocation (``name``, ``input``)
    - ``tool_result`` — tool output (``output``, ``is_error``)
    - ``done``      — turn complete (``session_id``, ``cost``)
    - ``error``     — unrecoverable failure (``message``)
    """
    from runtime import run_agent_turn
    import turn_queue

    ctx = get_context(req.context_id)
    if not ctx:
        raise HTTPException(404, f"Context '{req.context_id}' not found")

    if req.chat_id:
        chat = await database.get_chat(req.chat_id)
        if not chat:
            raise HTTPException(404, f"Chat '{req.chat_id}' not found")
        if chat["context_id"] != req.context_id:
            raise HTTPException(400, "chat_id belongs to a different context")
        chat_id = req.chat_id
    else:
        title = (req.message[:50] + "…") if len(req.message) > 50 else req.message
        chat = await database.create_chat(req.context_id, title=title, source="api", model=req.model)
        chat_id = chat["id"]

    # Parse provider flags
    stripped_message = req.message
    flag_match = FLAG_RE.match(req.message)
    if flag_match:
        stripped_message = req.message[flag_match.end():]
        await database.update_chat(chat_id, provider=flag_match.group(1).lower())

    queue: asyncio.Queue = asyncio.Queue()

    async def on_event(event: dict):
        await queue.put(event)

    async def run():
        try:
            await run_agent_turn(
                chat_id=chat_id,
                context=ctx,
                user_message=stripped_message,
                on_event=on_event,
            )
        except Exception as exc:
            await queue.put({"type": "error", "chat_id": chat_id, "message": str(exc)})
        finally:
            await queue.put(None)  # sentinel

    async def generate():
        yield f"data: {json.dumps({'type': 'chat_id', 'chat_id': chat_id, 'context_id': req.context_id})}\n\n"
        asyncio.create_task(turn_queue.run_queued(chat_id, run))
        while True:
            event = await queue.get()
            if event is None:
                break
            yield f"data: {json.dumps(event)}\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")


# ── General Claude API endpoint (Claude Agent SDK, Sonnet-only) ──

class CompletionRequest(BaseModel):
    system: str | None = None
    messages: list[dict]  # [{"role": "user", "content": "Hello"}]
    max_tokens: int = 12000
    temperature: float = 0


# Tools disallowed for the lightweight endpoint
_COMPLETION_DISALLOWED = {"Bash", "Edit", "Write", "NotebookEdit"}


@app.post("/api/complete")
async def api_complete(req: CompletionRequest, user: str = Depends(get_current_user)):
    """Lightweight Claude call through your Claude subscription, locked to Sonnet 4.6.

    Uses the Claude Agent SDK (no API key needed — uses your monthly Claude account).
    No context, no MCP, no persistence, no tool writes. Stateless single-turn.

    Accepts the standard Anthropic Messages format in ``messages``.
    The model is always claude-sonnet-4-6.
    """
    from claude_agent_sdk import (
        query, ClaudeAgentOptions,
        AssistantMessage, ResultMessage,
        TextBlock, ThinkingBlock,
    )

    # Build a single prompt from the messages array
    prompt_parts = []
    if req.system:
        prompt_parts.append(req.system)
    for msg in req.messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if role == "user":
            prompt_parts.append(content)
        elif role == "assistant":
            prompt_parts.append(f"[Assistant]: {content}")

    prompt = "\n\n".join(prompt_parts)

    collected: list[str] = []
    error_message: str | None = None

    try:
        async for msg in query(
            prompt=prompt,
            options=ClaudeAgentOptions(
                system_prompt="",
                cwd="/tmp",
                permission_mode="bypassPermissions",
                model="claude-sonnet-4-6",
                disallowed_tools=_COMPLETION_DISALLOWED,
                max_turns=1,
            ),
        ):
            if isinstance(msg, AssistantMessage):
                for block in msg.content:
                    if isinstance(block, TextBlock):
                        collected.append(block.text)
            elif isinstance(msg, ResultMessage):
                if msg.subtype == "error_during_execution":
                    error_message = str(msg.result)

    except Exception as exc:
        error_message = str(exc)

    # Return whatever we got — text or error
    text = "".join(collected).strip()
    if text:
        return {
            "model": "claude-sonnet-4-6",
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn",
            "usage": None,
        }

    if error_message:
        raise HTTPException(500, error_message)

    raise HTTPException(500, "No response from agent")


# ── WebSocket ──

connected_clients: dict[str, set[WebSocket]] = {}  # chat_id -> set of websockets
active_tasks: dict[str, asyncio.Task] = {}  # chat_id -> running agent task
pending_approvals: dict[str, asyncio.Future] = {}  # approval_id -> Future[bool]

FLAG_RE = re.compile(r'^--(deepseek|claude)\s*', re.IGNORECASE)


def verify_supabase_token(token: str) -> str | None:
    """Decode a Supabase JWT and check it has a valid sub claim and isn't expired."""
    try:
        # Decode without verification — token was already verified by Supabase client
        payload = jwt.decode(token, options={"verify_signature": False})
        sub = payload.get("sub")
        exp = payload.get("exp", 0)
        if sub and exp > time.time():
            return payload.get("email") or sub
    except Exception as e:
        logger.warning(f"Supabase token decode failed: {e}")
    return None


async def broadcast_to_chat(chat_id: str, event: dict):
    """Send event to all WebSocket clients watching this chat."""
    clients = connected_clients.get(chat_id, set())
    dead = set()
    for ws in clients:
        try:
            await ws.send_json(event)
        except Exception:
            dead.add(ws)
    clients -= dead


async def _run_agent(chat_id: str, context, content: str, protocol: str):
    """Run an agent turn and broadcast events in the right protocol format."""
    from runtime import run_agent_turn

    # Parse provider flags from message content
    stripped_content = content
    flag_match = FLAG_RE.match(content)
    if flag_match:
        provider_name = flag_match.group(1).lower()
        stripped_content = content[flag_match.end():]
        if not stripped_content.strip():
            await broadcast_to_chat(chat_id, {
                "type": "info",
                "chat_id": chat_id,
                "message": f"Provider switched to {provider_name}",
            })
            return
        await database.update_chat(chat_id, provider=provider_name)
        logger.info(f"Chat {chat_id} provider set to '{provider_name}' via text flag")

    async def approval_callback(cid: str, tool_name: str, tool_input: dict) -> bool:
        import uuid
        approval_id = str(uuid.uuid4())
        future = asyncio.get_event_loop().create_future()
        pending_approvals[approval_id] = future
        if protocol == "extended":
            await broadcast_to_chat(cid, {
                "type": "approval_request",
                "request_id": approval_id,
                "chat_id": cid,
                "tool_name": tool_name,
                "tool_input": tool_input,
            })
        else:
            await broadcast_to_chat(cid, {
                "type": "approval_request",
                "id": approval_id,
                "tool_name": tool_name,
                "tool_input": tool_input,
            })
        try:
            return await asyncio.wait_for(future, timeout=300)
        except asyncio.TimeoutError:
            return False

    async def on_event(event: dict):
        if protocol == "extended":
            # Translate UA events to Kiara protocol
            etype = event.get("type")
            cid = event.get("chat_id", chat_id)
            if etype == "token":
                await broadcast_to_chat(cid, {
                    "type": "assistant_text",
                    "chat_id": cid,
                    "text": event.get("text", ""),
                    "done": False,
                })
            elif etype == "tool_use":
                await broadcast_to_chat(cid, {
                    "type": "tool_use",
                    "chat_id": cid,
                    "tool_name": event.get("name", ""),
                    "tool_input": event.get("input", {}),
                })
            elif etype == "tool_result":
                await broadcast_to_chat(cid, {
                    "type": "tool_result",
                    "chat_id": cid,
                    "tool_name": "",
                    "result": event.get("output", ""),
                    "is_error": event.get("is_error", False),
                })
            elif etype == "done":
                # Send a final "done" assistant_text marker
                await broadcast_to_chat(cid, {
                    "type": "assistant_text",
                    "chat_id": cid,
                    "text": "",
                    "done": True,
                })
                await broadcast_to_chat(cid, {
                    "type": "result",
                    "chat_id": cid,
                    "session_id": event.get("session_id"),
                    "cost": event.get("cost"),
                })
            elif etype == "error":
                await broadcast_to_chat(cid, {
                    "type": "error",
                    "chat_id": cid,
                    "message": event.get("message", ""),
                })
        else:
            await broadcast_to_chat(chat_id, event)

    try:
        await run_agent_turn(
            chat_id=chat_id,
            context=context,
            user_message=stripped_content,
            on_event=on_event,
            approval_callback=approval_callback,
        )
    except asyncio.CancelledError:
        pass
    except Exception as e:
        logger.exception(f"Agent turn failed: {e}")
        await broadcast_to_chat(chat_id, {
            "type": "error",
            "chat_id": chat_id,
            "message": str(e),
        })


def _subscribe_ws(ws: WebSocket, chat_id: str, current_chat_id: str | None) -> str:
    """Subscribe ws to a chat, unsubscribing from previous."""
    if current_chat_id and current_chat_id in connected_clients:
        connected_clients[current_chat_id].discard(ws)
    connected_clients.setdefault(chat_id, set()).add(ws)
    return chat_id


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket, token: str = Query(None)):
    user: str | None = None
    protocol = "ua"  # "ua" or "extended"

    # Try URL token auth (UA PWA)
    if token:
        try:
            user = verify_token(token)
        except Exception:
            pass

    if user:
        await ws.accept()
    else:
        # Accept and wait for auth message (Kiara protocol)
        await ws.accept()

    current_chat_id: str | None = None

    try:
        while True:
            data = await ws.receive_json()
            msg_type = data.get("type")

            # ── Auth (Kiara protocol) ──
            if msg_type == "auth":
                auth_token = data.get("token", "")
                # Try UA token first
                try:
                    user = verify_token(auth_token)
                except Exception:
                    pass
                if not user:
                    # Try external token
                    user = verify_supabase_token(auth_token)
                if not user:
                    await ws.send_json({"type": "error", "message": "Authentication failed"})
                    await ws.close(code=4001, reason="Invalid token")
                    return
                protocol = "extended"
                continue

            if msg_type == "ping":
                continue

            # All other messages require auth
            if not user:
                await ws.send_json({"type": "error", "message": "Not authenticated"})
                continue

            # ── UA Protocol ──
            if msg_type == "message":
                chat_id = data.get("chat_id")
                context_id = data.get("context_id")
                content = data.get("content", "").strip()

                if not chat_id or not context_id or not content:
                    await ws.send_json({"type": "error", "message": "Missing chat_id, context_id, or content"})
                    continue

                context = get_context(context_id)
                if not context:
                    await ws.send_json({"type": "error", "message": f"Context '{context_id}' not found"})
                    continue

                current_chat_id = _subscribe_ws(ws, chat_id, current_chat_id)

                if chat_id in active_tasks:
                    active_tasks[chat_id].cancel()

                active_tasks[chat_id] = asyncio.create_task(
                    _run_agent(chat_id, context, content, "ua")
                )

            elif msg_type == "voice_message":
                chat_id = data.get("chat_id")
                content = data.get("content", "").strip()

                if not content:
                    await ws.send_json({"type": "error", "message": "Missing content"})
                    continue

                if not chat_id:
                    result = await router.classify_context(content, CONTEXTS)
                    context = CONTEXT_MAP.get(result.context_id)
                    if not context:
                        await ws.send_json({
                            "type": "error",
                            "message": f"Router returned unknown context '{result.context_id}'",
                        })
                        continue
                    chat = await database.create_chat(
                        context.id, title="Voice call", source="pwa"
                    )
                    chat_id = chat["id"]
                    await ws.send_json({
                        "type": "voice_chat_created",
                        "chat_id": chat_id,
                        "context_id": context.id,
                        "context_name": context.name,
                    })
                else:
                    chat_record = await database.get_chat(chat_id)
                    if not chat_record:
                        await ws.send_json({
                            "type": "error",
                            "message": f"Chat '{chat_id}' not found",
                        })
                        continue
                    context = CONTEXT_MAP.get(chat_record["context_id"])
                    if not context:
                        await ws.send_json({
                            "type": "error",
                            "message": f"Context '{chat_record['context_id']}' not found",
                        })
                        continue

                current_chat_id = _subscribe_ws(ws, chat_id, current_chat_id)

                if chat_id in active_tasks:
                    active_tasks[chat_id].cancel()

                active_tasks[chat_id] = asyncio.create_task(
                    _run_agent(chat_id, context, content, "ua")
                )

            elif msg_type == "approval_response":
                approval_id = data.get("id")
                approved = data.get("approved", False)
                future = pending_approvals.pop(approval_id, None)
                if future and not future.done():
                    future.set_result(approved)

            elif msg_type == "subscribe":
                chat_id = data.get("chat_id")
                if chat_id:
                    current_chat_id = _subscribe_ws(ws, chat_id, current_chat_id)

            # ── Extended (Dashboard) Protocol ──
            elif msg_type == "list_chats":
                context_id = data.get("room_id") or data.get("context_id", "client-ops")
                chats = await database.list_chats(context_id)
                await ws.send_json({
                    "type": "chat_list",
                    "chats": [
                        {
                            "chat_id": c["id"],
                            "title": c.get("title", "New Chat"),
                            "context_id": c.get("context_id", context_id),
                            "session_id": c.get("session_id"),
                            "created_at": c.get("created_at", ""),
                            "updated_at": c.get("updated_at", ""),
                        }
                        for c in chats
                    ],
                })

            elif msg_type == "new_chat":
                context_id = data.get("context_id", "client-ops")
                content = data.get("content", "").strip()

                context = get_context(context_id)
                if not context:
                    await ws.send_json({"type": "error", "message": f"Context '{context_id}' not found"})
                    continue

                chat = await database.create_chat(context_id)
                chat_id = chat["id"]
                title = (content[:80] + "...") if len(content) > 80 else (content or "New Chat")
                await database.update_chat(chat_id, title=title)

                await ws.send_json({
                    "type": "chat_created",
                    "chat_id": chat_id,
                    "title": title,
                    "context_id": context_id,
                    "initial_content": content or None,
                })

                current_chat_id = _subscribe_ws(ws, chat_id, current_chat_id)

                if content:
                    if chat_id in active_tasks:
                        active_tasks[chat_id].cancel()
                    active_tasks[chat_id] = asyncio.create_task(
                        _run_agent(chat_id, context, content, "extended")
                    )

            elif msg_type == "send_message":
                chat_id = data.get("chat_id")
                content = data.get("content", "").strip()

                if not chat_id or not content:
                    await ws.send_json({"type": "error", "message": "Missing chat_id or content"})
                    continue

                chat = await database.get_chat(chat_id)
                if not chat:
                    await ws.send_json({"type": "error", "message": "Chat not found"})
                    continue

                context_id = chat.get("context_id")
                context = get_context(context_id)
                if not context:
                    await ws.send_json({"type": "error", "message": f"Context '{context_id}' not found"})
                    continue

                current_chat_id = _subscribe_ws(ws, chat_id, current_chat_id)

                if chat_id in active_tasks:
                    active_tasks[chat_id].cancel()

                active_tasks[chat_id] = asyncio.create_task(
                    _run_agent(chat_id, context, content, "extended")
                )

            elif msg_type == "get_history":
                chat_id = data.get("chat_id")
                if not chat_id:
                    continue
                messages = await database.list_messages(chat_id)
                items = []
                for m in messages:
                    role = m.get("role", "")
                    if role == "user":
                        items.append({"kind": "user", "content": m.get("content", "")})
                    elif role == "assistant":
                        items.append({"kind": "assistant", "content": m.get("content", ""), "done": True})
                    elif role == "tool_use":
                        items.append({
                            "kind": "tool_use",
                            "tool_name": m.get("tool_name", ""),
                            "tool_input": json.loads(m["tool_input"]) if m.get("tool_input") else {},
                        })
                    elif role == "tool_result":
                        items.append({
                            "kind": "tool_result",
                            "tool_name": m.get("tool_name", ""),
                            "result": m.get("content", ""),
                            "is_error": False,
                        })
                await ws.send_json({"type": "chat_history", "chat_id": chat_id, "items": items})

            elif msg_type == "delete_chat":
                chat_id = data.get("chat_id")
                if chat_id:
                    await database.delete_chat(chat_id)
                    await ws.send_json({"type": "chat_deleted", "chat_id": chat_id})

            elif msg_type == "stop_generation":
                chat_id = data.get("chat_id")
                if chat_id and chat_id in active_tasks:
                    active_tasks[chat_id].cancel()
                    del active_tasks[chat_id]
                    await ws.send_json({"type": "generation_stopped", "chat_id": chat_id})

            elif msg_type == "approve_tool":
                request_id = data.get("request_id")
                future = pending_approvals.pop(request_id, None)
                if future and not future.done():
                    future.set_result(True)

            elif msg_type == "reject_tool":
                request_id = data.get("request_id")
                future = pending_approvals.pop(request_id, None)
                if future and not future.done():
                    future.set_result(False)

    except WebSocketDisconnect:
        pass
    finally:
        if current_chat_id and current_chat_id in connected_clients:
            connected_clients[current_chat_id].discard(ws)
