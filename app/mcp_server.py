"""The platform as an MCP server: any MCP client (Claude Desktop, an IDE, another
agent) can start research, poll it, read the cited report and compare architectures.

Two transports, one implementation:

- **Streamable HTTP at ``/mcp``**, inside the API process and behind the gateway
  layer (request IDs, API keys when enabled, rate limits, size limits, tracing).
- **stdio**: ``python -m app.mcp_server`` for clients that launch a local process.

The tools are a thin adapter over the REST API, called **in-process** (an httpx
ASGI client against the same FastAPI app, no network hop). MCP and REST therefore
share one implementation of validation, input guardrails, idempotency, rate limits
and error handling; a REST ``problem+json`` error becomes an MCP tool error.
"""

from __future__ import annotations

import asyncio
import functools
import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from fastapi import FastAPI
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from app.core import metrics
from app.core.config import Settings

INSTRUCTIONS = (
    "Deep research platform. Call start_research with a question (optionally an architecture: "
    "react, plan_parallel or critique), then poll get_research_status until the status is done, "
    "failed or cancelled, then call get_research_result for the cited report. compare_architectures "
    "runs every architecture on one question and stores a judged comparison; poll get_comparison. "
    "Research runs in the background and usually takes one to several minutes."
)


class ResearchApiError(Exception):
    """A REST call returned an error; the message carries the problem title and detail."""


class ApiClient:
    """Calls the FastAPI app in-process, forwarding the caller's API key."""

    def __init__(self, app: FastAPI, api_key: str | None = None) -> None:
        self.app = app
        self.api_key = api_key

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = {"X-API-Key": self.api_key} if self.api_key else {}
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://localhost", headers=headers
        ) as http:
            response = await http.request(method, path, **kwargs)
        body = response.json() if response.content else {}
        if response.status_code >= 400:
            title = body.get("title", f"HTTP {response.status_code}") if isinstance(body, dict) else ""
            detail = body.get("detail", "") if isinstance(body, dict) else str(body)
            raise ResearchApiError(f"{title}: {detail}".strip(": "))
        return body


def _counted(name: str, fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Count calls per tool. ``functools.wraps`` keeps the tool's signature visible
    (FastMCP builds the input schema from it)."""

    @functools.wraps(fn)
    async def wrapper(**kwargs: Any) -> Any:
        try:
            result = await fn(**kwargs)
        except Exception:
            metrics.MCP_SERVER_REQUESTS.labels(name, "error").inc()
            raise
        metrics.MCP_SERVER_REQUESTS.labels(name, "ok").inc()
        return result

    return wrapper


def build_mcp(settings: Settings, api: ApiClient) -> FastMCP:
    mcp = FastMCP(
        "deep-research",
        instructions=INSTRUCTIONS,
        stateless_http=True,  # every call is independent; no MCP session state to keep
        json_response=True,
        streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=settings.mcp_allowed_hosts,
            allowed_origins=[f"http://{h}" for h in settings.mcp_allowed_hosts]
            + [f"https://{h}" for h in settings.mcp_allowed_hosts],
        ),
    )

    def tool(fn: Callable[..., Awaitable[Any]]) -> None:
        mcp.add_tool(_counted(fn.__name__, fn), name=fn.__name__, description=fn.__doc__)

    async def list_architectures() -> dict[str, Any]:
        """The available agent architectures, how each controls its research, and its graph."""
        return {"architectures": await api.request("GET", "/research/architectures")}

    async def start_research(query: str, architecture: str | None = None) -> dict[str, Any]:
        """Start a background research run for one question. Returns run_id; poll
        get_research_status. architecture: react, plan_parallel or critique (default
        from server settings)."""
        body: dict[str, Any] = {"query": query}
        if architecture:
            body["architecture"] = architecture
        result: dict[str, Any] = await api.request("POST", "/research/query", json=body)
        return result

    async def get_research_status(run_id: str) -> dict[str, Any]:
        """Status (queued, planning, running, done, failed, cancelled), phase and progress of a run."""
        result: dict[str, Any] = await api.request("GET", f"/research/{run_id}/status")
        return result

    async def get_research_result(run_id: str) -> dict[str, Any]:
        """The finished run's cited report (markdown and structured), its sources and usage."""
        result: dict[str, Any] = await api.request("GET", f"/research/{run_id}/result")
        if isinstance(result, dict) and "status" in result and "report" not in result:
            raise ResearchApiError(
                f"Run not finished yet: status {result['status']}. Poll get_research_status."
            )
        return result

    async def cancel_research(run_id: str) -> dict[str, Any]:
        """Cancel a queued or running run."""
        result: dict[str, Any] = await api.request("POST", f"/research/{run_id}/cancel")
        return result

    async def compare_architectures(query: str) -> dict[str, Any]:
        """Run the question on every architecture, then judge them. Returns comparison_id; poll get_comparison."""
        result: dict[str, Any] = await api.request("POST", "/research/compare", json={"query": query})
        return result

    async def get_comparison(comparison_id: str) -> dict[str, Any]:
        """A comparison's runs, and once evaluated: per-run scores, rationale, winner and summary."""
        result: dict[str, Any] = await api.request("GET", f"/research/compare/{comparison_id}")
        return result

    for fn in (
        list_architectures,
        start_research,
        get_research_status,
        get_research_result,
        cancel_research,
        compare_architectures,
        get_comparison,
    ):
        tool(fn)

    @mcp.resource("research://runs/{run_id}/report", mime_type="text/markdown")
    async def report_resource(run_id: str) -> str:
        """The run's report as markdown."""
        result = await api.request("GET", f"/research/{run_id}/result")
        if "markdown" not in result:
            raise ResearchApiError(f"Run not finished yet: status {result.get('status')}.")
        return str(result["markdown"])

    @mcp.resource("research://runs/{run_id}/trace", mime_type="application/json")
    async def trace_resource(run_id: str) -> str:
        """The run's recorded steps, plan versions and guardrail events."""
        return json.dumps(await api.request("GET", f"/research/{run_id}/trace"))

    return mcp


def mount_mcp(app: FastAPI, settings: Settings) -> FastMCP:
    """Serve MCP at /mcp inside the API. Internal calls carry the first configured
    API key: the /mcp request itself already passed the gateway's auth check."""
    key = settings.api_keys[0].get_secret_value() if settings.api_keys else None
    mcp = build_mcp(settings, ApiClient(app, api_key=key))
    app.router.routes.extend(mcp.streamable_http_app().routes)
    return mcp


# --------------------------------------------------------------------------- stdio


async def _run_stdio() -> None:
    from app.core.config import get_settings
    from app.main import create_app

    # stdout is the MCP channel here: logs must go to stderr or they corrupt it.
    settings = get_settings().model_copy(update={"log_stream": "stderr"})
    app = create_app(settings)
    key = settings.api_keys[0].get_secret_value() if settings.api_keys else None
    mcp = build_mcp(settings, ApiClient(app, api_key=key))
    async with app.router.lifespan_context(app):
        await mcp.run_stdio_async()


def main() -> None:
    """``python -m app.mcp_server``: MCP over stdio (needs DATABASE_URL and a running worker)."""
    asyncio.run(_run_stdio())


if __name__ == "__main__":
    main()
