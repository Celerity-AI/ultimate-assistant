import logging
import os

logger = logging.getLogger(__name__)


def run(mcp, *, default_port: int):
    transport = os.environ.get("MCP_TRANSPORT", "stdio")
    if transport == "stdio":
        mcp.run(transport="stdio")
    elif transport == "http":
        _run_http(mcp, default_port=default_port)
    else:
        raise ValueError(f"Unknown MCP_TRANSPORT: {transport!r}")


def _run_http(mcp, *, default_port: int):
    import uvicorn
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import JSONResponse

    token = os.environ.get("UA_MCP_TOKEN")
    if not token:
        raise RuntimeError("UA_MCP_TOKEN must be set when MCP_TRANSPORT=http")

    expected = f"Bearer {token}"

    class BearerAuth(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            if request.url.path == "/healthz":
                return JSONResponse({"ok": True})
            if request.headers.get("authorization") != expected:
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            return await call_next(request)

    app = mcp.streamable_http_app()
    app.add_middleware(BearerAuth)

    host = os.environ.get("MCP_HTTP_HOST", "127.0.0.1")
    port = int(os.environ.get("MCP_HTTP_PORT", str(default_port)))
    logger.info("Starting MCP server (http) on %s:%s", host, port)
    uvicorn.run(app, host=host, port=port, log_level="info")
