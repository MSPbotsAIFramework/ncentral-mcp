"""GeneratedClient: /api prefix handling and write retry policy. Offline."""
import json

import httpx
import pytest

from ncentral_mcp.api_client import GeneratedClient, NcentralClient, NcentralCredentials, NcentralError


def _client():
    return GeneratedClient(NcentralClient(NcentralCredentials("https://nc.example.test", "jwt-test")))


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    import asyncio

    async def _fast(*a, **k):
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast)


def _patch(monkeypatch, status, calls):
    async def send(self, request, **kw):
        await request.aread()
        calls.append(request)
        if request.url.path == "/api/auth/authenticate":
            return httpx.Response(200, json={"tokens": {"access": {"token": "tok"}}}, request=request)
        return httpx.Response(status, json={"message": "x"}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)


async def test_api_prefix_is_not_doubled(monkeypatch):
    calls = []
    _patch(monkeypatch, 200, calls)
    await _client().request("PUT", "/api/devices/5/assets/lifecycle-info", json_body={"cost": 1})
    last = calls[-1]
    assert last.method == "PUT" and last.url.path == "/api/devices/5/assets/lifecycle-info"
    assert json.loads(last.content) == {"cost": 1}
    assert last.headers["authorization"] == "Bearer tok"


@pytest.mark.parametrize("path", ["/devices", "api/devices", "/apix/devices"])
async def test_bad_path_rejected(monkeypatch, path):
    calls = []
    _patch(monkeypatch, 200, calls)
    with pytest.raises(NcentralError):
        await _client().request("GET", path)
    assert calls == []


@pytest.mark.parametrize("status", [500, 503])
async def test_write_not_retried_on_5xx(monkeypatch, status):
    calls = []
    _patch(monkeypatch, status, calls)
    with pytest.raises(NcentralError):
        await _client().request("PATCH", "/api/devices/5/assets/lifecycle-info", json_body={"cost": 1})
    assert len([c for c in calls if c.url.path != "/api/auth/authenticate"]) == 1


async def test_read_retried_on_5xx(monkeypatch):
    calls = []
    _patch(monkeypatch, 500, calls)
    with pytest.raises(NcentralError):
        await _client().request("GET", "/api/devices")
    assert len([c for c in calls if c.url.path != "/api/auth/authenticate"]) == 3


async def test_server_registers_generated_tools_only_with_grant_gate():
    from ncentral_mcp.server import create_mcp_server
    from ncentral_mcp.tools.generated_ops import OPS

    plain = {t.name for t in await create_mcp_server().list_tools()}
    gated = {t.name for t in await create_mcp_server(check_grant=lambda name: False).list_tools()}
    names = {o["name"] for o in OPS}
    assert len(names) == 10 and not (names & plain)
    served = {o["name"] for o in OPS if o["cls"] == "read"}  # only plain reads are registered (SERVED)
    assert served <= gated and plain <= gated and not ((names - served) & gated)
