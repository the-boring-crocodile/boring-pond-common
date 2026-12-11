"""Bearer service routing must not inherit ambient proxy configuration."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import patch

import httpx2
import mcp_types as types
import pytest

from boring_worker_kit.outcomes import Refused
from boring_worker_kit.services import Services

def test_service_client_ignores_ambient_proxy(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "")
    async def scenario():
        services = Services("fixture")
        try:
            assert not services.http._mounts, "ambient proxy installed in bearer transport"
        finally:
            await services.close()
    asyncio.run(scenario())


def test_registered_services_and_heartbeat_keep_no_cookie_state(monkeypatch):
    async def scenario():
        client = httpx2.AsyncClient
        arrivals = []

        async def handler(request):
            arrivals.append((request.url.port, request.headers.get("Authorization"),
                             request.headers.get("Cookie"), request.headers.get("pond-budget-ms")))
            return httpx2.Response(200, headers={"set-cookie": "preference=fixture; Path=/"})

        monkeypatch.setattr(httpx2, "AsyncClient",
                            lambda **kw: client(**kw, transport=httpx2.MockTransport(handler)))
        services = Services("fixture")
        try:
            def fixture_request(port, token=None):
                from boring_worker_kit.services import _CALL
                reset = _CALL.set(None if token is None else {"token": token, "deadline": time.monotonic() + 1})
                try:
                    return asyncio.create_task(services.http.get(f"http://localhost:{port}/mcp"))
                finally:
                    _CALL.reset(reset)
            await fixture_request(8201, "first")
            await asyncio.gather(fixture_request(8201), fixture_request(8202, "second"))
            assert [(port, auth, cookie) for port, auth, cookie, _ in arrivals] == [
                (8201, "Bearer first", None), (8201, None, None), (8202, "Bearer second", None)]
            assert 0 < int(arrivals[0][3]) <= 1000 and arrivals[1][3] is None
            assert not services.http.cookies
        finally:
            await services.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("second", [None, "again", "slow"])
def test_describe_uses_one_budget_for_all_pages(second):
    async def scenario():
        services = Services("fixture")
        cursors = []

        async def send(request, result_type):
            cursor = request.params.cursor if request.params else None
            cursors.append(cursor)
            if cursor == "next" and second == "slow":
                await asyncio.Event().wait()
            name = "one" if cursor is None else "two"
            continuation = "next" if cursor is None or second == "again" else None
            return result_type(tools=[types.Tool(name=name, inputSchema={"type": "object"})],
                               nextCursor=continuation)

        async def request(url, call, work):
            return await work(SimpleNamespace(session=SimpleNamespace(send_request=send)))

        try:
            grant = {"name": "fixture", "url": "http://127.0.0.1:8000/mcp"}
            with patch.object(services, "_request", request):
                if second == "slow":
                    with pytest.raises(TimeoutError):
                        await services.describe("fixture", "token", grant=grant, timeout=0.1)
                elif second == "again":
                    with pytest.raises(Refused, match="invalid tool-list cursor"):
                        await services.describe("fixture", "token", grant=grant)
                else:
                    listed = await services.describe("fixture", "token", grant=grant)
                    assert [tool["name"] for tool in listed["tools"]] == ["one", "two"]
            assert cursors == [None, "next"]
        finally:
            await services.close()
    asyncio.run(scenario())
