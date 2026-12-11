"""Services: MCP servers the admin approved, reached by the worker as an MCP client.

The admin fixes a service's name, URL and Pond grant (`boring-crocodile-admin
service-add`). The service registers with the control plane over HTTP, which
forwards `{name, url}` to the worker of every granted Pond. From then on the
registry pings the service with MCP `server/discover` (no token; `_meta`
clientInfo name = this Pond) and calls reach it as stateless Streamable HTTP
requests that carry a bearer token the control plane minted for this Pond and
this service. The agent's own token never leaves the control plane.

Outcomes are data: an unknown service is `not_found`, one that missed its last
ping `unavailable`. A valid tool outcome keeps the service's status, code,
message and details. Other tool or JSON-RPC errors have unknown effects.
A connection that fails after sending is a failure: the request may have run,
and it is not re-sent.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import time
from collections.abc import Awaitable, Callable, Generator
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any, TypeVar, cast

import httpx2
import mcp_types as types
from boring_registry import POND_BUDGET_HEADER, PING_TIMEOUT_SECONDS, POND_CALL_SECONDS, Entry, Registry
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from mcp_types.version import LATEST_MODERN_VERSION

from .service_contract import SERVICE_NAME, service_ping_timeout, service_url
from .outcomes import Failed, Refused


class ServiceFailure(RuntimeError):
    """A downstream failed/unknown outcome: may have effects, never a refusal."""
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data
        super().__init__(json.dumps(data, separators=(",", ":"), ensure_ascii=False))

MAX_SERVICES = 32
CALL_TIMEOUT_SECONDS = POND_CALL_SECONDS
MAX_TOOL_PAGES = 20
MAX_TOOLS = 1000
# The SDK prefixes a tool's ToolError text with this and the tool's name.
TOOL_ERROR_PREFIX = "Error executing tool "
_T = TypeVar("_T")
_CALL: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("service_call", default=None)


class _Bearer(httpx2.Auth):
    """Authorization for the call in progress, if any, and its HTTP status.

    The SDK sends each request from the context of the code that issued it, so
    a token set around one call reaches only that call's requests. Pings run
    in the registry's own tasks and carry none. The SDK reports a non-2xx
    answer without its status, so the status is kept here.
    """

    def auth_flow(self, request: httpx2.Request) -> Generator[httpx2.Request, httpx2.Response, None]:
        call = _CALL.get()
        if call is None:
            yield request
            return
        request.headers["Authorization"] = f"Bearer {call['token']}"
        request.headers[POND_BUDGET_HEADER] = str(max(0, int((call["deadline"] - time.monotonic()) * 1000)))
        call["status"] = (yield request).status_code


def _cause(error: BaseException) -> BaseException:
    """The one exception inside the SDK's task-group wrapping."""
    while isinstance(error, BaseExceptionGroup) and len(error.exceptions) == 1:
        error = error.exceptions[0]
    return error


async def _never_pinged() -> bool:
    raise RuntimeError("a transient granted entry is not part of the heartbeat")


def _tool_refusal(result: types.CallToolResult) -> Refused | ServiceFailure:
    """Classify a tool error without erasing failed/possibly-affected outcomes.

    The service states its code and message as structured content
    `{status, code, message, ...}`, or as that JSON object for the text of a ToolError.
    Any other tool error is `upstream_error` with the service's text.
    """
    data: object = result.structured_content
    text = " ".join(item.text for item in result.content if isinstance(item, types.TextContent))
    if not isinstance(data, dict):
        body = text.partition(": ")[2] if text.startswith(TOOL_ERROR_PREFIX) else text
        try:
            data = json.loads(body)
        except ValueError:
            data = None
    if isinstance(data, dict) and data.get("status") in ("refused", "failed"):
        extra = {key: value for key, value in data.items() if key not in ("status", "code", "message")}
        try:
            cls = Refused if data["status"] == "refused" else Failed
            outcome = cls(data["code"], data["message"], **extra)
        except (KeyError, TypeError, ValueError):
            pass  # An invalid downstream outcome is an unknown tool failure.
        else:
            return outcome if isinstance(outcome, Refused) else ServiceFailure(outcome.as_data())
    return ServiceFailure(Failed("upstream_error", text or "service tool error",
                                 effects="unknown").as_data())


