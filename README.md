# Ultimate Assistant

A multi-context AI infrastructure layer built on the **Claude Agent SDK**.

The idea: give Claude a persistent, structured context per domain — a business, a client, a workflow — and expose each as a dedicated API endpoint. The same FastAPI backend powers N dashboards with zero context leakage between them. Adding a new context takes about 10 minutes.

Built and run in production. Happy to demo live.

---

## How it works

### Context = endpoint + instructions + memory

Every context is a directory with three things:

```
contexts/
├── personal/
│   ├── context.json    # id, name, color, workspace path, model
│   ├── CLAUDE.md       # system instructions scoped to this domain
│   └── memory/
│       └── MEMORY.md   # persistent facts injected into every conversation
├── job-search/
│   ├── context.json
│   ├── CLAUDE.md
│   └── memory/
│       └── MEMORY.md
└── client-ops/
    ├── context.json
    ├── CLAUDE.md
    └── memory/
        └── MEMORY.md
```

The backend loads all contexts at startup. Each one gets:
- Its own REST endpoint: `POST /chat/{context_id}`
- Its own WebSocket stream: `WS /ws` → `subscribe {context_id}`
- Its own conversation history in the database
- Its own `MEMORY.md` injected as persistent context

Contexts are fully isolated — no cross-contamination.

### Claude Agent SDK at the core

Each conversation turn calls the Claude Agent SDK directly, with the context's `CLAUDE.md` as the system prompt and `MEMORY.md` pre-pended as persistent memory:

```python
# runtime.py (simplified)
from claude_agent_sdk import query, ClaudeAgentOptions

async def run_agent_turn(chat_id, context, user_message, on_event, approval_callback):
    system_prompt = build_system_prompt(context)  # CLAUDE.md + MEMORY.md
    options = ClaudeAgentOptions(
        model=context.model or DEFAULT_MODEL,
        system_prompt=system_prompt,
        tools=get_tools_for_context(context),
        approval_callback=approval_callback,
    )
    async for event in query(messages=history, options=options):
        await on_event(event)
```

This means each context gets its own full Claude agent with its own tool access, instructions, and memory — not a shared bot with a system-prompt prefix.

### Haiku router for Telegram / quick-send

Incoming messages that don't specify a context are classified by a lightweight Haiku model:

```python
# router.py
ROUTER_MODEL = "claude-haiku-4-5-20251001"

# Reads all context descriptions and picks the best match
# "remind me about the meeting tomorrow" → personal (confidence 0.9)
# "any new logistics PM roles this week?" → job-search (confidence 0.95)
```

### MCP servers for live data

Two FastMCP servers extend what Claude can do inside each context:

- **`mcp/gmail/`** — read/send email, manage calendar, tasks (Google APIs)
- **`mcp/matrix/`** — read/send messages on a Matrix homeserver

Each context's `context.json` declares which MCP servers it gets access to. A `job-search` context gets the Gmail server (to send digest emails); a `client-ops` context can get both.

---

## Architecture

```
┌─────────────────────────────────────────────────────┐
│                   Clients                            │
│  React PWA  ·  Telegram Bot  ·  External Dashboard  │
└──────────────┬──────────────┬───────────────────────┘
               │ REST/WS      │ REST/WS
┌──────────────▼──────────────▼───────────────────────┐
│              FastAPI Backend (server.py)             │
│                                                      │
│  POST /chat/{context_id}   →  run agent turn         │
│  WS   /ws                  →  streaming events       │
│  GET  /contexts            →  list all contexts      │
│  GET  /chats/{context_id}  →  conversation history   │
│                                                      │
│  ┌─────────────────────────────────────────────┐    │
│  │           Context Registry                  │    │
│  │  personal · job-search · client-ops · ...   │    │
│  └──────────────────┬──────────────────────────┘    │
│                     │                                │
│  ┌──────────────────▼──────────────────────────┐    │
│  │        Claude Agent SDK (runtime.py)         │    │
│  │  system = CLAUDE.md + MEMORY.md              │    │
│  │  tools  = MCP servers scoped to context      │    │
│  └──────────────────┬──────────────────────────┘    │
│                     │                                │
│  ┌──────────────────▼──────────────────────────┐    │
│  │            MCP Servers                      │    │
│  │   gmail-mcp  ·  matrix-mcp  ·  custom       │    │
│  └─────────────────────────────────────────────┘    │
│                                                      │
│  PostgreSQL (conversation history + context state)   │
└─────────────────────────────────────────────────────┘
```

---

## Example: job-search context

One of the contexts running in production is a job-search agent. It:

1. Fans out parallel search agents across LinkedIn, Indeed, and company career pages
2. Deduplicates against a `seen_urls.txt` list
3. Scores each role on a rubric (domain fit, seniority, location, company stage)
4. Generates a tailored resume for roles scoring 9+ (HTML → PDF)
5. Inserts results to a Supabase table backing a live dashboard
6. Sends a daily email digest via the Gmail MCP server

This runs on a cron schedule. It's how I found and researched Burq.

---

## Adding a new context

```bash
mkdir -p contexts/my-new-context/memory
```

`contexts/my-new-context/context.json`:
```json
{
  "name": "My New Context",
  "color": "#6366f1",
  "workspace": "/workspaces/my-new-context",
  "description": "What this context does and which keywords route here.",
  "model": "claude-sonnet-4-6"
}
```

`contexts/my-new-context/CLAUDE.md`:
```markdown
# My New Context

You are a [role] assistant. Your job is to [purpose].

## Capabilities
- ...

## Memory
`memory/MEMORY.md` holds: [what persistent facts matter here]
```

Restart the server. The new context is live with its own endpoint, its own conversation history, and its own Claude agent.

---

## Stack

- **Backend**: Python / FastAPI / asyncio
- **AI**: Claude Agent SDK (`claude-agent-sdk`) — Sonnet 4.6 default, per-context model override
- **Router**: Claude Haiku 4.5 (context classification)
- **MCP servers**: FastMCP (Gmail + Matrix + custom)
- **Database**: PostgreSQL (conversation history, context state)
- **Frontend**: React + TypeScript + Vite PWA
- **Deploy**: PM2 + nginx + VPS

---

## Setup

```bash
cd backend
pip install -r requirements.txt

cp ../.env.example ../.env
# Fill in UA_JWT_SECRET, UA_USERNAME, UA_PASSWORD, DATABASE_URL, ANTHROPIC_API_KEY

python server.py
```

The server reads all `contexts/*/context.json` files at startup and registers them automatically.

---

## Project layout

```
ultimate-assistant/
├── backend/          # FastAPI server, agent runtime, context registry
│   ├── server.py     # REST + WebSocket API
│   ├── runtime.py    # Claude Agent SDK integration
│   ├── contexts.py   # Context registry (loads contexts/ dir)
│   ├── router.py     # Haiku-based context classifier
│   ├── database.py   # Conversation history
│   ├── auth.py       # JWT authentication
│   └── scheduler.py  # Cron-scheduled context runs
├── contexts/         # One directory per context (add yours here)
│   ├── personal/
│   ├── job-search/
│   └── client-ops/
├── mcp/              # FastMCP servers
│   ├── gmail/        # Google APIs (email, calendar, tasks)
│   └── matrix/       # Matrix messaging
└── pwa/              # React PWA frontend
```