class Services:
    """Registered services of one Pond, kept alive by the registry's heartbeat."""

    def __init__(self, pond: str, registry: Registry | None = None) -> None:
        self.pond = pond
        self.registry = registry or Registry()
        # Stateless service requests share connections, but never cookies.
        cookies = CookieJar(policy=DefaultCookiePolicy(allowed_domains=()))
        self.http = httpx2.AsyncClient(auth=_Bearer(), timeout=httpx2.Timeout(CALL_TIMEOUT_SECONDS),
                                      trust_env=False, cookies=cookies)

    async def _request(self, url: str, call: dict[str, Any] | None,
                       send: Callable[[Client], Awaitable[_T]]) -> _T:
        """One stateless MCP request: no session, nothing to keep."""
        reset = _CALL.set(call)
        try:
            async with Client(streamable_http_client(url, http_client=self.http,
                                                     terminate_on_close=False),
                              mode=LATEST_MODERN_VERSION, cache=None,
                              client_info=types.Implementation(name=self.pond, version="")) as client:
                return await send(client)
        except BaseExceptionGroup as group:
            cause = _cause(group)
            if isinstance(cause, Exception):
                raise cause from None
            raise
        finally:
            _CALL.reset(reset)

    def register(self, request: dict[str, object]) -> dict[str, Any]:
        """Forwarded by the control plane, which authenticated the service."""
        name, url = request.get("name"), request.get("url")
        if not isinstance(name, str) or not SERVICE_NAME.fullmatch(name) or not isinstance(url, str):
            raise Refused("invalid_request", "a service registers with its name and url")
        try:
            service_url(url)
        except ValueError as error:
            raise Refused("invalid_request", str(error)) from None
        timeout = request.get("ping_timeout_seconds", PING_TIMEOUT_SECONDS)
        try:
            service_ping_timeout(timeout)
        except ValueError as error:
            raise Refused("invalid_request", str(error)) from None
        identity = f"service/{name}"
        if self.registry.get(identity) is None and len(self.registry.list()) >= MAX_SERVICES:
            raise Refused("limit", "the service registry is full")

        async def ping() -> bool:
            await self._request(url, None, lambda client: client.session.send_discover(
                LATEST_MODERN_VERSION))
            return True

        return self.registry.register(identity, ping, details={"name": name, "url": url},
                                      timeout=cast(float, timeout))

    def forget(self, name: object) -> dict[str, object]:
        """The control plane withdrew this Pond's grant: stop pinging and listing it."""
        if not isinstance(name, str) or not SERVICE_NAME.fullmatch(name):
            raise Refused("invalid_request", "service must be a name")
        return {"forgotten": self.registry.remove(f"service/{name}")}

    def list(self) -> dict[str, object]:
        return {"services": [{
            "name": entry.details["name"], "available": entry.available,
            "misses": entry.misses, "last_miss": entry.last_miss,
        } for entry in self.registry.list()]}

    def _available(self, name: object) -> Entry:
        if not isinstance(name, str):
            raise Refused("invalid_request", "service must be a name")
        entry = self.registry.get(f"service/{name}")
        if entry is None:
            raise Refused("not_found", "no such service is registered with this Pond")
        if not entry.available:
            raise Refused("unavailable", f"{name} missed its last ping: {entry.last_miss}")
        return entry

    async def _call(self, entry: Entry, token: object, method: str,
                    send: Callable[[Client], Awaitable[_T]], timeout: float | None = None) -> _T:
        if not isinstance(token, str) or not token:
            raise Refused("invalid_request", "a service request needs the control plane's token")
        name, url = entry.details["name"], entry.details["url"]
        # The caller's time left (a carried deadline), never more than the service contract.
        limit = CALL_TIMEOUT_SECONDS if timeout is None else min(CALL_TIMEOUT_SECONDS, timeout)
        if limit <= 0:
            raise Refused("not_admitted", f"no time left for {method} to {name}; nothing was sent")
        call: dict[str, Any] = {"token": token, "deadline": time.monotonic() + limit}
        try:
            return await asyncio.wait_for(self._request(url, call, send), limit)
        except httpx2.ConnectError:
            raise Refused("unavailable", f"{name} accepts no connection at {url}; "
                          "nothing was sent") from None
        except MCPError as error:
            if call.get("status") in (401, 403):
                raise Refused("forbidden", "the service rejected the call token") from None
            raise ServiceFailure(Failed("upstream_error", error.message,
                                        service_code=error.code, effects="unknown").as_data()) from None
        except asyncio.TimeoutError:
            raise TimeoutError(f"{name} did not answer {method} within {limit:g} s; "
                               "the request may have run") from None
        except httpx2.TransportError as error:
            raise ConnectionError(f"the connection to {name} failed during {method} "
                                  f"({type(error).__name__}: {error}); the request may have run") from None

    def _granted(self, name: object, grant: dict[str, object]) -> Entry:
        """A fresh authority grant admits a direct caller without a Pond heartbeat.

        The caller must obtain this grant from its authenticated authority, never
        from model arguments. URL validation and downstream handling stay here.
        """
        if grant.get("name") != name:
            raise Refused("forbidden", "grant names another service")
        url = grant.get("url")
        if not isinstance(name, str) or not SERVICE_NAME.fullmatch(name) or not isinstance(url, str):
            raise Refused("invalid_request", "a grant names a service and its url")
        try:
            service_url(url)
        except ValueError as error:
            raise Refused("invalid_request", str(error)) from None
        # A transient entry for this call only: the shared heartbeat registry
        # (its liveness, misses and capacity) stays the heartbeat's own.
        now = time.monotonic()
        return Entry(f"service/{name}", _never_pinged, {"name": name, "url": url}, now, now)

    async def describe(self, name: object, token: object, *, grant: dict[str, object] | None = None,
                       timeout: float | None = None) -> dict[str, object]:
        """The service's tools, as its MCP tools/list states them."""
        entry = self._granted(name, grant) if grant is not None else self._available(name)
        async def list_all(client: Client) -> list[types.Tool]:
            tools: list[types.Tool] = []
            seen: set[str] = set()
            cursor: str | None = None
            for _ in range(MAX_TOOL_PAGES):
                request = (types.ListToolsRequest() if cursor is None else
                           types.ListToolsRequest(params=types.PaginatedRequestParams(cursor=cursor)))
                page = await client.session.send_request(request, types.ListToolsResult)
                tools.extend(page.tools)
                if len(tools) > MAX_TOOLS:
                    raise Refused("limit", "the service lists too many tools")
                cursor = page.next_cursor
                if cursor is None:
                    return tools
                if not cursor or cursor in seen:
                    raise Refused("upstream_error", "the service returned an invalid tool-list cursor")
                seen.add(cursor)
            raise Refused("limit", "the service lists too many pages of tools")

        tools = await self._call(entry, token, "tools/list", list_all, timeout)
        return {"service": name, "tools": [tool.model_dump(by_alias=True, mode="json", exclude_none=True)
                                           for tool in tools]}

    async def call(self, name: object, tool: object, arguments: object, token: object, *,
                   grant: dict[str, object] | None = None, timeout: float | None = None) -> dict[str, object]:
        """One MCP tools/call; the service owns the tool's argument validation. `timeout`:
        the caller's time left, capped by CALL_TIMEOUT_SECONDS; zero or less is refused
        (`not_admitted`) before anything is sent. A timeout or broken connection after sending
        raises (the call may have run); the service's own refusal comes back with its code."""
        entry = self._granted(name, grant) if grant is not None else self._available(name)
        if not isinstance(tool, str) or not tool:
            raise Refused("invalid_request", "tool must be a nonempty name")
        if not isinstance(arguments, dict):
            raise Refused("invalid_request", "arguments must be an object")
        request = types.CallToolRequest(params=types.CallToolRequestParams(name=tool, arguments=arguments))
        result = await self._call(entry, token, "tools/call", lambda client: client.session.send_request(
            request, types.CallToolResult), timeout)
        if result.is_error:
            raise _tool_refusal(result)
        answer: dict[str, object] = {"content": [item.model_dump(by_alias=True, mode="json", exclude_none=True)
                                                 for item in result.content]}
        if result.structured_content is not None:
            answer["structuredContent"] = result.structured_content
        return answer

    async def dispatch(self, request: dict[str, object]) -> dict[str, object]:
        operation = request.get("operation")
        keys = set(request) - {"request_id"}
        if operation == "service_register" and keys == {"operation", "name", "url", "ping_timeout_seconds"}:
            return self.register(request)
        if operation == "service_forget" and keys == {"operation", "name"}:
            return self.forget(request["name"])
        if operation == "service_list" and keys == {"operation"}:
            return self.list()
        if operation == "service_describe" and keys == {"operation", "service", "token"}:
            return await self.describe(request["service"], request["token"])
        if operation == "service_call" and keys == {"operation", "service", "tool", "arguments", "token"}:
            return await self.call(request["service"], request["tool"], request["arguments"], request["token"])
        raise Refused("invalid_request", "invalid service worker envelope")

    async def close(self) -> None:
        await self.http.aclose()
